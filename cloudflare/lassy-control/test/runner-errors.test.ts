import { exports } from "cloudflare:workers";
import { describe, expect, it } from "vitest";
import worker, { signObject } from "../src/index";

const CONTROL_SECRET = "control-test-secret-32-characters-long";
const RUNNER_SECRET = "runner-test-secret-32-characters-long";

function makeStubEnv(doFetch: () => Promise<Response>) {
  return {
    JOBS: {
      getByName: () => ({ fetch: doFetch }),
    },
    LASSY_RUNNER_SECRET: RUNNER_SECRET,
    LASSY_CONTROL_SECRET: CONTROL_SECRET,
  } as unknown as Parameters<typeof worker.fetch>[1];
}

describe("/runner/claim non-OK Durable Object response handling", () => {
  it("passes through a 400 JSON error from the DO without signing a 200 envelope", async () => {
    const env = makeStubEnv(async () =>
      Response.json({ error: "invalid_request" }, { status: 400 }),
    );
    const req = new Request("https://example.test/runner/claim", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${RUNNER_SECRET}`,
      },
      body: JSON.stringify({ runner_id: "bigg-rigg" }),
    });

    const res = await worker.fetch(req, env);
    expect(res.status).toBe(400);
    const data = (await res.json()) as Record<string, unknown>;
    expect(data).toEqual({ error: "invalid_request" });
    expect(data).not.toHaveProperty("signature");
  });

  it("passes through a 500 non-JSON error from the DO without throwing SyntaxError", async () => {
    const env = makeStubEnv(
      async () => new Response("internal error", { status: 500 }),
    );
    const req = new Request("https://example.test/runner/claim", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${RUNNER_SECRET}`,
      },
      body: JSON.stringify({ runner_id: "bigg-rigg" }),
    });

    const res = await worker.fetch(req, env);
    expect(res.status).toBe(500);
    await expect(res.text()).resolves.toBe("internal error");
  });
});

describe("/runner/result body parsing and DO passthrough (PR #5 readBounded verification)", () => {
  it("returns 400 invalid_json on malformed JSON without throwing", async () => {
    const res = await exports.default.fetch("https://example.test/runner/result", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${RUNNER_SECRET}`,
      },
      body: "{not-valid-json",
    });
    expect(res.status).toBe(400);
    await expect(res.json()).resolves.toEqual({ error: "invalid_json" });
  });

  it("returns 413 request_too_large on oversized body without throwing", async () => {
    const oversized = JSON.stringify({
      job_id: "job_12345678",
      runner_id: "bigg-rigg",
      status: "succeeded",
      output: "x".repeat(70_000),
    });
    const res = await exports.default.fetch("https://example.test/runner/result", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${RUNNER_SECRET}`,
      },
      body: oversized,
    });
    expect(res.status).toBe(413);
    await expect(res.json()).resolves.toEqual({ error: "request_too_large" });
  });

  it("passes through non-OK DO responses on /runner/result", async () => {
    const payload = {
      job_id: "job_missing1234",
      runner_id: "bigg-rigg",
      status: "succeeded",
    };
    const signed = {
      ...payload,
      signature: await signObject(payload, RUNNER_SECRET),
    };

    const liveRes = await exports.default.fetch("https://example.test/runner/result", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${RUNNER_SECRET}`,
      },
      body: JSON.stringify(signed),
    });
    expect(liveRes.status).toBe(404);
    await expect(liveRes.json()).resolves.toEqual({ error: "job_not_found" });

    const stubEnv = makeStubEnv(
      async () => new Response("internal error", { status: 500 }),
    );
    const stubRes = await worker.fetch(
      new Request("https://example.test/runner/result", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${RUNNER_SECRET}`,
        },
        body: JSON.stringify(signed),
      }),
      stubEnv,
    );
    expect(stubRes.status).toBe(500);
    await expect(stubRes.text()).resolves.toBe("internal error");
  });
});
