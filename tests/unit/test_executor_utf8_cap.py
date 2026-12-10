from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lassy.executor import MAX_OUTPUT_BYTES, JobExecutor
from lassy.protocol import JobEnvelope, JobResult, sign_bytes
from lassy.workspaces import Workspace, WorkspaceRegistry


def _executor() -> JobExecutor:
    return object.__new__(JobExecutor)


def _validate_job_result(output: str, truncated: bool, exit_code: int) -> None:
    now = datetime.now(UTC)
    model = JobResult(
        job_id="job_utf8_cap_01",
        runner_id="runner-1",
        status="succeeded" if exit_code == 0 else "failed",
        started_at=now,
        finished_at=now,
        exit_code=exit_code,
        output=output,
        output_truncated=truncated,
    )
    assert model.output == output
    assert model.output_truncated is truncated


def test_run_pr17_multibyte_overflow_payload(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.buffer.write(('a' + ('\\u00e9' * 16_000)).encode('utf-8'))"
    res = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=5)

    assert res.truncated is True
    assert len(res.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(res.output) <= MAX_OUTPUT_BYTES
    assert "\ufffd" not in res.output
    _validate_job_result(res.output, res.truncated, res.exit_code)


def test_execute_repo_status_multibyte_truncation_within_cap(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "core.quotePath", "false"], cwd=repo, check=True, capture_output=True
    )
    for idx in range(400):
        (repo / f"f{idx:03d}_{'\u00e9' * 40}.txt").write_text("x", encoding="utf-8")

    executor = JobExecutor(
        WorkspaceRegistry(
            workspaces={"demo": Workspace(path=repo, allowed_jobs=frozenset({"repo_status"}))}
        )
    )
    now = datetime.now(UTC)
    unsigned = JobEnvelope(
        id="job_repo_utf8_01",
        kind="repo_status",
        workspace="demo",
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
        nonce="nonce-utf8-cap-12345",
        signature="0" * 64,
    )
    job = unsigned.model_copy(
        update={"signature": sign_bytes(unsigned.signing_payload(), "s" * 32)}
    )

    res = executor.execute(job)
    assert res.truncated is True
    assert len(res.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(res.output) <= MAX_OUTPUT_BYTES
    assert "\ufffd" not in res.output
    _validate_job_result(res.output, res.truncated, res.exit_code)


@pytest.mark.parametrize(
    "char, count",
    [
        ("\u00e9", 16_000),
        ("\u20ac", 11_000),
        ("\U0001f600", 8_050),
    ],
)
@pytest.mark.parametrize("prefix_bytes", [b"EEEE", b"E" * 100])
def test_stdout_after_stderr_splice_never_emits_half_character(
    tmp_path: Path, char: str, count: int, prefix_bytes: bytes
) -> None:
    code = (
        "import sys, time\n"
        f"sys.stderr.buffer.write({prefix_bytes!r}); sys.stderr.buffer.flush()\n"
        "time.sleep(0.05)\n"
        f"sys.stdout.buffer.write(({char!r} * {count}).encode('utf-8'))\n"
        "sys.stdout.buffer.flush()\n"
    )
    res = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=5)

    assert res.truncated is True
    assert len(res.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(res.output) <= MAX_OUTPUT_BYTES
    assert "\ufffd" not in res.output
    _validate_job_result(res.output, res.truncated, res.exit_code)


@pytest.mark.parametrize(
    "char, count",
    [
        ("\u00e9", 16_000),
        ("\u20ac", 11_000),
        ("\U0001f600", 8_050),
    ],
)
def test_stderr_after_stdout_splice_never_emits_half_character(
    tmp_path: Path, char: str, count: int
) -> None:
    code = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'OOOO'); sys.stdout.buffer.flush()\n"
        "time.sleep(0.05)\n"
        f"sys.stderr.buffer.write(({char!r} * {count}).encode('utf-8'))\n"
        "sys.stderr.buffer.flush()\n"
    )
    res = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=5)

    assert res.truncated is True
    assert len(res.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(res.output) <= MAX_OUTPUT_BYTES
    assert "\ufffd" not in res.output
    _validate_job_result(res.output, res.truncated, res.exit_code)


@pytest.mark.parametrize("stdout_char", ["\u00e9", "\u20ac"])
def test_concurrent_interleaved_stdout_stderr_multibyte_chunks(
    tmp_path: Path, stdout_char: str
) -> None:
    code = (
        "import signal, sys, threading\n"
        "if hasattr(signal, 'SIGPIPE'):\n"
        "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "def write_chunks(stream, payload):\n"
        "    try:\n"
        "        for i in range(0, len(payload), 4096):\n"
        "            stream.write(payload[i:i+4096])\n"
        "            stream.flush()\n"
        "    except OSError:\n"
        "        pass\n"
        f"out_bytes = ({stdout_char!r} * 10000).encode('utf-8')\n"
        "err_bytes = ('\\U0001f600' * 5000).encode('utf-8')\n"
        "t1 = threading.Thread(target=write_chunks, args=(sys.stdout.buffer, out_bytes))\n"
        "t2 = threading.Thread(target=write_chunks, args=(sys.stderr.buffer, err_bytes))\n"
        "t1.start(); t2.start(); t1.join(); t2.join()\n"
    )
    for _ in range(5):
        res = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=5)
        assert res.truncated is True
        assert len(res.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
        assert len(res.output) <= MAX_OUTPUT_BYTES
        assert "\ufffd" not in res.output
        _validate_job_result(res.output, res.truncated, res.exit_code)


def test_timeout_partial_capture_multibyte_splits(tmp_path: Path) -> None:
    code = (
        "import sys, time\n"
        "three_byte = ('\\u20ac' * 2000).encode('utf-8')[:4096]\n"
        "two_byte = ('\\u00e9' * 2000).encode('utf-8')[:4095]\n"
        "sys.stdout.buffer.write(three_byte); sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write(two_byte); sys.stderr.buffer.flush()\n"
        "time.sleep(5)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        _executor()._run([sys.executable, "-c", code], tmp_path, timeout=0.3)

    out = exc_info.value.output
    err = exc_info.value.stderr
    assert isinstance(out, str)
    assert isinstance(err, str)
    assert len(out.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(err.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert "\ufffd" not in out
    assert "\ufffd" not in err


def test_invalid_byte_replacement_expansion_stays_bounded(tmp_path: Path) -> None:
    single_tail = "import sys; sys.stdout.buffer.write(b'a' * 31999 + b'\\xff')"
    res1 = _executor()._run([sys.executable, "-c", single_tail], tmp_path, timeout=5)
    assert res1.truncated is True
    assert len(res1.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert res1.output == "a" * 31999
    _validate_job_result(res1.output, res1.truncated, res1.exit_code)

    combined_expansion = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'\\xff' * 10666); sys.stdout.buffer.flush()\n"
        "time.sleep(0.05)\n"
        "sys.stderr.buffer.write(b'EEEE'); sys.stderr.buffer.flush()\n"
    )
    res2 = _executor()._run([sys.executable, "-c", combined_expansion], tmp_path, timeout=5)
    assert res2.truncated is True
    assert len(res2.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert res2.output == ("\ufffd" * 10666) + "EE"
    _validate_job_result(res2.output, res2.truncated, res2.exit_code)
