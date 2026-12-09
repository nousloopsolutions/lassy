/// <reference types="@cloudflare/vitest-plugin/types" />
import { env, exports } from "cloudflare:workers";
import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { signObject } from "../src/index";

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

async function claimJob(runnerId: string) {
  return exports.default.fetch("https://example.test/runner/claim", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${RUNNER_SECRET}`,
    },
    body: JSON.stringify({ runner_id: runnerId }),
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

describe("GET /control/jobs limit validation", () => {
  it("rejects non-numeric, empty, zero, and negative limit parameters with 400 invalid_limit", async () => {
    await createJob("runner-limit-bad", "limit-test-job-1");
    await createJob("runner-limit-bad", "limit-test-job-2");

    for (const badLimit of ["abc", "", "-1", "0", "1.5", "99999999999999999999"]) {
      const res = await exports.default.fetch(
        `https://example.test/control/jobs?limit=${encodeURIComponent(badLimit)}`,
        {
          headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
        },
      );
      expect(res.status, `expected 400 for limit=${JSON.stringify(badLimit)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_limit" });
    }
  });

  it("uses default 20 when omitted and clamps valid positive integers to 1..50", async () => {
    await createJob("runner-limit-ok", "limit-valid-job-1");
    await createJob("runner-limit-ok", "limit-valid-job-2");

    const oneRes = await exports.default.fetch("https://example.test/control/jobs?limit=1", {
      headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
    });
    expect(oneRes.status).toBe(200);
    const oneBody = (await oneRes.json()) as { jobs: unknown[] };
    expect(oneBody.jobs).toHaveLength(1);

    const clampedRes = await exports.default.fetch("https://example.test/control/jobs?limit=999", {
      headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
    });
    expect(clampedRes.status).toBe(200);
    const clampedBody = (await clampedRes.json()) as { jobs: unknown[] };
    expect(clampedBody.jobs.length).toBeGreaterThanOrEqual(2);

    const defaultRes = await exports.default.fetch("https://example.test/control/jobs", {
      headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
    });
    expect(defaultRes.status).toBe(200);
  });
});

describe("/runner/result attempt validation and stale-attempt protection", () => {
  it("rejects stale attempt after >15-min re-claim while accepting the current attempt", async () => {
    const runnerId = "runner-stale-1";
    const jobId = await createJob(runnerId, "stale-attempt-job-1");

    // Claim #1 (attempts = 1)
    const claim1 = await claimJob(runnerId);
    expect(claim1.status).toBe(200);
    const env1 = (await claim1.json()) as { id: string };
    expect(env1.id).toBe(jobId);

    // Simulate >15 min elapsed so claim() treats attempt #1 as stale and re-queues it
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

    // Claim #2 (attempts = 2)
    const claim2 = await claimJob(runnerId);
    expect(claim2.status).toBe(200);
    const env2 = (await claim2.json()) as { id: string };
    expect(env2.id).toBe(jobId);

    // Stale runner submits result for attempt 1 -> must be rejected with 409 stale_attempt
    const staleRes = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "stale attempt 1 output",
      attempt: 1,
    });
    expect(staleRes.status).toBe(409);
    await expect(staleRes.json()).resolves.toMatchObject({
      error: "stale_attempt",
      expected_attempt: 2,
      got_attempt: 1,
    });

    // Job must still be running at attempts=2
    const midGet = await exports.default.fetch(`https://example.test/control/jobs/${jobId}`, {
      headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
    });
    expect(midGet.status).toBe(200);
    const midJob = (await midGet.json()) as { job: { status: string; attempts: number; output: string | null } };
    expect(midJob.job.status).toBe("running");
    expect(midJob.job.attempts).toBe(2);
    expect(midJob.job.output).toBeNull();

    // Current runner submits result for attempt 2 -> succeeds
    const validRes = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "attempt 2 succeeded",
      attempt: 2,
    });
    expect(validRes.status).toBe(200);
    await expect(validRes.json()).resolves.toEqual({ ok: true });

    const finalGet = await exports.default.fetch(`https://example.test/control/jobs/${jobId}`, {
      headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
    });
    expect(finalGet.status).toBe(200);
    const finalJob = (await finalGet.json()) as { job: { status: string; attempts: number; output: string } };
    expect(finalJob.job.status).toBe("succeeded");
    expect(finalJob.job.attempts).toBe(2);
    expect(finalJob.job.output).toBe("attempt 2 succeeded");

    // Stale attempt 1 arriving even after completion is still 409 stale_attempt (not duplicate)
    const lateStaleRes = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "very late stale attempt 1",
      attempt: 1,
    });
    expect(lateStaleRes.status).toBe(409);
    await expect(lateStaleRes.json()).resolves.toMatchObject({
      error: "stale_attempt",
      expected_attempt: 2,
      got_attempt: 1,
    });

    // Idempotent retry of current attempt 2 returns duplicate: true
    const dupRes = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "attempt 2 succeeded",
      attempt: 2,
    });
    expect(dupRes.status).toBe(200);
    await expect(dupRes.json()).resolves.toEqual({ ok: true, duplicate: true });
  });

  it("rejects malformed attempt values with 400 invalid_attempt", async () => {
    const runnerId = "runner-bad-attempt";
    const jobId = await createJob(runnerId, "bad-attempt-job-1");
    const claim1 = await claimJob(runnerId);
    expect(claim1.status).toBe(200);

    for (const badAttempt of ["abc", 0, -1, 1.5]) {
      const res = await submitResult({
        job_id: jobId,
        runner_id: runnerId,
        status: "succeeded",
        output: "ignored",
        attempt: badAttempt,
      });
      expect(res.status, `expected 400 for attempt=${JSON.stringify(badAttempt)}`).toBe(400);
      await expect(res.json()).resolves.toEqual({ error: "invalid_attempt" });
    }
  });

  it("still accepts results without attempt for backwards compatibility with JobResult", async () => {
    const runnerId = "runner-compat";
    const jobId = await createJob(runnerId, "compat-no-attempt-job-1");
    const claim1 = await claimJob(runnerId);
    expect(claim1.status).toBe(200);

    const res = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "legacy runner output",
    });
    expect(res.status).toBe(200);
    await expect(res.json()).resolves.toEqual({ ok: true });
  });
});
