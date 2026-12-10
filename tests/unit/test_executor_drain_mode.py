from __future__ import annotations

import os
import subprocess
import sys
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lassy.executor import MAX_OUTPUT_BYTES, JobExecutor
from lassy.protocol import JobEnvelope, JobKind, sign_bytes
from lassy.workspaces import Workspace, WorkspaceRegistry


_TEST_SECRET = "d" * 32


def _executor() -> JobExecutor:
    return object.__new__(JobExecutor)


def _signed_job(
    kind: JobKind,
    *,
    job_id: str = "job_drain_mode_01",
    workspace: str | None = None,
) -> JobEnvelope:
    now = datetime.now(UTC)
    unsigned = JobEnvelope(
        id=job_id,
        kind=kind,
        workspace=workspace,
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
        nonce="nonce-drain-mode-1234",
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


def test_default_mode_still_kills_verbose_child_over_cap(tmp_path: Path) -> None:
    marker = tmp_path / "completed_kill.txt"
    code = (
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "if hasattr(signal, 'SIGPIPE'):\n"
        "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "try:\n"
        "    for _ in range(50):\n"
        "        sys.stdout.buffer.write(b'x' * 4096)\n"
        "        sys.stdout.buffer.flush()\n"
        "        time.sleep(0.01)\n"
        f"    Path({str(marker)!r}).write_text('done', encoding='utf-8')\n"
        "except OSError:\n"
        "    pass\n"
    )
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=5)

    assert result.exit_code != 0
    assert result.truncated is True
    assert result.killed_at_output_cap is True
    assert marker.exists() is False
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_drain_mode_200kb_child_exits_zero_with_truncated_true(tmp_path: Path) -> None:
    marker = tmp_path / "completed_drain.txt"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.stdout.buffer.write(b'a' * (200 * 1024))\n"
        "sys.stdout.buffer.flush()\n"
        f"Path({str(marker)!r}).write_text('done', encoding='utf-8')\n"
    )
    result = _executor()._run(
        [sys.executable, "-c", code],
        tmp_path,
        timeout=5,
        output_cap_mode="drain",
    )

    assert result.exit_code == 0
    assert result.truncated is True
    assert result.killed_at_output_cap is False
    assert marker.exists() is True
    assert len(result.output.encode("utf-8")) == MAX_OUTPUT_BYTES
    assert result.output == "a" * MAX_OUTPUT_BYTES


def test_drain_mode_combined_stdout_and_stderr_over_cap_exits_zero(tmp_path: Path) -> None:
    code = (
        "import sys, threading\n"
        "def write_stream(stream, byte):\n"
        "    for _ in range(30):\n"
        "        stream.write(byte * 4096)\n"
        "        stream.flush()\n"
        "t1 = threading.Thread(target=write_stream, args=(sys.stdout.buffer, b'o'))\n"
        "t2 = threading.Thread(target=write_stream, args=(sys.stderr.buffer, b'e'))\n"
        "t1.start(); t2.start(); t1.join(); t2.join()\n"
    )
    result = _executor()._run(
        [sys.executable, "-c", code],
        tmp_path,
        timeout=5,
        output_cap_mode="drain",
    )

    assert result.exit_code == 0
    assert result.truncated is True
    assert result.killed_at_output_cap is False
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_drain_mode_preserves_nonzero_exit_code_without_killed_flag(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'f' * (200 * 1024))\n"
        "sys.stdout.buffer.flush()\n"
        "sys.exit(3)\n"
    )
    result = _executor()._run(
        [sys.executable, "-c", code],
        tmp_path,
        timeout=5,
        output_cap_mode="drain",
    )

    assert result.exit_code == 3
    assert result.truncated is True
    assert result.killed_at_output_cap is False
    assert len(result.output.encode("utf-8")) == MAX_OUTPUT_BYTES


def test_drain_mode_bounds_memory_with_tracemalloc(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "chunk = b'm' * 16384\n"
        "for _ in range(128):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "sys.stdout.buffer.flush()\n"
    )
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        result = _executor()._run(
            [sys.executable, "-c", code],
            tmp_path,
            timeout=10,
            output_cap_mode="drain",
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.exit_code == 0
    assert result.truncated is True
    assert result.killed_at_output_cap is False
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert peak_bytes < 1024 * 1024


def test_drain_mode_still_enforces_timeout(tmp_path: Path) -> None:
    code = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'o' * 65536)\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(10)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        _executor()._run(
            [sys.executable, "-c", code],
            tmp_path,
            timeout=1,
            output_cap_mode="drain",
        )
    assert exc_info.value.output is not None
    assert len(exc_info.value.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_drain_mode_under_cap_sets_truncated_false(tmp_path: Path) -> None:
    code = f"import sys; sys.stdout.buffer.write(b'a' * {MAX_OUTPUT_BYTES})"
    result = _executor()._run(
        [sys.executable, "-c", code],
        tmp_path,
        timeout=5,
        output_cap_mode="drain",
    )

    assert result.exit_code == 0
    assert result.truncated is False
    assert result.killed_at_output_cap is False
    assert result.output == "a" * MAX_OUTPUT_BYTES


def test_drain_mode_via_job_executor_execute(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    verbose_uv = _write_python_shim(
        tmp_path,
        "fake_uv_verbose",
        (
            "import sys\n"
            "sys.stdout.buffer.write(b'v' * (200 * 1024))\n"
            "sys.stdout.buffer.flush()\n"
        ),
    )

    registry = WorkspaceRegistry(
        workspaces={
            "repo": Workspace(path=repo, allowed_jobs=frozenset({"repo_test"})),
        }
    )
    executor = JobExecutor(registry, output_cap_mode="drain")
    executor.uv = str(verbose_uv)

    result = executor.execute(_signed_job("repo_test", workspace="repo"))
    assert result.exit_code == 0
    assert result.truncated is True
    assert result.killed_at_output_cap is False
    assert len(result.output.encode("utf-8")) == MAX_OUTPUT_BYTES


def test_invalid_output_cap_mode_raises_value_error(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(workspaces={})
    with pytest.raises(ValueError, match="output_cap_mode"):
        JobExecutor(registry, output_cap_mode="invalid")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="output_cap_mode"):
        _executor()._run(
            [sys.executable, "-c", "pass"],
            tmp_path,
            output_cap_mode="invalid",  # type: ignore[arg-type]
        )
