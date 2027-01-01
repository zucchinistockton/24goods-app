"""Synthetic backup orchestration tests; no real Docker, remote host, data or keys.

The fake age command tests failure propagation/publication only, not cryptography.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.deploy = self.root / "deploy"
        self.deploy.mkdir()
        for name in [".env", "docker-compose.yml", "docker-compose.prod.yml"]:
            (self.deploy / name).write_text("synthetic\n")
        (self.deploy / "env").mkdir()
        (self.deploy / "secrets").mkdir()
        (self.deploy / "secrets/vault_private_keys.json").write_text("synthetic-only\n")
        for name in ["recipients", "vault-recipients"]:
            (self.root / name).write_text("public-synthetic-recipient\n")
        self._exe("age", '#!/bin/sh\nprintf "synthetic-age-test\\n"\ncat\n')
        self._exe(
            "docker",
            """#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_LOG"
case "$*" in
  *"ps --status running --services"*) printf '%s\n' $FAKE_ACTIVE;;
  *"--entrypoint alembic"*)
      if [ "$FAIL_DB" = 1 ]; then
        printf 'FATAL: password authentication failed for user "app_owner"\n'; exit 1
      fi
      printf '0011_operations_renewals (head)\n';;
  *"status = 'pending_payment'"*)
      n=$(cat "$FAKE_PAYING" 2>/dev/null || echo 0)
      if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$FAKE_PAYING"; echo 1; else echo 0; fi;;
  *"pg_dump"*) if [ "$FAIL_DUMP" = 1 ]; then exit 23; fi; printf 'synthetic dump\n';;
  *"-Atc"*) printf '0011_operations_renewals\n';;
  *"images --format json"*) printf '[]\n';;
  *"run --rm"*) printf 'synthetic archive\n';;
esac
""",
        )
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + ":" + os.environ["PATH"],
            "BACKUP_DIR": str(self.root / "backups"),
            "DEPLOY_DIR": str(self.deploy),
            "BACKUP_RECIPIENTS": str(self.root / "recipients"),
            "BACKUP_VAULT_RECIPIENTS": str(self.root / "vault-recipients"),
            "FAKE_LOG": str(self.root / "docker.log"),
            "FAKE_ACTIVE": "api delivery procurement bepusdt",
            "FAKE_PAYING": str(self.root / "paying"),
        }

    def _exe(self, name: str, code: str) -> None:
        p = self.bin / name
        p.write_text(code)
        p.chmod(0o700)

    def run_backup(self, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(ROOT / "deploy/backup.sh")],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_waits_while_a_buyer_is_paying_but_not_for_ever(self) -> None:
        # issue #257: the log shows the question asked until nobody pays, and only then the stop
        (self.root / "paying").write_text("2")
        r = self.run_backup(BACKUP_PAYING_STEP="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("a buyer is paying right now", r.stderr)
        log = (self.root / "docker.log").read_text()
        self.assertEqual(log.split(" stop -t 45")[0].count("SELECT count(*) FROM orders"), 3)
        (self.root / "paying").write_text("99")
        r = self.run_backup(BACKUP_PAYING_WAIT="2", BACKUP_PAYING_STEP="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("going on", r.stderr)

    def test_deploy_and_backup_ask_the_same_question(self) -> None:
        def sql(path: str) -> str:
            text = (ROOT / path).read_text()
            return text.split('PAYING_SQL="', 1)[1].split('"', 1)[0]

        self.assertEqual(sql("deploy/backup.sh"), sql("scripts/prod.sh"))

    def test_success_publishes_whole_encrypted_generation_and_resumes(self) -> None:
        r = self.run_backup()
        self.assertEqual(r.returncode, 0, r.stderr)
        complete = list((self.root / "backups").glob("*/COMPLETE"))
        self.assertEqual(len(complete), 1)
        files = {p.name for p in complete[0].parent.iterdir()}
        self.assertTrue(
            {
                "database.dump.age",
                "uploads.tgz.age",
                "bepusdt.tgz.age",
                "config.tgz.age",
                "vault-keys.tgz.age",
                "schema.txt",
                "MANIFEST.sha256",
            }
            <= files
        )
        self.assertFalse(
            any(p.suffix in (".dump", ".tgz") for p in complete[0].parent.iterdir())
        )
        log = (self.root / "docker.log").read_text()
        # issue #54 F1: procurement places paid supplier orders, so it is fenced too
        self.assertIn("stop -t 45 api delivery procurement bepusdt", log)
        # the writers come back on their own, never through migrate (see resume() in backup.sh)
        self.assertIn(
            "up -d --no-deps --wait --wait-timeout 180 api delivery procurement bepusdt", log
        )
        self.assertLess(log.index("stop -t 45"), log.index("pg_dump"))
        # and the database was proved reachable BEFORE anything was fenced
        self.assertLess(log.index("--entrypoint alembic"), log.index("stop -t 45"))
        self.assertFalse((complete[0].parent / "OFFSITE_VERIFIED").exists())

    def test_a_stopped_procurement_stays_stopped(self) -> None:
        r = self.run_backup(FAKE_ACTIVE="api delivery bepusdt")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = (self.root / "docker.log").read_text()
        self.assertIn("stop -t 45 api delivery bepusdt", log)
        self.assertIn("up -d --no-deps --wait --wait-timeout 180 api delivery bepusdt", log)
        self.assertNotIn("procurement", log)

    def test_dump_failure_never_publishes_and_resumes_previous_writers(self) -> None:
        r = self.run_backup(FAIL_DUMP="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(list((self.root / "backups").glob("*/COMPLETE")), [])
        self.assertIn(
            "up -d --no-deps --wait --wait-timeout 180 api delivery procurement bepusdt",
            (self.root / "docker.log").read_text(),
        )

    def test_an_unreachable_database_refuses_before_stopping_any_writer(self) -> None:
        """2026-12-18: the nightly run fenced the writers, then could not bring them back because
        the migrate role's password had gone stale in a credential rotation, and the shop was down
        for an hour. A backup must never be able to stop the shop: the credential is proved first,
        while everything still serves, and a failure costs that night's backup and nothing else."""
        r = self.run_backup(FAIL_DB="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("NOT fencing the writers", r.stderr)
        self.assertIn("app_owner", r.stderr)  # the reason is in the cron log, not just an exit code
        log = (self.root / "docker.log").read_text()
        self.assertNotIn("stop -t 45", log)  # nothing was ever taken down
        self.assertNotIn("pg_dump", log)
        self.assertEqual(list((self.root / "backups").glob("*/COMPLETE")), [])

    def test_missing_recovery_recipient_refuses_before_stopping_services(self) -> None:
        (self.root / "vault-recipients").unlink()
        self.assertNotEqual(self.run_backup().returncode, 0)
        self.assertFalse((self.root / "docker.log").exists())

    def test_backup_lock_refuses_concurrent_job(self) -> None:
        import fcntl

        backup = self.root / "backups"
        backup.mkdir()
        with (backup / ".backup.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.run_backup().returncode, 75)
        self.assertFalse((self.root / "docker.log").exists())

    def test_recovery_collector_never_infers_a_restore_test(self) -> None:
        self.assertEqual(self.run_backup().returncode, 0)
        spec = importlib.util.spec_from_file_location(
            "ops_collector", ROOT / "deploy/operations-status.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out = module.collect(self.root / "backups")
        self.assertIsNotNone(out["last_complete_at"])
        self.assertFalse(out["offsite_verified"])
        self.assertIsNone(out["last_restore_test_at"])


if __name__ == "__main__":
    unittest.main()
