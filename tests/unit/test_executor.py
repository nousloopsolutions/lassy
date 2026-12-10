from __future__ import annotations

import os
import subprocess
import sys
import time
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lassy.executor import MAX_OUTPUT_BYTES, JobExecutor
from lassy.protocol import JobResult


def _executor() -> JobExecutor:
    return object.__new__(JobExecutor)


def _read_proc_state(pid: int) -> str | None:
    if not Path("/proc/self/stat").exists():
        return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return "X"
    except OSError:
        return None
    rparen = stat_text.rfind(")")
    if rparen == -1:
        return None
    parts = stat_text[rparen + 1 :].split()
    return parts[0] if parts else None


def _is_process_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False

    wnohang = getattr(os, "WNOHANG", None)
    if wnohang is not None:
        try:
            waited_pid, _ = os.waitpid(pid, wnohang)
        except ChildProcessError:
            pass
        else:
            if waited_pid == pid:
                return True

    return _read_proc_state(pid) in {"Z", "X", "x"}


def _assert_process_dead(pid: int, *, timeout_seconds: float = 1.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        if _is_process_dead(pid):
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    pytest.fail(f"process {pid} remained alive after {timeout_seconds}s")


def test_large_output_bounds_memory_with_tracemalloc(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "chunk = b'x' * 16384\n"
        "for _ in range(512):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "sys.stdout.buffer.flush()\n"
    )

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=10)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.truncated is True
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert peak_bytes < 1024 * 1024


def test_chatty_child_killed_early_before_completion(tmp_path: Path) -> None:
    marker = tmp_path / "completed.txt"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "chunk = b'x' * 16384\n"
        "for _ in range(512):\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "sys.stdout.buffer.flush()\n"
        f"Path({str(marker)!r}).write_text('completed', encoding='utf-8')\n"
    )

    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=10)
    marker_exists = marker.exists()
    exit_code = result.exit_code

    assert result.truncated is True
    assert marker_exists is False
    assert exit_code != 0
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_continuous_flood_killed_without_waiting_for_timeout(tmp_path: Path) -> None:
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
    started = time.monotonic()
    result = _executor()._run([sys.executable, "-c", code], tmp_path, timeout=2)
    elapsed = time.monotonic() - started

    assert result.truncated is True
    assert result.exit_code != 0
    assert elapsed < 1.8
    assert len(result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_exact_output_byte_boundary(tmp_path: Path) -> None:
    exact_code = f"import sys; sys.stdout.buffer.write(b'a' * {MAX_OUTPUT_BYTES})"
    exact_result = _executor()._run([sys.executable, "-c", exact_code], tmp_path)
    assert exact_result.exit_code == 0
    assert exact_result.truncated is False
    assert exact_result.output == "a" * MAX_OUTPUT_BYTES
    assert len(exact_result.output.encode("utf-8")) == MAX_OUTPUT_BYTES

    over_code = f"import sys; sys.stdout.buffer.write(b'a' * {MAX_OUTPUT_BYTES + 1})"
    over_result = _executor()._run([sys.executable, "-c", over_code], tmp_path)
    assert over_result.truncated is True
    assert over_result.output == "a" * MAX_OUTPUT_BYTES
    assert len(over_result.output.encode("utf-8")) == MAX_OUTPUT_BYTES


def test_combined_stdout_and_stderr_cap(tmp_path: Path) -> None:
    half = MAX_OUTPUT_BYTES // 2
    exact_code = (
        "import sys\n"
        f"sys.stdout.buffer.write(b'o' * {half})\n"
        f"sys.stderr.buffer.write(b'e' * {MAX_OUTPUT_BYTES - half})\n"
    )
    exact_result = _executor()._run([sys.executable, "-c", exact_code], tmp_path)
    assert exact_result.exit_code == 0
    assert exact_result.truncated is False
    assert len(exact_result.output.encode("utf-8")) == MAX_OUTPUT_BYTES

    over_code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'o' * 20000)\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write(b'e' * 20000)\n"
        "sys.stderr.buffer.flush()\n"
    )
    over_result = _executor()._run([sys.executable, "-c", over_code], tmp_path)
    assert over_result.truncated is True
    assert len(over_result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


def test_concurrent_stdout_and_stderr_no_deadlock(tmp_path: Path) -> None:
    # Writing far more than a typical OS pipe buffer to stderr while stdout remains open
    # must not deadlock.
    stderr_flood_code = (
        "import signal, sys\n"
        "if hasattr(signal, 'SIGPIPE'):\n"
        "    signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "try:\n"
        "    for _ in range(64):\n"
        "        sys.stderr.buffer.write(b'e' * 4096)\n"
        "        sys.stderr.buffer.flush()\n"
        "    sys.stdout.buffer.write(b'done')\n"
        "    sys.stdout.buffer.flush()\n"
        "except OSError:\n"
        "    pass\n"
    )
    flood_result = _executor()._run(
        [sys.executable, "-c", stderr_flood_code], tmp_path, timeout=5
    )
    assert flood_result.truncated is True
    assert len(flood_result.output.encode("utf-8")) <= MAX_OUTPUT_BYTES

    # Concurrent stdout + stderr within cap completes cleanly with all output preserved.
    half = MAX_OUTPUT_BYTES // 2
    concurrent_code = (
        "import sys, threading\n"
        "def write_stream(stream, byte):\n"
        f"    stream.write(byte * {half})\n"
        "    stream.flush()\n"
        "t1 = threading.Thread(target=write_stream, args=(sys.stdout.buffer, b'o'))\n"
        "t2 = threading.Thread(target=write_stream, args=(sys.stderr.buffer, b'e'))\n"
        "t1.start(); t2.start(); t1.join(); t2.join()\n"
    )
    ok_result = _executor()._run([sys.executable, "-c", concurrent_code], tmp_path, timeout=5)
    assert ok_result.exit_code == 0
    assert ok_result.truncated is False
    assert ok_result.output.count("o") == half
    assert ok_result.output.count("e") == half


def test_timeout_raises_timeout_expired(tmp_path: Path) -> None:
    code = "import sys, time; sys.stdout.write('partial'); sys.stdout.flush(); time.sleep(10)"
    with pytest.raises(subprocess.TimeoutExpired):
        _executor()._run([sys.executable, "-c", code], tmp_path, timeout=1)

    # Closing stdout/stderr early must still enforce the process wait timeout.
    closed_pipes_code = "import os, time; os.close(1); os.close(2); time.sleep(10)"
    with pytest.raises(subprocess.TimeoutExpired):
        _executor()._run([sys.executable, "-c", closed_pipes_code], tmp_path, timeout=1)


@pytest.mark.parametrize(
    "payload_expr, expected_truncated",
    [
        ("'é'.encode('utf-8') * 16000", False),
        ("b'a' * 31999 + 'é'.encode('utf-8')", True),
        ("b'a' * 31997 + '😀'.encode('utf-8')", True),
        ("b'a' * 31998 + '😀'.encode('utf-8')", True),
        ("b'prefix\\xff\\xfesuffix'", False),
        ("b'\\xff' * 20000", True),
    ],
)
def test_utf8_boundary_and_invalid_bytes(
    tmp_path: Path, payload_expr: str, expected_truncated: bool
) -> None:
    code = f"import sys; sys.stdout.buffer.write({payload_expr})"
    result = _executor()._run([sys.executable, "-c", code], tmp_path)

    assert result.truncated is expected_truncated
    encoded = result.output.encode("utf-8")
    assert len(encoded) <= MAX_OUTPUT_BYTES
    assert len(result.output) <= MAX_OUTPUT_BYTES
    assert encoded.decode("utf-8") == result.output

    now = datetime.now(UTC)
    model = JobResult(
        job_id="job_utf8_1234",
        runner_id="runner-1",
        status="succeeded",
        started_at=now,
        finished_at=now,
        exit_code=result.exit_code,
        output=result.output,
        output_truncated=result.truncated,
    )
    assert model.output == result.output


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups only")
def test_posix_kills_process_group_on_cap_and_timeout(tmp_path: Path) -> None:
    cap_pid_file = tmp_path / "cap_grandchild.pid"
    cap_tmp_file = tmp_path / "cap_grandchild.pid.tmp"
    cap_code = (
        "import signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])\n"
        f"Path({str(cap_tmp_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
        f"Path({str(cap_tmp_file)!r}).replace({str(cap_pid_file)!r})\n"
        "try:\n"
        "    sys.stdout.buffer.write(b'a' * 100000)\n"
        "    sys.stdout.buffer.flush()\n"
        "except OSError:\n"
        "    pass\n"
        "time.sleep(10)\n"
    )
    cap_result = _executor()._run([sys.executable, "-c", cap_code], tmp_path, timeout=2)
    assert cap_result.truncated is True
    assert cap_result.exit_code != 0
    _assert_process_dead(int(cap_pid_file.read_text(encoding="utf-8")))

    timeout_pid_file = tmp_path / "timeout_grandchild.pid"
    timeout_tmp_file = tmp_path / "timeout_grandchild.pid.tmp"
    timeout_code = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])\n"
        f"Path({str(timeout_tmp_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
        f"Path({str(timeout_tmp_file)!r}).replace({str(timeout_pid_file)!r})\n"
        "time.sleep(10)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        _executor()._run([sys.executable, "-c", timeout_code], tmp_path, timeout=1)
    _assert_process_dead(int(timeout_pid_file.read_text(encoding="utf-8")))


def _ensure_wnohang(monkeypatch: pytest.MonkeyPatch) -> int:
    wnohang = getattr(os, "WNOHANG", None)
    if wnohang is None:
        monkeypatch.setattr(os, "WNOHANG", 1, raising=False)
        return 1
    return wnohang


def _patch_proc_stat(
    monkeypatch: pytest.MonkeyPatch,
    pid: int,
    *,
    proc_exists: bool,
    stat_outcome: str | BaseException,
) -> None:
    orig_exists = Path.exists
    orig_read_text = Path.read_text
    target = f"/proc/{pid}/stat"

    def fake_exists(path: Path) -> bool:
        if path.as_posix() == "/proc/self/stat":
            return proc_exists
        return orig_exists(path)

    def fake_read_text(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> str:
        if path.as_posix() == target:
            if isinstance(stat_outcome, BaseException):
                raise stat_outcome
            return stat_outcome
        return orig_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(Path, "read_text", fake_read_text)


@pytest.mark.parametrize(
    "stat_line",
    [
        "1234 (python) Z 1 1234 1234 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0",
        "1234 (py (3)) Z 1 1234 1234 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0",
        "1234 (worker ) x) X 1 1234 1234 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0",
        "1234 (helper) x 1 1234 1234 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0",
    ],
)
def test_assert_process_dead_accepts_zombie_and_dead_proc_states(
    monkeypatch: pytest.MonkeyPatch, stat_line: str
) -> None:
    pid = 1234
    _patch_proc_stat(monkeypatch, pid, proc_exists=True, stat_outcome=stat_line)
    monkeypatch.setattr(os, "kill", lambda p, sig: None)

    def fake_waitpid(p: int, flags: int) -> tuple[int, int]:
        raise ChildProcessError("No child processes")

    monkeypatch.setattr(os, "waitpid", fake_waitpid)
    _ensure_wnohang(monkeypatch)

    now = [100.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        _assert_process_dead(pid, timeout_seconds=1.0)

    assert sleeps == []


@pytest.mark.parametrize("state", ["S", "R"])
def test_assert_process_dead_fails_after_timeout_on_live_orphan(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    pid = 4321
    stat_line = f"{pid} (py (3)) {state} 1 {pid} {pid} 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0"
    _patch_proc_stat(monkeypatch, pid, proc_exists=True, stat_outcome=stat_line)
    monkeypatch.setattr(os, "kill", lambda p, sig: None)

    def fake_waitpid(p: int, flags: int) -> tuple[int, int]:
        raise ChildProcessError("No child processes")

    monkeypatch.setattr(os, "waitpid", fake_waitpid)
    _ensure_wnohang(monkeypatch)

    now = [200.0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        with pytest.raises(pytest.fail.Exception, match="process 4321 remained alive after 1.0s"):
            _assert_process_dead(pid)

    assert now[0] - 200.0 >= 1.0


def test_assert_process_dead_checks_dead_at_deadline_before_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = 4322
    monkeypatch.setattr(os, "kill", lambda p, sig: None)

    def fake_waitpid(p: int, flags: int) -> tuple[int, int]:
        raise ChildProcessError("No child processes")

    monkeypatch.setattr(os, "waitpid", fake_waitpid)
    _ensure_wnohang(monkeypatch)

    orig_exists = Path.exists
    orig_read_text = Path.read_text
    now = [300.0]

    def fake_exists(path: Path) -> bool:
        if path.as_posix() == "/proc/self/stat":
            return True
        return orig_exists(path)

    def fake_read_text(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> str:
        if path.as_posix() == f"/proc/{pid}/stat":
            state = "Z" if now[0] >= 301.0 else "S"
            return f"{pid} (python) {state} 1 {pid} {pid} 0 -1 0"
        return orig_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(Path, "read_text", fake_read_text)

    def fake_sleep(dt: float) -> None:
        now[0] += 0.5

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        _assert_process_dead(pid, timeout_seconds=1.0)

    assert now[0] == 301.0


def test_assert_process_dead_reaps_waitpid_child(monkeypatch: pytest.MonkeyPatch) -> None:
    pid = 5678
    _patch_proc_stat(monkeypatch, pid, proc_exists=False, stat_outcome="")
    monkeypatch.setattr(os, "kill", lambda p, sig: None)
    expected_wnohang = _ensure_wnohang(monkeypatch)
    waitpid_calls: list[tuple[int, int]] = []

    def fake_waitpid(p: int, flags: int) -> tuple[int, int]:
        waitpid_calls.append((p, flags))
        return (p, 0)

    monkeypatch.setattr(os, "waitpid", fake_waitpid)

    now = [400.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        _assert_process_dead(pid, timeout_seconds=1.0)

    assert waitpid_calls == [(pid, expected_wnohang)]
    assert sleeps == []


@pytest.mark.parametrize("exc", [FileNotFoundError("gone"), ProcessLookupError("gone")])
def test_assert_process_dead_treats_vanished_proc_stat_as_dead(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    pid = 6789
    _patch_proc_stat(monkeypatch, pid, proc_exists=True, stat_outcome=exc)
    monkeypatch.setattr(os, "kill", lambda p, sig: None)

    def fake_waitpid(p: int, flags: int) -> tuple[int, int]:
        raise ChildProcessError("No child processes")

    monkeypatch.setattr(os, "waitpid", fake_waitpid)
    _ensure_wnohang(monkeypatch)

    now = [450.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        _assert_process_dead(pid, timeout_seconds=1.0)

    assert sleeps == []


@pytest.mark.parametrize("waitpid_raises_echild", [True, False])
def test_assert_process_dead_does_not_treat_absent_proc_as_dead(
    monkeypatch: pytest.MonkeyPatch, waitpid_raises_echild: bool
) -> None:
    pid = 7890
    _patch_proc_stat(monkeypatch, pid, proc_exists=False, stat_outcome="")
    monkeypatch.setattr(os, "kill", lambda p, sig: None)
    _ensure_wnohang(monkeypatch)

    def fake_waitpid(p: int, flags: int) -> tuple[int, int]:
        if waitpid_raises_echild:
            raise ChildProcessError("No child processes")
        return (0, 0)

    monkeypatch.setattr(os, "waitpid", fake_waitpid)

    now = [500.0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        with pytest.raises(
            pytest.fail.Exception, match="process 7890 remained alive after 0.2s"
        ):
            _assert_process_dead(pid, timeout_seconds=0.2)

    assert now[0] - 500.0 >= 0.2


def test_assert_process_dead_permission_error_fails_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = 7891

    def fake_kill(p: int, sig: int) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(os, "kill", fake_kill)

    now = [600.0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    with monkeypatch.context() as mp:
        mp.setattr(time, "monotonic", lambda: now[0])
        mp.setattr(time, "sleep", fake_sleep)
        with pytest.raises(
            pytest.fail.Exception, match="process 7891 remained alive after 0.2s"
        ):
            _assert_process_dead(pid, timeout_seconds=0.2)

    assert now[0] - 600.0 >= 0.2
