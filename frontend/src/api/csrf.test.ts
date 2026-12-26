import { describe, expect, test } from "vitest";
import { createCsrf, type Token } from "./csrf";

// A token fetch the test controls: each call is counted and answered from `answers` in order, or
// held until the test releases it.
function tokens(...answers: Array<string | Error | "held">) {
  let calls = 0;
  const releases: Array<(token: Token) => void> = [];
  const fetchToken = (): Promise<Token> => {
    const answer = answers[Math.min(calls, answers.length - 1)];
    calls += 1;
    if (answer === "held") return new Promise((done) => releases.push(done));
    return answer instanceof Error ? Promise.reject(answer) : Promise.resolve(bound(answer));
  };
  return { fetchToken, calls: () => calls, release: (index: number, value: string) => releases[index](bound(value)) };
}

// Each token names a user of its own, so an acquisition shows which fetch it came from either way.
const bound = (value: string): Token => ({ value, userId: `user-of-${value}`, sentIn: 0 });

describe("the user a token is bound to (PLAN-T13-013)", () => {
  test("the acquisition carries it, and null for a pre-session token", async () => {
    const preSession: Token = { value: "p1", userId: null, sentIn: 0 };
    expect(await createCsrf(() => Promise.resolve(preSession)).acquire()).toEqual(preSession);
    expect(await createCsrf(tokens("a1").fetchToken).acquire()).toEqual({ value: "a1", userId: "user-of-a1", sentIn: 0 });
  });
});

describe("the held token", () => {
  test("is fetched when first needed and held after", async () => {
    const source = tokens("a1", "a2");
    const csrf = createCsrf(source.fetchToken);
    const first = await csrf.acquire();
    const second = await csrf.acquire();
    expect(first.value).toBe("a1");
    expect(second).toBe(first);
    expect(source.calls()).toBe(1);
  });

  test("is fetched once for callers that ask while the fetch is in flight", async () => {
    const source = tokens("held");
    const csrf = createCsrf(source.fetchToken);
    const first = csrf.acquire();
    const second = csrf.acquire();
    source.release(0, "b1");
    const [one, two] = await Promise.all([first, second]);
    expect(source.calls()).toBe(1);
    expect(two).toBe(one);
  });

  test("a failed fetch is not kept: the next acquire fetches again, and every waiter saw the failure", async () => {
    const source = tokens(new Error("no answer"), "c2");
    const csrf = createCsrf(source.fetchToken);
    const first = csrf.acquire();
    const second = csrf.acquire();
    await expect(first).rejects.toThrow("no answer");
    await expect(second).rejects.toThrow("no answer");
    expect((await csrf.acquire()).value).toBe("c2");
    expect(source.calls()).toBe(2);
  });

  test("a release of the held acquisition drops it", async () => {
    const source = tokens("d1", "d2");
    const csrf = createCsrf(source.fetchToken);
    const held = await csrf.acquire();
    csrf.release(held);
    const next = await csrf.acquire();
    expect(next.value).toBe("d2");
    expect(next).not.toBe(held);
  });

  test.each([
    ["different values", "e1", "e2"],
    ["the same value", "e-same", "e-same"],
  ])("a release of an older acquisition leaves a newer one, with %s", async (_name, older, newer) => {
    const source = tokens(older, newer);
    const csrf = createCsrf(source.fetchToken);
    const first = await csrf.acquire();
    csrf.release(first);
    const second = await csrf.acquire();
    // The first request's refusal arrives late, after the second was fetched and is held.
    csrf.release(first);
    expect(await csrf.acquire()).toBe(second);
    expect(source.calls()).toBe(2);
  });

  test("a reset drops the held token", async () => {
    const source = tokens("f1", "f2");
    const csrf = createCsrf(source.fetchToken);
    await csrf.acquire();
    csrf.reset();
    expect((await csrf.acquire()).value).toBe("f2");
  });

  test("a reset discards a fetch in flight: its waiters get its token, nobody holds it", async () => {
    const source = tokens("held", "g2");
    const csrf = createCsrf(source.fetchToken);
    const waiting = csrf.acquire();
    csrf.reset();
    source.release(0, "g1");
    const used = await waiting;
    expect(used.value).toBe("g1");
    const next = await csrf.acquire();
    expect(next.value).toBe("g2");
    expect(source.calls()).toBe(2);
  });

  test("a fetch started after a reset is kept", async () => {
    const source = tokens("held", "held");
    const csrf = createCsrf(source.fetchToken);
    const before = csrf.acquire();
    csrf.reset();
    const after = csrf.acquire();
    source.release(1, "h2");
    source.release(0, "h1");
    expect((await before).value).toBe("h1");
    const kept = await after;
    expect(kept.value).toBe("h2");
    expect(await csrf.acquire()).toBe(kept);
    expect(source.calls()).toBe(2);
  });
});
