"""Migration 0061 gives every earlier manual delivery its version 1, although ``orders`` is under
FORCE row level security (the owner role sees no rows there unless the migration lifts it)."""

from __future__ import annotations

import os
import uuid

import asyncpg

from tests.conftest import OWNER_PW, _with_db
from tests.test_migration_0022 import TENANT, _alembic, _plain, _superuser

SCRATCH_DB = "g24_mig0061"


async def _insert(su: asyncpg.Connection, table: str, given: dict) -> uuid.UUID:
    """A row with the columns that matter; the other required ones get a value of their type."""
    given = {"id": uuid.uuid4(), **given}
    filler = {"uuid": "gen_random_uuid()", "text": "'x'", "jsonb": "'{}'", "boolean": "false"}
    missing = await su.fetch(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = $1 "
        "AND is_nullable = 'NO' AND column_default IS NULL AND NOT column_name = ANY($2)",
        table,
        list(given),
    )
    cols = [*given, *(r["column_name"] for r in missing)]
    vals = [f"${i + 1}" for i in range(len(given))]
    for r in missing:
        vals.append(filler.get(r["data_type"], "now()" if "time" in r["data_type"] else "1"))
    await su.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(vals)})",  # noqa: S608
        *given.values(),
    )
    return given["id"]


async def _order(su: asyncpg.Connection, mode: str, note: str | None, file: uuid.UUID | None):
    return await _insert(
        su,
        "orders",
        {
            "tenant_id": TENANT,
            "delivery_mode": mode,
            "manual_delivery_text": note,
            "manual_delivery_attachment_id": file,
            "order_no": f"T{uuid.uuid4().hex[:10]}",
            "status": "delivered",
        },
    )


async def test_0061_backfills_version_one_under_force_rls(services):
    dsn = os.environ["TEST_DATABASE_URL"]
    admin = await asyncpg.connect(_plain(dsn), timeout=5)
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {SCRATCH_DB} OWNER app_owner")
        owner_url = _with_db(dsn, "app_owner", OWNER_PW, SCRATCH_DB)
        await _alembic(owner_url, "0060_final_price")
        su = await asyncpg.connect(_plain(_with_db(dsn, *_superuser(dsn), SCRATCH_DB)), timeout=5)
        try:
            await su.execute("SET session_replication_role = replica")  # no FK rows needed
            for check in await su.fetch(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'orders'::regclass "
                "AND contype = 'c'"
            ):
                await su.execute(f"ALTER TABLE orders DROP CONSTRAINT {check['conname']}")
            await _insert(su, "tenants", {"id": TENANT})
            file = uuid.uuid4()
            both = await _order(su, "manual", "user / pass", file)
            only_file = await _order(su, "manual", "", file)
            await _order(su, "manual", None, None)  # not delivered yet
            await _order(su, "auto_card", "not a manual delivery", None)
            await _alembic(owner_url, "0061_custom_service")
            rows = await su.fetch("SELECT order_id, version, text, file_ids FROM order_deliveries")
            assert {(r["order_id"], r["version"], r["text"], *r["file_ids"]) for r in rows} == {
                (both, 1, "user / pass", file),
                (only_file, 1, None, file),
            }
            for table in ("orders", "order_deliveries"):
                assert await su.fetchval(
                    "SELECT relforcerowsecurity FROM pg_class WHERE relname = $1", table
                )
            await _alembic(owner_url, "0060_final_price", down=True)
            assert await su.fetchval("SELECT to_regclass('order_deliveries')") is None
        finally:
            await su.close()
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DB} WITH (FORCE)")
        await admin.close()
