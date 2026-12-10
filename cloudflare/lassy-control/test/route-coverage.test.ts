/// <reference types="@cloudflare/vitest-plugin/types" />
import { runInDurableObject } from "cloudflare:test";
import { env, exports } from "cloudflare:workers";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import worker, {
  canonicalJson,
  runnerSecret,
  runnerSecretName,
  signObject,
  validateCreateJob,
} from "../src/index";

const CONTROL_SECRET = "control-test-secret-32-characters-long";
const SHARED_SECRET = "runner-test-secret-32-characters-long";
const LEGION_SECRET = "legion-own-secret-32-characters-long!!";

type WorkerEnv = Parameters<typeof runnerSecret>[0];

function envWith(overrides: Record<string, unknown> = {}): WorkerEnv {
  return { ...(env as unknown as WorkerEnv), ...overrides } as WorkerEnv;
}

const SECURITY_HEADERS = {
  "cache-control": "no-store",
  "content-security-policy": "default-src 'none'",
  "x-content-type-options": "nosniff",
  "referrer-policy": "no-referrer",
} as const;

function expectSecurityHeaders(response: Response) {
  for (const [header, value] of Object.entries(SECURITY_HEADERS)) {
    expect(response.headers.get(header)).toBe(value);
  }
}

async function createControlJob(
  body: Record<string, unknown>,
  secret: string | null = CONTROL_SECRET,
) {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (secret !== null) headers["X-Lassy-Control-Secret"] = secret;
  return exports.default.fetch("https://example.test/control/jobs", {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
}

async function claimJob(runner_id: string, secret: string = SHARED_SECRET) {
  return exports.default.fetch("https://example.test/runner/claim", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${secret}`,
    },
    body: JSON.stringify({ runner_id }),
  });
}

async function submitSignedResult(
  payload: Record<string, unknown>,
  authSecret: string = SHARED_SECRET,
  signingSecret: string = authSecret,
) {
  const signature = await signObject(payload, signingSecret);
  return exports.default.fetch("https://example.test/runner/result", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${authSecret}`,
    },
    body: JSON.stringify({ ...payload, signature }),
  });
}

async function expectedSha256Hex(value: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function isoMicrosFromMs(ms: number): string {
  return new Date(ms).toISOString().replace(/\.(\d{3})Z$/, ".$1000Z");
}

async function clearJobsTable() {
  const stub = env.JOBS.getByName("primary");
  await runInDurableObject(stub, (_instance, state) => {
    state.storage.sql.exec("DELETE FROM jobs");
  });
}

describe("lassy-control route and branch coverage", () => {
  beforeAll(async () => {
    // Ensure LassyJobQueue constructor has initialized the SQLite schema before cleanup.
    await env.JOBS.getByName("primary").fetch("https://internal/jobs");
  });

  beforeEach(async () => {
    await clearJobsTable();
  });

  afterAll(async () => {
    await clearJobsTable();
  });

  describe("health and unmatched top-level routes", () => {
    it("GET /health returns 200 ok with security headers", async () => {
      const response = await exports.default.fetch("https://example.test/health");
      expect(response.status).toBe(200);
      expectSecurityHeaders(response);
      await expect(response.json()).resolves.toEqual({
        service: "lassy-control",
        status: "ok",
      });
    });

    it("non-GET /health and unknown top-level paths return 404 not_found", async () => {
      for (const [method, path] of [
        ["POST", "/health"],
        ["PUT", "/health"],
        ["GET", "/"],
        ["GET", "/unknown"],
        ["GET", "/control"],
        ["POST", "/control"],
        ["GET", "/runner"],
        ["POST", "/runner"],
      ] as const) {
        const response = await exports.default.fetch(`https://example.test${path}`, { method });
        expect(response.status).toBe(404);
        expectSecurityHeaders(response);
        await expect(response.json()).resolves.toEqual({ error: "not_found" });
      }
    });
  });

  describe("/control/* authentication, routing, and forwarding bugs", () => {
    it("rejects missing, empty, wrong-length, mismatched, and Bearer-prefixed control secrets", async () => {
      const badHeaders: Array<Record<string, string>> = [
        {},
        { "X-Lassy-Control-Secret": "" },
        { "X-Lassy-Control-Secret": "short" },
        { "X-Lassy-Control-Secret": "x".repeat(CONTROL_SECRET.length) },
        { "X-Lassy-Control-Secret": `Bearer ${CONTROL_SECRET}` },
      ];
      for (const headers of badHeaders) {
        const response = await exports.default.fetch("https://example.test/control/jobs", {
          headers,
        });
        expect(response.status).toBe(401);
        expectSecurityHeaders(response);
        await expect(response.json()).resolves.toEqual({ error: "unauthorized" });
      }
    });

    it("rejects requests when LASSY_CONTROL_SECRET binding is empty", async () => {
      const customEnv = envWith({ LASSY_CONTROL_SECRET: "" });
      const req = new Request("https://example.test/control/jobs", {
        headers: { "X-Lassy-Control-Secret": "" },
      });
      const response = await worker.fetch(req, customEnv);
      expect(response.status).toBe(401);
      await expect(response.json()).resolves.toEqual({ error: "unauthorized" });
    });

    it("returns 404 not_found for unmatched /control/* methods, paths, and invalid job id patterns", async () => {
      for (const [method, path] of [
        ["DELETE", "/control/jobs"],
        ["GET", "/control/unknown"],
        ["GET", "/control/jobs/short"],
        ["GET", `/control/jobs/${"a".repeat(81)}`],
        ["GET", "/control/jobs/bad.job.id"],
        ["POST", "/control/jobs/job_12345678"],
        ["GET", "/control/jobs/job_12345678/cancel"],
      ] as const) {
        const response = await exports.default.fetch(`https://example.test${path}`, {
          method,
          headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
        });
        expect(response.status).toBe(404);
        await expect(response.json()).resolves.toEqual({ error: "not_found" });
      }
    });

    // BUG (src/index.ts:309-310): `/control/*` strips `/control` and forwards straight to
    // `LassyJobQueue.fetch`, exposing internal DO `/claim` on `/control/claim` without runner auth or HMAC signing.
    it.fails("BUG: POST /control/claim should return 404 instead of forwarding to DO /claim", async () => {
      await createControlJob({
        kind: "health",
        runner_id: "bigg-rigg",
        idempotency_key: "ctrl-claim-bug-1",
      });
      const response = await exports.default.fetch("https://example.test/control/claim", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Lassy-Control-Secret": CONTROL_SECRET,
        },
        body: JSON.stringify({ runner_id: "bigg-rigg" }),
      });
      expect(response.status).toBe(404);
    });

    // BUG (src/index.ts:309-310): `/control/*` forwards `/control/result` straight to DO `/result`,
    // allowing a control caller to submit forged runner results without runner secret auth or HMAC signature.
    it.fails("BUG: POST /control/result should return 404 instead of forwarding to DO /result", async () => {
      const created = await createControlJob({
        kind: "health",
        runner_id: "bigg-rigg",
        idempotency_key: "ctrl-result-bug-1",
      });
      const { job } = (await created.json()) as { job: { id: string } };
      await claimJob("bigg-rigg");

      const response = await exports.default.fetch("https://example.test/control/result", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Lassy-Control-Secret": CONTROL_SECRET,
        },
        body: JSON.stringify({
          job_id: job.id,
          runner_id: "bigg-rigg",
          status: "succeeded",
          output: "forged-without-signature",
        }),
      });
      expect(response.status).toBe(404);
    });
  });

  describe("job creation, validation, and idempotency", () => {
    it("creates all five allowlisted job kinds and returns expected creation shape", async () => {
      const cases: Array<Record<string, unknown>> = [
        { kind: "health", runner_id: "bigg-rigg" },
        { kind: "repo_status", runner_id: "bigg-rigg", workspace: "lassy" },
        { kind: "repo_test", runner_id: "bigg-rigg", workspace: "lassy" },
        { kind: "repo_lint", runner_id: "bigg-rigg", workspace: "lassy" },
        {
          kind: "opencode_review",
          runner_id: "bigg-rigg",
          workspace: "lassy",
          prompt: "Review diff cleanly",
        },
      ];
      const ids = new Set<string>();
      for (const payload of cases) {
        const res = await createControlJob(payload);
        expect(res.status).toBe(201);
        expectSecurityHeaders(res);
        const data = (await res.json()) as {
          job: { id: string; status: string; created_at: string };
        };
        expect(data.job.id).toMatch(/^job_[0-9a-f]{32}$/);
        expect(data.job.status).toBe("queued");
        expect(data.job.created_at).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}000Z$/);
        ids.add(data.job.id);
      }
      expect(ids.size).toBe(5);
    });

    it("returns 200 with duplicate: true and publicJob on repeated idempotency_key", async () => {
      const first = await createControlJob({
        kind: "opencode_review",
        runner_id: "bigg-rigg",
        workspace: "lassy",
        prompt: "sensitive prompt",
        idempotency_key: "dup-key-12345678",
      });
      expect(first.status).toBe(201);
      const firstBody = (await first.json()) as { job: { id: string } };

      const second = await createControlJob({
        kind: "opencode_review",
        runner_id: "bigg-rigg",
        workspace: "lassy",
        prompt: "sensitive prompt",
        idempotency_key: "dup-key-12345678",
      });
      expect(second.status).toBe(200);
      const secondBody = (await second.json()) as {
        job: Record<string, unknown>;
        duplicate: boolean;
      };
      expect(secondBody.duplicate).toBe(true);
      expect(secondBody.job.id).toBe(firstBody.job.id);
      expect(secondBody.job).not.toHaveProperty("prompt");
      expect(secondBody.job).not.toHaveProperty("idempotency_key");

      const list = await exports.default.fetch("https://example.test/control/jobs", {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      const { jobs } = (await list.json()) as { jobs: Array<{ id: string }> };
      expect(jobs).toHaveLength(1);

      // Omitting idempotency_key creates distinct jobs on identical payloads.
      const noKey1 = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const noKey2 = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      expect(noKey1.status).toBe(201);
      expect(noKey2.status).toBe(201);
      const idA = ((await noKey1.json()) as { job: { id: string } }).job.id;
      const idB = ((await noKey2.json()) as { job: { id: string } }).job.id;
      expect(idA).not.toBe(idB);
    });

    it("returns 400 invalid_request for invalid payloads, malformed JSON, and non-object bodies", async () => {
      const invalidPayloads: Array<Record<string, unknown>> = [
        { kind: "shell", runner_id: "bigg-rigg", workspace: "lassy" },
        { runner_id: "bigg-rigg", workspace: "lassy" },
        { kind: "health", runner_id: "ab" },
        { kind: "health", runner_id: "r".repeat(65) },
        { kind: "health", runner_id: "bad/runner" },
        { kind: "repo_status", runner_id: "bigg-rigg" },
        { kind: "repo_status", runner_id: "bigg-rigg", workspace: "" },
        { kind: "repo_status", runner_id: "bigg-rigg", workspace: "../escape" },
        { kind: "repo_status", runner_id: "bigg-rigg", workspace: "w".repeat(65) },
        { kind: "health", runner_id: "bigg-rigg", workspace: "lassy" },
        { kind: "health", runner_id: "bigg-rigg", workspace: "" },
        { kind: "opencode_review", runner_id: "bigg-rigg", workspace: "lassy" },
        { kind: "opencode_review", runner_id: "bigg-rigg", workspace: "lassy", prompt: "" },
        {
          kind: "opencode_review",
          runner_id: "bigg-rigg",
          workspace: "lassy",
          prompt: "p".repeat(4001),
        },
        { kind: "health", runner_id: "bigg-rigg", prompt: "disallowed" },
        { kind: "repo_lint", runner_id: "bigg-rigg", workspace: "lassy", prompt: "" },
        { kind: "health", runner_id: "bigg-rigg", idempotency_key: "short12" },
        { kind: "health", runner_id: "bigg-rigg", idempotency_key: "k".repeat(81) },
        { kind: "health", runner_id: "bigg-rigg", idempotency_key: "bad.key!" },
      ];
      for (const payload of invalidPayloads) {
        const res = await createControlJob(payload);
        expect(res.status).toBe(400);
        await expect(res.json()).resolves.toEqual({ error: "invalid_request" });
      }

      for (const rawBody of ["", "{bad", "null", "[]", "42", '"text"']) {
        const res = await exports.default.fetch("https://example.test/control/jobs", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Lassy-Control-Secret": CONTROL_SECRET,
          },
          body: rawBody,
        });
        expect(res.status).toBe(400);
        await expect(res.json()).resolves.toEqual({ error: "invalid_request" });
      }
    });

    // BUG (src/index.ts:98-100, 455-461): LassyJobQueue.fetch calls readJson(), which throws
    // Error("request_too_large"), but the catch block turns all errors into 400 invalid_request
    // instead of 413 request_too_large (unlike /runner/* which uses readBounded and returns 413).
    it.fails("BUG: POST /control/jobs oversized body (>64KB) should return 413 request_too_large", async () => {
      const big = JSON.stringify({
        kind: "opencode_review",
        runner_id: "bigg-rigg",
        workspace: "lassy",
        prompt: "x".repeat(70_000),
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
    });

    // BUG (src/index.ts:455-461): readJson() omits Content-Length streaming bounds and checks
    // UTF-16 `.length > 64_000` instead of UTF-8 byteLength, so a 30k multi-byte "€" streamed body
    // (~90KB > 64KB) bypasses the size check and succeeds with 201 instead of 413.
    it.fails("BUG: POST /control/jobs streamed multi-byte UTF-8 body (>64KB) should return 413", async () => {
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
    });
  });

  describe("job listing, limit clamping, get, and cancel", () => {
    it("lists empty queue, orders newest first, projects publicJob fields, and clamps limits", async () => {
      const empty = await exports.default.fetch("https://example.test/control/jobs", {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      expect(empty.status).toBe(200);
      await expect(empty.json()).resolves.toEqual({ jobs: [] });

      // Seed 55 jobs with deterministic increasing created_at timestamps.
      const stub = env.JOBS.getByName("primary");
      await stub.fetch("https://internal/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: "opencode_review",
          runner_id: "bigg-rigg",
          workspace: "lassy",
          prompt: "first-secret-prompt",
          idempotency_key: "seed-job-0000",
        }),
      });
      await runInDurableObject(stub, (_instance, state) => {
        const baseMs = Date.UTC(2026, 0, 1, 0, 0, 0);
        state.storage.sql.exec("DELETE FROM jobs");
        for (let i = 1; i <= 55; i++) {
          const ts = isoMicrosFromMs(baseMs + i * 1000);
          state.storage.sql.exec(
            `INSERT INTO jobs
             (id, kind, workspace, prompt, runner_id, status, created_at, idempotency_key)
             VALUES (?, 'opencode_review', 'lassy', 'hidden-prompt', 'bigg-rigg', 'queued', ?, ?)`,
            `job_seed_${String(i).padStart(4, "0")}`,
            ts,
            `seed-key-${String(i).padStart(4, "0")}`,
          );
        }
      });

      const defaultList = await exports.default.fetch("https://example.test/control/jobs", {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      expect(defaultList.status).toBe(200);
      const defaultData = (await defaultList.json()) as {
        jobs: Array<Record<string, unknown>>;
      };
      expect(defaultData.jobs).toHaveLength(20);
      expect(defaultData.jobs[0].id).toBe("job_seed_0055");
      expect(defaultData.jobs[19].id).toBe("job_seed_0036");
      expect(defaultData.jobs[0]).toEqual({
        id: "job_seed_0055",
        kind: "opencode_review",
        workspace: "lassy",
        runner_id: "bigg-rigg",
        status: "queued",
        created_at: expect.any(String),
        claimed_at: null,
        finished_at: null,
        exit_code: null,
        output: null,
        output_truncated: false,
        attempts: 0,
        evidence_sha256: null,
        verification_status: "pending",
      });
      expect(defaultData.jobs[0]).not.toHaveProperty("prompt");
      expect(defaultData.jobs[0]).not.toHaveProperty("idempotency_key");

      for (const [query, expectedCount] of [
        ["limit=5", 5],
        ["limit=0", 1],
        ["limit=-10", 1],
        ["limit=", 1],
        ["limit=50", 50],
        ["limit=100", 50],
      ] as const) {
        const res = await exports.default.fetch(`https://example.test/control/jobs?${query}`, {
          headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
        });
        expect(res.status).toBe(200);
        const body = (await res.json()) as { jobs: Array<unknown> };
        expect(body.jobs).toHaveLength(expectedCount);
      }
    });

    it("GET /control/jobs?limit=abc results in 400 invalid_request via SQLite NaN bind failure", async () => {
      await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const res = await exports.default.fetch("https://example.test/control/jobs?limit=abc", {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      expect(res.status).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_request" });
    });

    it("GET /control/jobs/:id returns job when found and 404 job_not_found when absent", async () => {
      const missing = await exports.default.fetch(
        "https://example.test/control/jobs/job_missing_1234",
        { headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      expect(missing.status).toBe(404);
      await expect(missing.json()).resolves.toEqual({ error: "job_not_found" });

      const created = await createControlJob({
        kind: "repo_test",
        runner_id: "bigg-rigg",
        workspace: "lassy",
      });
      const { job } = (await created.json()) as { job: { id: string } };

      const found = await exports.default.fetch(`https://example.test/control/jobs/${job.id}`, {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      expect(found.status).toBe(200);
      await expect(found.json()).resolves.toEqual({
        job: {
          id: job.id,
          kind: "repo_test",
          workspace: "lassy",
          runner_id: "bigg-rigg",
          status: "queued",
          created_at: expect.any(String),
          claimed_at: null,
          finished_at: null,
          exit_code: null,
          output: null,
          output_truncated: false,
          attempts: 0,
          evidence_sha256: null,
          verification_status: "pending",
        },
      });
    });

    it("POST /control/jobs/:id/cancel cancels queued jobs and handles missing/non-queued states", async () => {
      const missing = await exports.default.fetch(
        "https://example.test/control/jobs/job_missing_1234/cancel",
        { method: "POST", headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      expect(missing.status).toBe(404);
      await expect(missing.json()).resolves.toEqual({ error: "job_not_found" });

      // 1. Cancel a queued job -> 200, then second cancel -> 409
      const createdQueued = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const queuedId = ((await createdQueued.json()) as { job: { id: string } }).job.id;

      const cancelOk = await exports.default.fetch(
        `https://example.test/control/jobs/${queuedId}/cancel`,
        { method: "POST", headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      expect(cancelOk.status).toBe(200);
      await expect(cancelOk.json()).resolves.toEqual({ ok: true, status: "cancelled" });

      const afterCancel = await exports.default.fetch(
        `https://example.test/control/jobs/${queuedId}`,
        { headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      const afterCancelBody = (await afterCancel.json()) as {
        job: { status: string; finished_at: string | null };
      };
      expect(afterCancelBody.job.status).toBe("cancelled");
      expect(afterCancelBody.job.finished_at).toMatch(
        /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}000Z$/,
      );

      // Cancelled job cannot be claimed.
      expect((await claimJob("bigg-rigg")).status).toBe(204);

      const cancelAgain = await exports.default.fetch(
        `https://example.test/control/jobs/${queuedId}/cancel`,
        { method: "POST", headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      expect(cancelAgain.status).toBe(409);
      await expect(cancelAgain.json()).resolves.toEqual({ error: "job_not_queued" });

      // 2. Cancel running job -> 409
      const createdRunning = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const runningId = ((await createdRunning.json()) as { job: { id: string } }).job.id;
      expect((await claimJob("bigg-rigg")).status).toBe(200);
      const cancelRunning = await exports.default.fetch(
        `https://example.test/control/jobs/${runningId}/cancel`,
        { method: "POST", headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      expect(cancelRunning.status).toBe(409);
      await expect(cancelRunning.json()).resolves.toEqual({ error: "job_not_queued" });

      // 3. Cancel succeeded/failed/rejected jobs -> 409
      for (const terminalStatus of ["succeeded", "failed", "rejected"] as const) {
        const res = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
        const id = ((await res.json()) as { job: { id: string } }).job.id;
        // Finish the running job first if still running, or claim this one
        if (terminalStatus === "succeeded") {
          await submitSignedResult({
            job_id: runningId,
            runner_id: "bigg-rigg",
            status: "succeeded",
          });
        }
        expect((await claimJob("bigg-rigg")).status).toBe(200);
        await submitSignedResult({ job_id: id, runner_id: "bigg-rigg", status: terminalStatus });

        const cancelTerminal = await exports.default.fetch(
          `https://example.test/control/jobs/${id}/cancel`,
          { method: "POST", headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
        );
        expect(cancelTerminal.status).toBe(409);
        await expect(cancelTerminal.json()).resolves.toEqual({ error: "job_not_queued" });
      }
    });
  });

  describe("/runner/* body parsing, boundaries, auth, and routing", () => {
    it("handles empty/missing body, malformed JSON, non-object JSON, and missing runner_id", async () => {
      // GET without body -> readBounded returns "", JSON.parse("{}") -> invalid_runner_id
      const noBody = await exports.default.fetch("https://example.test/runner/claim");
      expect(noBody.status).toBe(400);
      await expect(noBody.json()).resolves.toEqual({ error: "invalid_runner_id" });

      for (const path of ["/runner/claim", "/runner/result"]) {
        for (const body of ["", "{}", '{"runner_id":7}', '{"runner_id":null}', '{"runner_id":true}']) {
          const res = await exports.default.fetch(`https://example.test${path}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body,
          });
          expect(res.status).toBe(400);
          await expect(res.json()).resolves.toEqual({ error: "invalid_runner_id" });
        }

        for (const badJson of ["{bad", "null", "[]", "true", "7", '"str"']) {
          const res = await exports.default.fetch(`https://example.test${path}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: badJson,
          });
          expect(res.status).toBe(400);
          await expect(res.json()).resolves.toEqual({ error: "invalid_json" });
        }
      }
    });

    it("enforces exact 64_000-byte limit including multi-chunk and multi-byte UTF-8 streams", async () => {
      const base = '{"runner_id":"bigg-rigg","pad":"';
      const tail = '"}';
      const padLen = 64_000 - base.length - tail.length;

      const atLimit = `${base}${"a".repeat(padLen)}${tail}`;
      expect(new TextEncoder().encode(atLimit).byteLength).toBe(64_000);
      const okRes = await exports.default.fetch("https://example.test/runner/claim", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${SHARED_SECRET}`,
        },
        body: atLimit,
      });
      expect(okRes.status).toBe(204);

      const overByOne = `${base}${"a".repeat(padLen + 1)}${tail}`;
      expect(new TextEncoder().encode(overByOne).byteLength).toBe(64_001);
      const tooLarge = await exports.default.fetch("https://example.test/runner/claim", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${SHARED_SECRET}`,
        },
        body: overByOne,
      });
      expect(tooLarge.status).toBe(413);
      await expect(tooLarge.json()).resolves.toEqual({ error: "request_too_large" });

      // Multi-chunk stream within 64,000 bytes succeeds.
      const encodedOk = new TextEncoder().encode(atLimit);
      const okStream = new ReadableStream({
        start(c) {
          c.enqueue(encodedOk.slice(0, 30_000));
          c.enqueue(encodedOk.slice(30_000));
          c.close();
        },
      });
      const streamedOk = await exports.default.fetch("https://example.test/runner/claim", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${SHARED_SECRET}`,
        },
        body: okStream,
        duplex: "half",
      } as RequestInit);
      expect(streamedOk.status).toBe(204);

      // Multi-byte UTF-8: 25,000 3-byte chars -> string length 25k <= 64k, byteLength > 75k > 64k -> 413
      const multiByte = `${base}${"€".repeat(25_000)}${tail}`;
      expect(multiByte.length).toBeLessThan(64_000);
      const encodedMulti = new TextEncoder().encode(multiByte);
      expect(encodedMulti.byteLength).toBeGreaterThan(64_000);
      const overStream = new ReadableStream({
        start(c) {
          c.enqueue(encodedMulti.slice(0, 40_000));
          c.enqueue(encodedMulti.slice(40_000));
          c.close();
        },
      });
      const streamedOver = await exports.default.fetch("https://example.test/runner/result", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${SHARED_SECRET}`,
        },
        body: overStream,
        duplex: "half",
      } as RequestInit);
      expect(streamedOver.status).toBe(413);
      await expect(streamedOver.json()).resolves.toEqual({ error: "request_too_large" });
    });

    it("rejects invalid runner_id strings, missing Authorization, and non-matching Authorization headers", async () => {
      for (const badRunnerId of ["ab", "r".repeat(65), "bad/id", "bad id"]) {
        const res = await exports.default.fetch("https://example.test/runner/claim", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${SHARED_SECRET}`,
          },
          body: JSON.stringify({ runner_id: badRunnerId }),
        });
        expect(res.status).toBe(401);
        await expect(res.json()).resolves.toEqual({ error: "unauthorized" });
      }

      const authCases: Array<Record<string, string>> = [
        {},
        { Authorization: "" },
        { Authorization: "Bearer " },
        { Authorization: "Bearer short" },
        { Authorization: `Bearer ${"x".repeat(SHARED_SECRET.length)}` },
        { Authorization: `Basic ${SHARED_SECRET}` },
        { Authorization: `bearer ${SHARED_SECRET}` },
      ];
      for (const headers of authCases) {
        const res = await exports.default.fetch("https://example.test/runner/claim", {
          method: "POST",
          headers: { "Content-Type": "application/json", ...headers },
          body: JSON.stringify({ runner_id: "bigg-rigg" }),
        });
        expect(res.status).toBe(401);
        await expect(res.json()).resolves.toEqual({ error: "unauthorized" });
      }
    });

    // BUG (src/index.ts:397): `authorized(value, expected, bearer = true)` evaluates
    // `bearer && value?.startsWith("Bearer ") ? value.slice(7) : value`, falling back to raw `value`
    // when the `"Bearer "` prefix is omitted, so `Authorization: <secret>` is accepted instead of 401.
    it.fails("BUG: /runner/claim should reject Authorization header missing 'Bearer ' prefix with 401", async () => {
      const res = await exports.default.fetch("https://example.test/runner/claim", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: SHARED_SECRET,
        },
        body: JSON.stringify({ runner_id: "bigg-rigg" }),
      });
      expect(res.status).toBe(401);
    });

    it.fails("BUG: /runner/result should reject Authorization header missing 'Bearer ' prefix with 401", async () => {
      const payload = { job_id: "job_missing_1234", runner_id: "bigg-rigg", status: "succeeded" };
      const signature = await signObject(payload, SHARED_SECRET);
      const res = await exports.default.fetch("https://example.test/runner/result", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: SHARED_SECRET,
        },
        body: JSON.stringify({ ...payload, signature }),
      });
      expect(res.status).toBe(401);
    });

    it("refuses fallback when per-runner secret is <32 chars and when shared secret is missing/short", async () => {
      const shortOwnEnv = envWith({
        LASSY_RUNNER_SECRET__CUSTOM_PC: "too-short-secret",
      });
      const res1 = await worker.fetch(
        new Request("https://example.test/runner/claim", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${SHARED_SECRET}`,
          },
          body: JSON.stringify({ runner_id: "custom-pc" }),
        }),
        shortOwnEnv,
      );
      expect(res1.status).toBe(401);

      const res2 = await worker.fetch(
        new Request("https://example.test/runner/claim", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: "Bearer too-short-secret",
          },
          body: JSON.stringify({ runner_id: "custom-pc" }),
        }),
        shortOwnEnv,
      );
      expect(res2.status).toBe(401);

      const shortSharedEnv = envWith({
        LASSY_RUNNER_SECRET: "short-shared",
      });
      const res3 = await worker.fetch(
        new Request("https://example.test/runner/claim", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: "Bearer short-shared",
          },
          body: JSON.stringify({ runner_id: "bigg-rigg" }),
        }),
        shortSharedEnv,
      );
      expect(res3.status).toBe(401);
    });

    it("returns 404 not_found for unmatched /runner/* paths or methods after valid auth", async () => {
      for (const [method, path] of [
        ["POST", "/runner/unknown"],
        ["PATCH", "/runner/unknown"],
        ["PUT", "/runner/claim"],
        ["DELETE", "/runner/result"],
      ] as const) {
        const res = await exports.default.fetch(`https://example.test${path}`, {
          method,
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${SHARED_SECRET}`,
          },
          body: JSON.stringify({ runner_id: "bigg-rigg" }),
        });
        expect(res.status).toBe(404);
        await expect(res.json()).resolves.toEqual({ error: "not_found" });
      }
    });
  });

  describe("/runner/claim lifecycle: empty, FIFO, envelope, stale reclaim, and exhaustion", () => {
    it("returns 204 when no jobs are queued for runner", async () => {
      const res = await claimJob("bigg-rigg");
      expect(res.status).toBe(204);
      expect(await res.text()).toBe("");
    });

    it("claims opencode_review in FIFO order, isolates runners, and signs 5-minute envelope", async () => {
      const r1 = await createControlJob({
        kind: "opencode_review",
        runner_id: "runner-alpha",
        workspace: "lassy",
        prompt: "first prompt",
      });
      const r2 = await createControlJob({
        kind: "repo_lint",
        runner_id: "runner-alpha",
        workspace: "lassy",
      });
      await createControlJob({
        kind: "health",
        runner_id: "runner-beta",
      });

      const id1 = ((await r1.json()) as { job: { id: string } }).job.id;
      const id2 = ((await r2.json()) as { job: { id: string } }).job.id;

      const claim1 = await claimJob("runner-alpha");
      expect(claim1.status).toBe(200);
      expectSecurityHeaders(claim1);
      const env1 = (await claim1.json()) as {
        id: string;
        kind: string;
        workspace: string | null;
        prompt: string | null;
        issued_at: string;
        expires_at: string;
        nonce: string;
        signature: string;
      };
      expect(env1.id).toBe(id1);
      expect(env1.kind).toBe("opencode_review");
      expect(env1.workspace).toBe("lassy");
      expect(env1.prompt).toBe("first prompt");
      expect(env1.nonce).toMatch(/^[0-9a-f]{32}$/);
      expect(env1.issued_at).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}000Z$/);
      expect(env1.expires_at).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}000Z$/);
      expect(Date.parse(env1.expires_at) - Date.parse(env1.issued_at)).toBe(5 * 60_000);

      const { signature, ...unsigned } = env1;
      expect(signature).toBe(await signObject(unsigned, SHARED_SECRET));

      const claim2 = await claimJob("runner-alpha");
      expect(claim2.status).toBe(200);
      const env2 = (await claim2.json()) as { id: string; prompt: string | null };
      expect(env2.id).toBe(id2);
      expect(env2.prompt).toBeNull();

      // runner-alpha now has no queued jobs; runner-beta's job stays queued.
      expect((await claimJob("runner-alpha")).status).toBe(204);
      const betaClaim = await claimJob("runner-beta");
      expect(betaClaim.status).toBe(200);
    });

    it("does not reclaim non-stale running jobs, reclaims stale jobs up to 3 attempts, then fails on exhaustion", async () => {
      const created = await createControlJob({
        kind: "repo_test",
        runner_id: "bigg-rigg",
        workspace: "lassy",
      });
      const { job } = (await created.json()) as { job: { id: string } };

      // Attempt 1
      const c1 = await claimJob("bigg-rigg");
      expect(c1.status).toBe(200);
      expect(((await c1.json()) as { id: string }).id).toBe(job.id);

      // Non-stale (14m ago) -> NOT reclaimed
      const stub = env.JOBS.getByName("primary");
      await runInDurableObject(stub, (_instance, state) => {
        state.storage.sql.exec(
          "UPDATE jobs SET claimed_at = ? WHERE id = ?",
          isoMicrosFromMs(Date.now() - 14 * 60_000),
          job.id,
        );
      });
      expect((await claimJob("bigg-rigg")).status).toBe(204);

      // Stale (15m + 5s ago) -> other runner does NOT reclaim it
      await runInDurableObject(stub, (_instance, state) => {
        state.storage.sql.exec(
          "UPDATE jobs SET claimed_at = ? WHERE id = ?",
          isoMicrosFromMs(Date.now() - (15 * 60_000 + 5_000)),
          job.id,
        );
      });
      expect((await claimJob("other-runner")).status).toBe(204);

      // Reclaimed by bigg-rigg -> Attempt 2
      const c2 = await claimJob("bigg-rigg");
      expect(c2.status).toBe(200);
      expect(((await c2.json()) as { id: string }).id).toBe(job.id);

      const after2 = await exports.default.fetch(`https://example.test/control/jobs/${job.id}`, {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      expect(((await after2.json()) as { job: { attempts: number } }).job.attempts).toBe(2);

      // Make stale again -> Reclaimed -> Attempt 3
      await runInDurableObject(stub, (_instance, state) => {
        state.storage.sql.exec(
          "UPDATE jobs SET claimed_at = ? WHERE id = ?",
          isoMicrosFromMs(Date.now() - (15 * 60_000 + 5_000)),
          job.id,
        );
      });
      const c3 = await claimJob("bigg-rigg");
      expect(c3.status).toBe(200);
      expect(((await c3.json()) as { id: string }).id).toBe(job.id);

      // Make stale after 3rd attempt -> exhausted & marked failed, returns 204 if no other job
      // (also queue a second job to verify next queued job is claimed in the same call)
      await runInDurableObject(stub, (_instance, state) => {
        state.storage.sql.exec(
          "UPDATE jobs SET claimed_at = ? WHERE id = ?",
          isoMicrosFromMs(Date.now() - (15 * 60_000 + 5_000)),
          job.id,
        );
      });
      const exhaustedEmpty = await claimJob("bigg-rigg");
      expect(exhaustedEmpty.status).toBe(204);

      const after3 = await exports.default.fetch(`https://example.test/control/jobs/${job.id}`, {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      const after3Body = (await after3.json()) as {
        job: {
          status: string;
          attempts: number;
          verification_status: string;
          output: string;
          finished_at: string | null;
        };
      };
      expect(after3Body.job.status).toBe("failed");
      expect(after3Body.job.attempts).toBe(3);
      expect(after3Body.job.verification_status).toBe("failed");
      expect(after3Body.job.output).toBe("Runner did not return a result after three claims.");
      expect(after3Body.job.finished_at).toMatch(
        /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}000Z$/,
      );

      // Submitting a late result after exhaustion is treated as a duplicate without overwriting failure.
      const lateResult = await submitSignedResult({
        job_id: job.id,
        runner_id: "bigg-rigg",
        status: "succeeded",
        output: "late",
      });
      expect(lateResult.status).toBe(200);
      await expect(lateResult.json()).resolves.toEqual({ ok: true, duplicate: true });

      // When a stale 3-attempt job exhausts while another job is queued, the next queued job is claimed.
      const jFirst = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const jFirstId = ((await jFirst.json()) as { job: { id: string } }).job.id;
      await runInDurableObject(stub, (_instance, state) => {
        state.storage.sql.exec(
          "UPDATE jobs SET status = 'running', attempts = 3, claimed_at = ? WHERE id = ?",
          isoMicrosFromMs(Date.now() - (15 * 60_000 + 5_000)),
          jFirstId,
        );
      });
      const jSecond = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const jSecondId = ((await jSecond.json()) as { job: { id: string } }).job.id;

      const nextClaim = await claimJob("bigg-rigg");
      expect(nextClaim.status).toBe(200);
      expect(((await nextClaim.json()) as { id: string }).id).toBe(jSecondId);
      const exhaustedFirst = await exports.default.fetch(
        `https://example.test/control/jobs/${jFirstId}`,
        { headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      expect(((await exhaustedFirst.json()) as { job: { status: string } }).job.status).toBe(
        "failed",
      );
    });
  });

  describe("/runner/result signature verification and finish state machine", () => {
    it("rejects missing, malformed, uppercase, tampered, and wrong-secret signatures with 401", async () => {
      const base = {
        job_id: "job_12345678",
        runner_id: "bigg-rigg",
        status: "succeeded",
        output: "ok",
      };
      const validSig = await signObject(base, SHARED_SECRET);

      const badSigs = [
        undefined,
        "",
        "abc",
        "0".repeat(63),
        "0".repeat(65),
        "g".repeat(64),
        validSig.toUpperCase(),
        await signObject(base, LEGION_SECRET),
      ];
      for (const sig of badSigs) {
        const payload = sig === undefined ? base : { ...base, signature: sig };
        const res = await exports.default.fetch("https://example.test/runner/result", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${SHARED_SECRET}`,
          },
          body: JSON.stringify(payload),
        });
        expect(res.status).toBe(401);
        await expect(res.json()).resolves.toEqual({ error: "invalid_signature" });
      }

      // Tampering a field after signing fails verification
      const tampered = await exports.default.fetch("https://example.test/runner/result", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${SHARED_SECRET}`,
        },
        body: JSON.stringify({ ...base, output: "tampered", signature: validSig }),
      });
      expect(tampered.status).toBe(401);
      await expect(tampered.json()).resolves.toEqual({ error: "invalid_signature" });
    });

    it("rejects invalid result payloads, missing job, runner mismatch, and non-running jobs", async () => {
      // Invalid job_id / runner_id (using valid runner secret for bigg-rigg or short-circuiting)
      for (const bad of [
        { job_id: "short", runner_id: "bigg-rigg", status: "succeeded" },
        { job_id: "j".repeat(81), runner_id: "bigg-rigg", status: "succeeded" },
        { job_id: "bad/jobid1", runner_id: "bigg-rigg", status: "succeeded" },
      ]) {
        const res = await submitSignedResult(bad);
        expect(res.status).toBe(400);
        await expect(res.json()).resolves.toEqual({ error: "invalid_result" });
      }

      // Invalid status
      for (const badStatus of ["", "queued", "running", "cancelled", "unknown"]) {
        const res = await submitSignedResult({
          job_id: "job_12345678",
          runner_id: "bigg-rigg",
          status: badStatus,
        });
        expect(res.status).toBe(400);
        await expect(res.json()).resolves.toEqual({ error: "invalid_result_status" });
      }

      // Non-existent job -> 404 job_not_found
      const missing = await submitSignedResult({
        job_id: "job_missing_1234",
        runner_id: "bigg-rigg",
        status: "succeeded",
      });
      expect(missing.status).toBe(404);
      await expect(missing.json()).resolves.toEqual({ error: "job_not_found" });

      // Queued job -> 409 job_not_running
      const queuedRes = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
      const queuedId = ((await queuedRes.json()) as { job: { id: string } }).job.id;
      const notRunning = await submitSignedResult({
        job_id: queuedId,
        runner_id: "bigg-rigg",
        status: "succeeded",
      });
      expect(notRunning.status).toBe(409);
      await expect(notRunning.json()).resolves.toEqual({
        error: "job_not_running",
        status: "queued",
      });

      // Runner mismatch -> 403 runner_mismatch (signed with bigg-legion's own secret)
      const mismatch = await submitSignedResult(
        {
          job_id: queuedId,
          runner_id: "bigg-legion",
          status: "succeeded",
        },
        LEGION_SECRET,
      );
      expect(mismatch.status).toBe(403);
      await expect(mismatch.json()).resolves.toEqual({ error: "runner_mismatch" });

      // Cancelled job -> 409 job_not_running status=cancelled
      await exports.default.fetch(`https://example.test/control/jobs/${queuedId}/cancel`, {
        method: "POST",
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      const cancelledFinish = await submitSignedResult({
        job_id: queuedId,
        runner_id: "bigg-rigg",
        status: "succeeded",
      });
      expect(cancelledFinish.status).toBe(409);
      await expect(cancelledFinish.json()).resolves.toEqual({
        error: "job_not_running",
        status: "cancelled",
      });
    });

    it("persists mechanically_verified, result_captured, failed, truncated output, evidence_sha256, and duplicate idempotency", async () => {
      // 1. Fixed job succeeded with oversized output (>32,000 chars) & custom finished_at
      const r1 = await createControlJob({
        kind: "repo_lint",
        runner_id: "bigg-rigg",
        workspace: "lassy",
      });
      const id1 = ((await r1.json()) as { job: { id: string } }).job.id;
      await claimJob("bigg-rigg");

      const longOutput = "A".repeat(32_500);
      const slicedOutput = longOutput.slice(0, 32_000);
      const finish1 = await submitSignedResult({
        job_id: id1,
        runner_id: "bigg-rigg",
        status: "succeeded",
        exit_code: 0,
        output: longOutput,
        output_truncated: true,
        finished_at: "2026-08-26T20:01:00.000000Z",
      });
      expect(finish1.status).toBe(200);
      await expect(finish1.json()).resolves.toEqual({ ok: true });

      const get1 = await exports.default.fetch(`https://example.test/control/jobs/${id1}`, {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      const job1 = ((await get1.json()) as { job: Record<string, unknown> }).job;
      expect(job1.status).toBe("succeeded");
      expect(job1.verification_status).toBe("mechanically_verified");
      expect(job1.exit_code).toBe(0);
      expect((job1.output as string).length).toBe(32_000);
      expect(job1.output_truncated).toBe(true);
      expect(job1.finished_at).toBe("2026-08-26T20:01:00.000000Z");
      expect(job1.evidence_sha256).toBe(await expectedSha256Hex(slicedOutput));

      // Duplicate submission does not overwrite output or error
      const dup1 = await submitSignedResult({
        job_id: id1,
        runner_id: "bigg-rigg",
        status: "failed",
        output: "should-not-overwrite",
      });
      expect(dup1.status).toBe(200);
      await expect(dup1.json()).resolves.toEqual({ ok: true, duplicate: true });

      const get1Again = await exports.default.fetch(`https://example.test/control/jobs/${id1}`, {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      expect(((await get1Again.json()) as { job: { status: string } }).job.status).toBe("succeeded");

      // 2. opencode_review succeeded -> verification_status = "result_captured"
      const r2 = await createControlJob({
        kind: "opencode_review",
        runner_id: "bigg-rigg",
        workspace: "lassy",
        prompt: "Review",
      });
      const id2 = ((await r2.json()) as { job: { id: string } }).job.id;
      await claimJob("bigg-rigg");
      const finish2 = await submitSignedResult({
        job_id: id2,
        runner_id: "bigg-rigg",
        status: "succeeded",
        exit_code: 0,
        output: "LGTM",
      });
      expect(finish2.status).toBe(200);
      const get2 = await exports.default.fetch(`https://example.test/control/jobs/${id2}`, {
        headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
      });
      const job2 = ((await get2.json()) as { job: Record<string, unknown> }).job;
      expect(job2.verification_status).toBe("result_captured");
      expect(job2.output_truncated).toBe(false);
      expect(job2.finished_at).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}000Z$/);

      // 3. failed / rejected -> verification_status = "failed", non-number exit_code -> null,
      // non-boolean output_truncated -> false, duplicate result -> { ok: true, duplicate: true }
      for (const status of ["failed", "rejected"] as const) {
        const r = await createControlJob({ kind: "health", runner_id: "bigg-rigg" });
        const id = ((await r.json()) as { job: { id: string } }).job.id;
        await claimJob("bigg-rigg");
        const fin = await submitSignedResult({
          job_id: id,
          runner_id: "bigg-rigg",
          status,
          exit_code: "not-a-number",
          output: `${status}-output`,
          output_truncated: "true",
        });
        expect(fin.status).toBe(200);
        const got = await exports.default.fetch(`https://example.test/control/jobs/${id}`, {
          headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
        });
        const job = ((await got.json()) as { job: Record<string, unknown> }).job;
        expect(job.status).toBe(status);
        expect(job.verification_status).toBe("failed");
        expect(job.exit_code).toBeNull();
        expect(job.output_truncated).toBe(false);
        expect(job.evidence_sha256).toBe(await expectedSha256Hex(`${status}-output`));

        const dup = await submitSignedResult({
          job_id: id,
          runner_id: "bigg-rigg",
          status: "succeeded",
          output: "ignored",
        });
        expect(dup.status).toBe(200);
        await expect(dup.json()).resolves.toEqual({ ok: true, duplicate: true });
      }

      // 4. Per-runner secret (bigg-legion) end-to-end claim + signed result with omitted output
      const legionCreated = await createControlJob({ kind: "health", runner_id: "bigg-legion" });
      const legionId = ((await legionCreated.json()) as { job: { id: string } }).job.id;
      const legionClaim = await claimJob("bigg-legion", LEGION_SECRET);
      expect(legionClaim.status).toBe(200);
      const legionFin = await submitSignedResult(
        { job_id: legionId, runner_id: "bigg-legion", status: "succeeded" },
        LEGION_SECRET,
      );
      expect(legionFin.status).toBe(200);
      await expect(legionFin.json()).resolves.toEqual({ ok: true });
      const legionGet = await exports.default.fetch(
        `https://example.test/control/jobs/${legionId}`,
        { headers: { "X-Lassy-Control-Secret": CONTROL_SECRET } },
      );
      const legionJob = ((await legionGet.json()) as { job: Record<string, unknown> }).job;
      expect(legionJob.output).toBe("");
      expect(legionJob.evidence_sha256).toBe(await expectedSha256Hex(""));
    });
  });

  describe("LassyJobQueue Durable Object direct branches", () => {
    it("covers DO-only /claim invalid_runner_id, invalid_result runner_id, JSON catch, and 404", async () => {
      const stub = env.JOBS.getByName("primary");

      for (const body of [{ runner_id: "ab" }, {}]) {
        const badClaimId = await stub.fetch("https://internal/claim", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        expect(badClaimId.status).toBe(400);
        await expect(badClaimId.json()).resolves.toEqual({ error: "invalid_runner_id" });
      }

      const nullClaim = await stub.fetch("https://internal/claim", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "null",
      });
      expect(nullClaim.status).toBe(400);
      await expect(nullClaim.json()).resolves.toEqual({ error: "invalid_request" });

      const badResultRunner = await stub.fetch("https://internal/result", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          job_id: "job_12345678",
          runner_id: "ab",
          status: "succeeded",
        }),
      });
      expect(badResultRunner.status).toBe(400);
      await expect(badResultRunner.json()).resolves.toEqual({ error: "invalid_result" });

      const nullResult = await stub.fetch("https://internal/result", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "null",
      });
      expect(nullResult.status).toBe(400);
      await expect(nullResult.json()).resolves.toEqual({ error: "invalid_request" });

      const badJsonJobs = await stub.fetch("https://internal/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{bad",
      });
      expect(badJsonJobs.status).toBe(400);
      await expect(badJsonJobs.json()).resolves.toEqual({ error: "invalid_request" });

      const notFound = await stub.fetch("https://internal/nonexistent");
      expect(notFound.status).toBe(404);
      await expect(notFound.json()).resolves.toEqual({ error: "not_found" });
    });
  });

  describe("helper edge cases", () => {
    it("validateCreateJob enforces boundaries across all fields", () => {
      expect(validateCreateJob({ kind: "health", runner_id: "abc" })).toEqual({
        kind: "health",
        runner_id: "abc",
        workspace: null,
        prompt: null,
        idempotency_key: null,
      });
      expect(
        validateCreateJob({
          kind: "repo_lint",
          runner_id: "r".repeat(64),
          workspace: "w",
          idempotency_key: "k".repeat(8),
        }),
      ).toMatchObject({ kind: "repo_lint", workspace: "w", idempotency_key: "k".repeat(8) });
      expect(
        validateCreateJob({
          kind: "opencode_review",
          runner_id: "runner-1",
          workspace: "w".repeat(64),
          prompt: "p".repeat(4000),
          idempotency_key: "k".repeat(80),
        }),
      ).toMatchObject({ kind: "opencode_review" });

      expect(() => validateCreateJob({ kind: "health", runner_id: "ab" })).toThrow(
        "invalid_runner_id",
      );
      expect(() => validateCreateJob({ kind: "health", runner_id: "r".repeat(65) })).toThrow(
        "invalid_runner_id",
      );
      expect(() => validateCreateJob({ kind: "repo_test", runner_id: "abc" })).toThrow(
        "registered_workspace_required",
      );
      expect(() =>
        validateCreateJob({ kind: "repo_test", runner_id: "abc", workspace: "w".repeat(65) }),
      ).toThrow("registered_workspace_required");
      expect(() =>
        validateCreateJob({ kind: "health", runner_id: "abc", workspace: "" }),
      ).toThrow("health_has_no_workspace");
      expect(() =>
        validateCreateJob({
          kind: "opencode_review",
          runner_id: "abc",
          workspace: "lassy",
          prompt: "p".repeat(4001),
        }),
      ).toThrow("review_prompt_required");
      expect(() =>
        validateCreateJob({
          kind: "health",
          runner_id: "abc",
          prompt: "",
        }),
      ).toThrow("prompt_not_allowed");
      expect(() =>
        validateCreateJob({
          kind: "health",
          runner_id: "abc",
          idempotency_key: "1234567",
        }),
      ).toThrow("invalid_idempotency_key");
      expect(() =>
        validateCreateJob({
          kind: "health",
          runner_id: "abc",
          idempotency_key: "k".repeat(81),
        }),
      ).toThrow("invalid_idempotency_key");
    });

    it("canonicalJson handles primitives, empty containers, and nested objects inside arrays", () => {
      expect(canonicalJson(null)).toBe("null");
      expect(canonicalJson(true)).toBe("true");
      expect(canonicalJson(42)).toBe("42");
      expect(canonicalJson("a\"b")).toBe('"a\\"b"');
      expect(canonicalJson({})).toBe("{}");
      expect(canonicalJson([])).toBe("[]");
      expect(canonicalJson([{ z: 1, a: 2 }, [3, { y: 1, x: 2 }]])).toBe(
        '[{"a":2,"z":1},[3,{"x":2,"y":1}]]',
      );
    });

    it("runnerSecretName, runnerSecret, and signObject cover boundaries and misconfiguration refusal", async () => {
      expect(runnerSecretName("ab")).toBeNull();
      expect(runnerSecretName("abc")).toBe("LASSY_RUNNER_SECRET__ABC");
      expect(runnerSecretName("runner-01")).toBe("LASSY_RUNNER_SECRET__RUNNER_01");
      expect(runnerSecretName("a".repeat(64))).toBe(`LASSY_RUNNER_SECRET__${"A".repeat(64)}`);
      expect(runnerSecretName("a".repeat(65))).toBeNull();

      expect(runnerSecret(envWith(), "ab")).toBeNull();
      expect(runnerSecret(envWith(), "bigg-legion")).toBe(LEGION_SECRET);
      expect(runnerSecret(envWith(), "bigg-rigg")).toBe(SHARED_SECRET);
      expect(runnerSecret(envWith(), "Bigg-Rigg")).toBe(SHARED_SECRET);
      expect(
        runnerSecret(envWith({ LASSY_RUNNER_SECRET__CUSTOM_PC: "too-short" }), "custom-pc"),
      ).toBeNull();
      expect(runnerSecret(envWith({ LASSY_RUNNER_SECRET: "short" }), "bigg-rigg")).toBeNull();

      await expect(signObject({ a: 1 }, "x".repeat(31))).rejects.toThrow(
        "runner secret is too short",
      );
      await expect(signObject({ a: 1 }, "x".repeat(32))).resolves.toMatch(/^[0-9a-f]{64}$/);
    });
  });
});
