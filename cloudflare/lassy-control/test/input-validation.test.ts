/// <reference types="@cloudflare/vitest-plugin/types" />
import { env, exports } from "cloudflare:workers";
import { describe, expect, it } from "vitest";
import { signObject, validateCreateJob } from "../src/index";

const CONTROL_SECRET = "control-test-secret-32-characters-long";
const RUNNER_SECRET = "runner-test-secret-32-characters-long";

async function createJob(payload: Record<string, unknown>) {
  return exports.default.fetch("https://example.test/control/jobs", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Lassy-Control-Secret": CONTROL_SECRET,
    },
    body: JSON.stringify(payload),
  });
}

async function claimJob(runnerId: string, extra: Record<string, unknown> = {}) {
  return exports.default.fetch("https://example.test/runner/claim", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${RUNNER_SECRET}`,
    },
    body: JSON.stringify({ runner_id: runnerId, ...extra }),
  });
}

async function submitSignedResult(payload: Record<string, unknown>) {
  const signature = await signObject(payload, RUNNER_SECRET);
  return exports.default.fetch("https://example.test/runner/result", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${RUNNER_SECRET}`,
    },
    body: JSON.stringify({ ...payload, signature }),
  });
}

describe("POST /control/jobs body size limits and malformed JSON handling", () => {
  it("returns 413 request_too_large for oversized JSON bodies (>64,000 bytes)", async () => {
    const big = JSON.stringify({
      kind: "opencode_review",
      runner_id: "bigg-rigg",
      workspace: "lassy",
      pad: "x".repeat(70_000),
    });
    const res = await exports.default.fetch("https://example.test/control/jobs", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Lassy-Control-Secret": CONTROL_SECRET,
      },
      body: big,
    });
    expect(res.status).toBe(413);
    await expect(res.json()).resolves.toEqual({ error: "request_too_large" });
  });

  it("enforces 64,000-byte limit on streamed multi-byte UTF-8 bodies without Content-Length", async () => {
    const multiByte = JSON.stringify({
      kind: "health",
      runner_id: "bigg-rigg",
      pad: "€".repeat(30_000),
    });
    expect(multiByte.length).toBeLessThan(64_000);
    const bytes = new TextEncoder().encode(multiByte);
    expect(bytes.byteLength).toBeGreaterThan(64_000);

    const stream = new ReadableStream({
      start(c) {
        c.enqueue(bytes.slice(0, 45_000));
        c.enqueue(bytes.slice(45_000));
        c.close();
      },
    });
    const res = await exports.default.fetch("https://example.test/control/jobs", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Lassy-Control-Secret": CONTROL_SECRET,
      },
      body: stream,
      duplex: "half",
    } as RequestInit);
    expect(res.status).toBe(413);
    await expect(res.json()).resolves.toEqual({ error: "request_too_large" });
  });

  it("enforces exact 64,000-byte boundary for streamed /control/jobs payloads", async () => {
    const prefix = '{"kind":"health","runner_id":"bigg-rigg","pad":"';
    const suffix = '"}';
    const maxPad = 64_000 - prefix.length - suffix.length;

    const exact = new TextEncoder().encode(`${prefix}${"a".repeat(maxPad)}${suffix}`);
    expect(exact.byteLength).toBe(64_000);
    const okRes = await exports.default.fetch("https://example.test/control/jobs", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Lassy-Control-Secret": CONTROL_SECRET,
      },
      body: new ReadableStream({
        start(c) {
          c.enqueue(exact);
          c.close();
        },
      }),
      duplex: "half",
    } as RequestInit);
    expect(okRes.status).toBe(201);

    const over = new TextEncoder().encode(`${prefix}${"a".repeat(maxPad + 1)}${suffix}`);
    expect(over.byteLength).toBe(64_001);
    const failRes = await exports.default.fetch("https://example.test/control/jobs", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Lassy-Control-Secret": CONTROL_SECRET,
      },
      body: new ReadableStream({
        start(c) {
          c.enqueue(over);
          c.close();
        },
      }),
      duplex: "half",
    } as RequestInit);
    expect(failRes.status).toBe(413);
    await expect(failRes.json()).resolves.toEqual({ error: "request_too_large" });
  });

  it("returns 400 invalid_json for empty, malformed, and non-object JSON on POST /control/jobs", async () => {
    for (const rawBody of ["", "   ", "{bad", "null", "[]", "42", '"text"', "true"]) {
      const res = await exports.default.fetch("https://example.test/control/jobs", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Lassy-Control-Secret": CONTROL_SECRET,
        },
        body: rawBody,
      });
      expect(res.status, `expected 400 for body=${JSON.stringify(rawBody)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_json" });
    }
  });
});

describe("/runner/* malformed and empty JSON consistency", () => {
  it("returns 400 invalid_json for empty body on /runner/claim and /runner/result", async () => {
    for (const path of ["/runner/claim", "/runner/result"]) {
      const res = await exports.default.fetch(`https://example.test${path}`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${RUNNER_SECRET}`,
        },
        body: "",
      });
      expect(res.status, `expected 400 for empty body on ${path}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_json" });
    }
  });

  it("does not crash with 500 when /runner/result receives non-string signature with null toString", async () => {
    const res = await exports.default.fetch("https://example.test/runner/result", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${RUNNER_SECRET}`,
      },
      body: JSON.stringify({
        job_id: "job_12345678",
        runner_id: "bigg-rigg",
        status: "succeeded",
        signature: { toString: null },
      }),
    });
    expect(res.status).toBe(401);
    await expect(res.json()).resolves.toEqual({ error: "invalid_signature" });
  });
});

describe("validateCreateJob and POST /control/jobs strict type checks", () => {
  it("rejects non-string field types instead of coercing via String()", () => {
    const toStringPoison = JSON.parse('{"toString":null}') as unknown;

    expect(() => validateCreateJob(null as unknown as Record<string, unknown>)).toThrow(
      "invalid_request",
    );
    expect(() => validateCreateJob([] as unknown as Record<string, unknown>)).toThrow(
      "invalid_request",
    );

    expect(() =>
      validateCreateJob({ kind: ["health"], runner_id: "bigg-rigg" }),
    ).toThrow("unsupported_job_kind");
    expect(() =>
      validateCreateJob({ kind: toStringPoison, runner_id: "bigg-rigg" }),
    ).toThrow("unsupported_job_kind");

    expect(() =>
      validateCreateJob({ kind: "health", runner_id: ["bigg-rigg"] }),
    ).toThrow("invalid_runner_id");
    expect(() =>
      validateCreateJob({ kind: "health", runner_id: toStringPoison }),
    ).toThrow("invalid_runner_id");

    expect(() =>
      validateCreateJob({ kind: "repo_test", runner_id: "bigg-rigg", workspace: 12345 }),
    ).toThrow("registered_workspace_required");
    expect(() =>
      validateCreateJob({ kind: "repo_test", runner_id: "bigg-rigg", workspace: ["lassy"] }),
    ).toThrow("registered_workspace_required");
    expect(() =>
      validateCreateJob({ kind: "health", runner_id: "bigg-rigg", workspace: 123 }),
    ).toThrow("health_has_no_workspace");

    expect(() =>
      validateCreateJob({
        kind: "opencode_review",
        runner_id: "bigg-rigg",
        workspace: "lassy",
        prompt: 42,
      }),
    ).toThrow("review_prompt_required");
    expect(() =>
      validateCreateJob({
        kind: "opencode_review",
        runner_id: "bigg-rigg",
        workspace: "lassy",
        prompt: ["review"],
      }),
    ).toThrow("review_prompt_required");
    expect(() =>
      validateCreateJob({
        kind: "health",
        runner_id: "bigg-rigg",
        prompt: 42,
      }),
    ).toThrow("prompt_not_allowed");

    expect(() =>
      validateCreateJob({
        kind: "health",
        runner_id: "bigg-rigg",
        idempotency_key: 12345678,
      }),
    ).toThrow("invalid_idempotency_key");
    expect(() =>
      validateCreateJob({
        kind: "health",
        runner_id: "bigg-rigg",
        idempotency_key: ["key_12345678"],
      }),
    ).toThrow("invalid_idempotency_key");
  });

  it("rejects non-string workspace/prompt/idempotency_key via POST /control/jobs", async () => {
    const badPayloads: Array<Record<string, unknown>> = [
      { kind: "repo_test", runner_id: "bigg-rigg", workspace: 12345 },
      { kind: "opencode_review", runner_id: "bigg-rigg", workspace: "lassy", prompt: 42 },
      { kind: "health", runner_id: "bigg-rigg", idempotency_key: 12345678 },
      { kind: ["health"], runner_id: "bigg-rigg" },
      { kind: "health", runner_id: ["bigg-rigg"] },
    ];
    for (const payload of badPayloads) {
      const res = await createJob(payload);
      expect(res.status, `expected 400 for ${JSON.stringify(payload)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_request" });
    }
  });
});

describe("/runner/claim and DO /claim type checks", () => {
  it("rejects non-boolean supports_attempt on POST /runner/claim", async () => {
    for (const badSupports of ["true", "false", 1, 0, null, [], {}]) {
      const res = await claimJob("runner-val-claim", { supports_attempt: badSupports });
      expect(res.status, `expected 400 for supports_attempt=${JSON.stringify(badSupports)}`).toBe(
        400,
      );
      await expect(res.json()).resolves.toEqual({ error: "invalid_supports_attempt" });
    }
  });

  it("rejects non-string runner_id and invalid JSON directly on DO /claim", async () => {
    const stub = env.JOBS.getByName("primary");

    const badRunnerRes = await stub.fetch("https://internal/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ runner_id: { toString: null } }),
    });
    expect(badRunnerRes.status).toBe(400);
    await expect(badRunnerRes.json()).resolves.toEqual({ error: "invalid_runner_id" });

    const badJsonRes = await stub.fetch("https://internal/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "null",
    });
    expect(badJsonRes.status).toBe(400);
    await expect(badJsonRes.json()).resolves.toEqual({ error: "invalid_json" });
  });
});

describe("POST /runner/result and DO finish() strict type checks", () => {
  it("rejects non-string job_id, status, output, finished_at, non-integer exit_code, and non-boolean output_truncated", async () => {
    const runnerId = "runner-val-result";
    const createRes = await createJob({
      kind: "health",
      runner_id: runnerId,
      idempotency_key: "val-result-job-1",
    });
    expect(createRes.status).toBe(201);
    const jobId = ((await createRes.json()) as { job: { id: string } }).job.id;

    const cRes = await claimJob(runnerId, { supports_attempt: true });
    expect(cRes.status).toBe(200);
    const envBody = (await cRes.json()) as { attempts: number };

    // Non-string job_id (e.g. 1-element array coerced by String())
    const badJobId = await submitSignedResult({
      job_id: [jobId],
      runner_id: runnerId,
      status: "succeeded",
      attempt: envBody.attempts,
    });
    expect(badJobId.status).toBe(400);
    await expect(badJobId.json()).resolves.toEqual({ error: "invalid_result" });

    // Non-string status (e.g. 1-element array coerced by String())
    const badStatus = await submitSignedResult({
      job_id: jobId,
      runner_id: runnerId,
      status: ["succeeded"],
      attempt: envBody.attempts,
    });
    expect(badStatus.status).toBe(400);
    await expect(badStatus.json()).resolves.toEqual({ error: "invalid_result_status" });

    // Non-string output
    for (const badOutput of [123, true, null, [], {}, { toString: null }]) {
      const res = await submitSignedResult({
        job_id: jobId,
        runner_id: runnerId,
        status: "succeeded",
        attempt: envBody.attempts,
        output: badOutput,
      });
      expect(res.status, `expected 400 for output=${JSON.stringify(badOutput)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_result" });
    }

    // Non-integer or non-number exit_code
    for (const badExit of ["0", true, 1.5, [], {}]) {
      const res = await submitSignedResult({
        job_id: jobId,
        runner_id: runnerId,
        status: "succeeded",
        attempt: envBody.attempts,
        exit_code: badExit,
      });
      expect(res.status, `expected 400 for exit_code=${JSON.stringify(badExit)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_result" });
    }

    // Non-boolean output_truncated
    for (const badTrunc of ["true", 1, 0, null, [], {}]) {
      const res = await submitSignedResult({
        job_id: jobId,
        runner_id: runnerId,
        status: "succeeded",
        attempt: envBody.attempts,
        output_truncated: badTrunc,
      });
      expect(res.status, `expected 400 for output_truncated=${JSON.stringify(badTrunc)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_result" });
    }

    // Non-string finished_at
    for (const badFinishedAt of [12345, true, null, [], {}, { toString: null }]) {
      const res = await submitSignedResult({
        job_id: jobId,
        runner_id: runnerId,
        status: "succeeded",
        attempt: envBody.attempts,
        finished_at: badFinishedAt,
      });
      expect(res.status, `expected 400 for finished_at=${JSON.stringify(badFinishedAt)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_result" });
    }

    // Valid negative/zero integer exit_code and valid string/boolean fields still succeed
    const validRes = await submitSignedResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      attempt: envBody.attempts,
      exit_code: -1,
      output: "exit -1",
      output_truncated: false,
      finished_at: "2026-08-26T20:00:01.000000Z",
    });
    expect(validRes.status).toBe(200);
    await expect(validRes.json()).resolves.toEqual({ ok: true });
  });

  it("rejects unsafe-integer exit_code and non-string runner_id directly on DO /result", async () => {
    const stub = env.JOBS.getByName("primary");

    const unsafeExitRes = await stub.fetch("https://internal/result", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        job_id: "job_12345678",
        runner_id: "bigg-rigg",
        status: "succeeded",
        exit_code: 1e20,
      }),
    });
    expect(unsafeExitRes.status).toBe(400);
    await expect(unsafeExitRes.json()).resolves.toEqual({ error: "invalid_result" });

    const badRunnerRes = await stub.fetch("https://internal/result", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        job_id: "job_12345678",
        runner_id: { toString: null },
        status: "succeeded",
      }),
    });
    expect(badRunnerRes.status).toBe(400);
    await expect(badRunnerRes.json()).resolves.toEqual({ error: "invalid_result" });

    const badJsonRes = await stub.fetch("https://internal/result", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{bad",
    });
    expect(badJsonRes.status).toBe(400);
    await expect(badJsonRes.json()).resolves.toEqual({ error: "invalid_json" });
  });
});
