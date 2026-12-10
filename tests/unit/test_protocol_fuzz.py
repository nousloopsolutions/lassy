from __future__ import annotations

import hmac
import json
import random
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from lassy.protocol import JobEnvelope, JobKind, JobResult, canonical_json, sign_bytes
from lassy.runner import Runner

SEED = 0x5EED1147
SECRET = "runner-test-secret-32-characters-long"
ALT_SECRET = "other--test-secret-32-characters-long"
FIXED_NOW = datetime(2026, 8, 26, 20, 1, 0, 123000, tzinfo=UTC)
JOB_KINDS: tuple[JobKind, ...] = (
    "health",
    "repo_status",
    "repo_test",
    "repo_lint",
    "opencode_review",
)
RESULT_STATUSES: tuple[str, ...] = ("succeeded", "failed", "rejected")


def _utf16_sort_key(key: str) -> bytes:
    return key.encode("utf-16-be")


def js_canonical_json(value: Any) -> str:
    """Reference implementation matching cloudflare/lassy-control/src/index.ts canonicalJson."""
    if isinstance(value, list):
        return "[" + ",".join(js_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda pair: _utf16_sort_key(str(pair[0])))
        parts = [f"{json.dumps(str(k), ensure_ascii=False)}:{js_canonical_json(v)}" for k, v in items]
        return "{" + ",".join(parts) + "}"
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return "null"
    if isinstance(value, float) and value == 0.0:
        return "0"
    return json.dumps(value, ensure_ascii=False)


def js_iso_micros(dt: datetime) -> str:
    """Reference implementation matching cloudflare/lassy-control/src/index.ts isoMicros."""
    utc_dt = dt.astimezone(UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}000Z"


def js_sign_object(value: Any, secret: str) -> str:
    """Reference implementation matching cloudflare/lassy-control/src/index.ts signObject."""
    if len(secret.encode("utf-16-le")) // 2 < 32:
        raise ValueError("runner secret is too short")
    return hmac.new(
        secret.encode("utf-8"),
        js_canonical_json(value).encode("utf-8"),
        "sha256",
    ).hexdigest()


def _rand_token(rng: random.Random, alphabet: str, min_len: int, max_len: int) -> str:
    length = rng.randint(min_len, max_len)
    return "".join(rng.choice(alphabet) for _ in range(length))


def _make_envelope_dict(
    *,
    kind: JobKind = "repo_status",
    job_id: str = "job_12345678abcd",
    workspace: str | None = "lassy",
    prompt: str | None = None,
    issued_at: datetime | str | None = None,
    expires_at: datetime | str | None = None,
    nonce: str = "nonce-1234567890abcdef",
    secret: str = SECRET,
) -> dict[str, Any]:
    if kind == "health":
        workspace = None
        prompt = None
    elif kind == "opencode_review" and prompt is None:
        prompt = "Review diff for safety invariants."
    elif kind != "opencode_review":
        prompt = None

    iss = issued_at if issued_at is not None else FIXED_NOW - timedelta(seconds=30)
    exp = expires_at if expires_at is not None else FIXED_NOW + timedelta(minutes=4)
    unsigned = JobEnvelope(
        id=job_id,
        kind=kind,
        workspace=workspace,
        prompt=prompt,
        issued_at=iss,
        expires_at=exp,
        nonce=nonce,
        signature="0" * 64,
    )
    sig = sign_bytes(unsigned.signing_payload(), secret)
    signed = unsigned.model_copy(update={"signature": sig})
    return signed.model_dump(mode="json")


def _make_result_dict(
    *,
    job_id: str = "job_12345678abcd",
    runner_id: str = "bigg-rigg",
    status: str = "succeeded",
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    exit_code: int | None = 0,
    output: str = "32 passed in 0.42s",
    output_truncated: bool = False,
    secret: str = SECRET,
) -> dict[str, Any]:
    start = started_at or (FIXED_NOW - timedelta(seconds=2))
    finish = finished_at or (FIXED_NOW - timedelta(seconds=1))
    result = JobResult(
        job_id=job_id,
        runner_id=runner_id,
        status=status,  # type: ignore[arg-type]
        started_at=start,
        finished_at=finish,
        exit_code=exit_code,
        output=output,
        output_truncated=output_truncated,
    ).signed(secret)
    return result.model_dump(mode="json")


def _flip_case(text: str, rng: random.Random) -> str:
    letters = [idx for idx, ch in enumerate(text) if ch.isalpha()]
    if not letters:
        return text
    idx = rng.choice(letters)
    ch = text[idx]
    swapped = ch.lower() if ch.isupper() else ch.upper()
    return text[:idx] + swapped + text[idx + 1 :]


def _flip_bit_in_str(text: str, idx: int, bit: int = 1) -> str:
    raw = bytearray(text.encode("utf-8"))
    raw[idx] ^= bit
    try:
        mutated = raw.decode("utf-8")
    except UnicodeDecodeError:
        mutated = text[:idx] + chr(ord(text[idx]) ^ bit) + text[idx + 1 :]
    if mutated == text:
        return text + "x"
    return mutated


def _verify_result_dict(data: dict[str, Any], secret: str) -> None:
    model = JobResult.model_validate(data)
    expected = sign_bytes(model.signing_payload(), secret)
    if not hmac.compare_digest(model.signature, expected):
        raise ValueError("result signature is invalid")


def _make_runner(
    tmp_path: Path,
    handler: httpx.MockTransport,
    *,
    secret: str = SECRET,
    runner_id: str = "bigg-rigg",
) -> Runner:
    workspaces = tmp_path / "workspaces.yaml"
    workspaces.write_text("workspaces: {}\n", encoding="utf-8")
    return Runner(
        control_url="https://control.example.com",
        runner_id=runner_id,
        secret=secret,
        workspace_config=workspaces,
        data_dir=tmp_path / "data",
        client=httpx.Client(transport=handler),
    )


# ---------------------------------------------------------------------------
# 1. Worker HMAC vector & JS canonicalJson / isoMicros parity
# ---------------------------------------------------------------------------


def test_worker_hmac_golden_vector_matches_python() -> None:
    envelope = {
        "expires_at": "2026-08-26T20:05:00.123000Z",
        "id": "job_12345678",
        "issued_at": "2026-08-26T20:00:00.123000Z",
        "kind": "health",
        "nonce": "1234567890123456",
        "prompt": None,
        "workspace": None,
    }
    expected_sig = "c29ab8eb36768f855b64f52ddae776ba5b4e4a6b89c9ee26259aaa3ab5540839"
    assert js_sign_object(envelope, SECRET) == expected_sig
    model = JobEnvelope.model_validate({**envelope, "signature": expected_sig})
    assert sign_bytes(model.signing_payload(), SECRET) == expected_sig
    model.verify(SECRET, now=datetime(2026, 8, 26, 20, 1, 0, tzinfo=UTC))


def test_js_iso_micros_nonzero_ms_parity_fuzz() -> None:
    rng = random.Random(SEED)
    id_alpha = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    ascii_alpha = id_alpha + " .,:/!?[](){}"
    for i in range(100):
        kind = JOB_KINDS[i % len(JOB_KINDS)]
        ms = rng.randint(1, 999)
        issued = datetime(2026, 8, 26, 20, 0, rng.randint(0, 59), ms * 1000, tzinfo=UTC)
        expires = issued + timedelta(minutes=5)
        raw_env = {
            "id": _rand_token(rng, id_alpha, 8, 40),
            "kind": kind,
            "workspace": None if kind == "health" else _rand_token(rng, id_alpha, 1, 32),
            "prompt": _rand_token(rng, ascii_alpha, 1, 120) if kind == "opencode_review" else None,
            "issued_at": js_iso_micros(issued),
            "expires_at": js_iso_micros(expires),
            "nonce": _rand_token(rng, id_alpha, 16, 64),
        }
        worker_sig = js_sign_object(raw_env, SECRET)
        parsed = JobEnvelope.model_validate({**raw_env, "signature": worker_sig})
        parsed.verify(SECRET, now=issued + timedelta(seconds=10))

        raw_res = _make_result_dict(
            job_id=raw_env["id"],
            status=RESULT_STATUSES[i % len(RESULT_STATUSES)],
            started_at=issued,
            finished_at=issued + timedelta(seconds=1),
            output=_rand_token(rng, ascii_alpha, 0, 200),
            output_truncated=bool(i % 2),
        )
        res_sig = raw_res.pop("signature")
        assert res_sig == js_sign_object(raw_res, SECRET)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: JobEnvelope.signing_payload omits .000000 on whole-second timestamps, "
        "rejecting valid Worker isoMicros() signatures"
    ),
)
def test_p1_worker_iso_micros_whole_second_boundary() -> None:
    issued = datetime(2026, 8, 26, 20, 0, 0, 0, tzinfo=UTC)
    expires = datetime(2026, 8, 26, 20, 5, 0, 0, tzinfo=UTC)
    raw_env = {
        "id": "job_12345678",
        "kind": "health",
        "workspace": None,
        "prompt": None,
        "issued_at": js_iso_micros(issued),  # 2026-08-26T20:00:00.000000Z
        "expires_at": js_iso_micros(expires),  # 2026-08-26T20:05:00.000000Z
        "nonce": "1234567890123456",
    }
    worker_sig = js_sign_object(raw_env, SECRET)
    assert worker_sig == "29f2e43c594a2d4e846298e1dddfe952f8af95a6a1729a695d9451ede0bf7f0b"
    model = JobEnvelope.model_validate({**raw_env, "signature": worker_sig})
    model.verify(SECRET, now=issued + timedelta(seconds=10))


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: canonical_json uses ensure_ascii=True, breaking Worker canonicalJson() "
        "UTF-8 parity and rejecting valid non-ASCII JobEnvelope signatures"
    ),
)
def test_p1_unicode_envelope_parity_with_worker() -> None:
    raw_env = {
        "id": "job_12345678",
        "kind": "opencode_review",
        "workspace": "lassy",
        "prompt": "café € 日本語 🚀",
        "issued_at": "2026-08-26T20:00:00.123000Z",
        "expires_at": "2026-08-26T20:05:00.123000Z",
        "nonce": "1234567890123456",
    }
    worker_sig = js_sign_object(raw_env, SECRET)
    assert worker_sig == "8c2236cf8bb1038bd8b8f0bdad965b3fb64c07e20a9af2608563b2e3124e175a"
    model = JobEnvelope.model_validate({**raw_env, "signature": worker_sig})
    model.verify(SECRET, now=FIXED_NOW)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: canonical_json uses ensure_ascii=True, producing JobResult signatures "
        "rejected by Worker verifyObject() on non-ASCII output"
    ),
)
def test_p1_unicode_result_parity_with_worker() -> None:
    raw_res = {
        "job_id": "job_12345678",
        "runner_id": "bigg-rigg",
        "status": "succeeded",
        "started_at": "2026-08-26T20:00:00.123000Z",
        "finished_at": "2026-08-26T20:00:01.123000Z",
        "exit_code": 0,
        "output": "✓ passed — café 🚀",
        "output_truncated": False,
    }
    worker_sig = js_sign_object(raw_res, SECRET)
    assert worker_sig == "bc69eb5b9cc7b6fa99b15f1dd2c9546db03d4c8adea20fc251958c729e3f5952"
    py_signed = JobResult.model_validate(raw_res).signed(SECRET)
    assert py_signed.signature == worker_sig


@pytest.mark.xfail(
    strict=True,
    reason="P1: canonical_json uses allow_nan=True and emits non-standard JSON NaN/Infinity tokens",
)
def test_p1_canonical_json_rejects_nan_infinity() -> None:
    with pytest.raises((ValueError, TypeError)):
        canonical_json({"x": float("nan"), "y": float("inf")})


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: canonical_json sorts keys by Python codepoint instead of JS UTF-16 "
        "code units for astral vs U+FFFF keys"
    ),
)
def test_p1_canonical_json_utf16_key_order_parity() -> None:
    assert canonical_json({"\uffff": 1, "🚀": 2}).decode("utf-8") == js_canonical_json(
        {"\uffff": 1, "🚀": 2}
    )


# ---------------------------------------------------------------------------
# 2. Single-field tampering on signed JobEnvelope (all 8 fields)
# ---------------------------------------------------------------------------


def test_envelope_single_field_bit_flips_rejected() -> None:
    rng = random.Random(SEED)
    for trial in range(120):
        kind = JOB_KINDS[trial % len(JOB_KINDS)]
        base = _make_envelope_dict(kind=kind)
        for field in (
            "id",
            "kind",
            "workspace",
            "prompt",
            "issued_at",
            "expires_at",
            "nonce",
            "signature",
        ):
            mutated = dict(base)
            val = mutated[field]
            if val is None:
                mutated[field] = "tampered_value_1" if field != "prompt" else "tampered prompt"
            else:
                sval = str(val)
                if field in ("issued_at", "expires_at"):
                    digit_positions = [i for i, ch in enumerate(sval) if ch.isdigit()]
                    pos = rng.choice(digit_positions)
                    new_digit = str((int(sval[pos]) ^ 1) % 10)
                    if new_digit == sval[pos]:
                        new_digit = str((int(sval[pos]) + 1) % 10)
                    mutated[field] = sval[:pos] + new_digit + sval[pos + 1 :]
                else:
                    pos = rng.randrange(len(sval))
                    mutated[field] = _flip_bit_in_str(sval, pos, 1 << rng.randint(0, 6))
            with pytest.raises((ValidationError, ValueError)):
                env = JobEnvelope.model_validate(mutated)
                env.verify(SECRET, now=FIXED_NOW)


def test_envelope_single_field_mutations_rejected() -> None:
    rng = random.Random(SEED + 1)
    id_alpha = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    for trial in range(100):
        kind = JOB_KINDS[trial % len(JOB_KINDS)]
        base = _make_envelope_dict(kind=kind)
        mutations: dict[str, Any] = {
            "id": _rand_token(rng, id_alpha, 8, 30),
            "kind": rng.choice([k for k in JOB_KINDS if k != kind]),
            "workspace": "other_ws" if base["workspace"] is None else _rand_token(rng, id_alpha, 1, 20),
            "prompt": "injected prompt" if base["prompt"] is None else base["prompt"] + "!",
            "issued_at": (FIXED_NOW - timedelta(seconds=rng.randint(1, 29)))
            .isoformat()
            .replace("+00:00", "Z"),
            "expires_at": (FIXED_NOW + timedelta(minutes=rng.randint(1, 4)))
            .isoformat()
            .replace("+00:00", "Z"),
            "nonce": _rand_token(rng, id_alpha, 16, 40),
            "signature": f"{rng.randrange(16**64):064x}",
        }
        for field, new_val in mutations.items():
            if new_val == base[field]:
                continue
            tampered = {**base, field: new_val}
            with pytest.raises((ValidationError, ValueError)):
                env = JobEnvelope.model_validate(tampered)
                env.verify(SECRET, now=FIXED_NOW)


def test_envelope_case_flips_rejected() -> None:
    rng = random.Random(SEED + 2)
    for kind in JOB_KINDS:
        base = _make_envelope_dict(kind=kind)
        for field in ("id", "kind", "workspace", "prompt", "nonce", "signature"):
            val = base[field]
            if not isinstance(val, str):
                continue
            flipped = _flip_case(val, rng)
            if flipped == val:
                flipped = val.upper() if val != val.upper() else val.lower()
            if flipped == val:
                continue
            tampered = {**base, field: flipped}
            with pytest.raises((ValidationError, ValueError)):
                env = JobEnvelope.model_validate(tampered)
                env.verify(SECRET, now=FIXED_NOW)


def test_envelope_type_swaps_non_datetime_rejected() -> None:
    type_pool: list[Any] = [123, 1.5, True, False, None, ["x"], {"k": "v"}]
    for kind in JOB_KINDS:
        base = _make_envelope_dict(kind=kind)
        for field in ("id", "kind", "workspace", "prompt", "nonce", "signature"):
            for swap in type_pool:
                if swap is None and base[field] is None:
                    continue
                tampered = {**base, field: swap}
                with pytest.raises((ValidationError, ValueError)):
                    env = JobEnvelope.model_validate(tampered)
                    env.verify(SECRET, now=FIXED_NOW)


def test_envelope_required_field_removals_and_nonnull_optionals_rejected() -> None:
    base = _make_envelope_dict(kind="opencode_review", workspace="lassy", prompt="audit code")
    for field in tuple(base.keys()):
        tampered = {k: v for k, v in base.items() if k != field}
        with pytest.raises((ValidationError, ValueError)):
            env = JobEnvelope.model_validate(tampered)
            env.verify(SECRET, now=FIXED_NOW)


def test_envelope_extra_keys_rejected() -> None:
    rng = random.Random(SEED + 3)
    base = _make_envelope_dict()
    adversarial_keys = ["admin", "__proto__", "constructor", "runner_id", "command", "cwd"]
    for i in range(50):
        key = (
            adversarial_keys[i]
            if i < len(adversarial_keys)
            else _rand_token(rng, "abcdefghij", 3, 12)
        )
        if key in base:
            continue
        tampered = {**base, key: rng.choice([True, "evil", 1, None, {}])}
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate(tampered)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: JobEnvelope validates and coerces timestamps/defaults before signing_payload(), "
        "accepting float epochs, lowercase t/z, offset rewrites, and omitted null keys"
    ),
)
@pytest.mark.parametrize(
    "mutation",
    ["float_issued_at", "lowercase_t_z", "offset_plus_0200", "omit_null_workspace", "omit_null_prompt"],
)
def test_p1_envelope_accepts_coerced_timestamps_case_flips_and_omitted_null_keys(
    mutation: str,
) -> None:
    dt_iss = datetime(2026, 8, 26, 20, 0, 0, 500000, tzinfo=UTC)
    dt_exp = datetime(2026, 8, 26, 20, 5, 0, 500000, tzinfo=UTC)
    base = _make_envelope_dict(kind="health", issued_at=dt_iss, expires_at=dt_exp)
    if mutation == "float_issued_at":
        variant = {**base, "issued_at": dt_iss.timestamp()}
    elif mutation == "lowercase_t_z":
        variant = {**base, "issued_at": str(base["issued_at"]).replace("T", "t").replace("Z", "z")}
    elif mutation == "offset_plus_0200":
        variant = {
            **base,
            "issued_at": dt_iss.astimezone(timezone(timedelta(hours=2))).isoformat(),
        }
    elif mutation == "omit_null_workspace":
        variant = {k: v for k, v in base.items() if k != "workspace"}
    else:
        variant = {k: v for k, v in base.items() if k != "prompt"}

    with pytest.raises((ValidationError, ValueError)):
        env = JobEnvelope.model_validate(variant)
        env.verify(SECRET, now=dt_iss + timedelta(seconds=30))


# ---------------------------------------------------------------------------
# 3. Single-field tampering on signed JobResult (all 9 fields)
# ---------------------------------------------------------------------------


def test_result_single_field_tampering_breaks_signature_and_extra_keys_rejected() -> None:
    rng = random.Random(SEED + 4)
    fields = (
        "job_id",
        "runner_id",
        "status",
        "started_at",
        "finished_at",
        "exit_code",
        "output",
        "output_truncated",
        "signature",
    )
    for trial in range(80):
        status = RESULT_STATUSES[trial % len(RESULT_STATUSES)]
        base = _make_result_dict(
            status=status,
            exit_code=0 if status == "succeeded" else (1 if status == "failed" else None),
            output_truncated=bool(trial % 2),
        )
        for field in fields:
            mutated = dict(base)
            if field == "exit_code":
                mutated[field] = 42 if base[field] != 42 else 7
            elif field == "output_truncated":
                mutated[field] = not bool(base[field])
            elif field == "status":
                mutated[field] = rng.choice([s for s in RESULT_STATUSES if s != status])
            elif field in ("started_at", "finished_at"):
                sval = str(base[field])
                pos = rng.choice([i for i, c in enumerate(sval) if c.isdigit()])
                new_digit = str((int(sval[pos]) + 1) % 10)
                mutated[field] = sval[:pos] + new_digit + sval[pos + 1 :]
            else:
                sval = str(base[field])
                if trial % 3 == 0:
                    mutated[field] = _flip_case(sval, rng)
                    if mutated[field] == sval:
                        mutated[field] = sval + "X"
                else:
                    mutated[field] = _flip_bit_in_str(sval, rng.randrange(len(sval)), 1)
            with pytest.raises((ValidationError, ValueError)):
                _verify_result_dict(mutated, SECRET)

        extra = {**base, f"extra_{trial}": "tamper"}
        with pytest.raises(ValidationError):
            JobResult.model_validate(extra)


def test_result_field_removals_and_incompatible_type_swaps_rejected() -> None:
    base = _make_result_dict(exit_code=0, output_truncated=True)
    # Removing any required field or non-default optional field must fail validation or signature
    for field in ("job_id", "runner_id", "status", "started_at", "finished_at", "output", "exit_code", "output_truncated", "signature"):
        tampered = {k: v for k, v in base.items() if k != field}
        with pytest.raises((ValidationError, ValueError)):
            _verify_result_dict(tampered, SECRET)

    # Incompatible type swaps on JobResult fields must fail validation or signature
    bad_swaps: dict[str, list[Any]] = {
        "job_id": [123, True, None, [], {}],
        "runner_id": [123, False, None, [], {}],
        "status": [123, True, None, [], {}, "unknown_status"],
        "started_at": [None, [], {}, "not-a-date"],
        "finished_at": [None, [], {}, "not-a-date"],
        "exit_code": ["abc", [], {}],
        "output": [123, True, None, [], {}],
        "output_truncated": ["not-a-bool", [], {}],
        "signature": [123, True, None, [], {}],
    }
    for field, swaps in bad_swaps.items():
        for swap in swaps:
            tampered = {**base, field: swap}
            with pytest.raises((ValidationError, ValueError)):
                _verify_result_dict(tampered, SECRET)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: JobResult coerces type-swapped fields and omitted defaults before signing_payload(), "
        "preserving valid HMAC on mutated JSON"
    ),
)
@pytest.mark.parametrize(
    "mutation",
    ["exit_code_str", "exit_code_bool", "truncated_str", "truncated_int", "omit_truncated"],
)
def test_p1_result_accepts_coerced_types_and_omitted_defaults_preserving_signature(
    mutation: str,
) -> None:
    base = _make_result_dict(exit_code=0, output_truncated=False)
    if mutation == "exit_code_str":
        variant = {**base, "exit_code": "0"}
    elif mutation == "exit_code_bool":
        variant = {**base, "exit_code": False}
    elif mutation == "truncated_str":
        variant = {**base, "output_truncated": "false"}
    elif mutation == "truncated_int":
        variant = {**base, "output_truncated": 0}
    else:
        variant = {k: v for k, v in base.items() if k != "output_truncated"}

    with pytest.raises((ValidationError, ValueError)):
        _verify_result_dict(variant, SECRET)


@pytest.mark.xfail(
    strict=True,
    reason="P1: JobResult provides signed() and signing_payload() but lacks a verify() method",
)
def test_p1_result_missing_verify_method() -> None:
    assert hasattr(JobResult, "verify"), "JobResult has no verify() method"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: JobResult accepts empty job_id/runner_id, unsigned/malformed signatures, "
        "naive datetimes, finished_at < started_at, and >32000 UTF-8 bytes"
    ),
)
@pytest.mark.parametrize(
    "field_updates",
    [
        {"job_id": ""},
        {"runner_id": ""},
        {"signature": ""},
        {"signature": "not-a-64-char-hex-sig"},
        {"started_at": "2026-08-26T20:00:00"},
        {"finished_at": "2026-08-26T19:00:00+00:00"},
        {"output": "🚀" * 32000},
    ],
)
def test_p1_result_accepts_invalid_structure_and_byte_overflow(
    field_updates: dict[str, Any],
) -> None:
    base = _make_result_dict()
    bad = {**base, **field_updates}
    with pytest.raises(ValidationError):
        JobResult.model_validate(bad)


# ---------------------------------------------------------------------------
# 4. Truncation fuzzing
# ---------------------------------------------------------------------------


def test_truncation_fuzzing() -> None:
    rng = random.Random(SEED + 5)
    base_env = _make_envelope_dict(
        kind="opencode_review",
        job_id="job_1234567890abcdef",
        workspace="lassy-main-ws",
        prompt="Inspect protocol boundary thoroughly",
        nonce="nonce_1234567890abcdef1234567890",
    )

    # Signature truncation (0..63) and overlength (65..128)
    for cut in list(range(0, 64, 3)) + [63, 65, 128]:
        sig = (
            base_env["signature"][:cut]
            if cut <= 64
            else base_env["signature"] + "0" * (cut - 64)
        )
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate({**base_env, "signature": sig})

    # Signing payload byte truncation (JobEnvelope & JobResult)
    env_model = JobEnvelope.model_validate(base_env)
    env_payload = env_model.signing_payload()
    for cut in [0, 1, len(env_payload) // 2, len(env_payload) - 1]:
        assert not hmac.compare_digest(sign_bytes(env_payload[:cut], SECRET), env_model.signature)

    res_dict = _make_result_dict(output="detailed verification output")
    res_model = JobResult.model_validate(res_dict)
    res_payload = res_model.signing_payload()
    for cut in [0, 1, len(res_payload) // 2, len(res_payload) - 1]:
        assert not hmac.compare_digest(sign_bytes(res_payload[:cut], SECRET), res_model.signature)

    # Raw JSON truncation
    raw_env_json = json.dumps(base_env)
    raw_res_json = json.dumps(res_dict)
    env_cuts = sorted({0, 1, 5, len(raw_env_json) - 1, *[rng.randrange(1, len(raw_env_json)) for _ in range(40)]})
    for cut in env_cuts:
        with pytest.raises((ValidationError, json.JSONDecodeError)):
            JobEnvelope.model_validate_json(raw_env_json[:cut])
    res_cuts = sorted({0, 1, 5, len(raw_res_json) - 1, *[rng.randrange(1, len(raw_res_json)) for _ in range(40)]})
    for cut in res_cuts:
        with pytest.raises((ValidationError, json.JSONDecodeError)):
            JobResult.model_validate_json(raw_res_json[:cut])

    # Nonce truncation: <16 fails schema, >=16 truncated signed nonce fails signature
    for cut in [0, 1, 8, 15]:
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate({**base_env, "nonce": base_env["nonce"][:cut]})
    for cut in [16, 20, len(base_env["nonce"]) - 1]:
        with pytest.raises(ValueError, match="signature"):
            JobEnvelope.model_validate({**base_env, "nonce": base_env["nonce"][:cut]}).verify(
                SECRET, now=FIXED_NOW
            )

    # ID truncation: <8 fails schema, >=8 truncated signed ID fails signature
    for cut in [0, 1, 7]:
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate({**base_env, "id": base_env["id"][:cut]})
    for cut in [8, 12, len(base_env["id"]) - 1]:
        with pytest.raises(ValueError, match="signature"):
            JobEnvelope.model_validate({**base_env, "id": base_env["id"][:cut]}).verify(
                SECRET, now=FIXED_NOW
            )

    # Workspace & prompt truncation
    with pytest.raises(ValidationError):
        JobEnvelope.model_validate({**base_env, "workspace": ""})
    with pytest.raises(ValueError, match="signature"):
        JobEnvelope.model_validate({**base_env, "workspace": base_env["workspace"][:5]}).verify(
            SECRET, now=FIXED_NOW
        )
    with pytest.raises(ValueError, match="signature"):
        JobEnvelope.model_validate({**base_env, "prompt": base_env["prompt"][:5]}).verify(
            SECRET, now=FIXED_NOW
        )


# ---------------------------------------------------------------------------
# 5. Reordered keys (valid signatures preserved, value edits rejected)
# ---------------------------------------------------------------------------


def test_reordered_keys_preserve_signatures_and_edits_reject() -> None:
    rng = random.Random(SEED + 6)
    for trial in range(50):
        kind = JOB_KINDS[trial % len(JOB_KINDS)]
        env_dict = _make_envelope_dict(kind=kind)
        keys = list(env_dict.keys())
        rng.shuffle(keys)
        reordered_env_json = json.dumps({k: env_dict[k] for k in keys})
        env_model = JobEnvelope.model_validate_json(reordered_env_json)
        env_model.verify(SECRET, now=FIXED_NOW)

        edited = {k: env_dict[k] for k in keys}
        edited["nonce"] = edited["nonce"][:-1] + ("a" if edited["nonce"][-1] != "a" else "b")
        with pytest.raises(ValueError, match="signature"):
            JobEnvelope.model_validate_json(json.dumps(edited)).verify(SECRET, now=FIXED_NOW)

        res_dict = _make_result_dict(status=RESULT_STATUSES[trial % len(RESULT_STATUSES)])
        rkeys = list(res_dict.keys())
        rng.shuffle(rkeys)
        reordered_res_json = json.dumps({k: res_dict[k] for k in rkeys})
        res_model = JobResult.model_validate_json(reordered_res_json)
        assert hmac.compare_digest(
            res_model.signature, sign_bytes(res_model.signing_payload(), SECRET)
        )

        redited = {k: res_dict[k] for k in rkeys}
        redited["output"] = str(redited["output"]) + "!"
        with pytest.raises(ValueError, match="signature"):
            _verify_result_dict(json.loads(json.dumps(redited)), SECRET)

    # Nested canonical_json permutation invariance
    for _ in range(50):
        pairs = [(f"k{i}", {"b": i, "a": [1, {"z": i, "m": True}]}) for i in range(6)]
        d1 = dict(pairs)
        shuffled = list(pairs)
        rng.shuffle(shuffled)
        d2 = {k: (dict(reversed(list(v.items()))) if isinstance(v, dict) else v) for k, v in shuffled}
        assert canonical_json(d1) == canonical_json(d2)


# ---------------------------------------------------------------------------
# 6. Unicode edge cases and huge values / boundaries
# ---------------------------------------------------------------------------


def test_unicode_and_boundary_fuzzing() -> None:
    # Lone surrogates must be rejected by model validation and fail UTF-8 encoding in canonical_json
    base_json = json.dumps(_make_envelope_dict(kind="opencode_review", workspace="lassy", prompt="ok"))
    surrogate_json = base_json.replace('"prompt": "ok"', '"prompt": "\\ud800"').replace(
        '"prompt":"ok"', '"prompt":"\\ud800"'
    )
    with pytest.raises(ValidationError):
        JobEnvelope.model_validate_json(surrogate_json)
    for bad_str in ("\ud800", "\udfff", "prefix\ud800suffix"):
        # Model validation rejects lone surrogates directly
        with pytest.raises(ValidationError):
            JobEnvelope(
                id="job_12345678",
                kind="opencode_review",
                workspace="lassy",
                prompt=bad_str,
                issued_at=FIXED_NOW - timedelta(seconds=10),
                expires_at=FIXED_NOW + timedelta(minutes=5),
                nonce="1234567890123456",
                signature="0" * 64,
            )
        with pytest.raises(ValidationError):
            JobResult.model_validate({**_make_result_dict(), "output": bad_str})

    # Self-signed Python Unicode preservation (NFC vs NFD, ZWJ, RTL, ANSI)
    nfc = "caf\u00e9"
    nfd = "cafe\u0301"
    for prompt_val in (nfc, nfd, "a\u200db", "\u202ereverse", "\x1b[31mred\x1b[0m", "日本語🚀"):
        signed = _make_envelope_dict(kind="opencode_review", workspace="lassy", prompt=prompt_val)
        JobEnvelope.model_validate(signed).verify(SECRET, now=FIXED_NOW)
    signed_nfc = _make_envelope_dict(kind="opencode_review", workspace="lassy", prompt=nfc)
    with pytest.raises(ValueError, match="signature"):
        JobEnvelope.model_validate({**signed_nfc, "prompt": nfd}).verify(SECRET, now=FIXED_NOW)

    # Exact length boundaries
    for bad_id in ("a" * 7, "a" * 81, "job_1234\n", "job 1234", "../job1234", "job/12345"):
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate(_make_envelope_dict(job_id=bad_id))
    for ok_id in ("a" * 8, "a" * 80):
        JobEnvelope.model_validate(_make_envelope_dict(job_id=ok_id)).verify(SECRET, now=FIXED_NOW)

    for bad_ws in ("", "w" * 65, "ws\n", "ws/sub", ".."):
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate(_make_envelope_dict(workspace=bad_ws))
    for ok_ws in ("w", "w" * 64):
        JobEnvelope.model_validate(_make_envelope_dict(workspace=ok_ws)).verify(SECRET, now=FIXED_NOW)

    for bad_prompt in ("p" * 4001, "p" * 50_000):
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate(
                _make_envelope_dict(kind="opencode_review", workspace="lassy", prompt=bad_prompt)
            )
    for ok_prompt in ("p", "p" * 4000):
        JobEnvelope.model_validate(
            _make_envelope_dict(kind="opencode_review", workspace="lassy", prompt=ok_prompt)
        ).verify(SECRET, now=FIXED_NOW)

    for bad_nonce in ("n" * 15, "n" * 129):
        with pytest.raises(ValidationError):
            JobEnvelope.model_validate(_make_envelope_dict(nonce=bad_nonce))
    for ok_nonce in ("n" * 16, "n" * 128):
        JobEnvelope.model_validate(_make_envelope_dict(nonce=ok_nonce)).verify(SECRET, now=FIXED_NOW)

    # JobResult output boundaries
    _verify_result_dict(_make_result_dict(output=""), SECRET)
    _verify_result_dict(_make_result_dict(output="x" * 32000), SECRET)
    for bad_out in ("x" * 32001, "x" * 100_000):
        with pytest.raises(ValidationError):
            JobResult.model_validate({**_make_result_dict(output="ok"), "output": bad_out})

    # Secret length boundaries
    for short in ("", "s" * 31, "🚀" * 16):
        with pytest.raises(ValueError, match="32"):
            sign_bytes(b"{}", short)
    assert len(sign_bytes(b"{}", "s" * 256)) == 64


# ---------------------------------------------------------------------------
# 7. Wrong keys
# ---------------------------------------------------------------------------


def test_wrong_keys_rejected() -> None:
    rng = random.Random(SEED + 7)
    env = JobEnvelope.model_validate(_make_envelope_dict(kind="repo_test", workspace="lassy"))
    res = _make_result_dict()

    wrong_secrets = [
        ALT_SECRET,
        SECRET[:-1] + ("Z" if SECRET[-1] != "Z" else "Y"),
        SECRET + "x",
        SECRET.upper(),
        "legion-own-secret-32-characters-long!!",
    ]
    for _ in range(55):
        chars = list(SECRET)
        idx = rng.randrange(len(chars))
        chars[idx] = chr((ord(chars[idx]) ^ rng.randint(1, 31)) % 95 + 32)
        candidate = "".join(chars)
        if candidate != SECRET:
            wrong_secrets.append(candidate)

    for wrong in wrong_secrets:
        with pytest.raises(ValueError, match="signature"):
            env.verify(wrong, now=FIXED_NOW)
        with pytest.raises(ValueError, match="signature"):
            _verify_result_dict(res, wrong)

    for short in ("", "short", SECRET[:31]):
        with pytest.raises(ValueError, match="32"):
            env.verify(short, now=FIXED_NOW)


# ---------------------------------------------------------------------------
# 8. Time window, expiry & replay checks
# ---------------------------------------------------------------------------


def test_time_window_and_expiry_boundaries() -> None:
    rng = random.Random(SEED + 8)
    now = FIXED_NOW

    # Exact +30s future skew boundary
    skew_ok = JobEnvelope.model_validate(
        _make_envelope_dict(issued_at=now + timedelta(seconds=30), expires_at=now + timedelta(minutes=5))
    )
    skew_ok.verify(SECRET, now=now)

    skew_bad = JobEnvelope.model_validate(
        _make_envelope_dict(
            issued_at=now + timedelta(seconds=30, microseconds=1),
            expires_at=now + timedelta(minutes=5),
        )
    )
    with pytest.raises(ValueError, match="future"):
        skew_bad.verify(SECRET, now=now)

    # Exact expiry boundary
    exp_ok = JobEnvelope.model_validate(
        _make_envelope_dict(issued_at=now - timedelta(minutes=1), expires_at=now + timedelta(microseconds=1))
    )
    exp_ok.verify(SECRET, now=now)

    for exp_delta in (timedelta(0), -timedelta(microseconds=1), -timedelta(minutes=1)):
        exp_bad = JobEnvelope.model_validate(
            _make_envelope_dict(issued_at=now - timedelta(minutes=5), expires_at=now + exp_delta)
        )
        with pytest.raises(ValueError, match="expired"):
            exp_bad.verify(SECRET, now=now)

    # expires_at <= issued_at even when both are in future
    for bad_exp in (now + timedelta(seconds=10), now + timedelta(seconds=5)):
        bad_order = JobEnvelope.model_validate(
            _make_envelope_dict(issued_at=now + timedelta(seconds=10), expires_at=bad_exp)
        )
        with pytest.raises(ValueError, match="follow issue time"):
            bad_order.verify(SECRET, now=now)

    # Naive timestamps rejected on model
    with pytest.raises(ValidationError, match="timezone"):
        JobEnvelope.model_validate(
            _make_envelope_dict(issued_at="2026-08-26T20:00:00", expires_at="2026-08-26T20:05:00Z")
        )
    with pytest.raises(ValidationError, match="timezone"):
        JobEnvelope.model_validate(
            _make_envelope_dict(issued_at="2026-08-26T20:00:00Z", expires_at="2026-08-26T20:05:00")
        )

    # Non-UTC aware offsets normalized accurately
    ist = timezone(timedelta(hours=5, minutes=30))
    pst = timezone(timedelta(hours=-8))
    offset_env = JobEnvelope.model_validate(
        _make_envelope_dict(
            issued_at=(now - timedelta(seconds=10)).astimezone(ist),
            expires_at=(now + timedelta(minutes=2)).astimezone(pst),
        )
    )
    offset_env.verify(SECRET, now=now)

    # 100 randomized time window trials
    for _ in range(100):
        iss = now + timedelta(seconds=rng.randint(-120, 60))
        exp = now + timedelta(seconds=rng.randint(-60, 120))
        env = JobEnvelope.model_validate(_make_envelope_dict(issued_at=iss, expires_at=exp))
        should_accept = (iss <= now + timedelta(seconds=30)) and (exp > now) and (exp > iss)
        if should_accept:
            env.verify(SECRET, now=now)
        else:
            with pytest.raises(ValueError):
                env.verify(SECRET, now=now)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P1: JobEnvelope.verify accepts health+workspace, non-review+prompt, "
        "whitespace/NUL prompt/nonce, 100-year TTL, and naive now"
    ),
)
@pytest.mark.parametrize(
    "case",
    [
        "health_with_workspace",
        "non_review_with_prompt",
        "whitespace_prompt_and_nonce",
        "nul_in_prompt_and_nonce",
        "unbounded_100y_ttl",
        "naive_now",
    ],
)
def test_p1_envelope_accepts_invalid_kind_field_combos_and_time_bounds(case: str) -> None:
    now = FIXED_NOW
    if case == "health_with_workspace":
        env = JobEnvelope.model_validate(
            {**_make_envelope_dict(kind="health"), "workspace": "lassy", "signature": "0" * 64}
        )
        env = env.model_copy(update={"signature": sign_bytes(env.signing_payload(), SECRET)})
        with pytest.raises(ValueError):
            env.verify(SECRET, now=now)
    elif case == "non_review_with_prompt":
        env = JobEnvelope.model_validate(
            {
                **_make_envelope_dict(kind="repo_test", workspace="lassy"),
                "prompt": "unexpected prompt",
                "signature": "0" * 64,
            }
        )
        env = env.model_copy(update={"signature": sign_bytes(env.signing_payload(), SECRET)})
        with pytest.raises(ValueError):
            env.verify(SECRET, now=now)
    elif case == "whitespace_prompt_and_nonce":
        env = JobEnvelope.model_validate(
            _make_envelope_dict(
                kind="opencode_review", workspace="lassy", prompt="   \t\n", nonce=" " * 16
            )
        )
        with pytest.raises(ValueError):
            env.verify(SECRET, now=now)
    elif case == "nul_in_prompt_and_nonce":
        env = JobEnvelope.model_validate(
            _make_envelope_dict(
                kind="opencode_review",
                workspace="lassy",
                prompt="review\x00cmd",
                nonce="nonce\x0012345678901",
            )
        )
        with pytest.raises(ValueError):
            env.verify(SECRET, now=now)
    elif case == "unbounded_100y_ttl":
        env = JobEnvelope.model_validate(
            _make_envelope_dict(issued_at=now, expires_at=now + timedelta(days=36500))
        )
        with pytest.raises(ValueError):
            env.verify(SECRET, now=now)
    else:
        env = JobEnvelope.model_validate(
            _make_envelope_dict(issued_at=now, expires_at=now + timedelta(minutes=5))
        )
        with pytest.raises(ValueError, match="timezone"):
            env.verify(SECRET, now=datetime(2026, 8, 26, 20, 1, 0))


def test_runner_rejects_replayed_job_id(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    job = _make_envelope_dict(
        kind="health",
        job_id="job_replay_test_1",
        issued_at=now,
        expires_at=now + timedelta(minutes=5),
        nonce="nonce-replay-unique-1234",
    )
    results: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=job)
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handler))
    assert runner.run_once() is True
    assert runner.run_once() is True
    assert len(results) == 2
    assert results[0]["status"] == "succeeded"
    assert results[1]["status"] == "rejected"
    assert "replay" in results[1]["output"]


@pytest.mark.xfail(
    strict=True,
    reason="P1: Runner only tracks job.id and never records or rejects replayed JobEnvelope.nonce values",
)
def test_p1_runner_accepts_replayed_nonce(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    shared_nonce = "nonce-replayed-across-ids-1234"
    jobs = [
        _make_envelope_dict(
            kind="health",
            job_id="job_nonce_first_001",
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
            nonce=shared_nonce,
        ),
        _make_envelope_dict(
            kind="health",
            job_id="job_nonce_second_02",
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
            nonce=shared_nonce,
        ),
    ]
    results: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=jobs.pop(0))
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handler))
    assert runner.run_once() is True
    assert runner.run_once() is True
    assert len(results) == 2
    assert results[0]["status"] == "succeeded"
    assert results[1]["status"] == "rejected"
    assert "nonce" in results[1]["output"].lower()


@pytest.mark.xfail(
    strict=True,
    reason="P1: Runner._remember slices unordered list(set)[-999:], prematurely evicting unexpired recent job IDs",
)
def test_p1_runner_unordered_set_eviction_permits_unexpired_replay(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    old_ids = [f"old_{i:04d}" for i in range(999)]
    new_jobs = [
        _make_envelope_dict(
            kind="health",
            job_id=f"new_{i:04d}",
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
            nonce=f"nonce-fifo-check-{i:04d}",
        )
        for i in range(25)
    ]
    queue = list(new_jobs)
    results: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=queue.pop(0))
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handler))
    runner.seen_path.write_text(json.dumps(old_ids), encoding="utf-8")

    for _ in range(25):
        assert runner.run_once() is True

    expected_retained = old_ids[24:] + [j["id"] for j in new_jobs]
    seen_now = runner._seen()
    prematurely_evicted = [jid for jid in expected_retained if jid not in seen_now]
    assert prematurely_evicted == []


@pytest.mark.xfail(
    strict=True,
    reason="P1: Runner.run_once crashes with AttributeError (raw.get) when /runner/claim returns valid JSON non-object",
)
@pytest.mark.parametrize("claim_payload", [[], None, "not-an-object", 42])
def test_p1_runner_crashes_on_non_object_claim(tmp_path: Path, claim_payload: Any) -> None:
    results: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(
                200,
                content=json.dumps(claim_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handler))
    assert runner.run_once() is True
    assert results[0]["status"] == "rejected"


@pytest.mark.xfail(
    strict=True,
    reason="P1: Runner.run_once crashes inside except handler when ValidationError exceeds JobResult.output 32000-char limit",
)
def test_p1_runner_crashes_on_large_validation_error(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    base = _make_envelope_dict(kind="health", issued_at=now, expires_at=now + timedelta(minutes=5))
    big_extra = {**base, **{f"extra_{i}": i for i in range(500)}}
    results: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runner/claim":
            return httpx.Response(200, json=big_extra)
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    runner = _make_runner(tmp_path, httpx.MockTransport(handler))
    assert runner.run_once() is True
    assert results[0]["status"] == "rejected"
