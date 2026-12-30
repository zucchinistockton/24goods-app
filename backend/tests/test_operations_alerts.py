"""Issue #218: crash loops, stopped services and old backups reach staff; the page shows them."""

from __future__ import annotations

# ruff: noqa: F811  (the ``tg`` fixture is imported)
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.core import notify_tg
from app.modules.operations import evidence, overview
from app.modules.payments import reconcile
from tests.test_epay_gateway_alerts import tg  # noqa: F401
from tests.test_telegram_v52 import _enable

NOW = datetime(2027, 1, 5, 12, 0, tzinfo=timezone.utc)


def _iso(ago: timedelta, now: datetime = NOW) -> str:
    return (now - ago).strftime("%Y-%m-%dT%H:%M:%SZ")


def _service(name="api", restarts=0, oom=0, problem=None, seconds=0) -> dict:
    return {
        "service": name,
        "restarts_1h": restarts,
        "oom_1h": oom,
        "problem": problem,
        "problem_s": seconds,
    }


def _facts(now: datetime = NOW, **over) -> dict:
    return {
        "collected_at": _iso(timedelta(minutes=3), now),
        "last_complete_at": _iso(timedelta(hours=17), now),
        "offsite_verified": True,
        "last_offsite_at": _iso(timedelta(hours=17), now),
        "last_restore_test_at": None,
        "containers": [_service()],
        **over,
    }


@pytest.mark.parametrize(
    ("over", "keys"),
    [
        ({}, []),
        # between the backup (19:00 UTC) and its copy (20:45) the newest one has no receipt: fine
        ({"offsite_verified": False, "last_offsite_at": _iso(timedelta(hours=25))}, []),
        ({"last_complete_at": _iso(timedelta(hours=31))}, ["ops:last_complete_at"]),
        ({"last_offsite_at": _iso(timedelta(hours=37))}, ["ops:last_offsite_at"]),
        ({"last_complete_at": None, "last_offsite_at": None},
         ["ops:last_complete_at", "ops:last_offsite_at"]),
        ({"containers": None}, ["ops:containers"]),
        ({"containers": [_service(restarts=1)]}, ["ops:restart:api"]),
        ({"containers": [_service(oom=2)]}, ["ops:restart:api"]),
        # one bad sample is a deploy or the nightly backup; two in a row are not
        ({"containers": [_service(problem="stopped", seconds=0)]}, []),
        ({"containers": [_service(problem="stopped", seconds=300)]}, ["ops:stopped:api"]),
        ({"containers": [_service(problem="unhealthy", seconds=300)]}, ["ops:unhealthy:api"]),
        # old facts are not judged, only their age is reported
        ({"collected_at": _iso(timedelta(minutes=21)), "last_complete_at": None},
         ["ops:collector"]),
    ],
)  # fmt: skip
def test_rules(over, keys):
    assert [p.key for p in evidence.problems(_facts(**over), NOW)] == keys


def test_no_file_is_a_problem_and_every_text_exists_in_both_languages():
    seen = [
        *evidence.problems(None, NOW),
        *evidence.problems(_facts(last_complete_at=None, last_offsite_at=None,
                                  containers=None), NOW),
        *evidence.problems(_facts(containers=[
            _service("a", restarts=3), _service("b", problem="stopped", seconds=900),
            _service("c", problem="unhealthy", seconds=900)]), NOW),
    ]  # fmt: skip
    assert seen[0].key == "ops:collector" and len(seen) == 7
    for problem in seen:
        for lang in ("en", "zh-CN"):
            assert problem.label in notify_tg.TEXTS[lang]
            for line in problem.lines:
                assert line.key in notify_tg.TEXTS[lang]
                assert "{" not in notify_tg.render(lang, line)


def test_a_hostile_or_broken_file_is_missing_data(tmp_path):
    path = tmp_path / "status.json"
    assert evidence.read(path) is None
    for raw in ("", "[]", "{", "x" * (evidence.MAX_BYTES + 1)):
        path.write_text(raw)
        assert evidence.read(path) is None
    path.write_text(json.dumps({
        "last_complete_at": "<script>", "offsite_verified": "yes",
        "containers": [1, {"service": "a b"}, {"service": "ok", "restarts_1h": -4, "oom_1h": True,
                                               "problem": "x", "problem_s": "9"}],
    }))  # fmt: skip
    facts = evidence.read(path)
    assert facts is not None
    assert facts["last_complete_at"] is None and facts["offsite_verified"] is None
    assert facts["containers"] == [_service("ok")]


async def test_staff_are_told_once(env, tg, tmp_path):
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    path = tmp_path / "status.json"
    tids = [env.tenant_id]
    # no collector outside production: silence, not an alarm
    assert reconcile.alert_operations(env.res, tids, path) == []
    now = datetime.now(timezone.utc)
    path.write_text(json.dumps(_facts(now)))
    assert reconcile.alert_operations(env.res, tids, path) == []
    path.write_text(json.dumps(_facts(now, containers=[_service("procurement", restarts=80)])))
    for _ in range(2):
        assert reconcile.alert_operations(env.res, tids, path) == ["ops:restart:procurement"]
        await notify_tg.drain()
    assert len(tg.calls) == 1, tg.texts
    assert "URGENT" in tg.texts[0] and "procurement: 80 crash restart(s)" in tg.texts[0]


def test_the_overview_shows_the_facts(monkeypatch, tmp_path):
    path = tmp_path / "status.json"
    monkeypatch.setattr(evidence, "STATUS_PATH", path)
    assert overview.collect(str(tmp_path))["recovery"]["status"] == "unknown"
    now = datetime.now(timezone.utc)
    path.write_text(json.dumps(_facts(now)))
    data = overview.collect(str(tmp_path))
    assert data["recovery"]["status"] == "reported" and data["recovery"]["offsite_verified"] is True
    assert data["recovery"]["last_offsite_at"] == _iso(timedelta(hours=17), now)
    assert data["containers"] == [_service()]
    path.write_text(json.dumps(_facts(now, collected_at=_iso(timedelta(hours=1), now))))
    assert overview.collect(str(tmp_path))["recovery"]["status"] == "stale"
