from datetime import UTC, datetime, timedelta

import pytest

from lassy.protocol import JobEnvelope, sign_bytes


SECRET = "a" * 32


def signed_job(**updates: object) -> JobEnvelope:
    now = datetime.now(UTC)
    data = {
        "id": "job_12345678",
        "kind": "repo_status",
        "workspace": "lassy",
        "prompt": None,
        "issued_at": now,
        "expires_at": now + timedelta(minutes=5),
        "nonce": "nonce-1234567890abcdef",
        "signature": "0" * 64,
        **updates,
    }
    unsigned = JobEnvelope.model_validate(data)
    signature = sign_bytes(unsigned.signing_payload(), SECRET)
    return unsigned.model_copy(update={"signature": signature})


def test_valid_signature_is_accepted() -> None:
    job = signed_job()
    job.verify(SECRET)


def test_tampered_job_is_rejected() -> None:
    job = signed_job().model_copy(update={"workspace": "other"})
    with pytest.raises(ValueError, match="signature"):
        job.verify(SECRET)


def test_expired_job_is_rejected() -> None:
    now = datetime.now(UTC)
    job = signed_job(issued_at=now - timedelta(minutes=2), expires_at=now - timedelta(minutes=1))
    with pytest.raises(ValueError, match="expired"):
        job.verify(SECRET, now=now)


def test_small_control_plane_clock_skew_is_accepted() -> None:
    now = datetime.now(UTC)
    job = signed_job(issued_at=now + timedelta(seconds=2), expires_at=now + timedelta(minutes=5))
    job.verify(SECRET, now=now)


def test_non_health_job_requires_workspace() -> None:
    job = signed_job(workspace=None)
    with pytest.raises(ValueError, match="registered workspace"):
        job.verify(SECRET)


def test_job_envelope_signing_payload_preserves_legacy_vector_when_attempts_none() -> None:
    from lassy.protocol import canonical_json

    legacy_secret = "runner-test-secret-32-characters-long"
    job = JobEnvelope.model_validate(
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
    assert job.attempts is None
    assert b"attempts" not in job.signing_payload()
    assert job.signing_payload() == canonical_json(
        {
            "expires_at": "2026-08-26T20:05:00.123000Z",
            "id": "job_12345678",
            "issued_at": "2026-08-26T20:00:00.123000Z",
            "kind": "health",
            "nonce": "1234567890123456",
            "prompt": None,
            "workspace": None,
        }
    )
    job.verify(legacy_secret, now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC))


def test_job_envelope_signs_and_verifies_attempts_when_present() -> None:
    from pydantic import ValidationError

    shared_secret = "runner-test-secret-32-characters-long"
    job = JobEnvelope.model_validate(
        {
            "attempts": 2,
            "expires_at": "2026-08-26T20:05:00.123000Z",
            "id": "job_12345678",
            "issued_at": "2026-08-26T20:00:00.123000Z",
            "kind": "health",
            "nonce": "1234567890123456",
            "prompt": None,
            "workspace": None,
            "signature": "b3b318a20342ec46accedf302f68bfbdbb91c3043db9f7c3932d640c34f1d0e9",
        }
    )
    assert job.attempts == 2
    assert b'"attempts":2' in job.signing_payload()
    job.verify(shared_secret, now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC))

    tampered = job.model_copy(update={"attempts": 1})
    with pytest.raises(ValueError, match="signature"):
        tampered.verify(shared_secret, now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC))

    for bad in (0, -1, True, "2", 1.5):
        with pytest.raises(ValidationError):
            signed_job(attempts=bad)


def test_job_result_attempt_signing_and_wire_payload() -> None:
    from pydantic import ValidationError

    from lassy.protocol import JobResult, canonical_json

    shared_secret = "runner-test-secret-32-characters-long"
    started = datetime(2026, 8, 26, 20, 0, 0, 123000, tzinfo=UTC)
    finished = datetime(2026, 8, 26, 20, 0, 1, 123000, tzinfo=UTC)

    without_attempt = JobResult(
        job_id="job_12345678",
        runner_id="bigg-rigg",
        status="succeeded",
        started_at=started,
        finished_at=finished,
        exit_code=0,
        output="ok",
    ).signed(shared_secret)
    assert without_attempt.attempt is None
    assert b"attempt" not in without_attempt.signing_payload()
    wire_no_attempt = without_attempt.wire_payload()
    assert "attempt" not in wire_no_attempt
    unsigned_no_attempt = {k: v for k, v in wire_no_attempt.items() if k != "signature"}
    assert sign_bytes(canonical_json(unsigned_no_attempt), shared_secret) == wire_no_attempt["signature"]

    with_attempt = JobResult(
        job_id="job_12345678",
        runner_id="bigg-rigg",
        status="succeeded",
        started_at=started,
        finished_at=finished,
        exit_code=0,
        output="ok",
        attempt=2,
    ).signed(shared_secret)
    assert with_attempt.attempt == 2
    assert with_attempt.signature == "ad223934d0e99150072e975fb817c5417cba113d09c8ea8d6d207bedc349a5af"
    wire_with_attempt = with_attempt.wire_payload()
    assert wire_with_attempt["attempt"] == 2
    unsigned_with_attempt = {k: v for k, v in wire_with_attempt.items() if k != "signature"}
    assert (
        sign_bytes(canonical_json(unsigned_with_attempt), shared_secret)
        == wire_with_attempt["signature"]
    )

    for bad in (0, -1, True, "2", 1.5):
        with pytest.raises(ValidationError):
            JobResult(
                job_id="job_12345678",
                runner_id="bigg-rigg",
                status="succeeded",
                started_at=started,
                finished_at=finished,
                output="ok",
                attempt=bad,  # type: ignore[arg-type]
            )
