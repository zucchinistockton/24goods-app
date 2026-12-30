"""Host facts published by ``deploy/operations-status.py`` and what is wrong with them.

The collector runs outside the API and writes one small JSON file into a directory this process sees
read-only. Everything read here is re-validated: a value of the wrong shape counts as missing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.notify_tg import Line, T

STATUS_PATH = Path("/run/24goods-operations/status.json")
MAX_BYTES = 16384
_ISO = re.compile(r"[0-9T:Z+. -]{10,40}")
_SERVICE = re.compile(r"[A-Za-z0-9_.-]{1,40}")

# The backup runs once a day (19:00 UTC) and is copied off-site at 20:45 UTC, so a healthy backup is
# never older than about 24 h and a healthy off-site copy never older than about 26 h.
COLLECTOR_STALE = timedelta(minutes=20)  # it runs every 5 minutes
BACKUP_STALE = timedelta(hours=30)
OFFSITE_STALE = timedelta(hours=36)
# Two samples in a row: the seconds a deploy or the nightly backup takes are not a problem.
DOWN_MIN_S = 240


@dataclass(frozen=True)
class Problem:
    key: str  # one alert per key and ``ttl_s``
    ttl_s: int
    label: str
    lines: tuple[Line, ...]


def read(path: Path | None = None) -> dict[str, Any] | None:
    """The validated facts, or ``None`` when there is no readable status file."""
    try:
        with (path or STATUS_PATH).open() as file:
            raw = file.read(MAX_BYTES + 1)
        source = json.loads(raw) if len(raw) <= MAX_BYTES else None
    except (OSError, ValueError):
        return None
    if not isinstance(source, dict):
        return None
    out: dict[str, Any] = {"containers": None}
    for key in (
        "collected_at",
        "last_complete_at",
        "last_offsite_at",
        "last_restore_test_at",
    ):
        value = source.get(key)
        out[key] = value if isinstance(value, str) and _ISO.fullmatch(value) else None
    verified = source.get("offsite_verified")
    out["offsite_verified"] = verified if isinstance(verified, bool) else None
    rows = source.get("containers")
    if isinstance(rows, list):
        out["containers"] = [c for c in map(_container, rows[:40]) if c]
    return out


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _container(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict) or not _SERVICE.fullmatch(str(row.get("service") or "")):
        return None
    problem = row.get("problem")
    return {
        "service": str(row["service"]),
        "restarts_1h": _count(row.get("restarts_1h")),
        "oom_1h": _count(row.get("oom_1h")),
        "problem": problem if problem in ("stopped", "unhealthy") else None,
        "problem_s": _count(row.get("problem_s")),
    }


def _age(value: str | None, now: datetime) -> timedelta | None:
    if value is None:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return now - (at if at.tzinfo else at.replace(tzinfo=timezone.utc))


def is_stale(facts: dict[str, Any] | None, now: datetime) -> bool:
    age = _age((facts or {}).get("collected_at"), now)
    return age is None or age > COLLECTOR_STALE


def problems(facts: dict[str, Any] | None, now: datetime) -> list[Problem]:
    """What staff must hear about. Old facts are not judged: only their age is reported."""
    if facts is None or is_stale(facts, now):
        return [
            Problem(
                "ops:collector",
                6 * 3600,
                "label.ops_blind",
                (T("ops.collector_stale"), T("ops.collector_hint")),
            )
        ]
    found: list[Problem] = []
    for key, limit, label, line in (
        ("last_complete_at", BACKUP_STALE, "label.urgent_backup", "ops.backup_stale"),
        ("last_offsite_at", OFFSITE_STALE, "label.urgent_offsite", "ops.offsite_stale"),
    ):
        age = _age(facts[key], now)
        if age is None or age > limit:
            hours = "?" if age is None else str(int(age.total_seconds() // 3600))
            found.append(
                Problem(
                    f"ops:{key}",
                    12 * 3600,
                    label,
                    (T(line, hours=hours, last=facts[key] or "-"), T(f"{line}_hint")),
                )
            )
    if facts["containers"] is None:
        found.append(
            Problem(
                "ops:containers",
                12 * 3600,
                "label.ops_blind",
                (T("ops.containers_unread"), T("ops.collector_hint")),
            )
        )
    for c in facts["containers"] or []:
        name = c["service"]
        if c["restarts_1h"] or c["oom_1h"]:
            found.append(
                Problem(
                    f"ops:restart:{name}",
                    6 * 3600,
                    "label.urgent_restarts",
                    (
                        T(
                            "ops.restarts",
                            service=name,
                            restarts=c["restarts_1h"],
                            oom=c["oom_1h"],
                        ),
                        T("ops.restarts_hint"),
                    ),
                )
            )
        if c["problem"] and c["problem_s"] >= DOWN_MIN_S:
            found.append(
                Problem(
                    f"ops:{c['problem']}:{name}",
                    6 * 3600,
                    "label.urgent_service_down",
                    (
                        T(
                            f"ops.service_{c['problem']}",
                            service=name,
                            minutes=c["problem_s"] // 60,
                        ),
                        T("ops.service_hint"),
                    ),
                )
            )
    return found
