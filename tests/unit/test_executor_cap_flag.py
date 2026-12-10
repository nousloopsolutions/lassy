from __future__ import annotations

import os
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lassy.executor import MAX_OUTPUT_BYTES, ExecutionResult, JobExecutor
from lassy.protocol import JobEnvelope, JobKind, sign_bytes
from lassy.workspaces import Workspace, WorkspaceRegistry


_TEST_SECRET = "s" * 32


def _executor() -> JobExecutor:
    return object.__new__(JobExecutor)


def _signed_job(
    kind: JobKind,
    *,
    job_id: str = "job_cap_flag_001",
    workspace: str | None = None,
    prompt: str | None = None,
) -> JobEnvelope:
    now = datetime.now(UTC)
    unsigned = JobEnvelope(
        id=job_id,
        kind=kind,
        workspace=workspace,
        prompt=prompt,
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
        nonce="nonce-cap-flag-123456",
        signature="0" * 64,
    )
    return unsigned.model_copy(
        update={"signature": sign_bytes(unsigned.signing_payload(), _TEST_SECRET)}
    )


def _write_python_shim(directory: Path, name: str, script_body: str) -> Path:
    script = directory / f"{name}_impl.py"
    script.write_text(script_body, encoding="utf-8")
    if os.name == "nt":
        shim = directory / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return shim
    shim = directory / name
    shim.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    shim.chmod(0o755)
    return shim


def test_execution_result_default_killed_at_output_cap_is_false() -> None:
    default_result = ExecutionResult(0, "ok", False)
    assert default_result.killed_at_output_cap is False

    explicit_result = ExecutionResult(
        exit_code=-9,
        output="x" * 100,
        truncated=True,
        killed_at_output_cap=True,
    )
    assert explicit_result.killed_at_output_cap is True

    executor = JobExecutor(WorkspaceRegistry(workspaces={}))
    health_result = executor.execute(_signed_job("health", job_id="job_health_cap_01"))
    assert health_result.exit_code == 0
    assert health_result.truncated is False
    assert health_result.killed_at_output_cap is False


def test_over_cap_child_killed_sets_killed_at_output_cap_true(tmp_path: Path) -> None:
    code = (
        "import signal, sys, time\n"
        "if hasattr(signal, 'SIGPIPE'):\n"
        "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "try:\n"
        "    sys.stdout.buffer.write(b'a' * 65536)\n"
        "    sys.stdout.buffer.flush()\n"
        "except OSError:\n"
        "    pass\n"
        "time.sleep(10)\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.killed_at_output_cap is True
    assert result.truncated is True
    assert result.exit_code != 0
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_combined_stdout_stderr_over_cap_sets_killed_at_output_cap_true(tmp_path: Path) -> None:
    code = (
        "import signal, sys, time\n"
        "if hasattr(signal, 'SIGPIPE'):\n"
        "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "try:\n"
        "    sys.stdout.buffer.write(b'o' * 20000)\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.stderr.buffer.write(b'e' * 20000)\n"
        "    sys.stderr.buffer.flush()\n"
        "except OSError:\n"
        "    pass\n"
        "time.sleep(10)\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.killed_at_output_cap is True
    assert result.truncated is True
    assert result.exit_code != 0
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_exact_cap_clean_exit_sets_killed_at_output_cap_false(tmp_path: Path) -> None:
    code = f"import sys; sys.stdout.buffer.write(b'a' * {MAX_OUTPUT_BYTES})"
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.exit_code == 0
    assert result.truncated is False
    assert result.killed_at_output_cap is False


def test_over_cap_clean_zero_exit_before_kill_sets_killed_at_output_cap_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("lassy.executor._terminate_process_group", lambda _proc: None)
    code = (
        "import signal, sys\n"
        "if hasattr(signal, 'SIGPIPE'):\n"
        "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "try:\n"
        f"    sys.stdout.buffer.write(b'a' * {MAX_OUTPUT_BYTES + 1})\n"
        "    sys.stdout.buffer.flush()\n"
        "except OSError:\n"
        "    pass\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.exit_code == 0
    assert result.truncated is True
    assert result.killed_at_output_cap is False


def test_nonzero_exit_under_cap_sets_killed_at_output_cap_false(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "sys.stdout.write('partial ok\\n')\n"
        "sys.stderr.write('fatal: assertion failed\\n')\n"
        "sys.exit(1)\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.exit_code == 1
    assert result.truncated is False
    assert result.killed_at_output_cap is False
    assert "fatal: assertion failed" in result.output


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGKILL signal check only")
def test_external_sigkill_under_cap_sets_killed_at_output_cap_false(tmp_path: Path) -> None:
    code = (
        "import os, signal, sys\n"
        "sys.stdout.write('before external sigkill\\n')\n"
        "sys.stdout.flush()\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.exit_code == -signal.SIGKILL
    assert result.truncated is False
    assert result.killed_at_output_cap is False
    assert "before external sigkill" in result.output


@pytest.mark.parametrize("exit_code", [0, 1])
def test_invalid_utf8_expansion_under_byte_cap_sets_killed_at_output_cap_false(
    tmp_path: Path, exit_code: int
) -> None:
    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'\\xff' * 20000)\n"
        "sys.stdout.buffer.flush()\n"
        f"sys.exit({exit_code})\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=3)

    assert result.exit_code == exit_code
    assert result.truncated is True
    assert result.killed_at_output_cap is False
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_execute_propagates_killed_at_output_cap_for_jobs(tmp_path: Path) -> None:
    clean_repo = tmp_path / "clean_repo"
    clean_repo.mkdir()
    subprocess.run(["git", "init"], cwd=clean_repo, check=True, capture_output=True)

    not_a_repo = tmp_path / "not_a_repo"
    not_a_repo.mkdir()

    chatty_uv = _write_python_shim(
        tmp_path,
        "fake_uv_chatty",
        (
            "import signal, sys, time\n"
            "if hasattr(signal, 'SIGPIPE'):\n"
            "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
            "try:\n"
            "    sys.stdout.buffer.write(b't' * 65536)\n"
            "    sys.stdout.buffer.flush()\n"
            "except OSError:\n"
            "    pass\n"
            "time.sleep(10)\n"
        ),
    )

    failing_uv = _write_python_shim(
        tmp_path,
        "fake_uv_fail",
        "import sys; sys.stderr.write('lint error\\n'); sys.exit(1)\n",
    )

    registry = WorkspaceRegistry(
        workspaces={
            "clean": Workspace(
                path=clean_repo,
                allowed_jobs=frozenset({"repo_status", "repo_test", "repo_lint"}),
            ),
            "broken": Workspace(
                path=not_a_repo,
                allowed_jobs=frozenset({"repo_status"}),
            ),
        }
    )

    executor = JobExecutor(registry)
    health_res = executor.execute(_signed_job("health", job_id="job_exec_health_1"))
    assert health_res.exit_code == 0
    assert health_res.truncated is False
    assert health_res.killed_at_output_cap is False

    status_ok = executor.execute(
        _signed_job("repo_status", job_id="job_exec_status_ok", workspace="clean")
    )
    assert status_ok.exit_code == 0
    assert status_ok.truncated is False
    assert status_ok.killed_at_output_cap is False

    status_fail = executor.execute(
        _signed_job("repo_status", job_id="job_exec_status_fail", workspace="broken")
    )
    assert status_fail.exit_code != 0
    assert status_fail.truncated is False
    assert status_fail.killed_at_output_cap is False

    executor.uv = str(chatty_uv)
    test_over_cap = executor.execute(
        _signed_job("repo_test", job_id="job_exec_test_cap", workspace="clean")
    )
    assert test_over_cap.killed_at_output_cap is True
    assert test_over_cap.truncated is True
    assert test_over_cap.exit_code != 0
    assert len(test_over_cap.output.encode("utf-8")) <= MAX_OUTPUT_BYTES

    executor.uv = str(failing_uv)
    lint_fail = executor.execute(
        _signed_job("repo_lint", job_id="job_exec_lint_fail", workspace="clean")
    )
    assert lint_fail.exit_code == 1
    assert lint_fail.truncated is False
    assert lint_fail.killed_at_output_cap is False
