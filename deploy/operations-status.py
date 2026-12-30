#!/usr/bin/env python3
"""Publish the host facts the API cannot see itself: backup evidence and container health.

Runs on the production host from cron (``scripts/prod.sh install-ops-status``), OUTSIDE the API. The
API gets the output DIRECTORY read-only at /run/24goods-operations (atomic replaces stay visible)
and turns the facts into the admin overview and the staff alerts. The API therefore needs no Docker
socket, no backup files and no host access. The output holds times, counts and service names only:
never a secret, a path or a log line.

``--project`` adds the containers of one compose project (read-only ``docker ps`` / ``inspect``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

STAMP = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
ISO = re.compile(r"[0-9TZ:-]{20}")
WINDOW_S = 3600
CGROUP = "/sys/fs/cgroup/system.slice/docker-{id}.scope/memory.events"


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _created_at(generation: Path) -> str | None:
    try:
        text = (generation / "metadata.txt").read_text()[:4096]
    except OSError:
        return None
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    value = fields.get("created_at", "")
    return value if ISO.fullmatch(value) else None


def collect(root: Path) -> dict[str, Any]:
    """Backup evidence. ``last_offsite_at`` is when the newest generation with an off-site receipt
    was MADE (how old the copy we could restore from is), not when it was copied."""
    sets = sorted(
        p
        for p in root.iterdir()
        if STAMP.fullmatch(p.name) and p.is_dir() and (p / "COMPLETE").is_file()
    )
    result: dict[str, Any] = {
        "last_complete_at": None,
        "offsite_verified": None,
        "last_offsite_at": None,
        "last_restore_test_at": None,
    }
    if sets:
        latest = sets[-1]
        result["last_complete_at"] = _created_at(latest)
        result["offsite_verified"] = (latest / "OFFSITE_VERIFIED").is_file()
        for generation in reversed(sets):
            if (generation / "OFFSITE_VERIFIED").is_file():
                result["last_offsite_at"] = _created_at(generation)
                break
    # Operator writes this only after an isolated restore drill, never from backup success.
    marker = root / "LAST_RESTORE_TEST"
    if marker.is_file():
        value = marker.read_text()[:128].strip()
        if ISO.fullmatch(value):
            result["last_restore_test_at"] = value
    return result


def docker_state(project: str) -> list[dict[str, Any]]:
    """The project's long-running containers (one-shots such as ``migrate`` are skipped)."""
    ids = subprocess.run(
        ["docker", "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}"],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.split()  # fmt: skip
    if not ids:
        return []
    raw = subprocess.run(
        ["docker", "inspect", *ids], capture_output=True, text=True, timeout=30, check=True
    ).stdout
    out = []
    for c in json.loads(raw):
        labels = c["Config"].get("Labels") or {}
        policy = ((c.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name")
        if labels.get("com.docker.compose.oneoff") == "True" or policy in ("", "no", None):
            continue
        state = c["State"]
        out.append(
            {
                "service": str(labels.get("com.docker.compose.service") or c["Name"].lstrip("/")),
                "id": c["Id"],
                "restarts": int(c.get("RestartCount") or 0),
                "running": state.get("Status") == "running",
                "unhealthy": (state.get("Health") or {}).get("Status") == "unhealthy",
                "oom": oom_kills(c["Id"]),
            }
        )
    return sorted(out, key=lambda x: x["service"])


def oom_kills(cid: str, template: str = CGROUP) -> int:
    """OOM kills inside the running container: a killed CHILD process never raises RestartCount."""
    try:
        text = Path(template.format(id=cid)).read_text()[:4096]
    except OSError:
        return 0
    found = re.search(r"^oom_kill (\d+)$", text, re.MULTILINE)
    return int(found[1]) if found else 0


def _delta(before: int, now: int) -> int:
    # a manual start resets the counter: what it shows now happened since then
    return now - before if now >= before else now


def _since(old: dict[str, Any], now: float) -> float:
    before = old.get("bad_since")
    return now if before is None else before


def container_facts(
    seen: list[dict[str, Any]], state: dict[str, Any], now: float
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(what to publish, what to remember). Restarts are counted over the last hour, so a loop is
    visible for an hour and one old crash does not alert for ever; ``bad_since`` needs two samples in
    a row, so a deploy or the nightly backup (a few seconds down) is not reported."""
    facts, keep = [], {}
    for c in seen:
        old = state.get(c["service"]) or {}
        events = [e for e in old.get("events", []) if now - e[0] < WINDOW_S]
        if old:
            same = old.get("id") == c["id"]
            restarts = _delta(old["restarts"], c["restarts"]) if same else c["restarts"]
            oom = _delta(old["oom"], c["oom"]) if same else c["oom"]
            if restarts or oom:
                events.append([now, restarts, oom])
        problem = "stopped" if not c["running"] else "unhealthy" if c["unhealthy"] else None
        since = _since(old, now) if problem else None
        facts.append(
            {
                "service": c["service"][:40],
                "restarts_1h": sum(e[1] for e in events),
                "oom_1h": sum(e[2] for e in events),
                "problem": problem,
                "problem_s": int(now - since) if since is not None else 0,
            }
        )
        keep[c["service"]] = {
            "id": c["id"],
            "restarts": c["restarts"],
            "oom": c["oom"],
            "events": events[-50:],
            "bad_since": since,
        }
    # a service that vanished altogether (``compose rm``) is remembered for a day, then forgotten:
    # it was running before, so its absence is a problem unless it was removed on purpose
    for name, old in state.items():
        if name in keep:
            continue
        since = _since(old, now)
        if now - since < 86400:
            facts.append(
                {"service": name[:40], "restarts_1h": 0, "oom_1h": 0, "problem": "stopped",
                 "problem_s": int(now - since)}
            )  # fmt: skip
            keep[name] = {**old, "events": [], "bad_since": since}
    return facts, keep


def _write(path: Path, data: Any, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".status-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backups", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--project", help="compose project whose containers are reported")
    parser.add_argument("--state", type=Path, help="private memory between runs (with --project)")
    args = parser.parse_args()
    now = time.time()
    data = {"collected_at": iso(now), **collect(args.backups)}
    if args.project:
        if args.state is None:
            parser.error("--project needs --state")
        try:
            state = json.loads(args.state.read_text())
        except (OSError, ValueError):
            state = {}
        try:
            data["containers"], state = container_facts(docker_state(args.project), state, now)
            _write(args.state, state, 0o600)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            # the backup facts are still published; the API reports the missing half
            data["containers"] = None
            print(f"containers not read: {type(exc).__name__}")
    _write(args.output, data, 0o644)


if __name__ == "__main__":
    main()
