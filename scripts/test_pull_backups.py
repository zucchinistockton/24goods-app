"""Synthetic tests of scripts/pull-prod-backups.sh (issues #54 F2, #164); no SSH, no real host or data.

A fake ``sshpass`` runs the remote command locally against a temporary "production" backup
directory, and a fake ``lxc`` drops ``exec <ct> ... --`` and runs the rest, so the LXD route is
exercised with the real quoting. ``FAIL_TAR`` cuts the tar stream short; the route comes from a
synthetic ``prod-access.env`` exactly as on the dev box.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GEN = "20261216T033000Z-0123abcd"
OLDER = "20261215T033000Z-89abcdef"
FAKE_SSHPASS = r"""#!/usr/bin/env bash
shift 2  # -f <password file>
tool=$1; shift
[[ $tool == ssh ]] || exit 99
cmd=${@: -1}; printf 'ssh %s\n' "$cmd" >> "$FAKE_LOG"
# the pattern also matches the %q-escaped form (tar\ -C) the LXD route sends
if [[ -n ${FAIL_TAR:-} && $cmd == *tar*-C* ]]; then bash -c "$cmd" | head -c 700; exit 23; fi
exec bash -c "$cmd"
"""
# key route: plain ``ssh -i <key> ... user@host <command>``; the options are logged for the assertions
FAKE_SSH = r"""#!/usr/bin/env bash
printf 'keyssh %s\n' "$*" >> "$FAKE_LOG"
exec bash -c "${@: -1}"
"""
FAKE_CT = r"""#!/usr/bin/env bash
[[ $1 == exec ]] || exit 98
while [[ $1 != -- ]]; do shift; done; shift
printf '%s %s\n' "${0##*/}" "$*" >> "$FAKE_LOG"
exec "$@"
"""


def make_generation(base: Path, name: str, *, complete: bool = True) -> Path:
    gen = base / name
    gen.mkdir(parents=True)
    lines = []
    for member in ("database.dump.age", "uploads.tgz.age", "config.tgz.age", "metadata.txt"):
        data = os.urandom(3000)
        (gen / member).write_bytes(data)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {member}\n")
    (gen / "MANIFEST.sha256").write_text("".join(lines))
    if complete:
        (gen / "COMPLETE").write_text(name[:16] + "\n")
    return gen


class PullTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "bin").mkdir()
        for name, body in (
            ("sshpass", FAKE_SSHPASS),
            ("ssh", FAKE_SSH),
            ("lxc", FAKE_CT),
            ("incus", FAKE_CT),
        ):
            (root / "bin" / name).write_text(body)
            (root / "bin" / name).chmod(0o700)
        self.remote, self.dest, self.secrets = root / "remote", root / "dest", root / "secrets"
        for d in (self.remote, self.dest, self.secrets):
            d.mkdir()
        (self.secrets / "prod_pw").write_text("synthetic\n")
        (self.secrets / "prod-access.env").write_text(
            "PROD_HOST=prod.invalid\nPROD_SSH_PORT=2200\nPROD_SSH_PW_FILE=prod_pw\n"
            "PROD_LXD_CONTAINER=app-ct\n"
        )
        make_generation(self.remote, OLDER)
        self.gen = make_generation(self.remote, GEN)
        self.log = root / "log"
        self.env = {
            **os.environ,
            "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
            "PROD_REMOTE_DIR": str(self.remote),
            "PROD_LOCAL_BACKUPS": str(self.dest),
            "PROD_SECRETS_DIR": str(self.secrets),
            "FAKE_LOG": str(self.log),
        }
        for key in (
            "PROD_HOST",
            "PROD_SSH_PORT",
            "PROD_SSH_PW_FILE",
            "PROD_SSH_KEY_FILE",
            "PROD_LXD_CONTAINER",
            "PROD_CONTAINER_CLI",
        ):
            self.env.pop(key, None)

    def run_pull(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "scripts/pull-prod-backups.sh")],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=30,
        )

    def receipt(self) -> Path:
        return self.gen / "OFFSITE_VERIFIED"

    def test_success_publishes_the_newest_generation_and_writes_the_receipt(self) -> None:
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ok pulled {GEN}", r.stdout)
        out = self.dest / GEN
        for member in ("database.dump.age", "MANIFEST.sha256", "COMPLETE"):
            self.assertEqual((out / member).read_bytes(), (self.gen / member).read_bytes())
        self.assertTrue(self.receipt().is_file())
        self.assertFalse((out / "OFFSITE_VERIFIED").exists())
        self.assertEqual(list(self.dest.glob(".partial-*")), [])
        # every command went through the LXD container, never straight to the host
        self.assertIn("lxc ", self.log.read_text())
        self.log.unlink()
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ok already have {GEN}", r.stdout)
        self.assertNotIn("tar ", self.log.read_text())  # verified locally, not copied again

    def test_a_missed_night_is_caught_up_and_a_receipted_one_is_not_copied_again(self) -> None:
        """An older generation without a receipt is pulled too: backup.sh prunes only receipted
        generations, so one the pull skipped would stay on production's disk forever."""
        receipted = make_generation(self.remote, "20261214T033000Z-00000014")
        (receipted / "OFFSITE_VERIFIED").write_text("earlier\n")
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ok pulled {OLDER}", r.stdout)
        self.assertTrue((self.remote / OLDER / "OFFSITE_VERIFIED").is_file())
        self.assertTrue((self.dest / OLDER / "COMPLETE").is_file())
        self.assertFalse((self.dest / receipted.name).exists())
        self.assertEqual((receipted / "OFFSITE_VERIFIED").read_text(), "earlier\n")
        # the newest is pulled first: it matters most if the run is cut short
        self.assertLess(r.stdout.index(GEN), r.stdout.index(OLDER))

    def test_without_the_container_setting_commands_go_to_the_host_directly(self) -> None:
        access = self.secrets / "prod-access.env"
        access.write_text(access.read_text().replace("PROD_LXD_CONTAINER=app-ct\n", ""))
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("lxc ", self.log.read_text())
        self.assertTrue(self.receipt().is_file())

    def test_an_incus_host_reached_with_a_key_needs_no_password(self) -> None:
        """The host rebuilt on 2026-12-24 runs Incus and has no ``lxc`` command (#212)."""
        (self.secrets / "prod_pw").unlink()
        (self.secrets / "prod_key").write_text("synthetic\n")
        access = self.secrets / "prod-access.env"
        access.write_text(
            access.read_text().replace("PROD_SSH_PW_FILE=prod_pw", "PROD_SSH_KEY_FILE=prod_key")
            + "PROD_CONTAINER_CLI=incus\n"
        )
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(
            (self.dest / GEN / "database.dump.age").read_bytes(),
            (self.gen / "database.dump.age").read_bytes(),
        )
        self.assertTrue(self.receipt().is_file())
        log = self.log.read_text()
        self.assertIn(f"-i {self.secrets / 'prod_key'} ", log)
        self.assertIn("BatchMode=yes", log)
        self.assertIn("\nincus ", log)
        self.assertNotIn("\nlxc ", log)

    def test_a_missing_key_never_falls_back_to_the_password(self) -> None:
        r = self.run_pull(PROD_SSH_KEY_FILE="absent_key")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("absent_key", r.stdout)
        self.assertFalse(self.log.exists())

    def test_an_unknown_container_cli_is_refused_before_any_connection(self) -> None:
        r = self.run_pull(PROD_CONTAINER_CLI="incus; reboot")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PROD_CONTAINER_CLI", r.stdout)
        self.assertFalse(self.log.exists())

    def test_an_interrupted_copy_publishes_nothing_and_the_retry_repairs_it(self) -> None:
        r = self.run_pull(FAIL_TAR="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.dest / GEN).exists())
        self.assertFalse(self.receipt().exists())
        self.assertEqual(list(self.dest.glob(".partial-*")), [])
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ok pulled", r.stdout)
        self.assertTrue(self.receipt().is_file())
        self.assertTrue((self.remote / OLDER / "OFFSITE_VERIFIED").is_file())

    def test_a_member_that_does_not_match_the_manifest_fails_without_a_receipt(self) -> None:
        with (self.gen / "uploads.tgz.age").open("ab") as f:
            f.write(b"x")
        r = self.run_pull()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("checksum mismatch", r.stdout)
        self.assertFalse((self.dest / GEN).exists())
        self.assertFalse(self.receipt().exists())
        # one bad generation does not stop the others
        self.assertTrue((self.remote / OLDER / "OFFSITE_VERIFIED").is_file())
        self.assertEqual(list(self.dest.glob(".partial-*")), [])

    def test_a_generation_still_being_written_is_skipped(self) -> None:
        make_generation(self.remote, "20261217T033000Z-fedcba98", complete=False)
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ok pulled {GEN}", r.stdout)

    def test_a_local_copy_that_no_longer_verifies_is_replaced(self) -> None:
        self.assertEqual(self.run_pull().returncode, 0)
        (self.dest / GEN / "database.dump.age").write_bytes(b"truncated")
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ok pulled", r.stdout)
        self.assertEqual(
            (self.dest / GEN / "database.dump.age").read_bytes(),
            (self.gen / "database.dump.age").read_bytes(),
        )

    def test_a_local_copy_with_a_shorter_manifest_is_not_receipted(self) -> None:
        """A receipt lets production delete its copy. A local copy whose manifest lists fewer
        members than production's still verifies against itself, so it must not earn one."""
        self.assertEqual(self.run_pull().returncode, 0)
        self.receipt().unlink()
        manifest = self.dest / GEN / "MANIFEST.sha256"
        manifest.write_text(manifest.read_text().splitlines(keepends=True)[0])
        (self.dest / GEN / "uploads.tgz.age").unlink()
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ok pulled {GEN}", r.stdout)  # copied again, not "already have"
        self.assertEqual(manifest.read_bytes(), (self.gen / "MANIFEST.sha256").read_bytes())
        self.assertTrue((self.dest / GEN / "uploads.tgz.age").is_file())
        self.assertFalse((self.dest / GEN / GEN).exists())  # replaced, never nested
        self.assertTrue(self.receipt().is_file())

    def test_a_second_run_while_one_holds_the_lock_does_nothing(self) -> None:
        holder = subprocess.Popen(
            ["flock", str(self.dest / ".pull.lock"), "sleep", "5"], env=self.env
        )
        self.addCleanup(holder.kill)
        for _ in range(50):  # until the holder has the lock
            if subprocess.run(["flock", "-n", str(self.dest / ".pull.lock"), "true"]).returncode:
                break
            subprocess.run(["sleep", "0.1"])
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("another pull is running", r.stdout)
        self.assertFalse(self.log.exists())  # never connected
        self.assertFalse(self.receipt().exists())

    def test_a_staging_directory_left_by_a_killed_run_is_removed_after_a_day(self) -> None:
        stale = self.dest / f".partial-{GEN}-AAAAAA"
        fresh = self.dest / f".partial-{GEN}-BBBBBB"  # maybe prod.sh backup, running right now
        for d in (stale, fresh):
            d.mkdir()
        os.utime(stale, (0, 0))
        r = self.run_pull()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_retention_keeps_the_newest_generations_and_never_touches_legacy_sets(self) -> None:
        for i in range(3):
            make_generation(self.dest, f"2026010{i}T000000Z-0000000{i}")
        legacy = self.dest / "nightly-20261118T051500Z"
        legacy.mkdir()
        r = self.run_pull(KEEP_SETS="2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        left = sorted(p.name for p in self.dest.iterdir() if p.is_dir())
        self.assertEqual(left, [OLDER, GEN, legacy.name])

    def test_no_route_configured_fails_before_any_connection(self) -> None:
        (self.secrets / "prod-access.env").unlink()
        r = self.run_pull()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PROD_HOST", r.stdout)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
