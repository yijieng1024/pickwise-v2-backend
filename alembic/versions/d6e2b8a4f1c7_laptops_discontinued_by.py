"""laptops.discontinued_by: who discontinued a laptop, so only the pipeline's can be undone

Revision ID: d6e2b8a4f1c7
Revises: c7a3e9d2f4b6
Create Date: 2026-12-09

Additive only: one nullable column. `hp_rule` is set by the weekly run when it discontinues
an HP laptop whose SKUs are all off the store (and is what lets a later run send it back
through the go-live check). Null is everything else, a laptop an admin discontinued by hand
included, which no run ever re-activates.
"""
from alembic import op
import sqlalchemy as sa

revision = "d6e2b8a4f1c7"
down_revision = "c7a3e9d2f4b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("laptops", sa.Column("discontinued_by", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("laptops", "discontinued_by")
