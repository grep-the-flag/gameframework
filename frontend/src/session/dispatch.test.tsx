// The dispatch check (PLAN-T13-002, 013, 018, 019, 024, 025), through the screens' own functions of
// `endpoints.ts` and the default client, with the session owner mounted: what the person's page
// shows, the token's `user_id` and the hold decide whether a mutation leaves.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer } from "../test/fetch";
import { AGGREGATE, CSRF, LOGIN, LOGOUT, PRIVACY, SESSION, count, live, loadShell, location, ok, rejection, settle, signedOut } from "../test/shell";

const START = (id: string) => `POST /api/v1/challenges/${id}/start`;
const menuShown = () => screen.queryByRole("button", { name: /^Account/ }) !== null;

// CODE-011: a token naming A that arrives after the page lost its identity is refused and starts
// nothing: a signed-out answer ends the chain, and an unanswered read waits for the person's retry
// (Q33, point 4). The control: while another account is shown, the same token starts the hold.
describe("a delayed token after the page lost its identity (CODE-011)", () => {
  test.each([
    ["a signed-out answer", signedOut, 2],
    ["an unanswered read", answer.reject(), 2],
    ["the control, another live account", live("u-b"), 3],
  ])("the second session read ends in %s, the token names A: refused", async (_name, second, reads) => {
    const token = answer.deferred();
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), second, live("u-b")],
      [AGGREGATE]: [ok],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    token.resolve(answer.csrf("tok-a", "u-a")());
    expect((await rejection(start)).code).toBe("session_held");
    await waitFor(() => expect(count(fake, SESSION)).toBe(reads));
    await settle();
    await settle();
    expect(count(fake, SESSION)).toBe(reads);
    expect(count(fake, START("c1"))).toBe(0);
  });
});

const logOutFromTheMenu = () => {
  fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
  fireEvent.click(within(screen.getByRole("menu")).getByRole("menuitem", { name: "Log out" }));
};

// CODE-002: the log out never leaves when its token fetch is refused, so the refusal's one hold and
// its one deciding read are all there is; the log out's own failure handling adds no second.
describe("a log out whose token fetch is refused (PLAN-T13-005, 014, 016)", () => {
  test.each([
    ["a code that names the session", answer.problem(401, "session_cookie_ambiguous")],
    ["a code that names none, the control", answer.problem(503, "internal_error")],
  ])("refused with %s: one hold, one deciding read, no log out sent", async (_name, refusal) => {
    const deciding = answer.deferred();
    const { fake } = await loadShell({
      [SESSION]: [live("u-a"), deciding.answer, live("u-a")],
      [CSRF]: [refusal],
      [LOGOUT]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    logOutFromTheMenu();
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    deciding.resolve(live("u-a")());
    await settle();
    await settle();
    expect(count(fake, SESSION)).toBe(2);
    expect(count(fake, LOGOUT)).toBe(0);
  });
});

describe("three identities agree before a mutation leaves (PLAN-T13-018)", () => {
  test("(a) called as A, its token deferred; a read publishes B and the token names B: nothing is sent", async () => {
    const token = answer.deferred();
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), live("u-b")],
      [AGGREGATE]: [ok],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    token.resolve(answer.csrf("tok-b", "u-b")());
    const problem = await rejection(start);
    expect(problem.code).toBe("session_held");
    expect(problem.requestId).toBeNull();
    await client.request("GET", "/dashboard/player");
    await settle();
    expect(count(fake, START("c1"))).toBe(0);
  });

  test("(b) the same with the token naming A while the page shows B: refused", async () => {
    const token = answer.deferred();
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), live("u-b")],
      [AGGREGATE]: [ok],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    token.resolve(answer.csrf("tok-a", "u-a")());
    expect((await rejection(start)).code).toBe("session_held");
    expect(count(fake, START("c1"))).toBe(0);
  });

  // CODE-003: the originating account changed (a read published B) and the token names A: that is
  // news of the session whatever the generation says, so the hold starts and one read decides.
  test("(b2) the token names A while the page shows B: the hold starts and one fresh read decides", async () => {
    const token = answer.deferred();
    const deciding = answer.deferred();
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), live("u-b"), deciding.answer],
      [AGGREGATE]: [ok],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    token.resolve(answer.csrf("tok-a", "u-a")());
    expect((await rejection(start)).code).toBe("session_held");
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    // Under the hold another action is refused before anything leaves, and no further read starts.
    expect((await rejection(endpoints.startChallenge("c1", "k-2"))).code).toBe("session_held");
    deciding.resolve(live("u-b")());
    await settle();
    expect(count(fake, START("c1"))).toBe(0);
    expect(count(fake, SESSION)).toBe(3);
  });

  test("(c) the control: the read confirms A and the token names A: sent once", async () => {
    const token = answer.deferred();
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), live("u-a")],
      [AGGREGATE]: [ok],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    token.resolve(answer.csrf("tok-a", "u-a")());
    await expect(start).resolves.toEqual({});
    expect(count(fake, START("c1"))).toBe(1);
  });

  test("an account change and back does not revive an action: A, B, A, the token naming A (PLAN-T13-024)", async () => {
    const token = answer.deferred();
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), live("u-b"), live("u-a")],
      [AGGREGATE]: [ok],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    await settle();
    token.resolve(answer.csrf("tok-a", "u-a")());
    expect((await rejection(start)).code).toBe("session_held");
    expect(count(fake, START("c1"))).toBe(0);
  });

  test("three nulls never pass: an authenticated call while signed out, on a pre-session token, sends nothing; the login is the control (PLAN-T13-025)", async () => {
    const { fake, endpoints } = await loadShell(
      { [SESSION]: [signedOut], [CSRF]: [answer.csrf("tok-pre", null)], [LOGOUT]: [ok], [LOGIN]: [ok] },
      { path: "/login" },
    );
    await waitFor(() => expect(location()).toBe("/login"));
    expect((await rejection(endpoints.logout())).code).toBe("session_held");
    await settle();
    expect(count(fake, LOGOUT)).toBe(0);
    await endpoints.login({ username: "ada", password: "pw" });
    expect(count(fake, LOGIN)).toBe(1);
  });

  test("a token for another account than the page shows is refused, released, and the deciding read lets the next action fetch its own (PLAN-T13-013, 019)", async () => {
    const { fake, client, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), live("u-b"), live("u-b")],
      [AGGREGATE]: [ok],
      [CSRF]: [answer.csrf("tok-a", "u-a"), answer.csrf("tok-b", "u-b")],
      [START("c1")]: [ok],
      [START("c2")]: [ok],
      [START("c3")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    await endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    expect((await rejection(endpoints.startChallenge("c2", "k-2"))).code).toBe("session_held");
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    await waitFor(() => expect(menuShown()).toBe(true));
    await settle();
    await endpoints.startChallenge("c3", "k-3");
    expect([count(fake, START("c1")), count(fake, START("c2")), count(fake, START("c3"))]).toEqual([1, 0, 1]);
    expect(count(fake, CSRF)).toBe(2);
  });
});

describe("the hold (PLAN-T13-002, 016)", () => {
  async function held() {
    const fresh = answer.deferred();
    const token = answer.deferred();
    const loaded = await loadShell({
      [SESSION]: [live("u-a"), fresh.answer],
      [AGGREGATE]: [answer.problem(401, "session_invalid")],
      [CSRF]: [token.answer],
      [START("c1")]: [ok],
      [START("c2")]: [ok],
      [LOGOUT]: [ok],
      [PRIVACY]: [answer.json({ privacy_notice_md: "text" })],
      [LOGIN]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    return { ...loaded, fresh, token };
  }

  test("a second Start while the deciding read is pending sends neither a token fetch nor a Start", async () => {
    const { fake, client, endpoints } = await held();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    const problem = await rejection(endpoints.startChallenge("c2", "k-2"));
    expect(problem.code).toBe("session_held");
    expect(count(fake, CSRF)).toBe(0);
    expect(count(fake, START("c2"))).toBe(0);
  });

  test("a log out under the hold is refused session_held, nothing sent", async () => {
    const { fake, client, endpoints } = await held();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    expect((await rejection(endpoints.logout())).code).toBe("session_held");
    expect(count(fake, LOGOUT)).toBe(0);
  });

  test("a Start waiting on its token when the hold begins is refused when the token lands during the hold", async () => {
    const { fake, client, endpoints, token } = await held();
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    token.resolve(answer.csrf("tok-a", "u-a")());
    expect((await rejection(start)).code).toBe("session_held");
    expect(count(fake, START("c1"))).toBe(0);
  });

  test("the same Start, its token landing after the fresh read lifted the hold, is still refused: it was called before the latest code", async () => {
    const { fake, client, endpoints, token, fresh } = await held();
    const start = endpoints.startChallenge("c1", "k-1");
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    fresh.resolve(live("u-a")());
    await waitFor(() => expect(menuShown()).toBe(true));
    await settle();
    token.resolve(answer.csrf("tok-a", "u-a")());
    expect((await rejection(start)).code).toBe("session_held");
    expect(count(fake, START("c1"))).toBe(0);
  });

  test("a GET and the login pass the check unchanged during the hold", async () => {
    const { fake, client, endpoints, token } = await held();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await endpoints.readPrivacyNotice();
    expect(count(fake, PRIVACY)).toBe(1);
    const login = endpoints.login({ username: "ada", password: "pw" });
    token.resolve(answer.csrf("tok-pre", null)());
    await login;
    expect(count(fake, LOGIN)).toBe(1);
  });
});

describe("a token fetch refused with a code that names the session (PLAN-T13-014)", () => {
  test("the caller keeps csrf_unavailable, and the session owner reads once and holds", async () => {
    const { fake, endpoints } = await loadShell({
      [SESSION]: [live("u-a"), signedOut],
      [CSRF]: [answer.problem(401, "session_cookie_ambiguous")],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    expect((await rejection(endpoints.startChallenge("c1", "k-1"))).code).toBe("csrf_unavailable");
    await waitFor(() => expect(location()).toBe("/login"));
    expect(count(fake, SESSION)).toBe(2);
    expect(count(fake, START("c1"))).toBe(0);
  });

  test("a token fetch refused with another code starts no session read", async () => {
    const { fake, endpoints } = await loadShell({
      [SESSION]: [live("u-a")],
      [CSRF]: [answer.problem(503, "internal_error")],
      [START("c1")]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    expect((await rejection(endpoints.startChallenge("c1", "k-1"))).code).toBe("csrf_unavailable");
    await settle();
    expect(count(fake, SESSION)).toBe(1);
  });
});
