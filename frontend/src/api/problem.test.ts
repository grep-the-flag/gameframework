import { describe, expect, expectTypeOf, test } from "vitest";
import * as problemModule from "./problem";
import { ApiProblem, problemFromResponse, type ClientCode, type ProblemCode } from "./problem";
import type { components } from "./schema";
import { answer, type Answer } from "../test/fetch";

async function read(served: Answer): Promise<ApiProblem> {
  return problemFromResponse(await served());
}

describe("the module", () => {
  test("exports exactly the documented values", () => {
    expect(Object.keys(problemModule).sort()).toEqual(["ApiProblem", "problemFromResponse"]);
  });

  test("the two code unions: the server's, the client's own, disjoint, and together the code of a problem", () => {
    expectTypeOf<ProblemCode>().toEqualTypeOf<components["schemas"]["Problem"]["code"]>();
    expectTypeOf<ClientCode>().toEqualTypeOf<"no_answer" | "not_a_problem" | "csrf_unavailable" | "session_held">();
    expectTypeOf<Extract<ProblemCode, ClientCode>>().toEqualTypeOf<never>();
    expectTypeOf<ApiProblem["code"]>().toEqualTypeOf<ProblemCode | ClientCode>();
    // A real code is a member and an invented one is not: a union widened to `string` fails here.
    expectTypeOf<"roster_frozen">().toExtend<ProblemCode>();
    expectTypeOf<"not_a_listed_code">().not.toExtend<ProblemCode | ClientCode>();
  });
});

describe("a Problem", () => {
  test("reaches the caller with its status, code and request id", async () => {
    const problem = await read(answer.problem(409, "roster_frozen"));
    expect(problem).toBeInstanceOf(ApiProblem);
    expect(problem).toBeInstanceOf(Error);
    expect(problem.status).toBe(409);
    expect(problem.code).toBe("roster_frozen");
    expect(problem.requestId).toBe("req-roster_frozen");
    expect(problem.retryAfter).toBeNull();
    expect(problem.fields).toEqual([]);
    expect(problem.extensions).toEqual({});
  });

  test.each([
    ["run_status", 503, "run_paused", { run_status: "paused" }],
    ["scheduled_start", 409, "run_not_started", { scheduled_start: "2026-12-24T10:00:00Z" }],
    ["a null scheduled_start", 409, "run_not_started", { scheduled_start: null }],
    ["both and an object", 409, "run_not_started", { run_status: "created", scheduled_start: null, errors: [{ a: 1 }] }],
  ] as const)("with extension members (%s) reaches the caller whole", async (_name, status, code, extra) => {
    const problem = await read(answer.problem(status, code, extra));
    expect(problem.extensions).toEqual(extra);
  });

  test("none of the eight reserved members is an extension", async () => {
    const problem = await read(
      answer.problem(409, "roster_frozen", { instance: "/runs/1", detail: "d", fields: [], run_status: "x" }),
    );
    expect(Object.keys(problem.extensions)).toEqual(["run_status"]);
  });

  test("the valid fields of a validation answer reach the caller as served", async () => {
    const fields = [
      { field: "body.name", message: "Field required" },
      { field: "path.team_id", message: "Input should be a valid UUID" },
      { field: "body.initial_password", message: "String should have at least 8 characters" },
    ];
    const problem = await read(answer.problem(422, "request_invalid", { fields }));
    expect(problem.fields).toEqual(fields);
  });

  test("an answer without fields has none", async () => {
    expect((await read(answer.problem(422, "request_invalid"))).fields).toEqual([]);
  });

  test("a detail is carried and never chosen for display: the message is the code", async () => {
    const detail = "Field required at body.name for team 7";
    const problem = await read(answer.problem(422, "request_invalid", { detail }));
    expect(problem.detail).toBe(detail);
    expect(problem.message).toBe("request_invalid");
    expect(String(problem)).not.toContain("Field required");
    expect(JSON.stringify(problem.extensions)).not.toContain("Field required");
  });

  test("Retry-After is read for a 429", async () => {
    const problem = await read(answer.problem(429, "rate_limited", {}, { "retry-after": "37" }));
    expect(problem.retryAfter).toBe(37);
  });

  test.each([
    ["a 429 with none", answer.problem(429, "rate_limited")],
    ["a 429 with an HTTP date", answer.problem(429, "rate_limited", {}, { "retry-after": "Wed, 21 Oct 2026 07:28:00 GMT" })],
    ["a 429 with a negative value", answer.problem(429, "rate_limited", {}, { "retry-after": "-5" })],
    ["a 503 that carries one", answer.problem(503, "run_paused", {}, { "retry-after": "37" })],
  ])("Retry-After is null for %s", async (_name, served) => {
    expect((await read(served)).retryAfter).toBeNull();
  });

  test("Retry-After of zero is zero", async () => {
    expect((await read(answer.problem(429, "source_blocked", {}, { "retry-after": "0" }))).retryAfter).toBe(0);
  });
});

describe("an answer that is no Problem", () => {
  const complete = { type: "about:blank", title: "t", status: 409, code: "roster_frozen", request_id: "r-1" };

  test.each([
    ["the proxy's own 502", answer.text(502, "<html>502 Bad Gateway</html>"), 502],
    ["the proxy's own 404", answer.text(404, "not found", "text/plain"), 404],
    ["an answer with no body and no media type", () => new Response(null, { status: 502 }), 502],
    ["an empty body", answer.text(500, "", "application/problem+json"), 500],
    ["invalid JSON under the Problem media type", answer.text(500, "{oops", "application/problem+json"), 500],
    ["a JSON array", answer.text(409, "[]", "application/problem+json"), 409],
    ["JSON that is none of it", answer.json({ error: "x" }, 409), 409],
    ["a complete body under the wrong media type", answer.json(complete, 409), 409],
    ["a body without a request id", answer.text(409, JSON.stringify({ ...complete, request_id: undefined }), "application/problem+json"), 409],
    ["a body without a code", answer.text(409, JSON.stringify({ ...complete, code: undefined }), "application/problem+json"), 409],
    ["a body without a title", answer.text(409, JSON.stringify({ ...complete, title: undefined }), "application/problem+json"), 409],
    ["a body without a type", answer.text(409, JSON.stringify({ ...complete, type: undefined }), "application/problem+json"), 409],
    ["a body whose status differs from the answer's", answer.text(409, JSON.stringify({ ...complete, status: 403 }), "application/problem+json"), 409],
    ["a fractional status", answer.text(409, JSON.stringify({ ...complete, status: 409.5 }), "application/problem+json"), 409],
    ["a detail that is null", answer.text(409, JSON.stringify({ ...complete, detail: null }), "application/problem+json"), 409],
    ["a detail that is a number", answer.text(409, JSON.stringify({ ...complete, detail: 7 }), "application/problem+json"), 409],
    ["fields that is not a list", answer.text(409, JSON.stringify({ ...complete, fields: "body.x" }), "application/problem+json"), 409],
    ["fields of strings", answer.text(409, JSON.stringify({ ...complete, fields: ["body.x"] }), "application/problem+json"), 409],
    ["a field without a message", answer.text(409, JSON.stringify({ ...complete, fields: [{ field: "body.x" }] }), "application/problem+json"), 409],
    ["a field without a path", answer.text(409, JSON.stringify({ ...complete, fields: [{ message: "m" }] }), "application/problem+json"), 409],
    ["a field whose message is a number", answer.text(409, JSON.stringify({ ...complete, fields: [{ field: "a", message: 1 }] }), "application/problem+json"), 409],
  ])("%s becomes not_a_problem, with the answer's status and no request id", async (_name, served, status) => {
    const problem = await read(served);
    expect(problem.code).toBe("not_a_problem");
    expect(problem.status).toBe(status);
    expect(problem.requestId).toBeNull();
    expect(problem.fields).toEqual([]);
    expect(problem.extensions).toEqual({});
    expect(problem.retryAfter).toBeNull();
  });

  test("a complete body under the Problem media type is a Problem (the control of the rows above)", async () => {
    const problem = await read(answer.text(409, JSON.stringify(complete), "application/problem+json"));
    expect(problem.code).toBe("roster_frozen");
  });

  test("the media type may carry parameters", async () => {
    const problem = await read(answer.text(409, JSON.stringify(complete), "application/problem+json; charset=utf-8"));
    expect(problem.code).toBe("roster_frozen");
  });
});
