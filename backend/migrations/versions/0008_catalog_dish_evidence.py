"""Add expiry, verified facts, provenance, and withdrawal tombstones to catalog dishes."""
from alembic import op
import sqlalchemy as sa

revision = "0008_catalog_dish_evidence"
down_revision = "0007_catalog_menu_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("catalog_dishes", sa.Column("expires_at", sa.Date(), nullable=True))
    op.add_column("catalog_dishes", sa.Column("verified_facts", sa.JSON(), nullable=True))
    op.add_column("catalog_dishes", sa.Column("provenance", sa.JSON(), nullable=True))
    op.create_table(
        "catalog_dish_withdrawals",
        sa.Column("restaurant_id", sa.String(40), sa.ForeignKey("catalog_restaurants.id"), primary_key=True),
        sa.Column("dish_key", sa.String(160), primary_key=True),
        sa.Column("withdrawn_on", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(160), nullable=False),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE catalog_dish_withdrawals ENABLE ROW LEVEL SECURITY")
        op.execute("REVOKE ALL ON catalog_dish_withdrawals FROM PUBLIC, anon, authenticated")


def downgrade() -> None:
    op.drop_table("catalog_dish_withdrawals")
    for column in ("provenance", "verified_facts", "expires_at"):
        op.drop_column("catalog_dishes", column)
