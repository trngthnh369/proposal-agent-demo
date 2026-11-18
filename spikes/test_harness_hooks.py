"""Harness checks: the git pre-commit secret gate and the Claude Code style hook.

Fake keys are generated at runtime inside a temporary repository, so no key-shaped literal
ever exists in this file or in the repo history.
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import REPO_ROOT

SH = shutil.which("sh")
NODE = shutil.which("node")
STYLE_HOOK = REPO_ROOT / ".claude" / "hooks" / "style-scan.cjs"


def _fake_openrouter() -> str:
    return "sk-or-v1-" + secrets.token_hex(32)


def _fake_langsmith() -> str:
    return "lsv2_pt_" + secrets.token_hex(16) + "_" + secrets.token_hex(5)


def _fake_anthropic() -> str:
    return "sk-ant-api03-" + secrets.token_urlsafe(80)[:93] + "AA"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=180
    )


@pytest.fixture
def hooked_repo(tmp_path: Path) -> Path:
    if SH is None:
        pytest.skip("sh is not on PATH (Git for Windows provides it)")
    repo = tmp_path / "repo"
    (repo / "scripts" / "hooks").mkdir(parents=True)
    shutil.copy(REPO_ROOT / ".gitleaks.toml", repo / ".gitleaks.toml")
    shutil.copy(REPO_ROOT / "scripts" / "setup-hooks.sh", repo / "scripts" / "setup-hooks.sh")
    shutil.copy(REPO_ROOT / "scripts" / "hooks" / "pre-commit", repo / "scripts" / "hooks" / "pre-commit")
    assert _git(repo, "init", "-q").returncode == 0
    _git(repo, "config", "user.email", "spike@example.invalid")
    _git(repo, "config", "user.name", "Spike")
    setup = subprocess.run(
        [SH, "scripts/setup-hooks.sh"], cwd=repo, capture_output=True, text=True, timeout=60
    )
    assert setup.returncode == 0, setup.stderr
    _git(repo, "add", ".")
    return repo


def _commit(repo: Path) -> subprocess.CompletedProcess[str]:
    # Pin the hooks path to this repo's .git/hooks so a machine-wide core.hooksPath
    # cannot make the test pass or fail for a reason other than our hook.
    return _git(repo, "-c", "core.hooksPath=.git/hooks", "commit", "-q", "-m", "test")


@pytest.mark.parametrize("make_key", [_fake_openrouter, _fake_langsmith, _fake_anthropic])
def test_pre_commit_blocks_a_staged_key(hooked_repo: Path, make_key) -> None:
    key = make_key()
    (hooked_repo / "settings.py").write_text(f'API_KEY = "{key}"\n', encoding="utf-8")
    _git(hooked_repo, "add", "settings.py")

    result = _commit(hooked_repo)

    assert result.returncode != 0
    assert LEAK_FOUND in result.stderr
    assert key not in result.stdout + result.stderr  # --redact keeps the value out of logs


LEAK_FOUND = "BLOCKED: gitleaks found a secret"


def test_pre_commit_allows_a_clean_change(hooked_repo: Path) -> None:
    (hooked_repo / "notes.md").write_text("Synthetic notes, no secrets.\n", encoding="utf-8")
    _git(hooked_repo, "add", "notes.md")

    result = _commit(hooked_repo)

    assert result.returncode == 0, result.stderr


def test_pre_commit_scans_binary_files(hooked_repo: Path) -> None:
    (hooked_repo / "blob.bin").write_bytes(b"\x00\x01" + _fake_openrouter().encode() + b"\x00\n")
    _git(hooked_repo, "add", "blob.bin")

    result = _commit(hooked_repo)

    assert result.returncode != 0
    assert LEAK_FOUND in result.stderr


def test_pre_commit_scans_files_marked_no_diff(hooked_repo: Path) -> None:
    (hooked_repo / ".gitattributes").write_text("*.json -diff\n", encoding="utf-8")
    (hooked_repo / "config.json").write_text(f'{{"key": "{_fake_openrouter()}"}}\n', encoding="utf-8")
    _git(hooked_repo, "add", ".gitattributes", "config.json")

    result = _commit(hooked_repo)

    assert result.returncode != 0
    assert LEAK_FOUND in result.stderr


def test_a_scanner_error_blocks_with_its_own_message(hooked_repo: Path) -> None:
    (hooked_repo / ".gitleaks.toml").write_text("this is [ not toml\n", encoding="utf-8")
    (hooked_repo / "notes.md").write_text("clean\n", encoding="utf-8")
    _git(hooked_repo, "add", ".gitleaks.toml", "notes.md")

    result = _commit(hooked_repo)

    assert result.returncode != 0
    assert "BLOCKED: the secret scanner failed" in result.stderr
    assert LEAK_FOUND not in result.stderr


def test_a_failing_git_diff_blocks_instead_of_passing(hooked_repo: Path) -> None:
    # Commit first so the config is read from HEAD; then only `git diff --cached` can fail.
    assert _commit(hooked_repo).returncode == 0
    (hooked_repo / ".git" / "index").write_bytes(b"corrupt")

    result = subprocess.run(
        [SH, "scripts/hooks/pre-commit"], cwd=hooked_repo, capture_output=True, text=True, timeout=120
    )

    assert result.returncode != 0
    assert "BLOCKED: git diff failed" in result.stderr


def test_a_machine_wide_hooks_dir_that_delegates_still_runs_the_gate(
    hooked_repo: Path, tmp_path: Path
) -> None:
    global_hooks = tmp_path / "global-hooks"
    global_hooks.mkdir()
    delegate = global_hooks / "pre-commit"
    delegate.write_text(
        '#!/bin/sh\nexec "$(git rev-parse --git-dir)/hooks/pre-commit" "$@"\n', encoding="utf-8"
    )
    delegate.chmod(0o755)
    (hooked_repo / "settings.py").write_text(f'KEY = "{_fake_openrouter()}"\n', encoding="utf-8")
    _git(hooked_repo, "add", "settings.py")

    result = _git(hooked_repo, "-c", f"core.hooksPath={global_hooks.as_posix()}", "commit", "-q", "-m", "t")

    assert result.returncode != 0
    assert LEAK_FOUND in result.stderr


def test_setup_refuses_a_hooks_path_that_does_not_delegate(hooked_repo: Path, tmp_path: Path) -> None:
    other_hooks = tmp_path / "other-hooks"
    other_hooks.mkdir()
    (other_hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    _git(hooked_repo, "config", "core.hooksPath", other_hooks.as_posix())

    result = subprocess.run(
        [SH, "scripts/setup-hooks.sh"], cwd=hooked_repo, capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 2
    assert "does not delegate" in result.stderr


def _run_style_hook(path: Path, project_dir: Path) -> subprocess.CompletedProcess[str]:
    if NODE is None:
        pytest.skip("node is not on PATH")
    payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(path)}})
    return subprocess.run(
        [NODE, str(STYLE_HOOK)], input=payload, capture_output=True, text=True, timeout=30,
        env={"CLAUDE_PROJECT_DIR": str(project_dir), "PATH": ""},
    )


def test_style_hook_flags_an_em_dash(tmp_path: Path) -> None:
    target = tmp_path / "doc.md"
    target.write_text("plain line\nwith an em \u2014 dash\n", encoding="utf-8")

    result = _run_style_hook(target, tmp_path)

    assert result.returncode == 2
    assert "line 2: em dash" in result.stderr


def test_style_hook_flags_emoji_and_keys_without_echoing_them(tmp_path: Path) -> None:
    key = _fake_openrouter()
    target = tmp_path / "config.py"
    target.write_text(f'KEY = "{key}"\nDONE = "\U0001F680"\n', encoding="utf-8")

    result = _run_style_hook(target, tmp_path)

    assert result.returncode == 2
    assert "possible OpenRouter key" in result.stderr
    assert "line 2: emoji" in result.stderr
    assert key not in result.stderr


def test_style_hook_passes_a_clean_file(tmp_path: Path) -> None:
    target = tmp_path / "clean.md"
    target.write_text("A plain - hyphen and plain words.\n", encoding="utf-8")

    assert _run_style_hook(target, tmp_path).returncode == 0
