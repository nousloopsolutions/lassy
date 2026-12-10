import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from lassy.protocol import JobEnvelope, sign_bytes
from lassy.runner import Runner


SECRET = "b" * 32


def _health_job() -> dict[str, object]:
    now = datetime.now(UTC)
    unsigned = JobEnvelope(
        id="job_health_1234",
        kind="health",
        workspace=None,
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
        nonce="nonce-health-12345678",
        signature="0" * 64,
    )
    return unsigned.model_copy(
        update={"signature": sign_bytes(unsigned.signing_payload(), SECRET)}
    ).model_dump(mode="json")


def _runner(tmp_path: Path, handler: httpx.MockTransport) -> Runner:
    workspaces = tmp_path / "workspaces.yaml"
    workspaces.write_text("workspaces: {}\n", encoding="utf-8")
    return Runner(
        control_url="https://control.example.com",
        runner_id="bigg-rigg",
        secret=SECRET,
        workspace_config=workspaces,
        data_dir=tmp_path / "data",
        client=httpx.Client(transport=handler),
    )


def test_runner_claims_executes_and_returns_signed_result(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=_health_job())
        return httpx.Response(200, json={"ok": True})

    runner = _runner(tmp_path, httpx.MockTransport(handle))
    assert runner.run_once() is True
    assert [path for path, _ in calls] == ["/runner/claim", "/runner/result"]
    result = calls[1][1]
    assert result["status"] == "succeeded"
    assert result["signature"]
    assert not runner.pending_result_path.exists()


def test_pending_result_is_retried_before_claiming(tmp_path: Path) -> None:
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    runner = _runner(tmp_path, httpx.MockTransport(handle))
    runner.pending_result_path.write_text('{"job_id":"job_old"}', encoding="utf-8")
    assert runner.run_once() is True
    assert paths == ["/runner/result"]
    assert not runner.pending_result_path.exists()


def test_runner_retries_transient_network_failure_with_bounded_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _runner(tmp_path, httpx.MockTransport(lambda request: httpx.Response(204)))
    attempts = 0
    sleeps: list[float] = []

    def run_once() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("temporary outage")
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "run_once", run_once)
    monkeypatch.setattr("lassy.runner.time.sleep", sleeps.append)

    with pytest.raises(KeyboardInterrupt):
        runner.run_forever(poll_seconds=2, max_backoff_seconds=10)

    assert sleeps == [2]
    audit_record = json.loads(runner.audit.path.read_text(encoding="utf-8"))
    assert audit_record["event"] == "runner_poll_error"
    assert audit_record["error_type"] == "ConnectError"
    assert audit_record["retry_in_seconds"] == 2


def _signed_envelope(**updates: object) -> dict[str, object]:
    now = datetime.now(UTC)
    data = {
        "id": "job_health_attempt_1",
        "kind": "health",
        "workspace": None,
        "issued_at": now,
        "expires_at": now + timedelta(minutes=5),
        "nonce": "nonce-health-12345678",
        "signature": "0" * 64,
        **updates,
    }
    unsigned = JobEnvelope.model_validate(data)
    return unsigned.model_copy(
        update={"signature": sign_bytes(unsigned.signing_payload(), SECRET)}
    ).model_dump(mode="json")


def test_runner_sends_supports_attempt_and_echoes_attempt_on_success(tmp_path: Path) -> None:
    from lassy.protocol import canonical_json

    calls: list[tuple[str, dict[str, object]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=_signed_envelope(attempts=2))
        return httpx.Response(200, json={"ok": True})

    runner = _runner(tmp_path, httpx.MockTransport(handle))
    assert runner.run_once() is True
    assert [path for path, _ in calls] == ["/runner/claim", "/runner/result"]
    claim_body = calls[0][1]
    assert claim_body == {"runner_id": "bigg-rigg", "supports_attempt": True}

    result = calls[1][1]
    assert result["status"] == "succeeded"
    assert result["attempt"] == 2
    unsigned = {k: v for k, v in result.items() if k != "signature"}
    assert result["signature"] == sign_bytes(canonical_json(unsigned), SECRET)

    audit_record = json.loads(runner.audit.path.read_text(encoding="utf-8"))
    assert audit_record["attempt"] == 2


def test_runner_echoes_attempt_on_failed_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lassy.executor import ExecutionResult
    from lassy.protocol import canonical_json

    calls: list[tuple[str, dict[str, object]]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=_signed_envelope(id="job_fail_attempt_1", attempts=3))
        return httpx.Response(200, json={"ok": True})

    runner = _runner(tmp_path, httpx.MockTransport(handle))
    monkeypatch.setattr(
        runner.executor,
        "execute",
        lambda job: ExecutionResult(exit_code=1, output="test failure", truncated=False),
    )

    assert runner.run_once() is True
    result = calls[1][1]
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["attempt"] == 3
    unsigned = {k: v for k, v in result.items() if k != "signature"}
    assert result["signature"] == sign_bytes(canonical_json(unsigned), SECRET)


def test_runner_echoes_valid_attempt_on_rejected_job_and_omits_invalid_attempt(
    tmp_path: Path,
) -> None:
    from lassy.protocol import canonical_json

    # 1. Valid attempts=2 on a job rejected at runtime (unregistered workspace)
    calls: list[tuple[str, dict[str, object]]] = []
    valid_rejected = _signed_envelope(
        id="job_reject_valid_1",
        kind="repo_status",
        workspace="unknown_ws",
        attempts=2,
    )

    def handle_valid(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=valid_rejected)
        return httpx.Response(200, json={"ok": True})

    r1_dir = tmp_path / "r1"
    r1_dir.mkdir()
    runner1 = _runner(r1_dir, httpx.MockTransport(handle_valid))
    assert runner1.run_once() is True
    res1 = calls[1][1]
    assert res1["status"] == "rejected"
    assert res1["attempt"] == 2
    unsigned1 = {k: v for k, v in res1.items() if k != "signature"}
    assert res1["signature"] == sign_bytes(canonical_json(unsigned1), SECRET)

    # 1b. Valid attempts=4 on an envelope that fails verify() (tampered signature)
    tampered_calls: list[tuple[str, dict[str, object]]] = []
    tampered_env = _signed_envelope(id="job_tampered_1", attempts=4)
    tampered_env["signature"] = "0" * 64

    def handle_tampered(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tampered_calls.append((request.url.path, body))
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=tampered_env)
        return httpx.Response(200, json={"ok": True})

    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    runner_tampered = _runner(tampered_dir, httpx.MockTransport(handle_tampered))
    assert runner_tampered.run_once() is True
    res_tampered = tampered_calls[1][1]
    assert res_tampered["status"] == "rejected"
    assert res_tampered["attempt"] == 4
    unsigned_tampered = {k: v for k, v in res_tampered.items() if k != "signature"}
    assert res_tampered["signature"] == sign_bytes(canonical_json(unsigned_tampered), SECRET)

    # 2. Invalid raw attempts (bool, 0, string) on malformed envelopes must not crash and must omit attempt
    for idx, bad_attempt in enumerate([True, 0, -2, "2"]):
        bad_calls: list[tuple[str, dict[str, object]]] = []
        malformed = {
            "id": f"job_bad_att_{idx}",
            "kind": "health",
            "attempts": bad_attempt,
        }

        def handle_bad(
            request: httpx.Request,
            payload: dict[str, object] = malformed,
            sink: list[tuple[str, dict[str, object]]] = bad_calls,
        ) -> httpx.Response:
            body = json.loads(request.content)
            sink.append((request.url.path, body))
            if request.url.path == "/runner/claim":
                return httpx.Response(200, json=payload)
            return httpx.Response(200, json={"ok": True})

        bad_dir = tmp_path / f"bad_{idx}"
        bad_dir.mkdir()
        runner_bad = _runner(bad_dir, httpx.MockTransport(handle_bad))
        assert runner_bad.run_once() is True
        res_bad = bad_calls[1][1]
        assert res_bad["status"] == "rejected"
        assert "attempt" not in res_bad
        unsigned_bad = {k: v for k, v in res_bad.items() if k != "signature"}
        assert res_bad["signature"] == sign_bytes(canonical_json(unsigned_bad), SECRET)


def test_runner_omits_attempt_on_wire_and_pending_retry_when_envelope_lacks_attempts(
    tmp_path: Path,
) -> None:
    from lassy.protocol import canonical_json

    calls: list[tuple[str, dict[str, object]]] = []
    result_attempts = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal result_attempts
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=_health_job())
        result_attempts += 1
        if result_attempts == 1:
            return httpx.Response(503, json={"error": "temporary"})
        return httpx.Response(200, json={"ok": True})

    runner = _runner(tmp_path, httpx.MockTransport(handle))
    with pytest.raises(httpx.HTTPStatusError):
        runner.run_once()

    assert runner.pending_result_path.exists()
    pending_payload = json.loads(runner.pending_result_path.read_text(encoding="utf-8"))
    assert "attempt" not in pending_payload

    assert runner.run_once() is True
    assert [path for path, _ in calls] == ["/runner/claim", "/runner/result", "/runner/result"]
    assert calls[0][1] == {"runner_id": "bigg-rigg", "supports_attempt": True}
    for _, result_body in calls[1:]:
        assert "attempt" not in result_body
        unsigned = {k: v for k, v in result_body.items() if k != "signature"}
        assert result_body["signature"] == sign_bytes(canonical_json(unsigned), SECRET)
    assert not runner.pending_result_path.exists()
