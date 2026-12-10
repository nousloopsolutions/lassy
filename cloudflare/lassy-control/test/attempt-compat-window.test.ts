/// <reference types="@cloudflare/vitest-plugin/types" />
import { env, exports } from "cloudflare:workers";
import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { ATTEMPT_COMPAT_WINDOW_REMOVAL_DATE, signObject } from "../src/index";

const CONTROL_SECRET = "control-test-secret-32-characters-long";
const RUNNER_SECRET = "runner-test-secret-32-characters-long";

function sixteenMinutesAgoIso(): string {
  return new Date(Date.now() - 16 * 60_000)
    .toISOString()
    .replace(/\.(\d{3})Z$/, ".$1000Z");
}

async function expireClaimInDo(jobId: string): Promise<void> {
  const queueStub = env.JOBS.getByName("primary");
  const staleAt = sixteenMinutesAgoIso();
  await runInDurableObject(queueStub, (_instance, state) => {
    state.storage.sql.exec(
      "UPDATE jobs SET claimed_at = ? WHERE id = ?",
      staleAt,
      jobId,
    );
  });
}

async function getJobRowInDo(jobId: string): Promise<{ attempts: number; attempt_required: number; status: string }> {
  const queueStub = env.JOBS.getByName("primary");
  let row: { attempts: number; attempt_required: number; status: string } | undefined;
  await runInDurableObject(queueStub, (_instance, state) => {
    row = state.storage.sql
      .exec<{ attempts: number; attempt_required: number; status: string }>(
        "SELECT attempts, attempt_required, status FROM jobs WHERE id = ?",
        jobId,
      )
      .toArray()[0];
  });
  if (!row) throw new Error(`Missing DO row for ${jobId}`);
  return row;
}

async function createJob(runnerId: string, idempotencyKey: string): Promise<string> {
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

async function claimJob(runnerId: string, extra: Record<string, unknown> = {}): Promise<Response> {
  return exports.default.fetch("https://example.test/runner/claim", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${RUNNER_SECRET}`,
    },
    body: JSON.stringify({ runner_id: runnerId, ...extra }),
  });
}

async function submitResult(payload: Record<string, unknown>): Promise<Response> {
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

async function getControlJob(jobId: string): Promise<{
  status: string;
  attempts: number;
  output: string | null;
}> {
  const res = await exports.default.fetch(`https://example.test/control/jobs/${jobId}`, {
    headers: { "X-Lassy-Control-Secret": CONTROL_SECRET },
  });
  expect(res.status).toBe(200);
  const body = (await res.json()) as {
    job: { status: string; attempts: number; output: string | null };
  };
  return body.job;
}

describe("Attempt compatibility window", () => {
  it("exports a valid ISO removal date constant for the temporary compatibility window", () => {
    expect(typeof ATTEMPT_COMPAT_WINDOW_REMOVAL_DATE).toBe("string");
    expect(ATTEMPT_COMPAT_WINDOW_REMOVAL_DATE).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    const parsed = new Date(`${ATTEMPT_COMPAT_WINDOW_REMOVAL_DATE}T00:00:00Z`);
    expect(Number.isNaN(parsed.getTime())).toBe(false);
    expect(parsed.toISOString().slice(0, 10)).toBe(ATTEMPT_COMPAT_WINDOW_REMOVAL_DATE);
    expect(ATTEMPT_COMPAT_WINDOW_REMOVAL_DATE > "2026-12-10").toBe(true);
  });

  it("upgrades job from old runner (no supports_attempt) to new runner (supports_attempt: true) on re-claim", async () => {
    const runnerId = "runner-compat-old-to-new";
    const jobId = await createJob(runnerId, "compat-old-to-new-1");

    // Attempt 1: old runner omits supports_attempt -> attempt_required stays 0, envelope omits attempts
    const claim1 = await claimJob(runnerId);
    expect(claim1.status).toBe(200);
    const env1 = (await claim1.json()) as Record<string, unknown>;
    expect(env1.id).toBe(jobId);
    expect(env1).not.toHaveProperty("attempts");
    const { signature: sig1, ...unsigned1 } = env1;
    expect(sig1).toBe(await signObject(unsigned1, RUNNER_SECRET));
    expect(await getJobRowInDo(jobId)).toEqual({
      attempts: 1,
      attempt_required: 0,
      status: "running",
    });

    await expireClaimInDo(jobId);

    // Attempt 2: new runner sends supports_attempt: true -> upgrades attempt_required to 1 and signs attempts=2
    const claim2 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim2.status).toBe(200);
    const env2 = (await claim2.json()) as Record<string, unknown>;
    expect(env2.id).toBe(jobId);
    expect(env2.attempts).toBe(2);
    const { signature: sig2, ...unsigned2 } = env2;
    expect(sig2).toBe(await signObject(unsigned2, RUNNER_SECRET));
    expect(await getJobRowInDo(jobId)).toEqual({
      attempts: 2,
      attempt_required: 1,
      status: "running",
    });

    // Late old-runner result (omitting attempt) is rejected with 400 invalid_attempt and does not mutate job
    const lateOldNoAttempt = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "late old runner output",
    });
    expect(lateOldNoAttempt.status).toBe(400);
    await expect(lateOldNoAttempt.json()).resolves.toEqual({ error: "invalid_attempt" });

    // Stale attempt 1 is rejected with 409 stale_attempt
    const staleAttempt1 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "stale attempt 1",
      attempt: 1,
    });
    expect(staleAttempt1.status).toBe(409);
    await expect(staleAttempt1.json()).resolves.toMatchObject({
      error: "stale_attempt",
      expected_attempt: 2,
      got_attempt: 1,
    });

    expect(await getControlJob(jobId)).toMatchObject({
      status: "running",
      attempts: 2,
      output: null,
    });

    // New runner submits attempt=2 -> accepted
    const validAttempt2 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "new runner attempt 2 succeeded",
      attempt: 2,
    });
    expect(validAttempt2.status).toBe(200);
    await expect(validAttempt2.json()).resolves.toEqual({ ok: true });

    expect(await getControlJob(jobId)).toMatchObject({
      status: "succeeded",
      attempts: 2,
      output: "new runner attempt 2 succeeded",
    });

    // Post-completion checks: missing attempt still gets 400, stale attempt=1 gets 409, attempt=2 gets duplicate
    const lateNoAttemptAfterDone = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "late old after done",
    });
    expect(lateNoAttemptAfterDone.status).toBe(400);
    await expect(lateNoAttemptAfterDone.json()).resolves.toEqual({ error: "invalid_attempt" });

    const lateStaleAfterDone = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "late attempt 1 after done",
      attempt: 1,
    });
    expect(lateStaleAfterDone.status).toBe(409);

    const dupAttempt2 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "new runner attempt 2 succeeded",
      attempt: 2,
    });
    expect(dupAttempt2.status).toBe(200);
    await expect(dupAttempt2.json()).resolves.toEqual({ ok: true, duplicate: true });
  });

  it("keeps attempt_required sticky when new runner claims first and old runner (no supports_attempt) re-claims", async () => {
    const runnerId = "runner-compat-new-to-old";
    const jobId = await createJob(runnerId, "compat-new-to-old-1");

    // Attempt 1: new runner opts in
    const claim1 = await claimJob(runnerId, { supports_attempt: true });
    expect(claim1.status).toBe(200);
    const env1 = (await claim1.json()) as Record<string, unknown>;
    expect(env1.attempts).toBe(1);
    expect(await getJobRowInDo(jobId)).toEqual({
      attempts: 1,
      attempt_required: 1,
      status: "running",
    });

    await expireClaimInDo(jobId);

    // Attempt 2: old runner re-claims without supports_attempt -> attempt_required remains 1 and attempts=2 is signed
    const claim2 = await claimJob(runnerId);
    expect(claim2.status).toBe(200);
    const env2 = (await claim2.json()) as Record<string, unknown>;
    expect(env2.attempts).toBe(2);
    const { signature: sig2, ...unsigned2 } = env2;
    expect(sig2).toBe(await signObject(unsigned2, RUNNER_SECRET));
    expect(await getJobRowInDo(jobId)).toEqual({
      attempts: 2,
      attempt_required: 1,
      status: "running",
    });

    // Stale attempt 1 from new runner is rejected with 409 stale_attempt
    const staleAttempt1 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "stale new runner attempt 1",
      attempt: 1,
    });
    expect(staleAttempt1.status).toBe(409);
    await expect(staleAttempt1.json()).resolves.toMatchObject({
      error: "stale_attempt",
      expected_attempt: 2,
      got_attempt: 1,
    });

    // Result omitting attempt cannot downgrade attempt_required -> rejected with 400 invalid_attempt
    const omittedAttempt = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "downgrade attempt",
    });
    expect(omittedAttempt.status).toBe(400);
    await expect(omittedAttempt.json()).resolves.toEqual({ error: "invalid_attempt" });

    // Valid attempt=2 succeeds
    const validAttempt2 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "attempt 2 completed",
      attempt: 2,
    });
    expect(validAttempt2.status).toBe(200);
    await expect(validAttempt2.json()).resolves.toEqual({ ok: true });
    expect(await getControlJob(jobId)).toMatchObject({
      status: "succeeded",
      attempts: 2,
      output: "attempt 2 completed",
    });
  });

  it("allows omitting attempt across re-claims when neither claim enables supports_attempt, while still rejecting explicit stale attempts", async () => {
    const runnerId = "runner-compat-old-to-old";
    const jobId = await createJob(runnerId, "compat-old-to-old-1");

    const claim1 = await claimJob(runnerId);
    expect(claim1.status).toBe(200);
    expect((await claim1.json()) as Record<string, unknown>).not.toHaveProperty("attempts");

    await expireClaimInDo(jobId);

    // Explicit supports_attempt: false also keeps attempt_required at 0
    const claim2 = await claimJob(runnerId, { supports_attempt: false });
    expect(claim2.status).toBe(200);
    const env2 = (await claim2.json()) as Record<string, unknown>;
    expect(env2).not.toHaveProperty("attempts");
    expect(await getJobRowInDo(jobId)).toEqual({
      attempts: 2,
      attempt_required: 0,
      status: "running",
    });

    // Explicit stale attempt=1 is still rejected even when attempt_required === 0
    const staleAttempt1 = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "failed",
      output: "stale explicit attempt 1",
      attempt: 1,
    });
    expect(staleAttempt1.status).toBe(409);
    await expect(staleAttempt1.json()).resolves.toMatchObject({
      error: "stale_attempt",
      expected_attempt: 2,
      got_attempt: 1,
    });

    // Old runner result omitting attempt is accepted during the compatibility window
    const compatResult = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "old runner attempt 2 completed",
    });
    expect(compatResult.status).toBe(200);
    await expect(compatResult.json()).resolves.toEqual({ ok: true });

    // Idempotent duplicate without attempt also returns duplicate: true when attempt_required === 0
    const dupCompat = await submitResult({
      job_id: jobId,
      runner_id: runnerId,
      status: "succeeded",
      output: "old runner attempt 2 completed",
    });
    expect(dupCompat.status).toBe(200);
    await expect(dupCompat.json()).resolves.toEqual({ ok: true, duplicate: true });
  });

  it("enforces the three-attempt limit across mixed old and new runner re-claims", async () => {
    const runnerId = "runner-compat-three-strikes";
    const jobId = await createJob(runnerId, "compat-three-strikes-1");

    // Claim 1: old runner
    const c1 = await claimJob(runnerId);
    expect(c1.status).toBe(200);
    expect((await c1.json()) as Record<string, unknown>).not.toHaveProperty("attempts");
    await expireClaimInDo(jobId);

    // Claim 2: new runner
    const c2 = await claimJob(runnerId, { supports_attempt: true });
    expect(c2.status).toBe(200);
    expect(((await c2.json()) as { attempts: number }).attempts).toBe(2);
    await expireClaimInDo(jobId);

    // Claim 3: old runner (sticky attempt_required === 1 -> receives attempts: 3)
    const c3 = await claimJob(runnerId);
    expect(c3.status).toBe(200);
    expect(((await c3.json()) as { attempts: number }).attempts).toBe(3);
    await expireClaimInDo(jobId);

    // Claim 4: exceeds 3 claims -> fails job and returns 204
    const c4 = await claimJob(runnerId, { supports_attempt: true });
    expect(c4.status).toBe(204);
    expect(await getControlJob(jobId)).toMatchObject({
      status: "failed",
      attempts: 3,
      output: "Runner did not return a result after three claims.",
    });
  });
});
