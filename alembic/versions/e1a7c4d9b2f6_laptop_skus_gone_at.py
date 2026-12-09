"""laptop_skus.gone_at: when a scrape first found the SKU off the store

Revision ID: e1a7c4d9b2f6
Revises: d6e2b8a4f1c7
Create Date: 2026-12-09

Additive only: one nullable column. Set when the weekly run finds the SKU's page marked
discontinued (or redirecting to HP's listing), cleared when the page is on sale again. The
laptop's price is the lowest among the SKUs where this is null.
"""
from alembic import op
import sqlalchemy as sa

revision = "e1a7c4d9b2f6"
down_revision = "d6e2b8a4f1c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("laptop_skus", sa.Column("gone_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("laptop_skus", "gone_at")
