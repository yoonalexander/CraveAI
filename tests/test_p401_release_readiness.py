"""Offline release-readiness checks for P4-01 (migrations, RLS, flags, quotas, disclosures)."""
from __future__ import annotations

from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory

import backend.config as app_config
from backend.config import Config, get_settings

ROOT = Path(__file__).resolve().parents[1]


def _alembic_config() -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", "postgresql+psycopg://offline:offline@localhost/craveai")
    return cfg


def test_alembic_migration_chain_is_linear_and_heads_at_0009():
    script = ScriptDirectory.from_config(_alembic_config())
    heads = script.get_heads()
    assert heads == ["0009_catalog_dish_fts"]
    revisions = [rev.revision for rev in script.walk_revisions("base", "heads")]
    assert revisions[0] == "0009_catalog_dish_fts"
    assert revisions[-1] == "0001_supabase_security"
    assert len(revisions) == 9


def test_offline_postgres_upgrade_and_downgrade_sql_0007_to_0009(monkeypatch):
    pg_url = "postgresql+psycopg://offline:offline@localhost/craveai"
    monkeypatch.setattr(app_config, "get_settings", lambda: SimpleNamespace(DATABASE_URL=pg_url))
    up_buf = StringIO()
    up_cfg = _alembic_config()
    up_cfg.output_buffer = up_buf
    command.upgrade(up_cfg, "0007_catalog_menu_index:0009_catalog_dish_fts", sql=True)
    up_sql = up_buf.getvalue()

    assert "ADD COLUMN expires_at DATE" in up_sql
    assert "ADD COLUMN verified_facts JSON" in up_sql
    assert "ADD COLUMN provenance JSON" in up_sql
    assert "CREATE TABLE catalog_dish_withdrawals" in up_sql
    assert "ALTER TABLE catalog_dish_withdrawals ENABLE ROW LEVEL SECURITY" in up_sql
    assert "REVOKE ALL ON catalog_dish_withdrawals FROM PUBLIC, anon, authenticated" in up_sql
    assert "GENERATED ALWAYS AS" in up_sql
    assert "USING GIN (search_vector)" in up_sql

    down_buf = StringIO()
    down_cfg = _alembic_config()
    down_cfg.output_buffer = down_buf
    command.downgrade(down_cfg, "0009_catalog_dish_fts:0007_catalog_menu_index", sql=True)
    down_sql = down_buf.getvalue()

    idx_pos = down_sql.index("DROP INDEX IF EXISTS ix_catalog_dishes_search_vector")
    col_pos = down_sql.index("DROP COLUMN IF EXISTS search_vector")
    tbl_pos = down_sql.index("DROP TABLE catalog_dish_withdrawals")
    assert idx_pos < col_pos < tbl_pos


def test_all_three_rollout_feature_flags_default_on_and_disable_independently(monkeypatch):
    flags = (
        "SESSION_CONSTRAINTS_ENABLED",
        "CATALOG_VERIFIED_FACTS_ENABLED",
        "CATALOG_FTS_ENABLED",
    )
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)
    get_settings.cache_clear()
    defaults = Config()
    for flag in flags:
        assert getattr(defaults, flag) is True

    for target in flags:
        monkeypatch.setenv(target, "false")
        cfg = Config()
        assert getattr(cfg, target) is False
        for other in flags:
            if other != target:
                assert getattr(cfg, other) is True
        monkeypatch.delenv(target, raising=False)


def test_production_quota_and_timeout_guardrails(monkeypatch):
    monkeypatch.delenv("AUTO_CREATE_SCHEMA", raising=False)
    cfg = Config()
    assert cfg.AUTO_CREATE_SCHEMA is False
    assert cfg.CHAT_PIPELINE_TIMEOUT_SECONDS >= cfg.CHAT_RANKING_TIMEOUT_SECONDS > 0
    assert 0 < cfg.GUEST_DAILY_CHAT_LIMIT <= cfg.ACCOUNT_DAILY_CHAT_LIMIT <= cfg.GLOBAL_DAILY_CHAT_LIMIT
    assert 0 < cfg.GUEST_DAILY_PLACES_LIMIT <= cfg.ACCOUNT_DAILY_PLACES_LIMIT <= cfg.GLOBAL_DAILY_PLACES_LIMIT


def test_provider_and_retention_disclosures_are_consistent():
    sec_ops = (ROOT / "docs" / "security_operations.md").read_text(encoding="utf-8")
    assert "Chat content is not stored." not in sec_ops
    assert "Guest chat content is not stored on the server" in sec_ops
    assert "opt into History" in sec_ops

    chat_panel = (ROOT / "frontend" / "src" / "components" / "ChatPanel.tsx").read_text(encoding="utf-8")
    assert "Prompts and bounded context go to OpenAI or Gemini." in chat_panel
    assert "CraveAI sends prompts and bounded context to OpenAI or Gemini," in chat_panel
