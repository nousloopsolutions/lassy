"""Fixed-command execution for allowlisted LASSY jobs."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from lassy.protocol import JobEnvelope
from lassy.workspaces import WorkspaceRegistry


MAX_OUTPUT_BYTES = 32_000
_READ_CHUNK_SIZE = 4096

# Child processes run repo code or a model, so they get an allowlisted
# environment instead of a copy of ours. Anything starting with LASSY_
# (including LASSY_RUNNER_SECRET) is never forwarded.
_ENV_ALLOW = frozenset(
    {
        "PATH", "HOME", "USER", "USERNAME", "LOGNAME", "SHELL", "LANG", "LC_ALL",
        "TMPDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    }
)
_ENV_ALLOW_PREFIXES = ("UV_", "XDG_")


def child_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for child processes, with no LASSY_* values."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("LASSY_")
        and (key.upper() in _ENV_ALLOW or key.upper().startswith(_ENV_ALLOW_PREFIXES))
    }
    if extra:
        env.update(extra)
    return env


@dataclass(frozen=True)
class ExecutionResult:
    exit_code: int
    output: str
    truncated: bool


class JobExecutor:
    def __init__(self, registry: WorkspaceRegistry) -> None:
        self.registry = registry
        self.git = _require_executable("git")
        self.uv = _require_executable("uv")
        self.opencode = shutil.which("opencode")

    def execute(self, job: JobEnvelope) -> ExecutionResult:
        if job.kind == "health":
            payload = {
                "runner": "ok",
                "git": self.git,
                "uv": self.uv,
                "opencode_available": self.opencode is not None,
            }
            return ExecutionResult(0, json.dumps(payload, sort_keys=True), False)

        assert job.workspace is not None
        cwd = self.registry.require(job.workspace, job.kind)
        if job.kind == "repo_status":
            return self._run([self.git, "status", "--short", "--branch"], cwd)
        if job.kind == "repo_test":
            return self._run([self.uv, "run", "pytest", "-q"], cwd)
        if job.kind == "repo_lint":
            return self._run([self.uv, "run", "ruff", "check", "."], cwd)
        if job.kind == "opencode_review":
            if self.opencode is None:
                raise RuntimeError("OpenCode is not installed")
            env = child_environment() | {
                "OPENCODE_DISABLE_AUTOUPDATE": "true",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                "OPENCODE_PERMISSION": json.dumps(
                    {
                        "*": "deny",
                        "read": "allow",
                        "glob": "allow",
                        "grep": "allow",
                        "list": "allow",
                        "lsp": "allow",
                        "edit": "deny",
                        "bash": "deny",
                        "external_directory": "deny",
                        "webfetch": "deny",
                        "websearch": "deny",
                        "task": "deny",
                    },
                    separators=(",", ":"),
                ),
            }
            return self._run(
                [self.opencode, "run", "--format", "json", "--agent", "plan", job.prompt or ""],
                cwd,
                env=env,
                timeout=900,
            )
        raise ValueError("unsupported job kind")

    def _run(
        self,
        command: list[str],
        cwd: Path,
        *,
        env: dict[str, str] | None = None,
        timeout: float = 600,
    ) -> ExecutionResult:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=child_environment() if env is None else env,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        assert process.stdout is not None
        assert process.stderr is not None

        max_capture = MAX_OUTPUT_BYTES + 1
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        stdout_eof = False
        stderr_eof = False
        total_bytes = 0
        limit_exceeded = False
        stop_reading = False
        open_streams = 2
        cond = threading.Condition()

        def _read_stream(stream: IO[bytes], target: bytearray, *, is_stdout: bool) -> None:
            nonlocal total_bytes, limit_exceeded, open_streams, stdout_eof, stderr_eof
            try:
                while True:
                    with cond:
                        if stop_reading or limit_exceeded:
                            break
                    chunk = stream.read(_READ_CHUNK_SIZE)
                    if not chunk:
                        with cond:
                            if not stop_reading and not limit_exceeded:
                                if is_stdout:
                                    stdout_eof = True
                                else:
                                    stderr_eof = True
                        break
                    with cond:
                        if stop_reading or limit_exceeded:
                            break
                        remaining = max_capture - total_bytes
                        if remaining > 0:
                            take = chunk[:remaining]
                            target.extend(take)
                            total_bytes += len(take)
                        if total_bytes >= max_capture:
                            limit_exceeded = True
                            cond.notify_all()
                            break
            finally:
                try:
                    stream.close()
                except OSError:
                    pass
                with cond:
                    open_streams -= 1
                    if open_streams == 0:
                        cond.notify_all()

        stdout_thread = threading.Thread(
            target=_read_stream,
            args=(process.stdout, stdout_buf),
            kwargs={"is_stdout": True},
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_read_stream,
            args=(process.stderr, stderr_buf),
            kwargs={"is_stdout": False},
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        deadline = time.monotonic() + timeout
        timed_out = False
        try:
            with cond:
                while open_streams > 0 and not limit_exceeded:
                    remaining_time = deadline - time.monotonic()
                    if remaining_time <= 0:
                        timed_out = True
                        stop_reading = True
                        break
                    cond.wait(timeout=remaining_time)
                if limit_exceeded:
                    stop_reading = True

            if limit_exceeded or timed_out:
                _terminate_process_group(process)
                returncode = process.wait()
                stdout_thread.join(timeout=1.0)
                stderr_thread.join(timeout=1.0)
            else:
                remaining_time = max(0.0, deadline - time.monotonic())
                try:
                    returncode = process.wait(timeout=remaining_time)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    with cond:
                        stop_reading = True
                    _terminate_process_group(process)
                    returncode = process.wait()
                stdout_thread.join()
                stderr_thread.join()
        except BaseException:
            with cond:
                stop_reading = True
            _terminate_process_group(process)
            try:
                process.wait()
            except OSError:
                pass
            stdout_thread.join(timeout=1.0)
            stderr_thread.join(timeout=1.0)
            raise

        with cond:
            if timed_out:
                out_text, _ = _bound_utf8_text(
                    _decode_stream(bytes(stdout_buf), reached_eof=stdout_eof),
                    MAX_OUTPUT_BYTES,
                )
                err_text, _ = _bound_utf8_text(
                    _decode_stream(bytes(stderr_buf), reached_eof=stderr_eof),
                    MAX_OUTPUT_BYTES,
                )
                raise subprocess.TimeoutExpired(command, timeout, output=out_text, stderr=err_text)
            out_text = _decode_stream(bytes(stdout_buf), reached_eof=stdout_eof)
            err_text = _decode_stream(bytes(stderr_buf), reached_eof=stderr_eof)
            combined, truncated = _bound_utf8_text(
                out_text + err_text,
                MAX_OUTPUT_BYTES,
                truncated=limit_exceeded,
            )
        return ExecutionResult(returncode, combined, truncated)


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    if process.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        pass


def _strip_incomplete_utf8_tail(raw: bytes) -> bytes:
    """Drop an incomplete trailing UTF-8 byte sequence without stripping invalid single bytes."""
    if not raw:
        return raw
    pos = len(raw)
    while pos > 0 and len(raw) - pos < 3 and (raw[pos - 1] & 0xC0) == 0x80:
        pos -= 1
    if pos > 0:
        lead = raw[pos - 1]
        expected_len = (
            2 if 0xC2 <= lead <= 0xDF
            else 3 if 0xE0 <= lead <= 0xEF
            else 4 if 0xF0 <= lead <= 0xF4
            else 1
        )
        if len(raw) - (pos - 1) < expected_len:
            return raw[: pos - 1]
    return raw


def _decode_stream(raw: bytes, *, reached_eof: bool) -> str:
    chunk = raw if reached_eof else _strip_incomplete_utf8_tail(raw)
    return chunk.decode("utf-8", errors="replace")


def _bound_utf8_text(text: str, limit: int, *, truncated: bool = False) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) > limit:
        truncated = True
        text = _strip_incomplete_utf8_tail(encoded[:limit]).decode("utf-8")
    return text, truncated


def _require_executable(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise RuntimeError(f"required executable '{name}' is not installed")
    return str(Path(executable).resolve())
