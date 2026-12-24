"""One-time SQLite migrations for multi-bot support."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

DEFAULT_BOT_ID = "default"
MIGRATION_KEY = "migration_multibot_v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def run_migrations(conn: sqlite3.Connection) -> None:
    if conn.execute(
        "SELECT 1 FROM app_state WHERE key = ?", (MIGRATION_KEY,)
    ).fetchone():
        return

    cols = _table_columns(conn, "agent_runs")
    if "bot_id" not in cols:
        conn.execute(
            "ALTER TABLE agent_runs ADD COLUMN bot_id TEXT NOT NULL DEFAULT 'default'"
        )
        conn.execute(
            "UPDATE agent_runs SET bot_id = 'default' WHERE bot_id IS NULL OR bot_id = ''"
        )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_agent_runs_bot_started
        ON agent_runs(bot_id, started_at DESC)
        """
    )

    now = _utc_now()
    conn.execute(
        """
        INSERT OR IGNORE INTO bots (id, name, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        """,
        (DEFAULT_BOT_ID, "Default Bot", now, now),
    )

    setup = conn.execute(
        "SELECT value FROM app_state WHERE key = 'setup_complete'"
    ).fetchone()
    if setup and setup[0] == "true":
        conn.execute(
            """
            INSERT OR IGNORE INTO app_state (key, value) VALUES (?, ?)
            """,
            (f"bot:{DEFAULT_BOT_ID}:setup_complete", "true"),
        )

    profile_ack = conn.execute(
        "SELECT value FROM app_state WHERE key = 'investor_profile_acknowledged'"
    ).fetchone()
    if profile_ack:
        conn.execute(
            """
            INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)
            """,
            (
                f"bot:{DEFAULT_BOT_ID}:investor_profile_acknowledged",
                profile_ack[0],
            ),
        )

    conn.execute(
        """
        INSERT OR IGNORE INTO app_state (key, value) VALUES (?, ?)
        """,
        (f"bot:{DEFAULT_BOT_ID}:scheduler_paused", "false"),
    )

    conn.execute(
        """
        INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)
        """,
        (MIGRATION_KEY, datetime.now(timezone.utc).isoformat()),
    )


RUN_NUMBER_MIGRATION_KEY = "migration_run_number_v1"
BOT_SETTINGS_MIGRATION_KEY = "migration_bot_settings_v1"


def migrate_bot_settings_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_settings (
            bot_id TEXT PRIMARY KEY,
            asset_class TEXT NOT NULL,
            strategy_md TEXT NOT NULL,
            limits_json TEXT NOT NULL,
            app_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (bot_id) REFERENCES bots(id) ON DELETE CASCADE ON UPDATE CASCADE
        )
        """
    )
    if conn.execute(
        "SELECT 1 FROM app_state WHERE key = ?", (BOT_SETTINGS_MIGRATION_KEY,)
    ).fetchone():
        return
    conn.execute(
        """
        INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)
        """,
        (BOT_SETTINGS_MIGRATION_KEY, _utc_now()),
    )


def migrate_run_numbers(conn: sqlite3.Connection) -> None:
    if conn.execute(
        "SELECT 1 FROM app_state WHERE key = ?", (RUN_NUMBER_MIGRATION_KEY,)
    ).fetchone():
        return

    cols = _table_columns(conn, "agent_runs")
    if "run_number" not in cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN run_number INTEGER")

    bot_rows = conn.execute(
        "SELECT DISTINCT bot_id FROM agent_runs ORDER BY bot_id"
    ).fetchall()
    for bot_row in bot_rows:
        bot_id = bot_row[0]
        runs = conn.execute(
            """
            SELECT id FROM agent_runs
            WHERE bot_id = ?
            ORDER BY id ASC
            """,
            (bot_id,),
        ).fetchall()
        for index, run_row in enumerate(runs):
            conn.execute(
                "UPDATE agent_runs SET run_number = ? WHERE id = ?",
                (index, run_row[0]),
            )

    conn.execute(
        """
        INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)
        """,
        (RUN_NUMBER_MIGRATION_KEY, _utc_now()),
    )


RUN_USAGE_MIGRATION_KEY = "migration_run_usage_v1"


def migrate_run_usage_columns(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "agent_runs")
    if "prompt_tokens" not in cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN prompt_tokens INTEGER")
    if "completion_tokens" not in cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN completion_tokens INTEGER")
    if "cost_usd" not in cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN cost_usd REAL")
    if conn.execute(
        "SELECT 1 FROM app_state WHERE key = ?", (RUN_USAGE_MIGRATION_KEY,)
    ).fetchone():
        return
    conn.execute(
        """
        INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)
        """,
        (RUN_USAGE_MIGRATION_KEY, _utc_now()),
    )


RUN_PROVIDER_MIGRATION_KEY = "migration_run_provider_v1"


def migrate_run_provider_column(conn: sqlite3.Connection) -> None:
    """Record which model provider ran each cycle, and backfill direct-provider runs."""
    import json

    cols = _table_columns(conn, "agent_runs")
    if "model_provider" not in cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN model_provider TEXT")
    if conn.execute(
        "SELECT 1 FROM app_state WHERE key = ?", (RUN_PROVIDER_MIGRATION_KEY,)
    ).fetchone():
        return
    rows = conn.execute(
        "SELECT run_id, payload_json FROM agent_events WHERE type = 'run_end'"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] if isinstance(row, sqlite3.Row) else row[1])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        provider = payload.get("provider")
        if provider not in ("cursor", "anthropic", "gemini", "local"):
            continue
        run_id = row["run_id"] if isinstance(row, sqlite3.Row) else row[0]
        conn.execute(
            """
            UPDATE agent_runs
            SET model_provider = ?
            WHERE id = ? AND (model_provider IS NULL OR model_provider = '')
            """,
            (provider, run_id),
        )
    conn.execute(
        """
        INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)
        """,
        (RUN_PROVIDER_MIGRATION_KEY, _utc_now()),
    )


def migrate_trade_review_columns(conn: sqlite3.Connection) -> None:
    cols = _table_columns(conn, "trade_scores")
    for name in ("review_verdict", "review_text", "review_model"):
        if name not in cols:
            conn.execute(f"ALTER TABLE trade_scores ADD COLUMN {name} TEXT")
