"""laptop_price_history.source_url and source_note: the reference behind an estimated price

Revision ID: f2b8d5a1c9e3
Revises: e1a7c4d9b2f6
Create Date: 2026-12-10

Additive only: two nullable text columns. Filled for source = 'estimated' (the page a
price was taken from and/or a short note); null on every other row.
"""
from alembic import op
import sqlalchemy as sa

revision = "f2b8d5a1c9e3"
down_revision = "e1a7c4d9b2f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("laptop_price_history", sa.Column("source_url", sa.Text(), nullable=True))
    op.add_column("laptop_price_history", sa.Column("source_note", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("laptop_price_history", "source_note")
    op.drop_column("laptop_price_history", "source_url")
