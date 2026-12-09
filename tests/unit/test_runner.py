import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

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


def test_remember_keeps_newest_999_ids_and_evicts_oldest(tmp_path: Path) -> None:
    runner = _runner(tmp_path, httpx.MockTransport(lambda _request: httpx.Response(204)))

    for index in range(1200):
        runner._remember(f"job-{index:04d}")

    expected = {f"job-{index:04d}" for index in range(201, 1200)}
    evicted = {f"job-{index:04d}" for index in range(201)}
    seen = runner._seen()

    assert len(seen) == 999
    assert seen == expected
    assert seen.isdisjoint(evicted)
    persisted = json.loads(runner.seen_path.read_text(encoding="utf-8"))
    assert persisted == [f"job-{index:04d}" for index in range(201, 1200)]


def test_run_once_rejects_replayed_job_id(tmp_path: Path) -> None:
    replayed_job = _health_job()
    results: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=replayed_job)
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _runner(tmp_path, httpx.MockTransport(handle))

    assert runner.run_once() is True
    assert runner.run_once() is True
    assert results[0]["status"] == "succeeded"
    assert results[1]["status"] == "rejected"
    assert "job replay detected" in str(results[1]["output"])
