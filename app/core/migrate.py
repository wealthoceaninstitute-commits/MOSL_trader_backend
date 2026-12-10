"""
Tiny additive migration: adds new columns to existing tables.
`Base.metadata.create_all` creates missing tables but never alters existing
ones, so databases created by v1 need these ALTERs. Safe to run every start.
"""

import logging

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

# table -> [(column, sqlite DDL, postgres DDL)]
COLUMNS = {
    "users": [
        ("is_admin", "BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("paid_until", "DATE", "DATE"),
        ("plan", "VARCHAR(60)", "VARCHAR(60)"),
        ("max_accounts", "INTEGER", "INTEGER"),
        ("notes", "TEXT", "TEXT"),
        ("last_login_at", "DATETIME", "TIMESTAMP WITH TIME ZONE"),
        ("token_version", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("must_change_password", "BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ],
    "mofsl_clients": [
        ("proxy_enabled", "BOOLEAN NOT NULL DEFAULT 0", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("proxy_scheme", "VARCHAR(10) NOT NULL DEFAULT 'https'", "VARCHAR(10) NOT NULL DEFAULT 'https'"),
        ("proxy_host", "VARCHAR(255)", "VARCHAR(255)"),
        ("proxy_port", "INTEGER", "INTEGER"),
        ("proxy_username", "VARCHAR(255)", "VARCHAR(255)"),
        ("proxy_password", "VARCHAR(255)", "VARCHAR(255)"),
        ("proxy_ip", "VARCHAR(64)", "VARCHAR(64)"),
        ("proxy_checked_at", "DATETIME", "TIMESTAMP WITH TIME ZONE"),
    ],
}


async def add_missing_columns(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        dialect = conn.dialect.name
        for table, cols in COLUMNS.items():
            existing = await conn.run_sync(lambda c: {col["name"] for col in inspect(c).get_columns(table)})
            for name, lite, pg in cols:
                if name in existing:
                    continue
                ddl = pg if dialect == "postgresql" else lite
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                logger.info("migration: added %s.%s", table, name)
