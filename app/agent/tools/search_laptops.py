import uuid
from typing import Optional

from langchain_core.tools import tool
from sqlmodel import Session, select

from app.laptops.brand_model import LaptopBrand
from app.laptops.options_service import is_configurable
from app.purposes import PURPOSES, normalize_purpose
from app.laptops.family_service import closest_to_budget, deduplicate_by_family
from app.laptops.pickscore_adapter import get_scoring_data, laptop_to_scorable
from app.laptops.pickscore_general import USE_CASE_PRIORITIES
from app.pickscore.engine import calculate_pick_score
from app.users.models import LaptopUserPreference
from app.rag.evaluation import log_pipeline_result
from app.rag.gating import relevance_gate
from app.rag.reranker import RankedCandidate, UserConstraints, rerank
from app.rag.relaxation import needs_relaxation, relax_and_retry
from app.rag import retrieval as _retrieval
from app.rag.retrieval import retrieve_candidates
from app.database import engine
from app.logger import get_logger

logger = get_logger(__name__)

# Hard ceiling on how many laptops a single search emits into the agent's
# context. See the _run_search slice for why this is the main tokens-per-minute
# lever. Tune here (not per-call) if the Gemini quota changes.
_MAX_RESULTS = 6

# The canonical labels, imported rather than restated. This set used to be
# {"Gaming", "Creative", "Programming", "Office"} — a second vocabulary that
# shared exactly one member with the questionnaire's, so four of five stored
# purposes were rewritten to "Office" on the way into reranking.
_KNOWN_PURPOSES = set(PURPOSES)


def _normalize_purpose(purpose: Optional[str]) -> list[str]:
    """
    No purpose is a valid state; an unrecognised one is not.

    The old version coerced anything it did not recognise to "Office", which
    made a wrong purpose and a right one indistinguishable downstream. Now it
    raises, and the model sees the allowed values in the error — the tool
    argument comes from an LLM, so a loud failure it can correct on the next
    step is strictly better than a silent rewrite nobody can see.
    """
    if not purpose or not purpose.strip():
        return []
    return [normalize_purpose(purpose)]


def _pick_scores_for(
    top: list[RankedCandidate],
    session: Session,
    user_pref: Optional[LaptopUserPreference] = None,
) -> dict[str, dict]:
    """
    PickScore for the gated top results only — personalized when the caller
    passes the authenticated user's preference row, general-mode otherwise
    (the eval harness and signed-in users without a questionnaire row).
    Ranges + benchmark tuples are fetched once and reused for every laptop.
    Keyed by str(laptop_id).

    Only the composite score and a compact top-3 factor summary are exposed —
    the full 8-factor breakdown would bloat the LLM context and overflow the
    eval harness's 3,000-char per-output truncation at top_k=10.
    """
    ranges, cpu_benchmarks, gpu_benchmarks = get_scoring_data(session)

    brand_names: dict[uuid.UUID, str] = {}
    scores: dict[str, dict] = {}
    for rc in top:
        laptop = rc._laptop  # type: ignore[attr-defined]
        if laptop.brand_id not in brand_names:
            brand = session.get(LaptopBrand, laptop.brand_id)
            brand_names[laptop.brand_id] = brand.name if brand else ""
        product = laptop_to_scorable(laptop, brand_names[laptop.brand_id])
        # General mode scores with the General Use profile, not DEFAULT_PRIORITY,
        # so a chat card shows the number the details page's General Use tab
        # does. Ignored when user_pref is set (their priorities win).
        resp = calculate_pick_score(
            product, user_pref, ranges, cpu_benchmarks, gpu_benchmarks,
            priority_override=USE_CASE_PRIORITIES["general_use"],
        )
        top_factors = sorted(resp.breakdown, key=lambda f: f.contribution, reverse=True)[:3]
        if resp.flags.get("score_withheld"):
            # Explicit, not absent (ADR-0016). A missing pick_score key means
            # "scoring failed"; this says "could not be scored, and why", so
            # the agent can relay it instead of quietly dropping the badge.
            scores[str(laptop.id)] = {
                "pick_score": None,
                "pick_score_unavailable": (
                    "neither the CPU nor the GPU could be identified, so this "
                    "laptop has no Pick Score -- do not state or estimate one"
                ),
            }
            continue
        scores[str(laptop.id)] = {
            "pick_score": resp.score,
            "pick_score_top_factors": ", ".join(
                f"{f.factor} {f.raw_score:.0f}" for f in top_factors
            ),
        }
    return scores


def _to_result_dict(rc: RankedCandidate) -> dict:
    laptop = rc._laptop  # type: ignore[attr-defined]
    # final_score / penalty_reasons / bonus_reasons are internal reranker
    # diagnostics — the gate/relaxation stages read them off the RankedCandidate
    # object, never this dict, and no downstream consumer (router persistence,
    # frontend cards) uses them either. Kept out of the emitted payload so they
    # don't inflate the LLM context on every follow-up step (Gemini free-tier
    # tokens-per-minute is the binding limit).
    out = {
        "laptop_id": str(laptop.id),
        "model_code": laptop.model_code,
        "product_name": rc.product_name,
        "price_rm": rc.price_rm,
        "processor_model": laptop.processor_model,
        "gpu_model": laptop.gpu_model,
        "ram_gb": laptop.ram_gb,
        "storage_gb": laptop.ssd_gb,
        "storage_type": laptop.storage_type,
        "weight_kg": laptop.weight_kg,
        "battery_wh": laptop.battery_wh,
        "display_size_inch": laptop.display_size_inch,
        "similarity_score": rc.similarity_score,
    }
    if getattr(laptop, "price_source", None) == "estimated":
        out["price_is_estimated"] = True  # the prompt says to tell the user; absent otherwise
    return out


_SEARCH_LAPTOPS_DOC = """
    Search the PickWise laptop catalog with the full retrieve -> rerank ->
    relax -> gate precision pipeline (pgvector semantic search, corrected
    against explicit constraints).

    Args:
        user_query: The user's natural-language description of what they want
            (e.g. "lightweight laptop for programming and long battery life").
        weight_max: Max weight in kg. Use when the user asks for something
                    light/portable (e.g. 1.5 for "thin and light"). May be
                    auto-relaxed in 0.2kg steps if nothing viable is found.
        budget_max: Maximum price in RM. Applied as a hard filter, but may be
            auto-relaxed in small steps if nothing viable is found.
        brand: Brand name (e.g. "Apple", "Asus"). Treated as a soft preference,
            not a hard filter — laptops from other brands can still appear if
            they otherwise match well.
        purpose: One of "Office/Study", "Programming/Development", "Gaming",
            "Creative Work", or "General Use". Any other value is rejected —
            omit the argument if the user has not said what they need it for.
        top_k: Max number of results to return on a successful match.

    Returns:
        A dict with:
        - results: list of matching laptops (empty when confidence is "low").
          Each result carries pick_score (0-100 deterministic hardware/value
          score) and pick_score_top_factors (its top scoring factors).
        - score_mode: "personalized" when pick_score values are weighted by
          the user's saved preference profile, "general" (the General Use
          weighting) otherwise.
        - confidence: "high" if good matches were found, "low" otherwise.
        - bottleneck: "budget" | "weight_limit" | "general" | None — only set
          when confidence is "low". Explains what's blocking a good match.
        - message: a ready-to-use clarifying question when confidence is
          "low" — you MUST relay this (or your own paraphrase of it) to the
          user instead of saying nothing was found and stopping.
        - relaxation_notice: set when a constraint had to be auto-relaxed to
          find any viable results — mention this to the user.
    """


def _run_search(
    user_query: str,
    budget_max: Optional[float] = None,
    weight_max: Optional[float] = None,
    brand: Optional[str] = None,
    purpose: Optional[str] = None,
    top_k: int = 10,
    user_id: Optional[uuid.UUID] = None,
) -> dict:
    constraints = UserConstraints(
        budget=budget_max,
        weight_limit=weight_max,
        purpose=_normalize_purpose(purpose),
        brand_preferences=[brand.lower()] if brand else [],
    )

    # Embed before the session opens, as hybrid_search does: the embedding
    # call (up to embedding_timeout_s x attempts) must not run inside a
    # transaction. retrieve_candidates and every relaxation retry then read
    # the cached vector.
    _retrieval.prefetch_query_vector(user_query)

    with Session(engine) as session:
        # user_id is bound by make_search_laptops() from the authenticated
        # request — never an LLM-visible argument (a model could fabricate it).
        user_pref = None
        if user_id is not None:
            user_pref = session.exec(
                select(LaptopUserPreference).where(LaptopUserPreference.user_id == user_id)
            ).first()

        candidates = retrieve_candidates(
            user_query, session, budget_max=budget_max, weight_max=weight_max
        )
        # Read before relaxation: a relaxation retry re-enters the same
        # retrieval function against the same embedding API, so if the first
        # call fell back every retry did too.
        retrieval_fallback = any(c.from_fallback for c in candidates)
        ranked = rerank(candidates, constraints)

        relaxation = None
        if needs_relaxation(ranked):
            relaxation = relax_and_retry(user_query, constraints, session)
            ranked = relaxation.candidates if relaxation else []

        # The ceiling the surviving candidates were actually retrieved under —
        # relaxation may have raised it. Family deduplication picks the member
        # nearest this, so it has to be the budget in force, not the one the
        # user first said, or the representative would be chosen against a
        # constraint no candidate was filtered by.
        effective_budget = (
            relaxation.relaxed_value
            if relaxation is not None and relaxation.relaxed_field == "budget"
            else budget_max
        )

        gate = relevance_gate(ranked)

        try:
            log_pipeline_result(
                gate=gate,
                query=user_query,
                relaxation=relaxation,
                # So DELETE /auth/me can find the search text this user typed.
                user_id=user_id,
                session=session,
                retrieval_fallback=retrieval_fallback,
            )
        except Exception:
            logger.exception("search_laptops: failed to log pipeline result")

        score_mode = "personalized" if user_pref else "general"

        if gate.status == "gated":
            return {
                "results": [],
                "score_mode": score_mode,
                "confidence": "low",
                "bottleneck": gate.bottleneck,
                "message": gate.message,
                "relaxation_notice": None,
            }

        # Collapse configuration variants before the slice, never after: the
        # catalog stores one row per RAM/SSD/CPU config, so a single machine
        # can fill five of six shortlist slots and crowd out every alternative.
        # Deduplicating after the cut would just leave a shorter list of the
        # same one product. Laptops with no family pass through ungrouped —
        # see family_service for why guessing is worse than leaving them.
        #
        # With a budget stated, each family is represented by the config
        # nearest that budget rather than by its best-ranked (usually
        # cheapest-matching) member, so a family spanning RM 4,500-8,000
        # answers a RM 5,000 question and a RM 8,000 one differently.
        deduped = deduplicate_by_family(
            gate.candidates,
            family_id_of=lambda rc: rc._laptop.family_id,  # type: ignore[attr-defined]
            prefer=(
                closest_to_budget(lambda rc: rc.price_rm, effective_budget)
                if effective_budget is not None
                else None
            ),
        )

        # Hard ceiling regardless of the top_k the LLM requests: every result
        # is re-sent in context on each follow-up reasoning step, so this is
        # the single biggest lever on tokens-per-minute. Six is plenty for a
        # chat shortlist (the frontend renders these as cards).
        top = deduped[: min(top_k, _MAX_RESULTS)]

        # PickScore failure must not take down the search itself — results
        # just go out unscored (pick_score stays absent, persisted as NULL).
        try:
            pick_scores = _pick_scores_for(top, session, user_pref)
        except Exception:
            logger.exception("search_laptops: PickScore computation failed")
            pick_scores = {}
            score_mode = "general"

        results = []
        for rc in top:
            d = _to_result_dict(rc)
            d.update(pick_scores.get(d["laptop_id"], {}))
            # A flag only: the options themselves would not fit the eval's 4,500
            # characters per output; get_configuration_options returns them.
            if is_configurable(session, rc._laptop.id):  # type: ignore[attr-defined]
                d["configurable"] = True
            results.append(d)

        return {
            "results": results,
            "score_mode": score_mode,
            "confidence": "high",
            "bottleneck": None,
            "message": None,
            "relaxation_notice": relaxation.user_message if relaxation else None,
        }


def _make_search_fn(user_id: Optional[uuid.UUID]):
    def search_laptops(
        user_query: str,
        budget_max: Optional[float] = None,
        weight_max: Optional[float] = None,
        brand: Optional[str] = None,
        purpose: Optional[str] = None,
        top_k: int = 10,
    ) -> dict:
        return _run_search(user_query, budget_max, weight_max, brand, purpose, top_k, user_id)

    search_laptops.__doc__ = _SEARCH_LAPTOPS_DOC
    return search_laptops


# Module-level tool: general-mode scores. Used by ALL_TOOLS (and therefore the
# eval harness), and by requests with no usable preference row.
search_laptops = tool(_make_search_fn(None))


def make_search_laptops(user_id: Optional[uuid.UUID]):
    """Per-request search_laptops bound to the authenticated user, so
    pick_score comes out personalized when their preference row exists.
    Same tool name, docstring, and arg schema as the module-level tool —
    the LLM cannot tell them apart."""
    if user_id is None:
        return search_laptops
    return tool(_make_search_fn(user_id))
