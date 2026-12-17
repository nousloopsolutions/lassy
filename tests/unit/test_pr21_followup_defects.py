from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from lassy.executor import MAX_OUTPUT_BYTES, JobExecutor
from lassy.protocol import JobEnvelope, sign_bytes
from lassy.runner import Runner


_SECRET = "f" * 32


def _executor() -> JobExecutor:
    return object.__new__(JobExecutor)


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


def _signed_repo_test_job() -> dict[str, object]:
    now = datetime.now(UTC)
    unsigned = JobEnvelope(
        id="job_pr21_followup_01",
        kind="repo_test",
        workspace="demo",
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
        nonce="nonce-pr21-followup-1234",
        signature="0" * 64,
    )
    return unsigned.model_copy(
        update={"signature": sign_bytes(unsigned.signing_payload(), _SECRET)}
    ).model_dump(mode="json")


def test_drain_mode_stderr_flood_does_not_crowd_out_stdout(tmp_path: Path) -> None:
    """PR #21 review note: stdout and stderr share one cap, so stderr crowds out stdout."""
    code = (
        "import sys\n"
        # Write well over typical OS pipe buffers (256 KiB) so stderr hits the
        # shared capture cap via pipe backpressure before stdout writes.
        "sys.stderr.buffer.write(b'e' * (256 * 1024))\n"
        "sys.stderr.buffer.flush()\n"
        "sys.stdout.buffer.write(b'STDOUT_SUMMARY_OK\\n')\n"
        "sys.stdout.buffer.flush()\n"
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
    assert "STDOUT_SUMMARY_OK" in result.output


def test_drain_mode_timeout_stderr_flood_does_not_crowd_out_stdout(tmp_path: Path) -> None:
    """PR #21 review note: shared cap also starves TimeoutExpired.output when stderr floods."""
    code = (
        "import sys, time\n"
        "sys.stderr.buffer.write(b'e' * (256 * 1024))\n"
        "sys.stderr.buffer.flush()\n"
        "sys.stdout.buffer.write(b'STDOUT_BEFORE_TIMEOUT\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(10)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        _executor()._run(
            [sys.executable, "-c", code],
            tmp_path,
            timeout=1.0,
            output_cap_mode="drain",
        )

    assert isinstance(exc_info.value.output, str)
    assert isinstance(exc_info.value.stderr, str)
    assert len(exc_info.value.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(exc_info.value.stderr.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert "STDOUT_BEFORE_TIMEOUT" in exc_info.value.output


def test_runner_verbose_healthy_repo_test_over_cap_not_reported_plain_failure(
    tmp_path: Path,
) -> None:
    """PR #21 review P2: Runner defaults to kill mode and drops killed_at_output_cap."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    workspaces = tmp_path / "workspaces.yaml"
    workspaces.write_text(
        yaml.safe_dump({"workspaces": {"demo": {"path": str(repo), "allowed_jobs": ["repo_test"]}}}),
        encoding="utf-8",
    )

    verbose_uv = _write_python_shim(
        tmp_path,
        "fake_uv_verbose",
        (
            "import signal, sys, time\n"
            "if hasattr(signal, 'SIGPIPE'):\n"
            "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
            "try:\n"
            "    for _ in range(50):\n"
            "        sys.stdout.buffer.write(b'p' * 4096)\n"
            "        sys.stdout.buffer.flush()\n"
            "        time.sleep(0.01)\n"
            "except OSError:\n"
            "    pass\n"
        ),
    )

    submitted_results: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=_signed_repo_test_job())
        if request.url.path == "/runner/result":
            submitted_results.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    runner = Runner(
        control_url="https://control.example.com",
        runner_id="runner-pr21-check",
        secret=_SECRET,
        workspace_config=workspaces,
        data_dir=tmp_path / "data",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    runner.executor.uv = str(verbose_uv)

    assert runner.run_once() is True
    assert len(submitted_results) == 1
    submitted = submitted_results[0]
    assert submitted["output_truncated"] is True
    assert submitted["status"] == "succeeded" or submitted.get("killed_at_output_cap") is True
    if submitted["status"] == "succeeded":
        assert submitted["exit_code"] == 0
