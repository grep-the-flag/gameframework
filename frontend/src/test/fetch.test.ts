import { describe, expect, test, vi } from "vitest";
import { answer, createFakeFetch, createFetchGuard, routeOf, sent } from "./fetch";

const capturedWhenLoaded = globalThis.fetch;

describe("the fake fetch", () => {
  test("records the method, URL, lower-cased headers, body and transport options", async () => {
    const fake = createFakeFetch({ "POST /api/v1/x": [answer.json({ a: 1 })] });
    await fake.fetch("/api/v1/x", {
      method: "POST",
      headers: { "X-CSRF-Token": "t", "Content-Type": "application/json" },
      body: '{"b":2}',
      credentials: "same-origin",
      redirect: "error",
      mode: "same-origin",
    });
    expect(fake.requests).toEqual([
      {
        url: "/api/v1/x",
        method: "POST",
        headers: { "x-csrf-token": "t", "content-type": "application/json" },
        body: '{"b":2}',
        credentials: "same-origin",
        redirect: "error",
        mode: "same-origin",
      },
    ]);
    expect(routeOf(fake.requests[0])).toBe("POST /api/v1/x");
    expect(sent(fake, "POST /api/v1/x")).toHaveLength(1);
    expect(sent(fake, "GET /api/v1/x")).toHaveLength(0);
  });

  test("a request with no init is a GET", async () => {
    const fake = createFakeFetch({ "GET /a": [answer.json({})] });
    await fake.fetch("/a");
    expect(fake.requests[0]).toMatchObject({ method: "GET", body: undefined, credentials: undefined });
  });

  test("answers in order and repeats the last", async () => {
    const fake = createFakeFetch({ "GET /a": [answer.json({ n: 1 }), answer.json({ n: 2 })] });
    const bodies = [];
    for (let call = 0; call < 3; call += 1) bodies.push(await (await fake.fetch("/a")).json());
    expect(bodies).toEqual([{ n: 1 }, { n: 2 }, { n: 2 }]);
  });

  test("a route nobody scripted is answered 599 and listed", async () => {
    const fake = createFakeFetch({});
    const response = await fake.fetch("/nobody", { method: "DELETE" });
    expect(response.status).toBe(599);
    expect(fake.unscripted).toEqual(["DELETE /nobody"]);
  });

  test("the answers: a Problem, a text, a rejection, and one released later", async () => {
    const problem = answer.problem(409, "roster_frozen", { run_status: "running" }, { "retry-after": "3" })();
    expect(problem).toBeInstanceOf(Response);
    const served = problem as Response;
    expect(served.status).toBe(409);
    expect(served.headers.get("content-type")).toBe("application/problem+json");
    expect(served.headers.get("retry-after")).toBe("3");
    expect(await served.json()).toEqual({
      type: "about:blank",
      title: "roster_frozen",
      status: 409,
      code: "roster_frozen",
      request_id: "req-roster_frozen",
      run_status: "running",
    });
    expect(await (answer.csrf("t", "u-1")() as Response).json()).toEqual({ csrf_token: "t", user_id: "u-1" });
    expect(await (answer.csrf("t", null)() as Response).json()).toEqual({ csrf_token: "t", user_id: null });
    const text = answer.text(502, "bad")() as Response;
    expect([text.status, text.headers.get("content-type"), await text.text()]).toEqual([502, "text/html", "bad"]);
    expect(() => answer.reject()()).toThrow(TypeError);
    const held = answer.deferred();
    const pending = held.answer();
    held.resolve(new Response("late"));
    expect(await (await pending).text()).toBe("late");
  });
});

describe("the guard", () => {
  test("records the attempt apart from the rejection it returns, even when the caller catches it", async () => {
    const guard = createFetchGuard();
    await guard.fetch("/api/v1/auth/session").catch(() => undefined);
    await expect(guard.fetch("/elsewhere")).rejects.toThrow("a unit test reached the network");
    expect(guard.calls).toEqual(["/api/v1/auth/session", "/elsewhere"]);
  });

  test("the setup has put the guard in the place of the real fetch for every test", () => {
    expect(globalThis.fetch.name).toBe("guard");
  });

  // A module that keeps the `fetch` it finds when it is loaded must find the guard, not the real
  // one: the setup installs it when the setup file runs, before any test file is evaluated.
  test("a fetch captured while the test file was evaluated is the guard", () => {
    expect(capturedWhenLoaded.name).toBe("guard");
  });

  test("a test that replaces fetch with a fake gets the fake, and the next test finds the guard again", async () => {
    const fake = createFakeFetch({ "GET /a": [answer.json({})] });
    vi.stubGlobal("fetch", fake.fetch);
    await globalThis.fetch("/a");
    expect(fake.requests).toHaveLength(1);
  });

  test("the guard is back after a test replaced it", () => {
    expect(globalThis.fetch.name).toBe("guard");
  });
});
