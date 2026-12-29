"""Add PostgreSQL stored generated tsvector and GIN index for catalog_dishes FTS."""
from alembic import op

revision = "0009_catalog_dish_fts"
down_revision = "0008_catalog_dish_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "ALTER TABLE catalog_dishes ADD COLUMN IF NOT EXISTS search_vector tsvector "
            "GENERATED ALWAYS AS ("
            "to_tsvector('english', coalesce(name, '') || ' ' || coalesce(family, '') || ' ' "
            "|| coalesce(prices::text, '') || ' ' || coalesce(verified_facts::text, ''))"
            ") STORED"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_catalog_dishes_search_vector "
            "ON catalog_dishes USING GIN (search_vector)"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_catalog_dishes_search_vector")
        op.execute("ALTER TABLE catalog_dishes DROP COLUMN IF EXISTS search_vector")
