import { describe, expect, test, vi } from "vitest";
import * as clientModule from "./client";
import { createClient, request as defaultRequest } from "./client";
import { ApiProblem } from "./problem";
import { answer, createFakeFetch, sent, type Answer, type Fake } from "../test/fetch";

const API = "/api/v1";
const CSRF = `GET ${API}/auth/csrf`;
const SESSION = `GET ${API}/auth/session`;
const LOGIN = `POST ${API}/auth/login`;
const LOGOUT = `POST ${API}/auth/logout`;
const PASSWORD = `POST ${API}/auth/password`;
const START = `POST ${API}/challenges/c1/start`;
const START_2 = `POST ${API}/challenges/c2/start`;
const START_3 = `POST ${API}/challenges/c3/start`;
const START_4 = `POST ${API}/challenges/c4/start`;
const RENAME = `PATCH ${API}/teams/t1`;

const ok = answer.json({});
const csrfRefused = answer.problem(403, "csrf_token_invalid");
// Task 12's tests build their client with no session owner, whose default check admits every send,
// so the user a token names decides nothing here; the session owner's tests bind it.
const tokenFor = (token: string) => answer.csrf(token, "u-1");

function harness(routes: Record<string, Answer[]>) {
  const fake = createFakeFetch(routes);
  return { fake, request: createClient(fake.fetch).request };
}

// What a request rejected with, so a test asserts on the problem and not on the throw.
async function rejection(promise: Promise<unknown>): Promise<ApiProblem> {
  try {
    await promise;
  } catch (error) {
    if (error instanceof ApiProblem) return error;
    throw error;
  }
  throw new Error("the request resolved");
}

// Lets every promise a request has already queued run, and the timers of this turn.
const settle = () => new Promise<void>((done) => setTimeout(done, 0));

function token(fake: Fake, route: string, index = 0): string | undefined {
  return sent(fake, route)[index]?.headers["x-csrf-token"];
}

describe("the token of a mutating request", () => {
  test("a GET carries no token and fetches none", async () => {
    const { fake, request } = harness({ [SESSION]: [answer.json({ user_id: "u1" })] });
    await request("GET", "/auth/session");
    expect(fake.requests.map((r) => `${r.method} ${r.url}`)).toEqual([SESSION]);
    expect(fake.requests[0].headers["x-csrf-token"]).toBeUndefined();
  });

  test("a POST fetches one token first and carries it", async () => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-a1")], [START]: [ok] });
    await request("POST", "/challenges/c1/start");
    expect(fake.requests.map((r) => `${r.method} ${r.url}`)).toEqual([CSRF, START]);
    expect(token(fake, START)).toBe("tok-a1");
    expect(fake.requests[0].headers["x-csrf-token"]).toBeUndefined();
  });

  test("the token is held: a second POST fetches none", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-a1"), tokenFor("tok-a2")],
      [START]: [ok],
      [START_2]: [ok],
    });
    await request("POST", "/challenges/c1/start");
    await request("POST", "/challenges/c2/start");
    expect(sent(fake, CSRF)).toHaveLength(1);
    expect(token(fake, START)).toBe("tok-a1");
    expect(token(fake, START_2)).toBe("tok-a1");
  });

  test.each([
    ["PUT", `PUT ${API}/teams/t1/captain`, "/teams/t1/captain"],
    ["PATCH", RENAME, "/teams/t1"],
    ["DELETE", `DELETE ${API}/users/u1`, "/users/u1"],
  ] as const)("a %s carries the token", async (method, route, path) => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-b1")], [route]: [ok] });
    await request(method, path);
    expect(token(fake, route)).toBe("tok-b1");
  });

  test.each([
    ["login", LOGIN, "/auth/login", { username: "u", password: "p" }],
    ["password change", PASSWORD, "/auth/password", { old_password: "p", new_password: "q" }],
    ["logout", LOGOUT, "/auth/logout", undefined],
  ] as const)(
    "after a %s answered with success the token is dropped, not fetched anew, and the next POST fetches first",
    async (_name, route, path, body) => {
      const { fake, request } = harness({
        [CSRF]: [tokenFor("tok-c1"), tokenFor("tok-c2")],
        [route]: [ok],
        [START]: [ok],
      });
      await request("POST", path, { body });
      expect(sent(fake, CSRF)).toHaveLength(1);
      expect(token(fake, route)).toBe("tok-c1");
      await request("POST", "/challenges/c1/start");
      expect(sent(fake, CSRF)).toHaveLength(2);
      expect(token(fake, START)).toBe("tok-c2");
    },
  );

  test("a login after a logout runs on a fresh pre-session token", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-bound"), tokenFor("tok-pre")],
      [LOGOUT]: [ok],
      [LOGIN]: [ok],
    });
    await request("POST", "/auth/logout");
    await request("POST", "/auth/login", { body: { username: "u", password: "p" } });
    expect(token(fake, LOGOUT)).toBe("tok-bound");
    expect(token(fake, LOGIN)).toBe("tok-pre");
  });

  test.each([
    ["refused", answer.problem(500, "internal_error")],
    ["answered by the proxy", answer.text(502, "<html>bad gateway</html>")],
    ["unanswered", answer.reject()],
    ["unreadable", answer.text(200, "not json", "application/json")],
    ["without a token", answer.json({})],
    // Each malformed token beside a valid `user_id`, so the row binds the token's own validation.
    ["with an empty token", answer.json({ csrf_token: "", user_id: "u-1" })],
    ["with a token that is no string", answer.json({ csrf_token: 7, user_id: "u-1" })],
    ["refused, with a token in the body", answer.json({ csrf_token: "tok-in-a-refusal", user_id: "u-1" }, 403)],
    ["with a whitespace-only token", answer.json({ csrf_token: "   ", user_id: "u-1" })],
    ["with a token that holds a space", answer.json({ csrf_token: "tok a", user_id: "u-1" })],
    ["with a token that holds a newline", answer.json({ csrf_token: "tok\nX-Evil: 1", user_id: "u-1" })],
    ["with a token that holds a NUL", answer.json({ csrf_token: "tok\u0000a", user_id: "u-1" })],
    ["with a token that holds a non-ASCII character", answer.json({ csrf_token: "tök", user_id: "u-1" })],
    // A good token whose `user_id` is no user id and no null (PLAN-T13-020).
    ["without a user_id", answer.json({ csrf_token: "tok-ok" })],
    ["with a numeric user_id", answer.json({ csrf_token: "tok-ok", user_id: 7 })],
    ["with an object for user_id", answer.json({ csrf_token: "tok-ok", user_id: { id: "u-1" } })],
    ["with a boolean user_id", answer.json({ csrf_token: "tok-ok", user_id: true })],
  ])("a token fetch %s fails the request before any request to its path", async (_name, tokenAnswer) => {
    const { fake, request } = harness({ [CSRF]: [tokenAnswer], [START]: [ok] });
    const problem = await rejection(request("POST", "/challenges/c1/start"));
    expect(problem.code).toBe("csrf_unavailable");
    expect(problem.requestId).toBeNull();
    expect(sent(fake, START)).toHaveLength(0);
    expect(fake.requests).toHaveLength(1);
  });

  test.each([
    ["login", LOGIN, "/auth/login", { username: "u", password: "p" }],
    ["password change", PASSWORD, "/auth/password", { old_password: "p", new_password: "q" }],
  ] as const)("a %s whose token fetch fails is not sent, then or later by itself", async (_n, route, path, body) => {
    const { fake, request } = harness({ [CSRF]: [answer.reject()], [route]: [ok] });
    const problem = await rejection(request("POST", path, { body }));
    expect(problem.code).toBe("csrf_unavailable");
    await settle();
    expect(sent(fake, route)).toHaveLength(0);
  });

  test("a token that cannot be a header value is held by nothing: the next request fetches again and carries the good one", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok z"), tokenFor("tok-z2")],
      [START]: [ok],
    });
    expect((await rejection(request("POST", "/challenges/c1/start"))).code).toBe("csrf_unavailable");
    await request("POST", "/challenges/c1/start");
    expect(sent(fake, CSRF)).toHaveLength(2);
    expect(token(fake, START)).toBe("tok-z2");
  });

  test("the person is free to try again: the next request fetches a token again", async () => {
    const { fake, request } = harness({
      [CSRF]: [answer.reject(), tokenFor("tok-d2")],
      [START]: [ok],
    });
    await rejection(request("POST", "/challenges/c1/start"));
    await request("POST", "/challenges/c1/start");
    expect(sent(fake, CSRF)).toHaveLength(2);
    expect(token(fake, START)).toBe("tok-d2");
  });

  test("two concurrent POSTs share one token fetch", async () => {
    const held = answer.deferred();
    const { fake, request } = harness({ [CSRF]: [held.answer], [START]: [ok], [START_2]: [ok] });
    const first = request("POST", "/challenges/c1/start");
    const second = request("POST", "/challenges/c2/start");
    await settle();
    expect(sent(fake, CSRF)).toHaveLength(1);
    held.resolve(tokenFor("tok-e1")() as Response);
    await Promise.all([first, second]);
    expect(token(fake, START)).toBe("tok-e1");
    expect(token(fake, START_2)).toBe("tok-e1");
  });
});

describe("a mutation refused csrf_token_invalid", () => {
  test.each([
    ["a start", "POST", START, "/challenges/c1/start"],
    ["a rename", "PATCH", RENAME, "/teams/t1"],
    ["a delete", "DELETE", `DELETE ${API}/users/u1`, "/users/u1"],
    ["a put", "PUT", `PUT ${API}/teams/t1/captain`, "/teams/t1/captain"],
    ["a logout", "POST", LOGOUT, "/auth/logout"],
    ["a password change", "POST", PASSWORD, "/auth/password"],
  ] as const)(
    "%s is sent once, rejects as it came, and nothing follows",
    async (_name, method, route, path) => {
      const { fake, request } = harness({
        [CSRF]: [tokenFor("tok-f1"), tokenFor("tok-f2")],
        [route]: [csrfRefused, ok],
      });
      const problem = await rejection(request(method, path, { body: { x: 1 } }));
      expect(problem.code).toBe("csrf_token_invalid");
      expect(problem.status).toBe(403);
      expect(problem.requestId).toBe("req-csrf_token_invalid");
      await settle();
      expect(sent(fake, route)).toHaveLength(1);
      expect(sent(fake, CSRF)).toHaveLength(1);
      expect(sent(fake, SESSION)).toHaveLength(0);
      expect(fake.unscripted).toEqual([]);
      // The person repeats the action: it fetches a new token first.
      await request(method, path, { body: { x: 1 } });
      expect(sent(fake, CSRF)).toHaveLength(2);
      expect(token(fake, route, 1)).toBe("tok-f2");
    },
  );

  test("tab A's mutation, refused after another account signed in in tab B, leaves once and no session is read", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-of-account-a"), tokenFor("tok-of-account-b")],
      [START]: [csrfRefused, ok],
      [SESSION]: [answer.json({ user_id: "account-b" })],
    });
    const problem = await rejection(request("POST", "/challenges/c1/start", { body: { n: 1 } }));
    expect(problem.code).toBe("csrf_token_invalid");
    await settle();
    expect(sent(fake, START)).toHaveLength(1);
    expect(sent(fake, SESSION)).toHaveLength(0);
    expect(sent(fake, CSRF)).toHaveLength(1);
  });

  test("a late refusal does not clear a token fetched after the one it was sent with", async () => {
    // Two acquisitions that return the same string: the refused request must tell its own token
    // from the newer one by the fetch, not by the value (PLAN-019). The second case has two
    // different values, the control that the first is not satisfied by luck.
    for (const [first, second] of [
      ["tok-g", "tok-g"],
      ["tok-g1", "tok-g2"],
    ]) {
      const late = answer.deferred();
      const { fake, request } = harness({
        [CSRF]: [tokenFor(first), tokenFor(second)],
        [START]: [late.answer],
        [START_2]: [csrfRefused],
        [START_3]: [ok],
        [START_4]: [ok],
      });
      const slow = request("POST", "/challenges/c1/start");
      await settle();
      // A second request refuses with the token the first holds: the held token goes.
      await rejection(request("POST", "/challenges/c2/start"));
      // The next request fetches the newer token and holds it.
      await request("POST", "/challenges/c3/start");
      expect(sent(fake, CSRF)).toHaveLength(2);
      // Now the first request's refusal arrives, late.
      late.resolve(csrfRefused() as Response);
      await rejection(slow);
      await request("POST", "/challenges/c4/start");
      expect(sent(fake, CSRF)).toHaveLength(2);
      expect(token(fake, START_4)).toBe(second);
    }
  });

  test("a refusal of the current token clears it", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-h1"), tokenFor("tok-h2")],
      [START]: [csrfRefused],
      [START_2]: [ok],
    });
    await rejection(request("POST", "/challenges/c1/start"));
    await request("POST", "/challenges/c2/start");
    expect(sent(fake, CSRF)).toHaveLength(2);
    expect(token(fake, START_2)).toBe("tok-h2");
  });

  test.each([
    ["a 403 that is no Problem", answer.text(403, "forbidden"), "not_a_problem"],
    ["a fractional status", answer.problem(403, "csrf_token_invalid", { status: 403.5 }), "not_a_problem"],
    ["a status that contradicts the answer's", answer.problem(409, "csrf_token_invalid", { status: 403 }), "not_a_problem"],
    ["the code under another status", answer.problem(409, "csrf_token_invalid"), "csrf_token_invalid"],
  ])("%s is never taken as the refusal the login retries", async (_name, refusal, code) => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-i1"), tokenFor("tok-i2")],
      [LOGIN]: [refusal, ok],
    });
    const problem = await rejection(request("POST", "/auth/login", { body: { username: "u", password: "p" } }));
    expect(problem.code).toBe(code);
    await settle();
    expect(sent(fake, LOGIN)).toHaveLength(1);
    expect(sent(fake, CSRF)).toHaveLength(1);
  });
});

describe("the login's one retry", () => {
  const body = { username: "ada", password: "correct horse" };

  test("refused csrf_token_invalid once, it is sent again once, on a fresh token, unchanged", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-j1"), tokenFor("tok-j2")],
      [LOGIN]: [csrfRefused, ok],
    });
    await expect(request("POST", "/auth/login", { body })).resolves.toEqual({});
    const logins = sent(fake, LOGIN);
    expect(logins).toHaveLength(2);
    expect(logins[0].headers["x-csrf-token"]).toBe("tok-j1");
    expect(logins[1].headers["x-csrf-token"]).toBe("tok-j2");
    expect(logins[1].body).toBe(logins[0].body);
    expect(logins[1].headers["content-type"]).toBe(logins[0].headers["content-type"]);
    expect(sent(fake, SESSION)).toHaveLength(0);
  });

  test("the body is serialized once, whatever happens to the caller's object meanwhile", async () => {
    const held = answer.deferred();
    const mutable = { username: "ada", password: "first" };
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-k1"), tokenFor("tok-k2")],
      [LOGIN]: [held.answer, ok],
    });
    const login = request("POST", "/auth/login", { body: mutable });
    await settle();
    mutable.password = "changed while the request was held";
    held.resolve(csrfRefused() as Response);
    await login;
    const logins = sent(fake, LOGIN);
    expect(logins[0].body).toBe(JSON.stringify({ username: "ada", password: "first" }));
    expect(logins[1].body).toBe(logins[0].body);
  });

  test("refused twice, it rejects after exactly two sends", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-l1"), tokenFor("tok-l2"), tokenFor("tok-l3")],
      [LOGIN]: [csrfRefused],
    });
    const problem = await rejection(request("POST", "/auth/login", { body }));
    expect(problem.code).toBe("csrf_token_invalid");
    await settle();
    expect(sent(fake, LOGIN)).toHaveLength(2);
    expect(sent(fake, CSRF)).toHaveLength(2);
  });

  test.each([
    ["invalid_credentials", answer.problem(401, "invalid_credentials")],
    ["source_blocked", answer.problem(429, "source_blocked", {}, { "retry-after": "30" })],
    ["run_not_started", answer.problem(409, "run_not_started", { scheduled_start: null })],
  ])("a login refused %s is not sent twice", async (code, refusal) => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-m1")], [LOGIN]: [refusal, ok] });
    const problem = await rejection(request("POST", "/auth/login", { body }));
    expect(problem.code).toBe(code);
    await settle();
    expect(sent(fake, LOGIN)).toHaveLength(1);
  });

  test("a token fetch that fails on the retry rejects with csrf_unavailable, the login sent once", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-n1"), answer.reject()],
      [LOGIN]: [csrfRefused, ok],
    });
    const problem = await rejection(request("POST", "/auth/login", { body }));
    expect(problem.code).toBe("csrf_unavailable");
    expect(sent(fake, LOGIN)).toHaveLength(1);
  });

  test("a key handed over is sent, the same on the retry", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-o1"), tokenFor("tok-o2")],
      [LOGIN]: [csrfRefused, ok],
    });
    await request("POST", "/auth/login", { body, idempotencyKey: "key-one" });
    expect(sent(fake, LOGIN).map((r) => r.headers["idempotency-key"])).toEqual(["key-one", "key-one"]);
    expect(fake.requests.every((r) => r.mode === "same-origin")).toBe(true);
  });

  test("the key is taken with the body: the options changed while the request is held change nothing, the content type is JSON on both sends", async () => {
    const held = answer.deferred();
    const options = { body, idempotencyKey: "key-one" };
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-y1"), tokenFor("tok-y2")],
      [LOGIN]: [held.answer, ok],
    });
    const login = request("POST", "/auth/login", options);
    await settle();
    options.idempotencyKey = "key-two";
    held.resolve(csrfRefused() as Response);
    await login;
    const logins = sent(fake, LOGIN);
    expect(logins.map((r) => r.headers["idempotency-key"])).toEqual(["key-one", "key-one"]);
    expect(logins.map((r) => r.headers["content-type"])).toEqual(["application/json", "application/json"]);
  });

  test("the key is taken before the token is fetched", async () => {
    const tokenHeld = answer.deferred();
    const options = { idempotencyKey: "key-one" };
    const { fake, request } = harness({ [CSRF]: [tokenHeld.answer], [START]: [ok] });
    const pending = request("POST", "/challenges/c1/start", options);
    await settle();
    options.idempotencyKey = "key-two";
    tokenHeld.resolve(tokenFor("tok-y3")() as Response);
    await pending;
    expect(sent(fake, START)[0].headers["idempotency-key"]).toBe("key-one");
  });
});

describe("what is never sent again", () => {
  test.each([
    ["a start", START, "/challenges/c1/start"],
    ["a login", LOGIN, "/auth/login"],
    ["a password change", PASSWORD, "/auth/password"],
  ])("%s whose fetch rejected is sent once", async (_name, route, path) => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-p1")], [route]: [answer.reject(), ok] });
    const problem = await rejection(request("POST", path, { body: { a: 1 } }));
    expect(problem.code).toBe("no_answer");
    expect(problem.status).toBe(0);
    await settle();
    expect(sent(fake, route)).toHaveLength(1);
  });

  test.each([
    ["role_denied", answer.problem(403, "role_denied")],
    ["session_required", answer.problem(401, "session_required")],
    ["object_not_found", answer.problem(404, "object_not_found")],
    ["internal_error", answer.problem(500, "internal_error")],
  ])("a mutation refused %s is sent once", async (code, refusal) => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-q1")], [START]: [refusal, ok] });
    const problem = await rejection(request("POST", "/challenges/c1/start"));
    expect(problem.code).toBe(code);
    await settle();
    expect(sent(fake, START)).toHaveLength(1);
    expect(sent(fake, CSRF)).toHaveLength(1);
  });
});

describe("the Idempotency-Key", () => {
  test("a key handed over is sent as given; none is invented", async () => {
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-r1")],
      [START]: [ok],
      [START_2]: [ok],
    });
    await request("POST", "/challenges/c1/start", { idempotencyKey: "intent-1" });
    await request("POST", "/challenges/c2/start");
    expect(sent(fake, START)[0].headers["idempotency-key"]).toBe("intent-1");
    expect(sent(fake, START_2)[0].headers["idempotency-key"]).toBeUndefined();
  });

  test("two intents carry two keys", async () => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-s1")], [START]: [ok] });
    await request("POST", "/challenges/c1/start", { idempotencyKey: "intent-1" });
    await request("POST", "/challenges/c1/start", { idempotencyKey: "intent-2" });
    expect(sent(fake, START).map((r) => r.headers["idempotency-key"])).toEqual(["intent-1", "intent-2"]);
  });
});

describe("a request waiting on a token fetch that a login has discarded", () => {
  test.each([
    ["session_required", 401],
    ["session_invalid", 401],
    ["session_restricted", 409],
    ["role_denied", 403],
    ["csrf_token_invalid", 403],
  ])("gets %s as served, sends nothing again, and the token it used is not held", async (code, status) => {
    const loginHeld = answer.deferred();
    const fetchHeld = answer.deferred();
    const { fake, request } = harness({
      [CSRF]: [tokenFor("tok-t0"), fetchHeld.answer, tokenFor("tok-t3")],
      [LOGIN]: [loginHeld.answer],
      [RENAME]: [csrfRefused],
      [START]: [answer.problem(status, code)],
      [START_2]: [ok],
    });
    // The login takes the first token and is answered later.
    const login = request("POST", "/auth/login", { body: { username: "u", password: "p" } });
    await settle();
    // A rename refused with that same token drops it: nothing is held, and a fetch will be needed.
    await rejection(request("PATCH", "/teams/t1", { body: { name: "n" } }));
    // A start begins that fetch, and waits on it.
    const waiting = request("POST", "/challenges/c1/start");
    await settle();
    expect(sent(fake, CSRF)).toHaveLength(2);
    // The login is answered with success meanwhile: its result must not be held.
    loginHeld.resolve(ok() as Response);
    await login;
    fetchHeld.resolve(tokenFor("tok-t2")() as Response);
    const problem = await rejection(waiting);
    expect(problem.code).toBe(code);
    expect(token(fake, START)).toBe("tok-t2");
    await settle();
    expect(sent(fake, START)).toHaveLength(1);
    // The token the waiter used was not kept: the next mutation fetches its own.
    await request("POST", "/challenges/c2/start");
    expect(sent(fake, CSRF)).toHaveLength(3);
    expect(token(fake, START_2)).toBe("tok-t3");
  });
});

describe("the answers", () => {
  test("a read that gets no answer rejects with no_answer, as a refused read", async () => {
    const { fake, request } = harness({ [SESSION]: [answer.reject()] });
    const problem = await rejection(request("GET", "/auth/session"));
    expect(problem.code).toBe("no_answer");
    expect(problem.status).toBe(0);
    expect(problem.requestId).toBeNull();
    expect(sent(fake, SESSION)).toHaveLength(1);
  });

  test("the proxy's own 502 is not_a_problem with its status and no request id", async () => {
    const { request } = harness({ [SESSION]: [answer.text(502, "<html>bad gateway</html>")] });
    const problem = await rejection(request("GET", "/auth/session"));
    expect(problem.code).toBe("not_a_problem");
    expect(problem.status).toBe(502);
    expect(problem.requestId).toBeNull();
  });

  test("a Problem with extension members reaches the caller whole, through the client", async () => {
    const { request } = harness({
      [CSRF]: [tokenFor("tok-u1")],
      [LOGIN]: [answer.problem(409, "run_not_started", { scheduled_start: "2026-12-24T10:00:00Z" })],
    });
    const problem = await rejection(request("POST", "/auth/login", { body: { username: "u", password: "p" } }));
    expect(problem.code).toBe("run_not_started");
    expect(problem.extensions).toEqual({ scheduled_start: "2026-12-24T10:00:00Z" });
  });

  test("Retry-After of a 429 reaches the caller, through the client", async () => {
    const { request } = harness({
      [CSRF]: [tokenFor("tok-u2")],
      [START]: [answer.problem(429, "rate_limited", {}, { "retry-after": "12" })],
    });
    const problem = await rejection(request("POST", "/challenges/c1/start"));
    expect(problem.retryAfter).toBe(12);
  });

  test.each([
    ["login", "/auth/login", { username: "u", password: "p" }],
    ["logout", "/auth/logout", undefined],
    ["password change", "/auth/password", { old_password: "p", new_password: "q" }],
  ] as const)("the empty object a %s answers decodes as a success", async (_name, path, body) => {
    const { request } = harness({ [CSRF]: [tokenFor("tok-v1")], [`POST ${API}${path}`]: [answer.json({})] });
    await expect(request("POST", path, { body })).resolves.toEqual({});
  });

  test.each([
    ["login", LOGIN, "/auth/login", { username: "u", password: "p" }],
    ["logout", LOGOUT, "/auth/logout", undefined],
    ["password change", PASSWORD, "/auth/password", { old_password: "p", new_password: "q" }],
  ] as const)(
    "a %s answered with success and an unreadable body rejects not_a_problem, is not sent again, and still drops the token",
    async (_name, route, path, body) => {
      const { fake, request } = harness({
        [CSRF]: [tokenFor("tok-w1"), tokenFor("tok-w2")],
        [route]: [answer.text(200, "<html>", "text/html"), ok],
        [START]: [ok],
      });
      const problem = await rejection(request("POST", path, { body }));
      expect(problem.code).toBe("not_a_problem");
      expect(problem.status).toBe(200);
      await settle();
      expect(sent(fake, route)).toHaveLength(1);
      await request("POST", "/challenges/c1/start");
      expect(token(fake, START)).toBe("tok-w2");
    },
  );

  test("a read answered with success and an unreadable body rejects not_a_problem", async () => {
    const { request } = harness({ [SESSION]: [answer.text(200, "", "application/json")] });
    expect((await rejection(request("GET", "/auth/session"))).code).toBe("not_a_problem");
  });

  test("a body decodes as served", async () => {
    const served = { user_id: "u1", role: "player", team_id: null, is_captain: false, must_change_password: false };
    const { request } = harness({ [SESSION]: [answer.json(served)] });
    await expect(request("GET", "/auth/session")).resolves.toEqual(served);
  });
});

// What the page's environment is asked while a client runs. Any access to a cookie, a store or the
// address is recorded; the controls below show each kind is seen where it is put on purpose, so an
// empty record means the client touched none (api-surface.md §2.2, Global Constraints).
function watchEnvironment() {
  const touched: string[] = [];
  const undo: Array<() => void> = [];
  function trap(target: object, name: string, label: string) {
    const original = Object.getOwnPropertyDescriptor(target, name);
    Object.defineProperty(target, name, {
      configurable: true,
      get() {
        touched.push(label);
        return undefined;
      },
      set() {
        touched.push(`${label} (set)`);
      },
    });
    undo.push(() => {
      if (original) Object.defineProperty(target, name, original);
      else Reflect.deleteProperty(target, name);
    });
  }
  trap(document, "cookie", "document.cookie");
  for (const name of ["localStorage", "sessionStorage", "indexedDB", "caches", "location", "history"]) {
    trap(globalThis, name, name);
  }
  for (const method of ["pushState", "replaceState", "go", "back", "forward"] as const) {
    const spy = vi.spyOn(History.prototype, method).mockImplementation(() => {
      touched.push(`history.${method}`);
    });
    undo.push(() => spy.mockRestore());
  }
  return {
    touched,
    stop() {
      for (const restore of undo.reverse()) restore();
      return touched;
    },
  };
}

describe("what the client never touches", () => {
  const SECRET_1 = "secret-token-4f81d0c2";
  const SECRET_2 = "secret-token-9a07be35";

  test("after a login, three mutations and a logout: only /api/v1/ URLs, no Authorization, and the token only in its header", async () => {
    const watch = watchEnvironment();
    const fake = createFakeFetch({
      [CSRF]: [tokenFor(SECRET_1), tokenFor(SECRET_2)],
      [LOGIN]: [ok],
      [START]: [ok],
      [RENAME]: [ok],
      [`PUT ${API}/teams/t1/captain`]: [ok],
      [LOGOUT]: [ok],
    });
    const { request } = createClient(fake.fetch);
    await request("POST", "/auth/login", { body: { username: "u", password: "p" } });
    await request("POST", "/challenges/c1/start", { idempotencyKey: "intent-1" });
    await request("PATCH", "/teams/t1", { body: { name: "n" } });
    await request("PUT", "/teams/t1/captain", { body: { user_id: "u2" } });
    await request("POST", "/auth/logout");
    const touched = watch.stop();

    expect(fake.unscripted).toEqual([]);
    // The token fetches are among the requests: a login, a rename's token, then the logout's fresh one.
    expect(sent(fake, CSRF).length).toBeGreaterThanOrEqual(2);
    for (const recorded of fake.requests) {
      expect(recorded.url.startsWith("/api/v1/")).toBe(true);
      expect(recorded.credentials).toBe("same-origin");
      expect(recorded.redirect).toBe("error");
      expect(recorded.mode).toBe("same-origin");
      expect(Object.keys(recorded.headers)).not.toContain("authorization");
    }
    // The control: the same search finds the token where it was put, in the header it was sent in.
    const everything = JSON.stringify(fake.requests);
    expect(everything).toContain(SECRET_1);
    expect(everything).toContain(SECRET_2);
    // Outside the header it is nowhere: no URL, no body, no storage, no cookie, no address.
    const outsideHeaders = JSON.stringify(
      fake.requests.map((r) => [r.url, r.method, r.body, r.credentials, r.redirect]),
    );
    const stores = JSON.stringify([
      Object.entries(localStorage),
      Object.entries(sessionStorage),
      document.cookie,
      window.location.href,
    ]);
    for (const secret of [SECRET_1, SECRET_2]) {
      expect(outsideHeaders).not.toContain(secret);
      expect(stores).not.toContain(secret);
    }
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(touched).toEqual([]);
  });

  // The controls of the instrumentation: each way of touching the environment is seen.
  test.each([
    ["a cookie read", () => document.cookie, "document.cookie"],
    ["a cookie write", () => void (document.cookie = "a=b"), "document.cookie (set)"],
    ["a method write to localStorage", () => localStorage.setItem("k", "v"), "localStorage"],
    ["a named-property write to localStorage", () => void ((localStorage as unknown as Record<string, string>).k = "v"), "localStorage"],
    ["a sessionStorage access", () => sessionStorage.length, "sessionStorage"],
    ["an indexedDB access", () => globalThis.indexedDB, "indexedDB"],
    ["a Cache API access", () => globalThis.caches, "caches"],
    ["a location read", () => window.location.href, "location"],
    ["a history read", () => window.history.state, "history"],
    ["history.replaceState", () => History.prototype.replaceState.call(window.history, null, ""), "history.replaceState"],
    ["history.pushState", () => History.prototype.pushState.call(window.history, null, ""), "history.pushState"],
  ])("the instrumentation sees %s", (_name, touch, label) => {
    const watch = watchEnvironment();
    try {
      touch();
    } catch {
      // The traps return nothing, so a method on them throws; the access was already recorded.
    }
    expect(watch.stop()).toContain(label);
  });

  test.each([
    ["an absolute URL", "https://evil.example/x"],
    ["a network-path reference", "//evil.example/x"],
    ["no leading slash", "auth/login"],
    ["an empty path", ""],
    ["a dot segment", "/challenges/../../x"],
    ["a single dot segment", "/challenges/./c1"],
    ["a percent-encoded dot segment", "/challenges/%2e%2e/x"],
    ["a mixed-case encoded dot segment", "/challenges/%2E%2e/x"],
    ["a half-encoded dot segment", "/challenges/.%2e/x"],
    ["a dot segment before a query", "/challenges/..?x=1"],
    ["a backslash", "/challenges\\..\\x"],
    ["a fragment", "/challenges/c1#frag"],
    ["a tab inside a dot segment", "/challenges/.\t./x"],
    ["a newline inside a dot segment", "/challenges/.\n./x"],
    ["a space", "/challenges/c 1"],
    ["a control character", "/challenges/c\u00001"],
    ["a percent-encoded letter in the password route", "/auth/%70assword"],
    ["a percent-encoded letter in the login route", "/auth/%6Cogin"],
    ["a percent-encoded letter in the logout route", "/auth/logou%74"],
    ["a percent-encoded slash in an id", "/challenges/c%2F1/start"],
    ["a percent-encoded question mark that ends the path", "/auth%3Flogin?x=1"],
    ["a lone percent sign", "/challenges/c1%"],
    ["a doubled slash in the password route", "/auth//password"],
    ["a doubled slash in the login route", "/auth//login"],
    ["a doubled slash in the logout route", "/auth//logout"],
    ["a doubled slash in an id route", "/challenges//c1/start"],
    ["a path parameter on a dot segment", "/auth/.;x/password"],
    ["a path parameter on the login route", "/auth;x=1/login"],
    ["a semicolon ending a segment", "/auth/login;"],
  ])("a path with %s is refused before any fetch, the token fetch included", async (_name, path) => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-x1")] });
    await expect(request("POST", path)).rejects.toBeInstanceOf(TypeError);
    await expect(request("GET", path)).rejects.toBeInstanceOf(TypeError);
    expect(fake.requests).toEqual([]);
  });

  test.each([
    ["a percent sign in the query alone", "GET", "/users?limit=5&cursor=a%20b", `GET ${API}/users?limit=5&cursor=a%20b`],
    ["a query on the login route", "POST", "/auth/login?x=1", `POST ${API}/auth/login?x=1`],
    ["a doubled slash in the query alone", "GET", "/users?next=a//b", `GET ${API}/users?next=a//b`],
    ["a semicolon in the query alone", "GET", "/users?a=b;c", `GET ${API}/users?a=b;c`],
    ["a name with dots", "GET", "/a...b/x", `GET ${API}/a...b/x`],
  ] as const)("a path with %s is sent as it is", async (_name, method, path, route) => {
    const { fake, request } = harness({ [CSRF]: [tokenFor("tok-x2")], [route]: [ok] });
    await request(method, path);
    expect(sent(fake, route)).toHaveLength(1);
  });

  test("the module exports exactly the documented values", () => {
    expect(Object.keys(clientModule).sort()).toEqual(["attachSession", "createClient", "request"]);
  });

  test("the default client sends no mutation before a session owner is attached; a GET and the login it sends", async () => {
    const fake = createFakeFetch({ [SESSION]: [answer.json({})], [CSRF]: [tokenFor("tok-d")], [LOGIN]: [ok], [START]: [ok] });
    vi.stubGlobal("fetch", fake.fetch);
    expect((await rejection(defaultRequest("POST", "/challenges/c1/start"))).code).toBe("session_held");
    await defaultRequest("GET", "/auth/session");
    await defaultRequest("POST", "/auth/login", { body: {} });
    expect(fake.requests.map((r) => `${r.method} ${r.url}`)).toEqual([SESSION, CSRF, LOGIN]);
  });

  test("the default client calls the global fetch when it is asked, not when it is loaded", async () => {
    const fake = createFakeFetch({ [SESSION]: [answer.json({ user_id: "u1" })] });
    vi.stubGlobal("fetch", fake.fetch);
    await expect(defaultRequest("GET", "/auth/session")).resolves.toEqual({ user_id: "u1" });
    expect(sent(fake, SESSION)).toHaveLength(1);
  });
});

// The session owner ignores an answer of an older epoch (M4 Task 16), so what it hears carries the
// epoch the request was sent in, not the one at its answer.
describe("the epoch a request was sent in", () => {
  function recording(routes: Record<string, Answer[]>) {
    const fake = createFakeFetch(routes);
    const owner = { epoch: 0 };
    const heard: string[] = [];
    const { request } = createClient(fake.fetch, {
      snapshot: () => ({ epoch: owner.epoch, generation: 0, identity: "u-1" }),
      admit: () => true,
      answered: (_method, route, problem, sentIn) => heard.push(`${route} ${problem?.code ?? "success"} ${sentIn}`),
      tokenRefused: (problem, sentIn) => heard.push(`token ${problem.code} ${sentIn}`),
    });
    return { fake, request, owner, heard };
  }

  test.each([
    ["a success", ok, "success"],
    ["a refusal", answer.problem(401, "session_invalid"), "session_invalid"],
    ["an unreadable success", answer.text(200, "<html></html>"), "not_a_problem"],
    ["no answer", answer.reject(), "no_answer"],
  ] as const)("%s is heard with it, though the epoch has risen meanwhile", async (_name, outcome, code) => {
    const held = answer.deferred();
    const { request, owner, heard } = recording({ [SESSION]: [held.answer] });
    const waiting = request("GET", "/auth/session").catch(() => undefined);
    owner.epoch = 1;
    held.resolve(Promise.resolve().then(outcome));
    await waiting;
    expect(heard).toEqual([`/auth/session ${code} 0`]);
  });

  test("a refused token fetch is heard with the epoch the fetch was sent in", async () => {
    const held = answer.deferred();
    const { request, owner, heard } = recording({ [CSRF]: [held.answer], [START]: [ok] });
    const waiting = request("POST", "/challenges/c1/start").catch(() => undefined);
    await settle();
    owner.epoch = 1;
    held.resolve((await answer.problem(401, "session_invalid")()) as Response);
    await waiting;
    expect(heard).toEqual(["token session_invalid 0"]);
  });

  test("a login that waited for its token is heard with the epoch of its send", async () => {
    const held = answer.deferred();
    const { request, owner, heard } = recording({ [CSRF]: [held.answer], [LOGIN]: [ok] });
    const waiting = request("POST", "/auth/login", { body: {} });
    await settle();
    owner.epoch = 1;
    held.resolve((await tokenFor("tok-e")()) as Response);
    await waiting;
    expect(heard).toEqual(["/auth/login success 1"]);
  });
});
