"""Verify volume upgrade from the P7 baseline commit and pg_dump/restore rollback (P8).

Creates a temporary detached worktree at the P7 baseline commit (`git log -S "## P7"`), boots a
stack, creates runs in three states (completed, rejected, awaiting_review), takes a `pg_dump`,
upgrades the populated volume to the current working tree, and separately restores the dump into
a fresh database stack. Cleans up temp worktree, dump file, and both compose projects.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
UPGRADE_PROJECT = "pa-upgrade"
UPGRADE_PORT = "18081"
RESTORE_PROJECT = "pa-restore"
RESTORE_PORT = "18082"


def _run(
    cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    check: bool = True,
    timeout: float = 300,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(  # noqa: S603 - fixed CLI invocations
        cmd,
        cwd=cwd,
        env=env or dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        )
    return res


def _compose(
    project: str,
    port: str,
    cwd: Path,
    *args: str,
    check: bool = True,
    timeout: float = 420,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "WEB_PORT": port}
    return _run(["docker", "compose", "-p", project, *args], cwd=cwd, env=env, check=check, timeout=timeout)


def _baseline_sha() -> str:
    res = _run(["git", "log", "-S", "## P7", "--format=%H", "--", "docs/phase-handoff.md"])
    commits = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if not commits:
        raise RuntimeError("could not find P7 baseline commit in git history")
    return commits[-1]


def _wait_healthz(base_url: str, timeout_s: float = 120.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with httpx.Client(base_url=base_url, timeout=3) as client:
                if client.get("/api/healthz").status_code == 200:
                    return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError(f"{base_url} did not become healthy within {timeout_s}s")


def _create_run(base_url: str, brief: str) -> str:
    with httpx.Client(base_url=base_url, timeout=10) as client:
        res = client.post("/api/runs", json={"brief": brief})
        res.raise_for_status()
        return str(res.json()["run_id"])


def _wait_status(base_url: str, run_id: str, wanted: set[str], timeout_s: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last = None
    with httpx.Client(base_url=base_url, timeout=10) as client:
        while time.monotonic() < deadline:
            res = client.get(f"/api/runs/{run_id}")
            if res.status_code == 200:
                view = dict(res.json())
                last = view["status"]
                if last in wanted:
                    return view
            time.sleep(0.5)
    raise RuntimeError(f"run {run_id} did not reach {wanted} (last={last})")


def _review(base_url: str, run_id: str, decision: str) -> None:
    with httpx.Client(base_url=base_url, timeout=15) as client:
        res = client.post(
            f"/api/runs/{run_id}/review",
            json={"expected_version": 1, "submission_id": uuid.uuid4().hex, "decision": decision},
        )
        assert res.status_code == 200, res.text


def _assert_unique_delivery(base_url: str, run_id: str, view: dict[str, Any]) -> None:
    scope_count = len(view["proposal"]["proposal"]["scope_items"])
    targets = [r["target"] for r in view["task_refs"]]
    assert targets.count("epic") == 1, view["task_refs"]
    assert targets.count("issue") == scope_count, view["task_refs"]
    assert targets.count("deal") == 1, view["task_refs"]
    with httpx.Client(base_url=base_url, timeout=10) as client:
        page = client.get(f"/mock/?run_id={run_id}")
        assert page.status_code == 200
        assert "epic" in page.text


def main() -> None:
    baseline = _baseline_sha()
    print(f"P7 baseline commit: {baseline}")
    tmp_dir = Path(tempfile.mkdtemp(prefix="pa-p7-baseline-"))
    dump_path = Path(tempfile.mkdtemp(prefix="pa-dump-")) / "backup.sql"
    upgrade_url = f"http://127.0.0.1:{UPGRADE_PORT}"
    restore_url = f"http://127.0.0.1:{RESTORE_PORT}"

    try:
        _run(["git", "worktree", "add", "--detach", str(tmp_dir), baseline])
        print("Starting P7 baseline stack...")
        _compose(UPGRADE_PROJECT, UPGRADE_PORT, tmp_dir, "up", "--build", "--wait", "--wait-timeout", "300")
        _wait_healthz(upgrade_url)

        with httpx.Client(base_url=upgrade_url, timeout=10) as client:
            brief = str(client.get("/api/samples").json()[0]["text"])

        completed_id = _create_run(upgrade_url, brief)
        _wait_status(upgrade_url, completed_id, {"awaiting_review"})
        _review(upgrade_url, completed_id, "approve")
        _assert_unique_delivery(upgrade_url, completed_id, _wait_status(upgrade_url, completed_id, {"completed"}))

        rejected_id = _create_run(upgrade_url, brief)
        _wait_status(upgrade_url, rejected_id, {"awaiting_review"})
        _review(upgrade_url, rejected_id, "reject")
        _wait_status(upgrade_url, rejected_id, {"rejected"})

        pending_id = _create_run(upgrade_url, brief)
        _wait_status(upgrade_url, pending_id, {"awaiting_review"})

        print("Taking pg_dump before upgrade...")
        dump = _compose(
            UPGRADE_PROJECT,
            UPGRADE_PORT,
            tmp_dir,
            "exec",
            "-T",
            "db",
            "sh",
            "-c",
            'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump -U postgres -d proposal_agent --clean --if-exists',
            timeout=120,
        )
        dump_path.write_text(dump.stdout, encoding="utf-8")

        print("Stopping baseline stack (keeping volume)...")
        _compose(UPGRADE_PROJECT, UPGRADE_PORT, tmp_dir, "down", timeout=120)

        print("Upgrading populated volume to current working tree...")
        _compose(UPGRADE_PROJECT, UPGRADE_PORT, REPO_ROOT, "up", "--build", "--wait", "--wait-timeout", "300")
        _wait_healthz(upgrade_url)
        assert _wait_status(upgrade_url, completed_id, {"completed"})["status"] == "completed"
        assert _wait_status(upgrade_url, rejected_id, {"rejected"})["status"] == "rejected"
        assert _wait_status(upgrade_url, pending_id, {"awaiting_review"})["status"] == "awaiting_review"
        _review(upgrade_url, pending_id, "approve")
        _assert_unique_delivery(upgrade_url, pending_id, _wait_status(upgrade_url, pending_id, {"completed"}))
        print("Volume upgrade smoke PASSED.")
        _compose(UPGRADE_PROJECT, UPGRADE_PORT, REPO_ROOT, "down", "-v", timeout=120)

        print("Testing pg_dump restore into a fresh stack...")
        _compose(RESTORE_PROJECT, RESTORE_PORT, REPO_ROOT, "up", "-d", "--wait", "--wait-timeout", "120", "db")
        # Ensure cluster-level role `mock_svc` exists before restoring a dump whose alembic_version is at head.
        role_sql = (
            "DO $r$ BEGIN "
            "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mock_svc') THEN "
            "CREATE ROLE mock_svc LOGIN; "
            "END IF; "
            "END $r$; "
            "ALTER ROLE mock_svc WITH PASSWORD :'mock_pw';"
        )
        role_proc = subprocess.run(  # noqa: S603 - fixed docker compose CLI args
            [
                "docker",
                "compose",
                "-p",
                RESTORE_PROJECT,
                "exec",
                "-T",
                "db",
                "sh",
                "-c",
                'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -U postgres -d proposal_agent '
                '-v ON_ERROR_STOP=1 -v mock_pw="$MOCK_DB_PASSWORD"',
            ],
            cwd=REPO_ROOT,
            env={**os.environ, "WEB_PORT": RESTORE_PORT},
            input=role_sql,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if role_proc.returncode != 0:
            raise RuntimeError(
                f"failed to ensure mock_svc role ({role_proc.returncode})\n"
                f"stdout:\n{role_proc.stdout}\nstderr:\n{role_proc.stderr}"
            )
        restore_proc = subprocess.run(  # noqa: S603 - fixed docker compose CLI args
            [
                "docker",
                "compose",
                "-p",
                RESTORE_PROJECT,
                "exec",
                "-T",
                "db",
                "sh",
                "-c",
                'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -U postgres -d proposal_agent -v ON_ERROR_STOP=1',
            ],
            cwd=REPO_ROOT,
            env={**os.environ, "WEB_PORT": RESTORE_PORT},
            input=dump_path.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if restore_proc.returncode != 0:
            raise RuntimeError(
                f"pg_dump restore failed ({restore_proc.returncode})\n"
                f"stdout:\n{restore_proc.stdout}\nstderr:\n{restore_proc.stderr}"
            )
        _compose(RESTORE_PROJECT, RESTORE_PORT, REPO_ROOT, "up", "-d", "--no-build", "--wait", "--wait-timeout", "300")
        _wait_healthz(restore_url)
        assert _wait_status(restore_url, completed_id, {"completed"})["status"] == "completed"
        assert _wait_status(restore_url, rejected_id, {"rejected"})["status"] == "rejected"
        assert _wait_status(restore_url, pending_id, {"awaiting_review"})["status"] == "awaiting_review"
        _review(restore_url, pending_id, "approve")
        _assert_unique_delivery(restore_url, pending_id, _wait_status(restore_url, pending_id, {"completed"}))
        print("Restore smoke PASSED.")
    finally:
        _compose(UPGRADE_PROJECT, UPGRADE_PORT, REPO_ROOT, "down", "-v", check=False, timeout=120)
        _compose(RESTORE_PROJECT, RESTORE_PORT, REPO_ROOT, "down", "-v", check=False, timeout=120)
        _run(["git", "worktree", "remove", "--force", str(tmp_dir)], check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        shutil.rmtree(dump_path.parent, ignore_errors=True)


if __name__ == "__main__":
    main()
