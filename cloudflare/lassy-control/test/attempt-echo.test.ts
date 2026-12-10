/// <reference types="@cloudflare/vitest-plugin/types" />
import { env, exports } from "cloudflare:workers";
import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { LassyJobQueue, signObject } from "../src/index";

const CONTROL_SECRET = "control-test-secret-32-characters-long";
const RUNNER_SECRET = "runner-test-secret-32-characters-long";

async function createJob(runnerId: string, idempotencyKey: string) {
  const response = await exports.default.fetch("https://example.test/control/jobs", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Lassy-Control-Secret": CONTROL_SECRET,
    },
    body: JSON.stringify({
      kind: "health",
      runner_id: runnerId,
      idempotency_key: idempotencyKey,
    }),
  });
  expect(response.status).toBe(201);
  const data = (await response.json()) as { job: { id: string } };
  return data.job.id;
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

async function submitResult(payload: Record<string, unknown>) {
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

describe("Runner attempt echo and attempt_required enforcement", () => {
  it("includes signed attempts in /runner/claim when supports_attempt is true and rejects missing attempt on /runner/result", async () => {
    const runnerId = "runner-echo-1";
    const jobId = await createJob(runnerId, "echo-attempt-job-1");

    const claim1 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim1.status).toBe(200);
    const envelope = (await claim1.json()) as Record<string, unknown>;
    expect(envelope.id).toBe(jobId);
    expect(envelope.attempts).toBe(1);
    const { signature, ...unsigned } = envelope;
    expect(signature).toBe(await signObject(unsigned, RUNNER_SECRET));

    // Missing attempt must be rejected with 400 invalid_attempt while running
    const missingWhileRunning = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "missing attempt",
    });
    expect(missingWhileRunning.status).toBe(400);
    await expect(missingWhileRunning.json()).resolves.toEqual({ error: "invalid_attempt" });

    // Submitting matching attempt=1 succeeds
    const valid = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "echoed attempt 1",
      attempt: envelope.attempts,
    });
    expect(valid.status).toBe(200);
    await expect(valid.json()).resolves.toEqual({ ok: true });

    // Missing attempt after completion still gets 400 invalid_attempt, not duplicate: true
    const missingAfterDone = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "missing attempt after completion",
    });
    expect(missingAfterDone.status).toBe(400);
    await expect(missingAfterDone.json()).resolves.toEqual({ error: "invalid_attempt" });

    // Idempotent duplicate with matching attempt=1 still returns duplicate: true
    const dup = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "echoed attempt 1",
      attempt: 1,
    });
    expect(dup.status).toBe(200);
    await expect(dup.json()).resolves.toEqual({ ok: true, duplicate: true });
  });

  it("rejects stale attempt=1 (and missing attempt) after >15-min re-claim when supports_attempt is true", async () => {
    const runnerId = "runner-echo-stale";
    const jobId = await createJob(runnerId, "echo-stale-job-1");

    const claim1 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim1.status).toBe(200);
    const env1 = (await claim1.json()) as { id: string; attempts: number };
    expect(env1.attempts).toBe(1);

    const sixteenMinutesAgo = new Date(Date.now() - 16 * 60_000)
      .toISOString()
      .replace(/\.(\d{3})Z$/, ".$1000Z");
    const queueStub = env.JOBS.getByName("primary");
    await runInDurableObject(queueStub, (_instance, state) => {
      state.storage.sql.exec(
        "UPDATE jobs SET claimed_at = ? WHERE id = ?",
        sixteenMinutesAgo,
        jobId,
      );
    });

    const claim2 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim2.status).toBe(200);
    const env2 = (await claim2.json()) as { id: string; attempts: number; signature: string };
    expect(env2.attempts).toBe(2);
    const { signature, ...unsigned2 } = env2;
    expect(signature).toBe(await signObject(unsigned2, RUNNER_SECRET));

    const staleAttempt1 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "rejected",
      output: "stale attempt 1 rejected result",
      attempt: env1.attempts,
    });
    expect(staleAttempt1.status).toBe(409);
    await expect(staleAttempt1.json()).resolves.toMatchObject({
      error: "stale_attempt",
      expected_attempt: 2,
      got_attempt: 1,
    });

    const missingAttempt = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "missing attempt",
    });
    expect(missingAttempt.status).toBe(400);
    await expect(missingAttempt.json()).resolves.toEqual({ error: "invalid_attempt" });

    const validAttempt2 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "attempt 2 succeeded",
      attempt: env2.attempts,
    });
    expect(validAttempt2.status).toBe(200);
    await expect(validAttempt2.json()).resolves.toEqual({ ok: true });
  });

  it("rejects stale results lacking attempt with 400 invalid_attempt when claimed with supports_attempt: true", async () => {
    const runnerId = "runner-echo-stale-no-attempt";
    const jobId = await createJob(runnerId, "echo-stale-no-attempt-1");

    const claim1 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim1.status).toBe(200);

    const sixteenMinutesAgo = new Date(Date.now() - 16 * 60_000)
      .toISOString()
      .replace(/\.(\d{3})Z$/, ".$1000Z");
    const queueStub = env.JOBS.getByName("primary");
    await runInDurableObject(queueStub, (_instance, state) => {
      state.storage.sql.exec(
        "UPDATE jobs SET claimed_at = ? WHERE id = ?",
        sixteenMinutesAgo,
        jobId,
      );
    });

    const claim2 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim2.status).toBe(200);

    // Stale runner omits attempt -> must get 400 invalid_attempt (not 200 ok!)
    const staleNoAttempt = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "stale result omitting attempt",
    });
    expect(staleNoAttempt.status).toBe(400);
    await expect(staleNoAttempt.json()).resolves.toEqual({ error: "invalid_attempt" });
  });

  it("allows omitting attempt only during the temporary 1-release compatibility window when supports_attempt is omitted", async () => {
    // TEMPORARY compatibility window: remove once all deployed runners send supports_attempt: true.
    const runnerId = "runner-temp-compat";
    const jobId = await createJob(runnerId, "temp-compat-job-1");

    const legacyClaim = await claimJob(runnerId);
    expect(legacyClaim.status).toBe(200);
    const legacyEnv = (await legacyClaim.json()) as Record<string, unknown>;
    expect(legacyEnv).not.toHaveProperty("attempts");
    const { signature, ...unsigned } = legacyEnv;
    expect(signature).toBe(await signObject(unsigned, RUNNER_SECRET));

    const legacyResult = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "legacy runner without attempt",
    });
    expect(legacyResult.status).toBe(200);
    await expect(legacyResult.json()).resolves.toEqual({ ok: true });
  });

  it("upgrades attempt_required on re-claim with supports_attempt and does not downgrade once enabled", async () => {
    const queueStub = env.JOBS.getByName("primary");
    const sixteenMinutesAgo = new Date(Date.now() - 16 * 60_000)
      .toISOString()
      .replace(/\.(\d{3})Z$/, ".$1000Z");

    // 1. Legacy claim -> timeout -> upgraded claim with supports_attempt: true
    const upgradeRunner = "runner-upgrade-1";
    const upgradeJobId = await createJob(upgradeRunner, "upgrade-compat-job-1");
    const c1 = await claimJob(upgradeRunner);
    expect(c1.status).toBe(200);
    expect((await c1.json()) as Record<string, unknown>).not.toHaveProperty("attempts");

    await runInDurableObject(queueStub, (_instance, state) => {
      state.storage.sql.exec(
        "UPDATE jobs SET claimed_at = ? WHERE id = ?",
        sixteenMinutesAgo,
        upgradeJobId,
      );
    });

    const c2 = await claimJob(upgradeRunner, { supports_attempt: true });
    expect(c2.status).toBe(200);
    const env2 = (await c2.json()) as { attempts: number };
    expect(env2.attempts).toBe(2);

    // Late legacy result without attempt from claim #1 is now rejected with 400 invalid_attempt
    const lateLegacy = await submitResult({
      job_id: upgradeJobId,
      runner_id: upgradeRunner,
      status: "failed",
      output: "late legacy",
    });
    expect(lateLegacy.status).toBe(400);
    await expect(lateLegacy.json()).resolves.toEqual({ error: "invalid_attempt" });

    // 2. Opted-in job cannot downgrade attempt_required back to 0 on re-claim
    const stickyRunner = "runner-sticky-1";
    const stickyJobId = await createJob(stickyRunner, "sticky-attempt-job-1");
    const s1 = await claimJob(stickyRunner, { supports_attempt: true });
    expect(s1.status).toBe(200);

    await runInDurableObject(queueStub, (_instance, state) => {
      state.storage.sql.exec(
        "UPDATE jobs SET claimed_at = ? WHERE id = ?",
        sixteenMinutesAgo,
        stickyJobId,
      );
    });

    const s2 = await claimJob(stickyRunner);
    expect(s2.status).toBe(200);
    const sEnv2 = (await s2.json()) as { attempts: number };
    expect(sEnv2.attempts).toBe(2);

    const noAttemptOnSticky = await submitResult({
      job_id: stickyJobId,
      runner_id: stickyRunner,
      status: "succeeded",
      output: "attempted downgrade",
    });
    expect(noAttemptOnSticky.status).toBe(400);
    await expect(noAttemptOnSticky.json()).resolves.toEqual({ error: "invalid_attempt" });
  });

  it("idempotently migrates legacy jobs table lacking attempt_required column", async () => {
    const migrationStub = env.JOBS.getByName("migration-test-do");
    await runInDurableObject(migrationStub, (_instance, state) => {
      state.storage.sql.exec("DROP TABLE IF EXISTS jobs");
      state.storage.sql.exec(`
        CREATE TABLE jobs (
          id TEXT PRIMARY KEY,
          kind TEXT NOT NULL,
          workspace TEXT,
          prompt TEXT,
          runner_id TEXT NOT NULL,
          status TEXT NOT NULL,
          created_at TEXT NOT NULL,
          claimed_at TEXT,
          finished_at TEXT,
          exit_code INTEGER,
          output TEXT,
          output_truncated INTEGER NOT NULL DEFAULT 0,
          idempotency_key TEXT UNIQUE,
          attempts INTEGER NOT NULL DEFAULT 0,
          evidence_sha256 TEXT,
          verification_status TEXT NOT NULL DEFAULT 'pending'
        )
      `);
      state.storage.sql.exec(
        `INSERT INTO jobs (id, kind, runner_id, status, created_at, attempts)
         VALUES ('job_legacy_0001', 'health', 'runner-migrated', 'running', '2026-08-26T20:00:00.000000Z', 1)`,
      );

      // Run constructor migration twice to prove idempotency
      const queueEnv = env as unknown as ConstructorParameters<typeof LassyJobQueue>[1];
      new LassyJobQueue(state, queueEnv);
      new LassyJobQueue(state, queueEnv);

      const cols = state.storage.sql.exec<{ name: string }>("PRAGMA table_info(jobs)").toArray();
      expect(cols.some((c) => c.name === "attempt_required")).toBe(true);

      const row = state.storage.sql
        .exec<{ attempt_required: number }>("SELECT attempt_required FROM jobs WHERE id = 'job_legacy_0001'")
        .toArray()[0];
      expect(row?.attempt_required).toBe(0);
    });
  });

  it("matches Python runner HMAC vectors with and without attempts/attempt", async () => {
    const envelopeWithAttempts = {
      attempts: 2,
      expires_at: "2026-08-26T20:05:00.123000Z",
      id: "job_12345678",
      issued_at: "2026-08-26T20:00:00.123000Z",
      kind: "health",
      nonce: "1234567890123456",
      prompt: null,
      workspace: null,
    };
    await expect(signObject(envelopeWithAttempts, RUNNER_SECRET)).resolves.toBe(
      "b3b318a20342ec46accedf302f68bfbdbb91c3043db9f7c3932d640c34f1d0e9",
    );

    const resultWithAttempt = {
      attempt: 2,
      exit_code: 0,
      finished_at: "2026-08-26T20:00:01.123000Z",
      job_id: "job_12345678",
      output: "ok",
      output_truncated: false,
      runner_id: "bigg-rigg",
      started_at: "2026-08-26T20:00:00.123000Z",
      status: "succeeded",
    };
    await expect(signObject(resultWithAttempt, RUNNER_SECRET)).resolves.toBe(
      "ad223934d0e99150072e975fb817c5417cba113d09c8ea8d6d207bedc349a5af",
    );
  });
});
