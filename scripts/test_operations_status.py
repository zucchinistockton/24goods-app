"""Tests of deploy/operations-status.py (issue #218); a fake ``docker``, no real host."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/operations-status.py"
spec = importlib.util.spec_from_file_location("ops_status", SCRIPT)
assert spec and spec.loader
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)

FAKE_DOCKER = """#!/usr/bin/env bash
[[ -z ${FAIL:-} ]] || exit 1
case $1 in ps) echo aaa; echo bbb ;; inspect) cat "$FAKE_INSPECT" ;; esac
"""


def seen(service="api", cid="a", restarts=0, oom=0, running=True, unhealthy=False) -> dict:
    return {
        "service": service, "id": cid, "restarts": restarts, "oom": oom,
        "running": running, "unhealthy": unhealthy,
    }  # fmt: skip


class ContainerFacts(unittest.TestCase):
    def step(self, state, now, *rows):
        facts, state = ops.container_facts(list(rows), state, now)
        return {f["service"]: f for f in facts}, state

    def test_restarts_are_counted_for_an_hour(self) -> None:
        f, st = self.step({}, 0, seen(restarts=900))  # the first sample is only the baseline
        self.assertEqual(f["api"]["restarts_1h"], 0)
        f, st = self.step(st, 300, seen(restarts=903))
        self.assertEqual(f["api"]["restarts_1h"], 3)
        f, st = self.step(st, 600, seen(restarts=904, oom=1))
        self.assertEqual((f["api"]["restarts_1h"], f["api"]["oom_1h"]), (4, 1))
        f, st = self.step(st, 3950, seen(restarts=904, oom=1))
        self.assertEqual((f["api"]["restarts_1h"], f["api"]["oom_1h"]), (1, 1))
        f, st = self.step(st, 4300, seen(restarts=904, oom=1))
        self.assertEqual(f["api"]["restarts_1h"], 0)

    def test_a_deploy_or_a_manual_start_is_not_a_crash(self) -> None:
        _, st = self.step({}, 0, seen(restarts=5))
        f, st = self.step(st, 300, seen(cid="new", restarts=0))
        self.assertEqual(f["api"]["restarts_1h"], 0)
        f, st = self.step(st, 600, seen(cid="new2", restarts=2))  # it crashed after the deploy
        self.assertEqual(f["api"]["restarts_1h"], 2)
        f, st = self.step(st, 900, seen(cid="new2", restarts=0))  # docker start resets the counter
        self.assertEqual(f["api"]["restarts_1h"], 2)

    def test_problem_time_grows_and_ends(self) -> None:
        f, st = self.step({}, 0, seen(running=False))
        self.assertEqual((f["api"]["problem"], f["api"]["problem_s"]), ("stopped", 0))
        f, st = self.step(st, 300, seen(unhealthy=True))
        self.assertEqual((f["api"]["problem"], f["api"]["problem_s"]), ("unhealthy", 300))
        f, st = self.step(st, 600, seen())
        self.assertEqual((f["api"]["problem"], f["api"]["problem_s"]), (None, 0))

    def test_a_vanished_service_is_reported_for_a_day(self) -> None:
        _, st = self.step({}, 0, seen(), seen("web", "b"))
        f, st = self.step(st, 300, seen())
        self.assertEqual(f["web"]["problem"], "stopped")
        f, st = self.step(st, 600, seen())
        self.assertEqual(f["web"]["problem_s"], 300)
        f, st = self.step(st, 300 + 86400, seen())
        self.assertNotIn("web", f)


class Program(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "bin").mkdir()
        docker = self.root / "bin/docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        self.backups = self.root / "backups"
        for day, receipt in (("20270103", True), ("20270104", False)):
            gen = self.backups / f"{day}T190000Z-0123abcd"
            gen.mkdir(parents=True)
            (gen / "COMPLETE").write_text("x")
            iso = f"{day[:4]}-{day[4:6]}-{day[6:]}T19:00:20Z"
            (gen / "metadata.txt").write_text(f"format=v2\ncreated_at={iso}\n")
            if receipt:
                (gen / "OFFSITE_VERIFIED").write_text("y")

        def box(service, policy="unless-stopped", oneoff="False"):
            return {
                "Id": service, "Name": f"/goods24-{service}-1", "RestartCount": 4,
                "Config": {"Labels": {"com.docker.compose.service": service,
                                      "com.docker.compose.oneoff": oneoff},
                           "Env": ["SECRET=marker"]},
                "HostConfig": {"RestartPolicy": {"Name": policy}},
                "State": {"Status": "running", "Health": {"Status": "healthy"}},
            }  # fmt: skip

        (self.root / "inspect.json").write_text(
            json.dumps([box("web"), box("api"), box("migrate", "no"), box("job", oneoff="True")])
        )

    def run_it(self, **env: str) -> dict:
        out = self.root / "out/status.json"
        subprocess.run(
            [sys.executable, str(SCRIPT), "--backups", str(self.backups), "--output", str(out),
             "--project", "goods24", "--state", str(self.root / "state.json")],
            check=True, capture_output=True,
            env={**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                 "FAKE_INSPECT": str(self.root / "inspect.json"), **env},
        )  # fmt: skip
        self.assertEqual(out.stat().st_mode & 0o777, 0o644)
        self.assertNotIn("marker", out.read_text())
        return json.loads(out.read_text())

    def test_publishes_backups_and_long_running_services_only(self) -> None:
        data = self.run_it()
        self.assertEqual(data["last_complete_at"], "2027-01-04T19:00:20Z")
        self.assertIs(data["offsite_verified"], False)
        self.assertEqual(data["last_offsite_at"], "2027-01-03T19:00:20Z")
        self.assertIsNone(data["last_restore_test_at"])
        self.assertEqual([c["service"] for c in data["containers"]], ["api", "web"])
        self.assertEqual((self.root / "state.json").stat().st_mode & 0o777, 0o600)

    def test_backup_facts_survive_a_docker_failure(self) -> None:
        data = self.run_it(FAIL="1")
        self.assertIsNone(data["containers"])
        self.assertEqual(data["last_complete_at"], "2027-01-04T19:00:20Z")


if __name__ == "__main__":
    unittest.main()
