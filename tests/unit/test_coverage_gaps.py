"""Targeted unit tests closing Python coverage gaps across ``src/lassy``."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from pytest_httpx import HTTPXMock
from typer.testing import CliRunner

import lassy.secret_store as secret_store_mod
from lassy import __version__
from lassy.audit import AuditLog
from lassy.cli import app
from lassy.config import _apply_env_overrides, _deep_merge, load_config
from lassy.executor import MAX_OUTPUT_BYTES, ExecutionResult, JobExecutor
from lassy.protocol import JobEnvelope, JobResult, canonical_json, sign_bytes
from lassy.runner import Runner
from lassy.secret_store import DataBlob, RunnerSecretStore, _blob, _protect, _unprotect, fingerprint
from lassy.workspaces import WorkspaceRegistry

SECRET = "s" * 32
ALT_SECRET = "t" * 32


def _make_job(
    *,
    secret: str = SECRET,
    sign_payload_override: dict[str, Any] | None = None,
    **updates: Any,
) -> JobEnvelope:
    now = datetime.now(UTC)
    data: dict[str, Any] = {
        "id": "job_12345678",
        "kind": "repo_status",
        "workspace": "demo",
        "prompt": None,
        "issued_at": now,
        "expires_at": now + timedelta(minutes=5),
        "nonce": "nonce-1234567890abcdef",
        "signature": "0" * 64,
        **updates,
    }
    envelope = JobEnvelope.model_validate(data)
    payload_bytes = (
        canonical_json(sign_payload_override)
        if sign_payload_override is not None
        else envelope.signing_payload()
    )
    signature = sign_bytes(payload_bytes, secret)
    return envelope.model_copy(update={"signature": signature})


def _write_workspaces(path: Path, workspaces: dict[str, dict[str, Any]]) -> Path:
    lines = ["workspaces:"]
    if not workspaces:
        lines = ["workspaces: {}"]
    else:
        for name, spec in workspaces.items():
            lines.append(f"  {name}:")
            lines.append(f"    path: {json.dumps(str(spec['path']))}")
            if "allowed_jobs" in spec:
                jobs = ", ".join(spec["allowed_jobs"])
                lines.append(f"    allowed_jobs: [{jobs}]")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_runner(
    tmp_path: Path,
    handler: httpx.MockTransport,
    *,
    workspaces: dict[str, dict[str, Any]] | None = None,
    control_url: str = "https://control.example.com",
    secret: str = SECRET,
) -> Runner:
    ws_path = _write_workspaces(
        tmp_path / "workspaces.yaml",
        workspaces if workspaces is not None else {},
    )
    return Runner(
        control_url=control_url,
        runner_id="bigg-rigg",
        secret=secret,
        workspace_config=ws_path,
        data_dir=tmp_path / "data",
        client=httpx.Client(transport=handler),
    )


# ---------------------------------------------------------------------------
# config.py coverage gaps
# ---------------------------------------------------------------------------


def test_non_loopback_ollama_url_rejected(repo_root: Path) -> None:
    profile = repo_root / "config" / "profiles" / "bad-ollama-url.yaml"
    profile.write_text('ollama:\n  url: "http://192.168.1.50:11434"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="ollama URL must be loopback"):
        load_config(repo_root, "bad-ollama-url", {})


def test_env_gateway_url_initializes_null_gateway(repo_root: Path) -> None:
    config = load_config(
        repo_root,
        "windows-gpu-host",
        {"NOUS_STACK_GATEWAY_URL": "http://127.0.0.1:4000"},
    )
    assert config.gateway is not None
    assert config.gateway.url == "http://127.0.0.1:4000"


def test_env_gateway_key_with_blank_gateway_url_rejected(repo_root: Path) -> None:
    with pytest.raises(ValueError, match="requires a configured gateway URL"):
        load_config(
            repo_root,
            "windows-gpu-host",
            {
                "NOUS_STACK_GATEWAY_URL": "",
                "NOUS_STACK_GATEWAY_KEY": "secret123",
            },
        )


def test_env_allowed_gateway_hosts_normalized_and_ipv6_loopback_accepted(repo_root: Path) -> None:
    config = load_config(
        repo_root,
        "windows-gpu-host",
        {
            "NOUS_STACK_ALLOWED_GATEWAY_HOSTS": "  GW.Example.COM , , internal.local ",
            "NOUS_STACK_GATEWAY_URL": "https://gw.example.com/v1",
        },
    )
    assert config.security.allowed_gateway_hosts == ["gw.example.com", "internal.local"]
    ipv6 = load_config(
        repo_root,
        "windows-gpu-host",
        {"NOUS_STACK_GATEWAY_URL": "http://[::1]:4000/v1"},
    )
    assert ipv6.gateway is not None
    assert ipv6.gateway.url == "http://[::1]:4000/v1"


def test_deep_merge_and_env_overrides_helpers() -> None:
    merged = _deep_merge(
        {"a": {"x": 1, "y": 2}, "b": {"nested": True}},
        {"a": {"y": 99, "z": 3}, "b": "replaced"},
    )
    assert merged == {"a": {"x": 1, "y": 99, "z": 3}, "b": "replaced"}

    overridden = _apply_env_overrides(
        {},
        {
            "NOUS_STACK_ALLOWED_GATEWAY_HOSTS": "HostA.Test",
            "NOUS_STACK_BROWSER_DOMAINS": "docs.python.org, ,example.org",
        },
    )
    assert overridden["security"]["allowed_gateway_hosts"] == ["hosta.test"]
    assert overridden["security"]["browser_domains"] == ["docs.python.org", "example.org"]


# ---------------------------------------------------------------------------
# workspaces.py coverage gaps
# ---------------------------------------------------------------------------


def test_registry_rejects_file_path_as_workspace(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "plain.txt"
    not_a_dir.write_text("hi", encoding="utf-8")
    cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": not_a_dir, "allowed_jobs": ["repo_status"]}},
    )
    with pytest.raises(ValueError, match="is not a directory"):
        WorkspaceRegistry.load(cfg)


def test_registry_rejects_missing_directory_and_resolves_symlinks(tmp_path: Path) -> None:
    missing_cfg = _write_workspaces(
        tmp_path / "missing.yaml",
        {"demo": {"path": tmp_path / "does-not-exist", "allowed_jobs": ["repo_status"]}},
    )
    with pytest.raises(FileNotFoundError):
        WorkspaceRegistry.load(missing_cfg)

    real_dir = tmp_path / "real_repo"
    real_dir.mkdir()
    unnormalized = real_dir / ".." / "real_repo"
    if os.name != "nt":
        link_dir = tmp_path / "link_repo"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        workspace_path = link_dir
    else:
        workspace_path = unnormalized
    default_jobs_cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": workspace_path}},
    )
    registry = WorkspaceRegistry.load(default_jobs_cfg)
    assert registry.workspaces["demo"].path == real_dir.resolve()
    with pytest.raises(ValueError, match="not allowed"):
        registry.require("demo", "repo_status")


def test_registry_rejects_extra_fields(tmp_path: Path) -> None:
    cfg = tmp_path / "workspaces.yaml"
    cfg.write_text("workspaces: {}\nextra_key: 1\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        WorkspaceRegistry.load(cfg)


# ---------------------------------------------------------------------------
# audit.py coverage gaps
# ---------------------------------------------------------------------------


def test_audit_log_appends_sorted_compact_json_lines(tmp_path: Path) -> None:
    log_path = tmp_path / "nested" / "dir" / "audit.jsonl"
    audit = AuditLog(log_path)
    audit.append({"z": 1, "a": "first"})
    audit.append({"b": 2, "a": "second"})

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert lines == ['{"a":"first","z":1}', '{"a":"second","b":2}']
    if os.name != "nt":
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# protocol.py coverage gaps
# ---------------------------------------------------------------------------


def test_naive_timestamps_are_rejected() -> None:
    naive = datetime(2026, 8, 26, 20, 0, 0)
    with pytest.raises(ValidationError, match="timestamps must include a timezone"):
        JobEnvelope(
            id="job_12345678",
            kind="health",
            issued_at=naive,
            expires_at=datetime(2026, 8, 26, 20, 5, 0, tzinfo=UTC),
            nonce="nonce-1234567890abcdef",
            signature="0" * 64,
        )


def test_non_utc_timezone_normalized_and_verifies() -> None:
    plus_two = timezone(timedelta(hours=2))
    issued = datetime(2026, 8, 26, 22, 0, 0, 123000, tzinfo=plus_two)
    expires = issued + timedelta(minutes=5)
    job = _make_job(kind="health", workspace=None, issued_at=issued, expires_at=expires)
    assert job.issued_at.tzinfo == UTC
    assert job.issued_at.hour == 20
    job.verify(SECRET, now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC))


def test_job_issued_in_future_beyond_skew_rejected() -> None:
    now = datetime(2026, 8, 26, 20, 0, 0, 123000, tzinfo=UTC)
    boundary = _make_job(
        kind="health",
        workspace=None,
        issued_at=now + timedelta(seconds=30),
        expires_at=now + timedelta(minutes=5),
    )
    boundary.verify(SECRET, now=now)

    too_far = _make_job(
        kind="health",
        workspace=None,
        issued_at=now + timedelta(seconds=31),
        expires_at=now + timedelta(minutes=5),
    )
    with pytest.raises(ValueError, match="issued in the future"):
        too_far.verify(SECRET, now=now)


def test_job_expiry_must_follow_issue_time_and_exact_expiry_rejected() -> None:
    now = datetime(2026, 8, 26, 20, 0, 0, 123000, tzinfo=UTC)
    inverted = _make_job(
        kind="health",
        workspace=None,
        issued_at=now + timedelta(seconds=20),
        expires_at=now + timedelta(seconds=10),
    )
    with pytest.raises(ValueError, match="expiry must follow issue time"):
        inverted.verify(SECRET, now=now)

    exact_expiry = _make_job(
        kind="health",
        workspace=None,
        issued_at=now - timedelta(minutes=1),
        expires_at=now,
    )
    with pytest.raises(ValueError, match="expired"):
        exact_expiry.verify(SECRET, now=now)


def test_opencode_review_requires_non_empty_prompt() -> None:
    now = datetime(2026, 8, 26, 20, 0, 0, 123000, tzinfo=UTC)
    for prompt in (None, ""):
        job = _make_job(
            kind="opencode_review",
            workspace="demo",
            prompt=prompt,
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        with pytest.raises(ValueError, match="opencode_review requires a prompt"):
            job.verify(SECRET, now=now)

    valid = _make_job(
        kind="opencode_review",
        workspace="demo",
        prompt="Review recent changes",
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
    )
    valid.verify(SECRET, now=now)


def test_sign_bytes_rejects_short_secret() -> None:
    with pytest.raises(ValueError, match="at least 32 characters"):
        sign_bytes(b"{}", "too-short")


def test_job_envelope_matches_cloudflare_control_golden_vector() -> None:
    envelope = JobEnvelope.model_validate(
        {
            "expires_at": "2026-08-26T20:05:00.123000Z",
            "id": "job_12345678",
            "issued_at": "2026-08-26T20:00:00.123000Z",
            "kind": "health",
            "nonce": "1234567890123456",
            "prompt": None,
            "workspace": None,
            "signature": "c29ab8eb36768f855b64f52ddae776ba5b4e4a6b89c9ee26259aaa3ab5540839",
        }
    )
    envelope.verify(
        "runner-test-secret-32-characters-long",
        now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC),
    )


def test_job_result_signing_and_validation() -> None:
    now = datetime(2026, 8, 26, 20, 0, 0, 123000, tzinfo=UTC)
    result = JobResult(
        job_id="job_12345678",
        runner_id="bigg-rigg",
        status="succeeded",
        started_at=now,
        finished_at=now + timedelta(seconds=1),
        exit_code=0,
        output="ok",
    )
    signed = result.signed(SECRET)
    assert signed.signature == sign_bytes(signed.signing_payload(), SECRET)
    assert signed.signing_payload() != signed.model_copy(update={"exit_code": 1}).signing_payload()

    with pytest.raises(ValidationError):
        JobEnvelope(
            id="bad",
            kind="health",
            issued_at=now,
            expires_at=now + timedelta(minutes=1),
            nonce="nonce-1234567890abcdef",
            signature="0" * 64,
        )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG in src/lassy/protocol.py (JobEnvelope.signing_payload): Pydantic "
        "model_dump(mode='json') omits '.000000' on microsecond==0 UTC datetimes, "
        "mismatching cloudflare/lassy-control isoMicros ('...00.000000Z') on exact seconds."
    ),
)
def test_job_envelope_whole_second_iso_micros_from_control_plane_verifies() -> None:
    wire_unsigned = {
        "expires_at": "2026-08-26T20:05:00.000000Z",
        "id": "job_12345678",
        "issued_at": "2026-08-26T20:00:00.000000Z",
        "kind": "health",
        "nonce": "1234567890123456",
        "prompt": None,
        "workspace": None,
    }
    worker_secret = "runner-test-secret-32-characters-long"
    signature = sign_bytes(canonical_json(wire_unsigned), worker_secret)
    envelope = JobEnvelope.model_validate({**wire_unsigned, "signature": signature})
    envelope.verify(worker_secret, now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC))


# ---------------------------------------------------------------------------
# executor.py coverage gaps
# ---------------------------------------------------------------------------


def test_executor_requires_git_and_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _write_workspaces(tmp_path / "workspaces.yaml", {})
    registry = WorkspaceRegistry.load(cfg)

    monkeypatch.setattr(
        "lassy.executor.shutil.which",
        lambda name: None if name == "uv" else sys.executable,
    )
    with pytest.raises(RuntimeError, match="required executable 'uv' is not installed"):
        JobExecutor(registry)


def test_executor_health_reports_opencode_presence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_workspaces(tmp_path / "workspaces.yaml", {})
    registry = WorkspaceRegistry.load(cfg)

    monkeypatch.setattr(
        "lassy.executor.shutil.which",
        lambda name: None if name == "opencode" else sys.executable,
    )
    absent = JobExecutor(registry).execute(_make_job(kind="health", workspace=None))
    assert absent.exit_code == 0
    assert json.loads(absent.output)["opencode_available"] is False

    monkeypatch.setattr("lassy.executor.shutil.which", lambda name: sys.executable)
    present = JobExecutor(registry).execute(_make_job(kind="health", workspace=None))
    assert json.loads(present.output)["opencode_available"] is True


def test_executor_repo_status_runs_real_git_in_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "untracked.txt").write_text("hello\n", encoding="utf-8")

    cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": repo, "allowed_jobs": ["repo_status"]}},
    )
    executor = JobExecutor(WorkspaceRegistry.load(cfg))
    result = executor.execute(_make_job(kind="repo_status", workspace="demo"))
    assert result.exit_code == 0
    assert result.truncated is False
    assert "untracked.txt" in result.output


def test_executor_repo_test_and_lint_invoke_pinned_uv_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": repo, "allowed_jobs": ["repo_test", "repo_lint"]}},
    )
    executor = JobExecutor(WorkspaceRegistry.load(cfg))
    recorded: list[tuple[list[str], Path, dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((cmd, kwargs["cwd"], kwargs))
        return subprocess.CompletedProcess(cmd, 1 if "pytest" in cmd else 0, "out\n", "err\n")

    monkeypatch.setattr("lassy.executor.subprocess.run", fake_run)

    test_res = executor.execute(_make_job(kind="repo_test", workspace="demo"))
    lint_res = executor.execute(_make_job(kind="repo_lint", workspace="demo"))

    assert test_res == ExecutionResult(1, "out\nerr\n", False)
    assert lint_res == ExecutionResult(0, "out\nerr\n", False)
    assert recorded[0][0] == [executor.uv, "run", "pytest", "-q"]
    assert recorded[1][0] == [executor.uv, "run", "ruff", "check", "."]
    assert all(cwd == repo.resolve() for _, cwd, _ in recorded)
    assert all(kw["shell"] is False and kw["timeout"] == 600 for _, _, kw in recorded)


def test_executor_opencode_review_requires_binary_and_restricts_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": repo, "allowed_jobs": ["opencode_review"]}},
    )
    job = _make_job(kind="opencode_review", workspace="demo", prompt="Audit diff")

    monkeypatch.setattr(
        "lassy.executor.shutil.which",
        lambda name: None if name == "opencode" else sys.executable,
    )
    no_opencode = JobExecutor(WorkspaceRegistry.load(cfg))
    with pytest.raises(RuntimeError, match="OpenCode is not installed"):
        no_opencode.execute(job)

    monkeypatch.setattr("lassy.executor.shutil.which", lambda name: sys.executable)
    with_opencode = JobExecutor(WorkspaceRegistry.load(cfg))
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, '{"ok":true}', "")

    monkeypatch.setattr("lassy.executor.subprocess.run", fake_run)
    res = with_opencode.execute(job)

    assert res == ExecutionResult(0, '{"ok":true}', False)
    assert captured["cmd"] == [
        with_opencode.opencode,
        "run",
        "--format",
        "json",
        "--agent",
        "plan",
        "Audit diff",
    ]
    assert captured["kwargs"]["timeout"] == 900
    assert captured["kwargs"]["shell"] is False
    env = captured["kwargs"]["env"]
    assert env["OPENCODE_DISABLE_AUTOUPDATE"] == "true"
    assert env["OPENCODE_DISABLE_DEFAULT_PLUGINS"] == "true"
    perms = json.loads(env["OPENCODE_PERMISSION"])
    assert perms["*"] == "deny"
    assert perms["edit"] == "deny"
    assert perms["bash"] == "deny"
    assert perms["external_directory"] == "deny"
    assert perms["webfetch"] == "deny"
    assert perms["websearch"] == "deny"
    assert perms["task"] == "deny"
    assert perms["read"] == "allow"
    assert perms["glob"] == "allow"
    assert perms["grep"] == "allow"
    assert perms["list"] == "allow"
    assert perms["lsp"] == "allow"


def test_executor_unsupported_job_kind_and_ascii_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": repo, "allowed_jobs": ["repo_status", "shell"]}},
    )
    executor = JobExecutor(WorkspaceRegistry.load(cfg))

    constructed = JobEnvelope.model_construct(
        id="job_12345678",
        kind="shell",
        workspace="demo",
        prompt=None,
        issued_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        nonce="n" * 16,
        signature="0" * 64,
    )
    with pytest.raises(ValueError, match="unsupported job kind"):
        executor.execute(constructed)

    monkeypatch.setattr(
        "lassy.executor.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, "a" * 20_000, "b" * 15_000
        ),
    )
    truncated_res = executor.execute(_make_job(kind="repo_status", workspace="demo"))
    assert truncated_res.truncated is True
    assert len(truncated_res.output.encode("utf-8")) == MAX_OUTPUT_BYTES


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG in src/lassy/executor.py (_run): slicing encoded[:MAX_OUTPUT_BYTES] inside a "
        "multi-byte UTF-8 character and decoding with errors='replace' appends a 3-byte U+FFFD "
        "replacement character, producing 32,002 UTF-8 bytes (> MAX_OUTPUT_BYTES=32,000)."
    ),
)
def test_executor_multibyte_truncation_stays_within_max_utf8_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = _write_workspaces(
        tmp_path / "workspaces.yaml",
        {"demo": {"path": repo, "allowed_jobs": ["repo_status"]}},
    )
    executor = JobExecutor(WorkspaceRegistry.load(cfg))
    monkeypatch.setattr(
        "lassy.executor.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, "a" + ("\u00e9" * 16_000), ""
        ),
    )
    res = executor.execute(_make_job(kind="repo_status", workspace="demo"))
    assert res.truncated is True
    assert len(res.output.encode("utf-8")) <= MAX_OUTPUT_BYTES


# ---------------------------------------------------------------------------
# runner.py coverage gaps
# ---------------------------------------------------------------------------


def test_runner_control_url_validation_and_trailing_slash(tmp_path: Path) -> None:
    ws = _write_workspaces(tmp_path / "workspaces.yaml", {})
    with pytest.raises(ValueError, match="HTTPS or loopback HTTP"):
        Runner(
            control_url="http://control.example.com",
            runner_id="bigg-rigg",
            secret=SECRET,
            workspace_config=ws,
            data_dir=tmp_path / "data",
            client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(204))),
        )

    runner = Runner(
        control_url="http://127.0.0.1:8787/",
        runner_id="bigg-rigg",
        secret=SECRET,
        workspace_config=ws,
        data_dir=tmp_path / "data2",
        client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(204))),
    )
    assert runner.control_url == "http://127.0.0.1:8787"
    assert runner.run_once() is False
    assert not runner.audit.path.exists()


def test_runner_replay_detection_and_rejection_paths(tmp_path: Path) -> None:
    health = _make_job(id="job_health_1", kind="health", workspace=None).model_dump(mode="json")
    bad_sig = _make_job(id="job_badsig_1", kind="health", workspace=None).model_dump(mode="json")
    bad_sig["signature"] = "f" * 64
    now = datetime.now(UTC)
    expired = _make_job(
        id="job_expired1",
        kind="health",
        workspace=None,
        issued_at=now - timedelta(minutes=10),
        expires_at=now - timedelta(minutes=1),
    ).model_dump(mode="json")
    unknown_ws = _make_job(id="job_unknownw", kind="repo_status", workspace="missing").model_dump(
        mode="json"
    )

    claims = iter([health, health, bad_sig, expired, unknown_ws])
    results: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            assert request.headers["Authorization"] == f"Bearer {SECRET}"
            return httpx.Response(200, json=next(claims))
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handle))
    for _ in range(5):
        assert runner.run_once() is True

    assert [r["status"] for r in results] == [
        "succeeded",
        "rejected",
        "rejected",
        "rejected",
        "rejected",
    ]
    assert "replay detected" in results[1]["output"]
    assert "signature is invalid" in results[2]["output"]
    assert "expired" in results[3]["output"]
    assert "not registered" in results[4]["output"]
    # Verified jobs are recorded before execution; signature/expiry failures are not
    assert runner._seen() == {"job_health_1", "job_unknownw"}
    audit_lines = [
        json.loads(line) for line in runner.audit.path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(audit_lines) == 5


def test_runner_failed_exit_code_and_pending_result_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_payload = _make_job(id="job_fail_123", kind="health", workspace=None).model_dump(mode="json")
    attempt = 0
    submitted: list[dict[str, Any]] = []
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        paths.append(request.url.path)
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=job_payload)
        attempt += 1
        if attempt == 1:
            return httpx.Response(500, json={"error": "upstream down"})
        submitted.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handle))
    monkeypatch.setattr(
        runner.executor,
        "execute",
        lambda job: ExecutionResult(exit_code=2, output="lint failed", truncated=True),
    )

    with pytest.raises(httpx.HTTPStatusError):
        runner.run_once()

    assert runner.pending_result_path.exists()
    assert runner._seen() == {"job_fail_123"}

    assert runner.run_once() is True
    assert paths == ["/runner/claim", "/runner/result", "/runner/result"]
    assert not runner.pending_result_path.exists()
    assert submitted[0]["status"] == "failed"
    assert submitted[0]["exit_code"] == 2
    assert submitted[0]["output_truncated"] is True


def test_runner_run_forever_covers_work_idle_backoff_cap_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _make_runner(tmp_path, httpx.MockTransport(lambda req: httpx.Response(204)))
    outcomes: list[Any] = [
        True,
        False,
        httpx.ConnectError("e1"),
        json.JSONDecodeError("bad", "x", 0),
        OSError("disk"),
        False,
        httpx.ReadTimeout("e4"),
        KeyboardInterrupt(),
    ]
    idx = 0
    sleeps: list[float] = []

    def fake_run_once() -> bool:
        nonlocal idx
        item = outcomes[idx]
        idx += 1
        if isinstance(item, BaseException):
            raise item
        return bool(item)

    monkeypatch.setattr(runner, "run_once", fake_run_once)
    monkeypatch.setattr("lassy.runner.time.sleep", sleeps.append)

    with pytest.raises(KeyboardInterrupt):
        runner.run_forever(poll_seconds=2.0, max_backoff_seconds=6.0)

    # True -> no sleep; False -> 2.0; errs -> 2.0, 4.0, 6.0 (cap); False -> 2.0; err -> 2.0 (reset)
    assert sleeps == [2.0, 2.0, 4.0, 6.0, 2.0, 2.0]
    records = [
        json.loads(line) for line in runner.audit.path.read_text(encoding="utf-8").splitlines()
    ]
    assert [r["error_type"] for r in records] == [
        "ConnectError",
        "JSONDecodeError",
        "OSError",
        "ReadTimeout",
    ]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG in src/lassy/runner.py (Runner.__init__): control_url.startswith('http://127.0.0.1') "
        "accepts non-loopback plain HTTP hosts such as 'http://127.0.0.1.attacker.example'."
    ),
)
def test_runner_rejects_http_127_prefix_spoof_url(tmp_path: Path) -> None:
    ws = _write_workspaces(tmp_path / "workspaces.yaml", {})
    with pytest.raises(ValueError, match="HTTPS or loopback HTTP"):
        Runner(
            control_url="http://127.0.0.1.attacker.example",
            runner_id="bigg-rigg",
            secret=SECRET,
            workspace_config=ws,
            data_dir=tmp_path / "data",
            client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(204))),
        )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG in src/lassy/runner.py (Runner.run_once): non-dict JSON claim payloads raise "
        "AttributeError in raw.get('id', 'invalid-job') inside the except handler."
    ),
)
def test_runner_handles_non_object_json_claim_payload_as_rejected(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=["not", "an", "object"])
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handle))
    assert runner.run_once() is True
    assert posted[0]["status"] == "rejected"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG in src/lassy/runner.py (Runner.run_once): exception message in rejected JobResult "
        "output is not bounded to 32,000 chars, raising ValidationError when exc exceeds 32,000."
    ),
)
def test_runner_caps_long_rejection_error_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_payload = _make_job(id="job_big_err1", kind="health", workspace=None).model_dump(mode="json")
    posted: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=job_payload)
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handle))
    monkeypatch.setattr(
        runner.executor,
        "execute",
        lambda job: (_ for _ in ()).throw(RuntimeError("x" * 40_000)),
    )
    assert runner.run_once() is True
    assert posted[0]["status"] == "rejected"
    assert len(posted[0]["output"]) <= 32_000


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG in src/lassy/runner.py (Runner._seen/_remember): _seen() converts the JSON list to an "
        "unordered set before _remember() slices [-999:], evicting arbitrary recent job IDs."
    ),
)
def test_runner_remember_evicts_oldest_seen_job_fifo(tmp_path: Path) -> None:
    runner = _make_runner(tmp_path, httpx.MockTransport(lambda req: httpx.Response(204)))
    runner.seen_path.write_text(
        json.dumps([f"job_{i:04d}" for i in range(1000)]), encoding="utf-8"
    )
    for i in range(1000, 1100):
        runner._remember(f"job_{i:04d}")
    assert runner._seen() == {f"job_{i:04d}" for i in range(100, 1100)}


# ---------------------------------------------------------------------------
# secret_store.py coverage gaps (mockable non-Windows parts)
# ---------------------------------------------------------------------------


def test_secret_store_non_windows_raises_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secret_store_mod.os, "name", "posix")
    with pytest.raises(OSError, match="available only on Windows"):
        _protect(b"secret-bytes")
    with pytest.raises(OSError, match="available only on Windows"):
        _unprotect(b"cipher-bytes")


def test_secret_store_protect_unprotect_delegates_on_nt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(secret_store_mod.os, "name", "nt")
    monkeypatch.setattr(secret_store_mod, "_crypt_protect", lambda raw: b"dpapi:" + raw)
    monkeypatch.setattr(
        secret_store_mod, "_crypt_unprotect", lambda blob: blob.removeprefix(b"dpapi:")
    )
    assert _protect(b"payload") == b"dpapi:payload"
    assert _unprotect(b"dpapi:payload") == b"payload"


def test_secret_store_roundtrip_with_mocked_dpapi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RunnerSecretStore(tmp_path / "private")
    assert store.fingerprint() is None
    with pytest.raises(FileNotFoundError, match="has not been initialized"):
        store.get()
    with pytest.raises(ValueError, match="at least 32 characters"):
        store.set("too-short")

    monkeypatch.setattr(secret_store_mod, "_protect", lambda raw: b"dpapi:" + raw)
    monkeypatch.setattr(
        secret_store_mod, "_unprotect", lambda blob: blob.removeprefix(b"dpapi:")
    )

    fp = store.set(SECRET)
    assert fp == fingerprint(SECRET)
    assert store.path.exists()
    assert not store.path.with_suffix(".tmp").exists()
    if os.name != "nt":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.path.read_bytes() == b"dpapi:" + SECRET.encode("utf-8")
    assert store.get() == SECRET
    assert store.fingerprint() == fp


def test_secret_store_blob_constructs_datablob() -> None:
    blob, buf = _blob(b"hello-dpapi")
    assert isinstance(blob, DataBlob)
    assert blob.cbData == 11
    assert bytes(buf.raw[:11]) == b"hello-dpapi"


# ---------------------------------------------------------------------------
# cli.py coverage gaps
# ---------------------------------------------------------------------------


def test_cli_version_prints_package_version() -> None:
    res = CliRunner().invoke(app, ["version"])
    assert res.exit_code == 0
    assert res.output.strip() == __version__


def test_cli_runner_once_uses_env_secret_and_reports_outcomes(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _write_workspaces(tmp_path / "workspaces.yaml", {})
    data_dir = tmp_path / "data"
    monkeypatch.setenv("LASSY_CONTROL_URL", "https://control.example.com")
    monkeypatch.setenv("LASSY_RUNNER_ID", "bigg-rigg")
    monkeypatch.setenv("LASSY_RUNNER_SECRET", SECRET)

    job_payload = _make_job(id="job_cli_once", kind="health", workspace=None).model_dump(
        mode="json"
    )
    httpx_mock.add_response(
        method="POST", url="https://control.example.com/runner/claim", json=job_payload
    )
    httpx_mock.add_response(
        method="POST", url="https://control.example.com/runner/result", json={"ok": True}
    )
    httpx_mock.add_response(
        method="POST", url="https://control.example.com/runner/claim", status_code=204
    )

    cli = CliRunner()
    worked = cli.invoke(
        app,
        ["runner-once", "--workspace-config", str(ws), "--data-dir", str(data_dir)],
    )
    assert worked.exit_code == 0
    assert "job processed" in worked.output

    idle = cli.invoke(
        app,
        [
            "runner-once",
            "--control-url",
            "https://control.example.com",
            "--runner-id",
            "bigg-rigg",
            "--workspace-config",
            str(ws),
            "--data-dir",
            str(data_dir),
        ],
    )
    assert idle.exit_code == 0
    assert "no job available" in idle.output


def test_cli_runner_once_falls_back_to_secret_store_or_errors(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _write_workspaces(tmp_path / "workspaces.yaml", {})
    data_dir = tmp_path / "data"
    monkeypatch.delenv("LASSY_RUNNER_SECRET", raising=False)
    cli = CliRunner()

    missing = cli.invoke(
        app,
        [
            "runner-once",
            "--control-url",
            "https://control.example.com",
            "--runner-id",
            "bigg-rigg",
            "--workspace-config",
            str(ws),
            "--data-dir",
            str(data_dir),
        ],
    )
    assert missing.exit_code != 0
    assert "runner credential is not initialized" in missing.output

    monkeypatch.setattr(RunnerSecretStore, "get", lambda self: SECRET)
    httpx_mock.add_response(
        method="POST", url="https://control.example.com/runner/claim", status_code=204
    )
    ok = cli.invoke(
        app,
        [
            "runner-once",
            "--control-url",
            "https://control.example.com",
            "--runner-id",
            "bigg-rigg",
            "--workspace-config",
            str(ws),
            "--data-dir",
            str(data_dir),
        ],
    )
    assert ok.exit_code == 0
    assert "no job available" in ok.output


def test_cli_runner_loop_passes_poll_seconds_and_validates_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _write_workspaces(tmp_path / "workspaces.yaml", {})
    data_dir = tmp_path / "data"
    monkeypatch.setenv("LASSY_RUNNER_SECRET", SECRET)

    called: list[float] = []
    monkeypatch.setattr(
        Runner, "run_forever", lambda self, poll_seconds=5.0: called.append(poll_seconds)
    )

    cli = CliRunner()
    ok = cli.invoke(
        app,
        [
            "runner",
            "--control-url",
            "https://control.example.com",
            "--runner-id",
            "bigg-rigg",
            "--workspace-config",
            str(ws),
            "--data-dir",
            str(data_dir),
            "--poll-seconds",
            "12.5",
        ],
    )
    assert ok.exit_code == 0
    assert called == [12.5]

    for bad_poll in ("0.5", "61.0"):
        bad = cli.invoke(
            app,
            [
                "runner",
                "--control-url",
                "https://control.example.com",
                "--runner-id",
                "bigg-rigg",
                "--workspace-config",
                str(ws),
                "--data-dir",
                str(data_dir),
                "--poll-seconds",
                bad_poll,
            ],
        )
        assert bad.exit_code != 0


def test_cli_runner_secret_set_interactive_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "secrets"
    cli = CliRunner()

    status_missing = cli.invoke(app, ["runner-secret-status", "--data-dir", str(data_dir)])
    assert status_missing.exit_code == 0
    assert "credential not initialized" in status_missing.output

    mismatch_prompts = iter([SECRET, ALT_SECRET])
    monkeypatch.setattr("lassy.cli.getpass", lambda prompt: next(mismatch_prompts))
    mismatch = cli.invoke(app, ["runner-secret-set", "--data-dir", str(data_dir)])
    assert mismatch.exit_code != 0
    assert "does not match" in mismatch.output

    monkeypatch.setattr(secret_store_mod, "_protect", lambda raw: b"enc:" + raw)
    monkeypatch.setattr(
        secret_store_mod, "_unprotect", lambda blob: blob.removeprefix(b"enc:")
    )

    match_prompts = iter([SECRET, SECRET])
    monkeypatch.setattr("lassy.cli.getpass", lambda prompt: next(match_prompts))
    stored = cli.invoke(app, ["runner-secret-set", "--data-dir", str(data_dir)])
    assert stored.exit_code == 0
    expected_fp = fingerprint(SECRET)
    assert f"credential stored (fingerprint {expected_fp})" in stored.output
    assert SECRET not in stored.output

    status_present = cli.invoke(app, ["runner-secret-status", "--data-dir", str(data_dir)])
    assert status_present.exit_code == 0
    assert f"credential present (fingerprint {expected_fp})" in status_present.output
