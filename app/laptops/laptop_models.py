import uuid
from enum import Enum
from typing import TYPE_CHECKING, List, Optional, Dict, Any
from datetime import datetime, timezone
from pydantic import field_validator
from sqlmodel import Relationship, SQLModel, Field
from sqlalchemy import Boolean, Column, DateTime, Index, JSON, String, Text, UniqueConstraint, event, func, select as sa_select, text
from sqlalchemy.orm import column_property
from pydantic import computed_field
from sqlalchemy.dialects.postgresql import JSONB
from pgvector.sqlalchemy import Vector

from app.laptops.laptop_category_model import LaptopCategory

if TYPE_CHECKING:
    from app.taxonomy.category_model import Category


class LaptopStatus(str, Enum):
    """Catalog listing state. Only ACTIVE laptops are recommendable — see
    app/rag/retrieval.py, which filters on this for every agent search."""
    ACTIVE = "active"
    INACTIVE = "inactive"
    # A real machine no longer sold: found by name, never recommended (ADR-0009 II).
    DISCONTINUED = "discontinued"
    SUSPENDED = "suspended"  # hidden everywhere; same spelling as users.status, deliberately


LAPTOP_STATUS_VALUES = {s.value for s in LaptopStatus}


def _validate_status(value: Optional[str]) -> Optional[str]:
    """Kept as a plain VARCHAR column (like users.status) rather than a native
    Postgres enum, so adding a state later needs no ALTER TYPE migration —
    validation lives here at the API boundary instead."""
    if value is None:
        return value
    if value not in LAPTOP_STATUS_VALUES:
        raise ValueError(
            f"status must be one of {sorted(LAPTOP_STATUS_VALUES)}, got {value!r}"
        )
    return value

# Base model for laptops, not tied to any specific database table
class LaptopBase(SQLModel):
    # Part 1: Core Identifiers & Categorization
    brand_id: uuid.UUID = Field(foreign_key="laptop_brands.id")
    # The coarse product line this configuration belongs to (see
    # app/laptops/family_model.py). Nullable on purpose and null by default:
    # a null passes through family deduplication untouched, while a WRONG
    # family_id silently hides a machine the user could have bought. Nothing
    # guesses — POST /families/regroup surfaces the nulls as a work queue.
    family_id: Optional[uuid.UUID] = Field(
        default=None, foreign_key="laptop_family.id", index=True, nullable=True
    )
    model_code: str = Field(unique=True, index=True)
    product_name: str
    release_year: Optional[int] = None
    price_rm: float
    status: str = Field(
        default=LaptopStatus.ACTIVE.value,
        description="Listing status: 'active', 'inactive', 'discontinued', or 'suspended'. Only 'active' laptops are returned by the agent's search_laptops tool.",
    )

    # Part 2: Processor & AI Engine
    processor_brand: Optional[str] = None
    processor_model: str 
    processor_ghz: Optional[str] = None 
    cpu_cores: Optional[int] = None
    cpu_threads: Optional[int] = None
    npu_model: Optional[str] = None
    npu_tops: Optional[float] = None
    ai_ready: bool = Field(default=False)
    ai_features: List[str] = Field(default_factory=list, sa_column=Column(JSONB))

    # Part 3: Graphics & Hardware Acceleration
    gpu_brand: Optional[str] = None
    gpu_model: str
    gpu_cores: Optional[int] = None
    media_engine_details: Optional[str] = None

    # Part 4: Memory & Storage
    ram_gb: int
    ram_type: Optional[str] = None
    ram_upgradable: bool = Field(default=False)
    max_ram_gb: Optional[int] = None

    ssd_gb: int
    storage_type: Optional[str] = None
    storage_upgradable: bool = Field(default=False)
    expansion_slots_summary: Optional[str] = None 

    # Part 5: Display & External Video
    display_size_inch: float
    display_resolution: Optional[str] = None
    display_type: Optional[str] = None
    display_refresh_rate_hz: Optional[int] = None
    display_brightness_nits: Optional[int] = None
    touchscreen: bool = Field(default=False)
    external_display_support: Optional[str] = None

    # Part 6: Build, Battery & Connectivity
    weight_kg: Optional[float]  # null = unknown (an Apple parse that failed, 10a)
    dimensions_cm: Optional[str] = None
    battery_wh: float 
    power_supply_details: Optional[str] = None 
    os: Optional[str] = None
    colors: List[str] = Field(default_factory=list, sa_column=Column(JSONB)) 
    ports_summary: List[str] = Field(default_factory=list, sa_column=Column(JSONB)) 
    wifi_standard: Optional[str] = None 
    bluetooth_version: Optional[str] = None 

    # Part 7: Peripherals, Input & Audio
    keyboard_touchpad_details: Optional[str] = None
    audio_details: Optional[str] = None
    camera_details: Optional[str] = None
    facial_recognition: bool = Field(default=False)
    fingerprint_reader: Optional[bool] = Field(default=False)  # null = unknown, 10a

    # Part 8: Security, Certifications & Extras
    security_features: Optional[str] = None  # Captures TPM, BIOS protection, McAfee
    materials_and_certifications: Optional[str] = None  # Captures MIL-STD 810H, REACH
    microsoft_office_included: bool = Field(default=False)
    bundled_accessories: Optional[str] = None 
    warranty_details: Optional[str] = None 

    # Part 9: RAG & LLM Embedding Block
    # Used strictly for footnotes, extreme edge cases, and legal disclaimers
    raw_specs: Dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB))
    image_urls: List[str] = Field(default_factory=list, sa_column=Column(JSONB))

    # Runs on LaptopCreate/LaptopRead (SQLModel skips validation on table=True
    # models), which is enough — every write comes in through LaptopCreate or
    # LaptopUpdate.
    @field_validator("status")
    @classmethod
    def check_status(cls, value: str) -> str:
        return _validate_status(value)  # type: ignore[return-value]

# DB Table Model
class Laptop(LaptopBase, table=True):
    __tablename__ = "laptops"  # type: ignore
    __table_args__ = (
        Index(
            "uq_laptops_manufacturer_sku", "manufacturer_sku", unique=True,
            postgresql_where=text("manufacturer_sku IS NOT NULL"),
        ),
    )
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # The maker's SKU, which the product guides key on. Filled by the processor
    # only when one raw row became one variant: with several, which one is the
    # SKU would be a guess. Not on LaptopBase, so no request body can set it.
    manufacturer_sku: Optional[str] = Field(default=None, sa_column=Column(String(64), nullable=True))
    # Apple's part numbers for this configuration, one per colour (MGDN4ZP/A silver,
    # MGDR4ZP/A space black), from the Apple MY buy page. The buy-page processor matches
    # on these first. Not on LaptopBase, so no request body can set it.
    part_numbers: Optional[list] = Field(default=None, sa_column=Column(JSONB, nullable=True))
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # "Last Checked" on the details page: the last time a scrape/process or an
    # admin confirmed price_rm, changed or not. LaptopPriceHistory records only
    # changes, so it cannot answer that. NULL means no trustworthy check date.
    # Not on LaptopBase, so no create/update body can set it directly.
    price_checked_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Step 11: the go-live check is holding this laptop. Set by the processor on every
    # laptop it inserts (always `inactive`); cleared when the check passes it, or when
    # an admin changes its status. The check (app/laptops/go_live.py) reads only rows
    # with this set, so a laptop set inactive by hand is never activated by it.
    # Not on LaptopBase, so no request body can set it.
    go_live_held: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false"))
    )
    # Who discontinued this laptop: `hp_rule` when the weekly run did (its SKUs were all off
    # HP's store), so a later run may send it back through the go-live check; null for
    # everything else, a laptop an admin discontinued by hand included, which no run
    # re-activates. Cleared by any admin status change (PUT /laptops/{id}).
    # Not on LaptopBase, so no request body can set it.
    discontinued_by: Optional[str] = Field(default=None, sa_column=Column(String(20), nullable=True))
    # The conditions the last go-live check found failing, for the admin catalog.
    # Null when not held, or held and not checked yet.
    go_live_failures: Optional[list] = Field(default=None, sa_column=Column(JSONB, nullable=True))
    # The Dashboard's "latest catalog change", which PickScore staleness is
    # judged against. Set by _deactivate_unpriced on every ORM insert/update;
    # Core UPDATEs bypass it.
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )

    # 1. Embeddings cascade (1-to-1)
    embedding: Optional["LaptopEmbedding"] = Relationship(
        back_populates="laptop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 2. Price History cascade
    price_history: List["LaptopPriceHistory"] = Relationship(
        back_populates="laptop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 3. PickScore cache rows cascade
    pick_scores: List["LaptopPickScore"] = Relationship(
        back_populates="laptop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 3c. Every SKU this laptop is sold under (step 11, decision 15): derived
    skus: List["LaptopSku"] = Relationship(
        back_populates="laptop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 3d. Guide rows an admin reviewed (price_guide_reviews): derived, go with the laptop
    guide_reviews: List["PriceGuideReview"] = Relationship(
        back_populates="laptop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 3b. Education price (step 10d): derived, at most one row
    edu_price: Optional["LaptopEduPrice"] = Relationship(
        back_populates="laptop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"}
    )

    # 4. Many-to-Many Categories link table cascade.
    # No passive_deletes: that would hand the junction rows to a database-level
    # ON DELETE CASCADE, and laptop_categories.laptop_id (like every FK to
    # laptops.id) is NO ACTION — so nothing would delete them and the parent
    # delete would fail on the FK.
    category_links: List["LaptopCategory"] = Relationship(
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "overlaps": "categories",
        }
    )
    categories: List["Category"] = Relationship(
        back_populates="laptops",
        link_model=LaptopCategory
    )


# A laptop with no price is not sellable, and `price_rm = 0` is the schema's
# "price unknown" (see LaptopPriceHistory and the processor's upsert) -- so it
# belongs in the awaiting-a-price work queue, which ADR-0009 says is `inactive`.
# Done as a mapper event rather than at the four write sites (POST /laptops/,
# PUT /laptops/{id}, and the processor's insert and update branches) because
# every one of them ends in a flush of this class, and a guard per caller is a
# guard the fifth caller will not have.
#
# One direction only, and never out of `suspended`: `suspended` is the retired
# archive, and demoting it would file a discontinued machine in the list of
# machines to go find a price for. Restoring a price does NOT re-activate --
# that is an admin decision (an `inactive` row may be delisted for other
# reasons), so status stays put until someone sets it.
#
# The same event stamps updated_at, for the same reason: every write path ends
# here. SQLAlchemy runs before_update for any dirty Laptop, so a category or
# family change counts as a catalog change too.
@event.listens_for(Laptop, "before_insert")
@event.listens_for(Laptop, "before_update")
def _deactivate_unpriced(_mapper, _connection, target: "Laptop") -> None:
    target.updated_at = datetime.now(timezone.utc)
    if not target.price_rm and target.status == LaptopStatus.ACTIVE.value:
        target.status = LaptopStatus.INACTIVE.value


class LaptopRead(LaptopBase):
    id: uuid.UUID
    created_at: datetime
    price_checked_at: Optional[datetime] = None
    go_live_held: bool = False
    go_live_failures: Optional[list] = None
    # Where the current price came from (null on the oldest rows); see PriceSource.
    price_source: Optional[str] = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def price_is_estimated(self) -> bool:
        return self.price_source == PriceSource.ESTIMATED.value


class LaptopLastPriceRead(LaptopRead):
    """GET /laptops/{id} and GET /saved/: a discontinued laptop's last official price.
    Null otherwise, and null when there is no recorded price."""
    last_official_price_rm: Optional[float] = None
    last_official_price_at: Optional[datetime] = None


def last_official_fields(laptop: "Laptop") -> dict:
    """The two LaptopLastPriceRead fields for *laptop*: empty unless discontinued."""
    if laptop.status != LaptopStatus.DISCONTINUED.value:
        return {}
    price, at = last_official_price(laptop.price_rm, laptop.price_checked_at,
                                    [(h.price_rm, h.recorded_at, h.source) for h in laptop.price_history])
    return {"last_official_price_rm": price, "last_official_price_at": at}


class LaptopDetailRead(LaptopLastPriceRead):
    # Marketplace search links (GET /laptops/{id} only). No prices from them.
    shopee_search_url: str
    lazada_search_url: str

class LaptopCreate(LaptopBase):
    pass


# AI Vector Embedding
class LaptopEmbedding(SQLModel, table=True):
    __tablename__ = "laptop_embeddings"  # type: ignore
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    laptop_id: uuid.UUID = Field(foreign_key="laptops.id", unique=True)
    laptop: Optional["Laptop"] = Relationship(back_populates="embedding")
    embedding: Any = Field(sa_column=Column(Vector(768)))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class HybridSearchRequest(SQLModel):
    query: str
    budget_max: Optional[float] = None
    brand: Optional[str] = None
    top_k: int = Field(default=10, le=50)


class LaptopSearchResult(SQLModel):
    laptop_id: uuid.UUID
    product_name: str
    price_rm: float
    similarity_score: float


class PriceSource(str, Enum):
    PAGE = "page"  # scraped from the maker's page
    APPLE_BUY_PAGE = "apple-buy-page"  # Apple's own price, from the Apple MY buy page
    GUIDE = "guide"  # a product guide import
    MANUAL = "manual"  # typed in by an admin
    WEBSITE = "website"  # read by hand off the maker's website
    ESTIMATED = "estimated"  # a guess from a reference (a retailer, a sibling): lowest priority


# Every price before 2026-11-01 (null source) came from a maker's site or Jack, so all
# of these count; a source added later is not official until it is listed here.
# An estimate is never official: it is a reference price, and a discontinued laptop's
# "last official price" must not show one.
OFFICIAL_SOURCES = {None, *(s.value for s in PriceSource if s is not PriceSource.ESTIMATED)}


def last_official_price(price_rm, price_checked_at, history) -> tuple[Optional[float], Optional[datetime]]:
    """The discontinued details page's "Last official price" (ADR-0009 Amendment II).
    history: (price_rm, recorded_at, source) rows. The newest official row, or price_rm
    with price_checked_at when that check is newer and the newest row of all is official
    (price_rm is that row's price). RM 0 is no price, never shown: (None, None)."""
    utc = lambda d: d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    # recorded_at is a naive UTC column, price_checked_at an aware one.
    price_checked_at = utc(price_checked_at)
    rows = sorted(((p, utc(at), src) for p, at, src in history), key=lambda r: r[1])
    found = [(p, at) for p, at, src in rows if src in OFFICIAL_SOURCES and p]
    if price_rm and price_checked_at and (not rows or rows[-1][2] in OFFICIAL_SOURCES)             and (not found or price_checked_at > found[-1][1]):
        found.append((price_rm, price_checked_at))
    return found[-1] if found else (None, None)


class LaptopPriceHistory(SQLModel, table=True):
    __tablename__ = "laptop_price_history"  # type: ignore
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    laptop_id: uuid.UUID = Field(foreign_key="laptops.id", index=True)
    laptop: Optional["Laptop"] = Relationship(back_populates="price_history")
    price_rm: float
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Where this price came from. Null on rows older than the column, which
    # counts as "not a guide": the import never overwrites those.
    source: Optional[str] = Field(default=None, max_length=20)
    price_guide_id: Optional[uuid.UUID] = Field(default=None, foreign_key="price_guides.id")
    # For an "estimated" price: the page it was taken from and/or a short note saying why.
    source_url: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    source_note: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))


class LaptopPriceHistoryRead(SQLModel):
    price_rm: float
    recorded_at: datetime
    source: Optional[str] = None
    source_url: Optional[str] = None
    source_note: Optional[str] = None


# The source of the laptop's current price: the newest history row's. A read-only, always
# in-sync column on Laptop (no write site to keep up), so every LaptopRead carries it.
Laptop.__mapper__.add_property("price_source", column_property(
    sa_select(LaptopPriceHistory.source)
    .where(LaptopPriceHistory.laptop_id == Laptop.id)
    .order_by(LaptopPriceHistory.recorded_at.desc())
    .limit(1).scalar_subquery()
))


# Precomputed general-mode PickScore, one row per laptop x use case. The table
# lives here, next to Laptop's other children, rather than in pickscore_general
# (which owns the weight profiles and the generation logic): Laptop.pick_scores
# names this class as a string, and SQLAlchemy can only resolve that name once
# the class has been imported. pickscore_general imports pickscore_adapter,
# which imports this module — so importing it from here would deadlock the
# import graph whenever pickscore_adapter is the entry point. It is re-exported
# from pickscore_general, so existing importers are unaffected.
class LaptopPickScore(SQLModel, table=True):
    __tablename__ = "laptop_pick_scores"  # type: ignore
    __table_args__ = (
        UniqueConstraint("laptop_id", "use_case", name="uq_laptop_pick_scores_laptop_use_case"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    laptop_id: uuid.UUID = Field(foreign_key="laptops.id", index=True)
    laptop: Optional["Laptop"] = Relationship(back_populates="pick_scores")
    use_case: str = Field(index=True)  # slug from pickscore_general.USE_CASE_PRIORITIES
    # Nullable so a withheld score is an EXPLICIT absence (ADR-0016). The row
    # is still written, with flags.score_withheld saying why -- a missing row
    # and a withheld score look identical to a caller, and that ambiguity is
    # the whole thing being fixed.
    score: Optional[int] = Field(default=None, nullable=True)
    breakdown: list = Field(default_factory=list, sa_column=Column(JSON))
    flags: dict = Field(default_factory=dict, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class LaptopEduPrice(SQLModel, table=True):
    """A laptop's education-store price (step 10d, decided 2026-11-10). Brand-neutral:
    `source` says whose store. Read only by the details page's Edu toggle
    (options_service): never by Pico, rankings, budget filters, the scoring ranges or
    generate-all, which tests/unit/test_edu_price_guard.py holds. Not in
    laptop_price_history, and it has its own checked-at date. Declared here, like
    LaptopPickScore, so Laptop's delete cascade can name it."""
    __tablename__ = "laptop_edu_prices"  # type: ignore

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    laptop_id: uuid.UUID = Field(foreign_key="laptops.id", unique=True)
    laptop: Optional["Laptop"] = Relationship(back_populates="edu_price")
    price_rm: float
    source: str = Field(max_length=40)             # "apple_my_edu"
    source_url: Optional[str] = None
    # Stamped on every successful check, changed or not.
    checked_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    price_changed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


class PriceGuideDecision(str, Enum):
    KEPT = "kept"  # the stored price stays
    USED_GUIDE = "used_guide"  # "Use guide price" wrote the guide's price


class PriceGuideReview(SQLModel, table=True):
    """A guide row an admin has decided on (Jack, 2026-11-15). It leaves the waiting and
    differs lists, and the weekly email's counts, until the guide price for this laptop
    and SKU differs from `guide_price_rm`; a later guide with the same price stays
    reviewed. `guide_sku` is in sku_key form (-W and -WP one). Declared here, like
    LaptopSku, so Laptop's delete cascade can name it."""
    __tablename__ = "price_guide_reviews"  # type: ignore
    __table_args__ = (UniqueConstraint("laptop_id", "guide_id", name="uq_price_guide_reviews_laptop_guide"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    laptop_id: uuid.UUID = Field(foreign_key="laptops.id", index=True)
    laptop: Optional["Laptop"] = Relationship(back_populates="guide_reviews")
    guide_id: uuid.UUID = Field(foreign_key="price_guides.id", index=True)
    guide_sku: str = Field(max_length=64)
    guide_price_rm: float
    decision: str = Field(max_length=20)
    # Null after the admin who decided deletes their account (DELETE /auth/me).
    reviewed_by: Optional[uuid.UUID] = Field(default=None, foreign_key="users.id")
    reviewed_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )


class LaptopSku(SQLModel, table=True):
    """One SKU a laptop is sold under (plan step 11, decisions 15 and 16). One machine has
    several: HP has a page and a part number per colour, and ROG renames a SKU and keeps
    the specs. A table, not a column on `laptops`: a SKU belongs to one laptop only, which
    the unique index holds, the processor looks a laptop up by it, and each SKU has its
    own colour and its own last price (the laptop keeps the lowest). The processor writes
    a row for every SKU it sees, the first one included; `laptops.manufacturer_sku` stays
    the SKU the product guides match on. Declared here, like LaptopPickScore, so Laptop's
    delete cascade can name it."""
    __tablename__ = "laptop_skus"  # type: ignore

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    laptop_id: uuid.UUID = Field(foreign_key="laptops.id", index=True)
    laptop: Optional["Laptop"] = Relationship(back_populates="skus")
    sku: str = Field(sa_column=Column(String(64), nullable=False, unique=True))
    # The colour name the page gives ("Starlit blue aluminum"), when it gives one.
    colour: Optional[str] = None
    # The price this SKU's page showed when it was last processed. Null: none was read.
    price_rm: Optional[float] = None
    # When a scrape first found this SKU off the store (HP: the page says Discontinued or
    # redirects to the listing); null while it is on sale. The laptop's price ignores it.
    gone_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
    # When a weekly run's scrape last saw this SKU on its page (-W and -WP read as one).
    # Null: not seen since tracking started (2026-11-15). Read by the weekly email's
    # "SKUs no longer on their page"; never changes a status.
    last_seen_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True),
    )


class LaptopUpdate(SQLModel):
    # Part 1: Core Identifiers & Categorization
    brand_id: Optional[uuid.UUID] = None
    model_code: Optional[str] = None
    product_name: Optional[str] = None
    release_year: Optional[int] = None
    price_rm: Optional[float] = None
    # Not a column: the admin checked the price and it is still right, so bump
    # price_checked_at without a price change. Popped before the setattr loop.
    price_confirmed: bool = False
    status: Optional[str] = Field(
        default=None, description="'active', 'inactive', 'discontinued', or 'suspended'"
    )

    # Part 2: Processor & AI Engine
    processor_brand: Optional[str] = None
    processor_model: Optional[str] = None
    processor_ghz: Optional[str] = None
    cpu_cores: Optional[int] = None
    cpu_threads: Optional[int] = None
    npu_model: Optional[str] = None
    npu_tops: Optional[float] = None
    ai_ready: Optional[bool] = None
    ai_features: Optional[List[str]] = None

    # Part 3: Graphics & Hardware Acceleration
    gpu_brand: Optional[str] = None
    gpu_model: Optional[str] = None
    gpu_cores: Optional[int] = None
    media_engine_details: Optional[str] = None

    # Part 4: Memory & Storage
    ram_gb: Optional[int] = None
    ram_type: Optional[str] = None
    ram_upgradable: Optional[bool] = None
    max_ram_gb: Optional[int] = None
    ssd_gb: Optional[int] = None
    storage_type: Optional[str] = None
    storage_upgradable: Optional[bool] = None
    expansion_slots_summary: Optional[str] = None

    # Part 5: Display & External Video
    display_size_inch: Optional[float] = None
    display_resolution: Optional[str] = None
    display_type: Optional[str] = None
    display_refresh_rate_hz: Optional[int] = None
    display_brightness_nits: Optional[int] = None
    touchscreen: Optional[bool] = None
    external_display_support: Optional[str] = None

    # Part 6: Build, Battery & Connectivity
    weight_kg: Optional[float] = None
    dimensions_cm: Optional[str] = None
    battery_wh: Optional[float] = None
    power_supply_details: Optional[str] = None
    os: Optional[str] = None
    colors: Optional[List[str]] = None
    ports_summary: Optional[List[str]] = None
    wifi_standard: Optional[str] = None
    bluetooth_version: Optional[str] = None

    # Part 7: Peripherals, Input & Audio
    keyboard_touchpad_details: Optional[str] = None
    audio_details: Optional[str] = None
    camera_details: Optional[str] = None
    facial_recognition: Optional[bool] = None
    fingerprint_reader: Optional[bool] = None

    # Part 8: Security, Certifications & Extras
    security_features: Optional[str] = None
    materials_and_certifications: Optional[str] = None
    microsoft_office_included: Optional[bool] = None
    bundled_accessories: Optional[str] = None
    warranty_details: Optional[str] = None

    # Part 9: External/Raw Assets
    raw_specs: Optional[Dict[str, Any]] = None
    image_urls: Optional[List[str]] = None

    # Declared only so update_laptop can SEE it and refuse it (400). Unknown keys
    # are dropped silently, and family_id used to be one: PUT returned 200 and
    # changed nothing. Membership moves go through POST /families/laptops/move.
    family_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Not writable here; sending it is a 400. Use POST /families/laptops/move.",
    )

    @field_validator("status")
    @classmethod
    def check_status(cls, value: Optional[str]) -> Optional[str]:
        return _validate_status(value)


# --- Deferred imports: mapper registration, not usage ------------------------
# Laptop's relationships name "Category" as a string, and SQLAlchemy resolves a
# string only against classes that have actually been imported. It lives in
# another module, so importing this module on its own — a standalone script, a
# test, the eval harness — used to configure mappers against a registry that had
# never heard of it and die with
#   InvalidRequestError: expression 'Category' failed to locate a name
# Importing any name from a module registers all of its tables, so one import is
# enough. It sits at the bottom, after Laptop is defined, because category_model
# refers back to Laptop — the deferred-import trick that breaks the cycle.
# LaptopPickScore needs no entry here: it is declared in this module.
from app.taxonomy.category_model import Category  # noqa: E402,F401
# laptop_family is not a relationship target — laptops.family_id is a plain FK
# column and members are read with an explicit join — but the ForeignKey still
# names a table, and alembic/create_all can only resolve that name against a
# table already registered in SQLModel.metadata. Importing the module here
# guarantees it is, whichever of these modules a script enters through.
from app.laptops.family_model import LaptopFamily  # noqa: E402,F401
# The same for laptop_price_history.price_guide_id.
from app.laptops.price_guide_model import PriceGuide  # noqa: E402,F401
