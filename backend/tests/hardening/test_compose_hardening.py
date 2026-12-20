"""Compose-level P8 hardening suite: kill matrix, delivery faults, budget, and cold restart.

Skipped unless `RUN_HARDENING=1`. Uses `docker kill` against the real `api` container (never a
host SIGKILL) and calls `/_test/pause` and `/_fail_next` inside the compose network via
`docker compose exec`, never through nginx.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

import httpx
import pytest

pytestmark = [
    pytest.mark.hardening,
    pytest.mark.skipif(
        os.environ.get("RUN_HARDENING") != "1",
        reason="set RUN_HARDENING=1 to run the compose-level hardening suite",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[3]
PROJECT = os.environ.get("HARDENING_PROJECT", "proposal-agent-hardening")
WEB_PORT = os.environ.get("HARDENING_WEB_PORT", "18080")
BASE_URL = f"http://127.0.0.1:{WEB_PORT}"
MOCK_TOKEN = "demo-mock-service-credential"  # noqa: S105 - tracked demo value from compose
COMPOSE_FILES = (
    "-f",
    str(REPO_ROOT / "docker-compose.yml"),
    "-f",
    str(REPO_ROOT / "scripts" / "compose.hardening.yml"),
)


def _compose(
    *args: str,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
    timeout: float = 300,
) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, "WEB_PORT": WEB_PORT}
    if env:
        merged_env.update(env)
    cmd = ["docker", "compose", "-p", PROJECT, *COMPOSE_FILES, *args]
    res = subprocess.run(  # noqa: S603 - fixed docker compose CLI args
        cmd,
        cwd=REPO_ROOT,
        env=merged_env,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        raise AssertionError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        )
    return res


def _kill_api() -> None:
    _compose("kill", "api", timeout=30)
    # `docker compose kill` returns before containerd finishes reaping; starting while still
    # marked running turns `docker compose start` into a no-op and leaves api exited (137).
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        running = _compose("ps", "-q", "--status", "running", "api", timeout=15).stdout.strip()
        if not running:
            return
        time.sleep(0.1)
    raise AssertionError("api container remained running 15s after docker compose kill")


def _start_api(
    *,
    deadline_s: int | None = None,
    barrier_node: str = "",
    recreate: bool = False,
) -> None:
    if recreate:
        extra_env: dict[str, str] = {"HARDENING_BARRIER_NODE": barrier_node}
        if deadline_s is not None:
            extra_env["HARDENING_DEADLINE_S"] = str(deadline_s)
        _compose("up", "-d", "--no-build", "--force-recreate", "api", env=extra_env, timeout=120)
    else:
        _compose("start", "api", timeout=60)
    _wait_healthz()


def _wait_healthz(timeout_s: float = 120.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE_URL}/api/healthz", timeout=3) as resp:  # noqa: S310
                if resp.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            pass
        time.sleep(0.5)
    ps_out = _compose("ps", "-a", check=False, timeout=15).stdout.strip()
    logs_out = _compose("logs", "--tail", "80", "api", check=False, timeout=15).stdout.strip()
    raise AssertionError(
        f"stack did not become healthy within {timeout_s}s\nps -a:\n{ps_out}\napi logs:\n{logs_out}"
    )


def _api_exec_python(code: str, *args: str, timeout: float = 30) -> str:
    res = _compose("exec", "-T", "api", "python", "-c", code, *args, timeout=timeout)
    return res.stdout.strip()


def _mock_exec_python(code: str, *, timeout: float = 30) -> str:
    res = _compose("exec", "-T", "mock-integrations", "python", "-c", code, timeout=timeout)
    return res.stdout.strip()


def _arm_pause(point: str) -> None:
    url = f"http://127.0.0.1:8000/_test/pause?point={point}"
    code = (
        "import urllib.request; "
        f"req=urllib.request.Request({url!r}, method='POST'); "
        "r=urllib.request.urlopen(req, timeout=5); assert r.status==204"
    )
    _api_exec_python(code)


def _disarm_pause() -> None:
    code = (
        "import urllib.request; "
        "req=urllib.request.Request('http://127.0.0.1:8000/_test/pause', method='DELETE'); "
        "r=urllib.request.urlopen(req, timeout=5); assert r.status==204"
    )
    _api_exec_python(code)


def _wait_pause_reached(timeout_s: float = 60.0) -> dict[str, Any]:
    url = "http://127.0.0.1:8000/_test/pause"
    code = (
        f"import urllib.request; print(urllib.request.urlopen({url!r}, timeout=5).read().decode())"
    )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            raw = _api_exec_python(code, timeout=10)
            data = json.loads(raw)
            if data.get("reached"):
                return dict(data)
        except Exception:  # noqa: S110 - retry polling transient exec error
            pass
        time.sleep(0.3)
    raise AssertionError(f"pause hook not reached within {timeout_s}s")


def _arm_mock_fault(target: str, mode: str, count: int = 1) -> None:
    url = f"http://127.0.0.1:8000/_fail_next?mode={mode}&target={target}&count={count}"
    code = (
        "import urllib.request; "
        f"req=urllib.request.Request({url!r}, "
        f"method='POST', headers={{'Authorization': 'Bearer {MOCK_TOKEN}'}}); "
        "r=urllib.request.urlopen(req, timeout=5); assert r.status==204"
    )
    _mock_exec_python(code)


def _psql(sql: str, params: dict[str, str] | None = None) -> str:
    """Run a read-only SQL check inside the db container with psql -v quoting."""
    vars_args: list[str] = []
    for key, value in (params or {}).items():
        vars_args.extend(["-v", f"{key}={value}"])
    res = _compose(
        "exec",
        "-T",
        "db",
        "sh",
        "-c",
        'PGPASSWORD="$POSTGRES_PASSWORD" exec psql "$@"',
        "_",
        "-U",
        "postgres",
        "-d",
        "proposal_agent",
        "-v",
        "ON_ERROR_STOP=1",
        *vars_args,
        "-At",
        "-F",
        "|",
        input_text=sql + "\n",
        timeout=30,
    )
    return res.stdout.strip()


def _run_status(run_id: str) -> str:
    return _psql(
        "SELECT status FROM runs WHERE id = :'run_id'",
        {"run_id": run_id},
    )


def _sample_brief() -> str:
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        res = client.get("/api/samples")
        res.raise_for_status()
        return str(res.json()[0]["text"])


def _create_run(brief: str) -> str:
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        res = client.post("/api/runs", json={"brief": brief})
        assert res.status_code == 202, res.text
        return str(res.json()["run_id"])


def _get_run(run_id: str) -> dict[str, Any]:
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        res = client.get(f"/api/runs/{run_id}")
        res.raise_for_status()
        return dict(res.json())


def _wait_status(run_id: str, wanted: set[str], timeout_s: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_status = None
    while time.monotonic() < deadline:
        try:
            view = _get_run(run_id)
            last_status = view["status"]
            if last_status in wanted:
                return view
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise AssertionError(
        f"run {run_id} did not reach {wanted} within {timeout_s}s (last={last_status})"
    )


def _approve(run_id: str, *, version: int = 1, submission_id: str | None = None) -> httpx.Response:
    sid = submission_id or uuid.uuid4().hex
    with httpx.Client(base_url=BASE_URL, timeout=15) as client:
        return client.post(
            f"/api/runs/{run_id}/review",
            json={"expected_version": version, "submission_id": sid, "decision": "approve"},
        )


def _retry_delivery(run_id: str) -> httpx.Response:
    with httpx.Client(base_url=BASE_URL, timeout=15) as client:
        return client.post(f"/api/runs/{run_id}/retry-delivery", json={})


def _assert_unique_delivery(run_id: str, view: dict[str, Any]) -> None:
    scope_count = len(view["proposal"]["proposal"]["scope_items"])
    refs = view["task_refs"]
    targets = [r["target"] for r in refs]
    assert targets.count("epic") == 1, refs
    assert targets.count("issue") == scope_count, refs
    assert targets.count("deal") == 1, refs

    rows = _psql(
        "SELECT target, external_id FROM mock.records WHERE run_id = :'run_id' ORDER BY id",
        {"run_id": run_id},
    ).splitlines()
    parsed = [line.split("|") for line in rows if line]
    db_targets = [p[0] for p in parsed]
    db_ids = [p[1] for p in parsed]
    assert db_targets.count("epic") == 1, parsed
    assert db_targets.count("issue") == scope_count, parsed
    assert db_targets.count("deal") == 1, parsed
    assert len(set(db_ids)) == len(db_ids), parsed


def _assert_no_orphan_ledger_rows(run_id: str) -> None:
    # 1. Zero ledger rows without a parent run row.
    missing_parents = _psql(
        "SELECT count(*) FROM llm_calls l LEFT JOIN runs r ON r.id = l.run_id WHERE r.id IS NULL"
    )
    assert int(missing_parents) == 0, f"found {missing_parents} ledger rows without run"

    # 2. Zero 'ok' draft rows that were not applied in the checkpoint.
    check_code = (
        "import asyncio, json, os, sys, psycopg; "
        "from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver; "
        "from psycopg.conninfo import make_conninfo; "
        "from psycopg.rows import dict_row\n"
        "RUN_ID = sys.argv[1]\n"
        "async def main():\n"
        "    conninfo = make_conninfo(\n"
        "        host=os.environ.get('DB_HOST', 'db'),\n"
        "        port=os.environ.get('DB_PORT', '5432'),\n"
        "        dbname=os.environ.get('DB_NAME', 'proposal_agent'),\n"
        "        user=os.environ.get('DB_USER', 'postgres'),\n"
        "        password=os.environ['POSTGRES_PASSWORD'],\n"
        "    )\n"
        "    async with await psycopg.AsyncConnection.connect("
        "conninfo, autocommit=True, row_factory=dict_row) as conn:\n"
        "        saver = AsyncPostgresSaver(conn)\n"
        "        tup = await saver.aget_tuple({'configurable': {'thread_id': RUN_ID}})\n"
        "        applied = set()\n"
        "        if tup and tup.checkpoint:\n"
        "            vals = tup.checkpoint.get('channel_values', {})\n"
        "            applied = {str(x) for x in vals.get('applied_llm_calls', [])}\n"
        "        cur = await conn.execute(\n"
        "            'SELECT id::text FROM llm_calls '\n"
        "            \"WHERE run_id = %s AND node = 'draft' AND status = 'ok'\",\n"
        "            (RUN_ID,),\n"
        "        )\n"
        "        ok_rows = [str(r['id']) for r in await cur.fetchall()]\n"
        "    orphans = [x for x in ok_rows if x not in applied]\n"
        "    print(json.dumps({'ok': ok_rows, 'applied': sorted(applied), 'orphans': orphans}))\n"
        "asyncio.run(main())\n"
    )
    raw = _api_exec_python(check_code, run_id, timeout=30)
    data = json.loads(raw)
    assert data["orphans"] == [], f"orphan ok draft ledger rows for {run_id}: {data}"


def _assert_terminal_event(run_id: str, expected_event: str) -> None:
    count = int(
        _psql(
            "SELECT count(*) FROM run_events WHERE run_id = :'run_id' AND type = :'ev'",
            {"run_id": run_id, "ev": expected_event},
        )
    )
    assert count == 1, f"expected 1 {expected_event} event for {run_id}, got {count}"


@pytest.fixture(scope="module", autouse=True)
def stack() -> Generator[None]:
    _compose("up", "--build", "--wait", "--wait-timeout", "300", timeout=420)
    _wait_healthz()
    try:
        yield
    finally:
        _compose("down", "-v", check=False, timeout=120)


@pytest.fixture(autouse=True)
def reset_pause_hook() -> Generator[None]:
    try:
        yield
    finally:
        try:
            _disarm_pause()
        except Exception:  # noqa: S110 - best-effort cleanup if api was killed mid-test
            pass


def test_proxy_never_exposes_test_hooks_or_mock_fault_switch() -> None:
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        for path in ("/_test/pause", "/_test/pause?point=before_project"):
            res = client.post(path)
            # nginx serves SPA index.html (GET) or 405/404/403; never 204/armed.
            assert res.status_code not in (200, 204), f"{path} returned {res.status_code}"
        assert client.post("/mock/_fail_next?mode=before&target=epic").status_code == 403
        assert client.get("/mock/_fail_next").status_code == 403


def test_kill_while_queued_recovers_and_completes() -> None:
    _arm_pause("before_start_segment")
    run_id = _create_run(_sample_brief())
    _wait_pause_reached()
    assert _run_status(run_id) == "queued"
    _kill_api()
    _start_api()
    _wait_status(run_id, {"awaiting_review"})
    assert _approve(run_id).status_code == 200
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)
    _assert_terminal_event(run_id, "completed")


def test_kill_while_running_resumes_and_completes() -> None:
    _arm_pause("before_node:draft")
    run_id = _create_run(_sample_brief())
    _wait_pause_reached()
    assert _run_status(run_id) == "running"
    _kill_api()
    _start_api()
    _wait_status(run_id, {"awaiting_review"})
    assert _approve(run_id).status_code == 200
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)


def test_kill_between_draft_checkpoint_and_projection_publishes_without_redrafting() -> None:
    _arm_pause("before_project")
    run_id = _create_run(_sample_brief())
    _wait_pause_reached()
    assert _run_status(run_id) == "running"
    _kill_api()
    _start_api()
    _wait_status(run_id, {"awaiting_review"})
    ok_drafts = int(
        _psql(
            "SELECT count(*) FROM llm_calls "
            "WHERE run_id = :'run_id' AND node = 'draft' AND status = 'ok'",
            {"run_id": run_id},
        )
    )
    assert ok_drafts == 1
    assert _approve(run_id).status_code == 200
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)


def test_kill_while_awaiting_review_stays_paused_and_approves() -> None:
    run_id = _create_run(_sample_brief())
    _wait_status(run_id, {"awaiting_review"})
    _kill_api()
    _start_api()
    assert _get_run(run_id)["status"] == "awaiting_review"
    assert _approve(run_id).status_code == 200
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)


def test_kill_after_review_claim_resumes_and_replays_lost_response() -> None:
    run_id = _create_run(_sample_brief())
    _wait_status(run_id, {"awaiting_review"})
    submission_id = uuid.uuid4().hex
    _arm_pause("after_review_claim")
    outcome: dict[str, Any] = {}

    def submit_bg() -> None:
        try:
            outcome["resp"] = _approve(run_id, submission_id=submission_id)
        except Exception as exc:
            outcome["err"] = exc

    thread = threading.Thread(target=submit_bg, daemon=True)
    thread.start()
    _wait_pause_reached()
    assert _run_status(run_id) == "resuming"
    _kill_api()
    thread.join(timeout=10)
    resp = outcome.get("resp")
    assert "err" in outcome or resp is None or resp.status_code >= 500

    _start_api()
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)

    # Lost response replay: same submission_id returns 200 with original stored result.
    replay = _approve(run_id, submission_id=submission_id)
    assert replay.status_code == 200, replay.text
    assert replay.json()["status"] == "resuming"


def test_kill_while_resuming_before_apply_edits_completes() -> None:
    run_id = _create_run(_sample_brief())
    _wait_status(run_id, {"awaiting_review"})
    _arm_pause("before_node:apply_edits")
    assert _approve(run_id).status_code == 200
    _wait_pause_reached()
    _kill_api()
    _start_api()
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)


def test_kill_while_delivering_completes_without_manual_retry() -> None:
    for point in ("after_begin_delivery", "after_epic_delivery"):
        run_id = _create_run(_sample_brief())
        _wait_status(run_id, {"awaiting_review"})
        _arm_pause(point)
        assert _approve(run_id).status_code == 200
        _wait_pause_reached()
        assert _run_status(run_id) == "delivering"
        _kill_api()
        _start_api()
        view = _wait_status(run_id, {"completed"})
        _assert_unique_delivery(run_id, view)
        _assert_no_orphan_ledger_rows(run_id)
        _assert_terminal_event(run_id, "completed")


def test_kill_between_terminal_checkpoint_and_projection_repairs_event() -> None:
    run_id = _create_run(_sample_brief())
    _wait_status(run_id, {"awaiting_review"})
    _arm_pause("before_project")
    assert _approve(run_id).status_code == 200
    _wait_pause_reached()
    assert _run_status(run_id) == "delivering"
    _kill_api()
    _start_api()
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)
    _assert_terminal_event(run_id, "completed")


def test_kill_after_retry_delivery_claim_completes_automatically() -> None:
    run_id = _create_run(_sample_brief())
    _wait_status(run_id, {"awaiting_review"})
    _arm_mock_fault("epic", "before", count=5)
    assert _approve(run_id).status_code == 200
    _wait_status(run_id, {"delivery_failed"})

    _arm_pause("after_retry_delivery_claim")
    thread = threading.Thread(target=lambda: _retry_delivery(run_id), daemon=True)
    thread.start()
    _wait_pause_reached()
    assert _run_status(run_id) == "delivering"
    _kill_api()
    thread.join(timeout=10)
    _start_api()
    view = _wait_status(run_id, {"completed"})
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)


def test_delivery_faults_and_mock_restart_and_concurrent_writes() -> None:
    # after_commit on epic
    r1 = _create_run(_sample_brief())
    _wait_status(r1, {"awaiting_review"})
    _arm_mock_fault("epic", "after_commit")
    assert _approve(r1).status_code == 200
    _assert_unique_delivery(r1, _wait_status(r1, {"completed"}))

    # after_commit on issue
    r2 = _create_run(_sample_brief())
    _wait_status(r2, {"awaiting_review"})
    _arm_mock_fault("issue", "after_commit")
    assert _approve(r2).status_code == 200
    _assert_unique_delivery(r2, _wait_status(r2, {"completed"}))

    # before on deal (single retry succeeds)
    r3 = _create_run(_sample_brief())
    _wait_status(r3, {"awaiting_review"})
    _arm_mock_fault("deal", "before")
    assert _approve(r3).status_code == 200
    _assert_unique_delivery(r3, _wait_status(r3, {"completed"}))

    # exhausted retries -> delivery_failed -> retry-delivery completes
    r4 = _create_run(_sample_brief())
    _wait_status(r4, {"awaiting_review"})
    _arm_mock_fault("deal", "before", count=5)
    assert _approve(r4).status_code == 200
    _wait_status(r4, {"delivery_failed"})
    assert _retry_delivery(r4).status_code == 202
    _assert_unique_delivery(r4, _wait_status(r4, {"completed"}))

    # mock-integrations restart mid-delivery
    r5 = _create_run(_sample_brief())
    _wait_status(r5, {"awaiting_review"})
    _arm_pause("after_epic_delivery")
    assert _approve(r5).status_code == 200
    _wait_pause_reached()
    _compose("restart", "mock-integrations", timeout=60)
    _disarm_pause()
    _assert_unique_delivery(r5, _wait_status(r5, {"completed"}))

    # Two concurrent identical delivery requests inside compose network
    conc_run = uuid.uuid4().hex
    idem_key = f"conc-{conc_run}:1:epic:epic"
    conc_payload = json.dumps(
        {
            "fields": {
                "project": {"key": "DEMO"},
                "issuetype": {"name": "Epic"},
                "summary": "Concurrent",
                "description": "test",
            },
            "properties": [
                {
                    "key": "proposal_agent",
                    "value": {
                        "run_id": conc_run,
                        "proposal_id": "p-conc",
                        "version": 1,
                        "item_id": "epic",
                    },
                }
            ],
        }
    )
    conc_headers = json.dumps(
        {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {MOCK_TOKEN}",
            "Idempotency-Key": idem_key,
        }
    )
    conc_code = (
        "import asyncio, json, urllib.request\n"
        f"BODY = {conc_payload!r}.encode()\n"
        f"HEADERS = json.loads({conc_headers!r})\n"
        "def send():\n"
        "    req = urllib.request.Request(\n"
        "        'http://127.0.0.1:8000/rest/api/3/issue',\n"
        "        data=BODY, method='POST', headers=HEADERS,\n"
        "    )\n"
        "    with urllib.request.urlopen(req, timeout=10) as r:\n"
        "        return json.loads(r.read().decode())['key']\n"
        "async def main():\n"
        "    a, b = await asyncio.gather(asyncio.to_thread(send), asyncio.to_thread(send))\n"
        "    print(json.dumps([a, b]))\n"
        "asyncio.run(main())\n"
    )
    keys = json.loads(_mock_exec_python(conc_code, timeout=30))
    assert keys[0] == keys[1]
    count_sql = "SELECT count(*) FROM mock.records WHERE run_id = :'run_id'"
    assert int(_psql(count_sql, {"run_id": conc_run})) == 1


def test_cold_restart_with_delayed_mock_completes_delivery_automatically() -> None:
    run_id = _create_run(_sample_brief())
    _wait_status(run_id, {"awaiting_review"})
    _arm_pause("after_begin_delivery")
    assert _approve(run_id).status_code == 200
    _wait_pause_reached()
    _compose("stop", timeout=60)
    _compose("up", "-d", "--no-build", env={"MOCK_STARTUP_DELAY_S": "8"}, timeout=120)
    _wait_healthz()
    view = _wait_status(run_id, {"completed"}, timeout_s=90)
    _assert_unique_delivery(run_id, view)
    _assert_no_orphan_ledger_rows(run_id)
    # Restore default mock startup delay.
    _compose("up", "-d", "--no-build", env={"MOCK_STARTUP_DELAY_S": "0"}, timeout=60)


def test_budget_survives_long_outage_and_bounds_repeated_kills() -> None:
    # 1. Long outage (> deadline) must not consume execution budget.
    _start_api(deadline_s=20, barrier_node="", recreate=True)
    try:
        _arm_pause("before_node:draft")
        r_outage = _create_run(_sample_brief())
        _wait_pause_reached()
        _kill_api()
        time.sleep(22)
        _start_api()
        _wait_status(r_outage, {"awaiting_review"}, timeout_s=60)
        _assert_no_orphan_ledger_rows(r_outage)

        # 2. Repeated immediate kills of a partially spent run stay within budget + 5s * kills.
        budget_s = 10
        _start_api(deadline_s=budget_s, barrier_node="draft", recreate=True)
        r_budget = _create_run(_sample_brief())
        kills = 0
        while kills < 6:
            deadline = time.monotonic() + 20.0
            target_elapsed = (kills + 1) * 2.0
            while time.monotonic() < deadline:
                view_now = _get_run(r_budget)
                if view_now["status"] == "failed":
                    break
                raw_elapsed = _psql(
                    "SELECT active_elapsed_s FROM runs WHERE id = :'run_id'",
                    {"run_id": r_budget},
                )
                if float(raw_elapsed) >= min(target_elapsed, budget_s):
                    break
                time.sleep(0.5)
            if _get_run(r_budget)["status"] == "failed":
                break
            _kill_api()
            kills += 1
            _start_api()
        final = _wait_status(r_budget, {"failed"}, timeout_s=30)
        assert final["failure_reason"] == "deadline"
        elapsed = float(
            _psql(
                "SELECT active_elapsed_s FROM runs WHERE id = :'run_id'",
                {"run_id": r_budget},
            )
        )
        assert elapsed <= budget_s + 5.0 * max(kills, 1)
    finally:
        _start_api(deadline_s=60, barrier_node="", recreate=True)
