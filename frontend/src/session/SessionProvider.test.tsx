import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, routeOf, sent, type Answer } from "../test/fetch";
import {
  AGGREGATE,
  CSRF,
  LOGIN,
  LOGOUT,
  PASSWORD,
  REWARDS,
  SESSION,
  ask,
  asking,
  count,
  live,
  loadShell,
  location,
  ok,
  quietFor,
  restricted,
  settle,
  shownScreen,
  signedOut,
  staff,
} from "../test/shell";

const GENERIC = "That did not work. Please try again.";
const unansweredShown = () => screen.queryByRole("button", { name: "Try again" }) !== null;
const loginFormShown = () => shownScreen() === "/login";
const menuShown = () => screen.queryByRole("button", { name: /^Account/ }) !== null;

// The outcomes of a deciding session read, and where each lands (Q33, point 4).
const OUTCOMES: Array<[string, Answer, string, boolean]> = [
  ["a live session stays where it belongs", live(), "/", false],
  ["a restricted one goes to /password", restricted(), "/password", false],
  ["a session code goes to the login form", signedOut, "/login", false],
  ["a read without an answer shows the state that the server did not answer", answer.reject(), "/", true],
];

describe("the first session read", () => {
  test("two session reads asked for at once send one request", async () => {
    const held = answer.deferred();
    const { fake } = await loadShell({ [SESSION]: [held.answer, live()] }, asking);
    ask();
    ask();
    expect(count(fake, SESSION)).toBe(1);
    held.resolve(live()());
    await waitFor(() => expect(shownScreen()).toBe("/"));
    expect(count(fake, SESSION)).toBe(1);
  });

  test("the loading state has its accessible name and offers nothing", async () => {
    const held = answer.deferred();
    await loadShell({ [SESSION]: [held.answer] });
    expect(screen.getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(shownScreen()).toBeNull();
    expect(menuShown()).toBe(false);
  });

  test("a signed-out first load lands on the login form, and no further request leaves", async () => {
    const { fake } = await loadShell({ [SESSION]: [signedOut] });
    await waitFor(() => expect(location()).toBe("/login"));
    expect(loginFormShown()).toBe(true);
    await quietFor();
    expect(fake.requests.map(routeOf)).toEqual([SESSION]);
  });

  test.each([
    ["refused with another code", answer.problem(503, "internal_error"), "Request ID req-internal_error"],
    ["left without an answer", answer.reject(), null],
  ])("a session read %s shows the state that the server did not answer, and reads again on the person's action alone", async (_name, first, requestId) => {
    const { fake } = await loadShell({ [SESSION]: [first, live()] });
    await waitFor(() => expect(unansweredShown()).toBe(true));
    expect(screen.getByRole("alert")).toHaveTextContent(GENERIC);
    if (requestId === null) expect(screen.queryByText(/Request ID/)).toBeNull();
    else expect(screen.getByText(requestId)).toBeInTheDocument();
    expect(shownScreen()).toBeNull();
    expect(menuShown()).toBe(false);
    await quietFor();
    expect(count(fake, SESSION)).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(shownScreen()).toBe("/"));
    expect(count(fake, SESSION)).toBe(2);
  });

  // Only `captain` and `player` are participants, and `admin` and `gameadmin` are staff; a role that
  // is none of the four is a session the page does not understand, never a participant's page.
  test.each(["captain", "player"])("a session whose role is %s is a participant's: the page is shown", async (role) => {
    await loadShell({ [SESSION]: [live("u-a", { role })] });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    expect(unansweredShown()).toBe(false);
  });

  test.each(["spectator", "Player", "", "operator"])(
    "a session whose role is %j shows the state that the server did not answer, never a participant's page",
    async (role) => {
      const { fake } = await loadShell({ [SESSION]: [live("u-a", { role }), live()] });
      await waitFor(() => expect(unansweredShown()).toBe(true));
      expect(screen.getByRole("alert")).toHaveTextContent(GENERIC);
      expect(screen.queryByText(/Request ID/)).toBeNull();
      expect(shownScreen()).toBeNull();
      expect(menuShown()).toBe(false);
      await quietFor();
      expect(count(fake, SESSION)).toBe(1);
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      await waitFor(() => expect(shownScreen()).toBe("/"));
      expect(count(fake, SESSION)).toBe(2);
    },
  );

  test.each(OUTCOMES)("after trying again, %s", async (_name, outcome, place, unanswered) => {
    const { fake } = await loadShell({ [SESSION]: [answer.reject(), outcome] });
    await waitFor(() => expect(unansweredShown()).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    await waitFor(() => expect(location()).toBe(place));
    expect(unansweredShown()).toBe(unanswered);
    await quietFor();
    expect(count(fake, SESSION)).toBe(2);
  });
});

describe("the session that changes while a page is open", () => {
  test.each(OUTCOMES)("an aggregate read refused with a session code leads to exactly one session read: %s", async (_name, outcome, place, unanswered) => {
    const { fake, client } = await loadShell({ [SESSION]: [live(), outcome], [AGGREGATE]: [answer.problem(401, "session_invalid")] });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    await waitFor(() => expect(location()).toBe(place));
    expect(unansweredShown()).toBe(unanswered);
    await quietFor();
    expect(count(fake, SESSION)).toBe(2);
  });

  test.each(["session_required", "session_invalid", "session_cookie_ambiguous", "session_restricted", "role_denied"])(
    "an aggregate read refused %s reads the session once, and that read decides",
    async (code) => {
      const status = code === "session_restricted" || code === "role_denied" ? 403 : 401;
      const { fake, client } = await loadShell({ [SESSION]: [live(), restricted()], [AGGREGATE]: [answer.problem(status, code)] });
      await waitFor(() => expect(shownScreen()).toBe("/"));
      await client.request("GET", "/dashboard/player").catch(() => undefined);
      await waitFor(() => expect(location()).toBe("/password"));
      expect(count(fake, SESSION)).toBe(2);
    },
  );

  test("the session is read again whenever the aggregate is: a captaincy that moved shows after the next read", async () => {
    const { fake, client } = await loadShell(
      { [SESSION]: [live("u-a", { is_captain: false }), live("u-a", { is_captain: true })], [AGGREGATE]: [ok] },
      {
        screens: ({ session }) => {
          function Captaincy() {
            const { view } = session.useSession();
            return <div data-testid="captain" data-captain={view.status === "live" ? String(view.session.is_captain) : "none"} />;
          }
          return { "/": () => <Captaincy /> };
        },
      },
    );
    await waitFor(() => expect(screen.getByTestId("captain")).toHaveAttribute("data-captain", "false"));
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(screen.getByTestId("captain")).toHaveAttribute("data-captain", "true"));
    expect(count(fake, SESSION)).toBe(2);
  });

  test("a refusal that names the session on a mutation enters the hold, and the fresh read decides: session_restricted goes to the change form", async () => {
    const { fake, endpoints } = await loadShell({
      [SESSION]: [live(), restricted()],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [`POST /api/v1/challenges/c1/start`]: [answer.problem(403, "session_restricted")],
    });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    await endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(location()).toBe("/password"));
    expect(count(fake, SESSION)).toBe(2);
  });

  test.each([
    ["csrf_token_invalid", 403],
    ["session_required", 401],
    ["session_invalid", 401],
    ["session_cookie_ambiguous", 401],
    ["session_restricted", 403],
    ["role_denied", 403],
  ])("a mutation refused %s leaves the page with nothing of the session, through one fresh read", async (code, status) => {
    const { fake, endpoints } = await loadShell({
      [SESSION]: [live(), signedOut],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [`POST /api/v1/challenges/c1/start`]: [answer.problem(status, code)],
    });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    await endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(location()).toBe("/login"));
    expect(menuShown()).toBe(false);
    expect(count(fake, SESSION)).toBe(2);
    expect(count(fake, `POST /api/v1/challenges/c1/start`)).toBe(1);
  });
});

describe("an answer that arrives after the session's identity changed is discarded and never rendered", () => {
  test("held back across a logout", async () => {
    const held = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live(), held.answer],
      [AGGREGATE]: [ok],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [ok],
    });
    await waitFor(() => expect(menuShown()).toBe(true));
    await client.request("GET", "/dashboard/player");
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(location()).toBe("/login"));
    held.resolve(staff()());
    await settle();
    await settle();
    expect(location()).toBe("/login");
    expect(menuShown()).toBe(false);
    expect(count(fake, SESSION)).toBe(2);
  });

  test("held back across a login", async () => {
    const stale = answer.deferred();
    const fresh = answer.deferred();
    const { fake, endpoints } = await loadShell(
      { [SESSION]: [signedOut, stale.answer, fresh.answer], [CSRF]: [answer.csrf("tok-pre", null)], [LOGIN]: [ok] },
      { path: "/login", ...asking },
    );
    await waitFor(() => expect(loginFormShown()).toBe(true));
    ask();
    expect(count(fake, SESSION)).toBe(2);
    await endpoints.login({ username: "ada", password: "pw" });
    stale.resolve(staff()());
    await settle();
    await settle();
    expect(location()).toBe("/login");
    expect(count(fake, SESSION)).toBe(3);
    fresh.resolve(live("u-b")());
    await waitFor(() => expect(location()).toBe("/"));
  });

  test("held back across a session code: the read in flight lifts nothing, one fresh read decides", async () => {
    const stale = answer.deferred();
    const fresh = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live(), stale.answer, fresh.answer],
      [AGGREGATE]: [ok, answer.problem(401, "session_invalid")],
    });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    await client.request("GET", "/dashboard/player");
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    expect(count(fake, SESSION)).toBe(2);
    stale.resolve(staff()());
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    expect(location()).toBe("/");
    fresh.resolve(signedOut());
    await waitFor(() => expect(location()).toBe("/login"));
    await quietFor();
    expect(count(fake, SESSION)).toBe(3);
  });

  test("a second refusal while the fresh read is pending starts one more fresh read, never two at once", async () => {
    const first = answer.deferred();
    const second = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live(), first.answer, second.answer],
      [AGGREGATE]: [answer.problem(401, "session_invalid")],
    });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    expect(count(fake, SESSION)).toBe(2);
    first.resolve(live()());
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    second.resolve(live()());
    await waitFor(() => expect(menuShown()).toBe(true));
    expect(count(fake, SESSION)).toBe(3);
  });

  test("a fresh read without an answer leaves no authenticated action offered", async () => {
    const { client } = await loadShell({ [SESSION]: [live(), answer.reject()], [AGGREGATE]: [answer.problem(401, "session_invalid")] });
    await waitFor(() => expect(menuShown()).toBe(true));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(unansweredShown()).toBe(true));
    expect(menuShown()).toBe(false);
  });
});

describe("after a login and after a password change answered with success", () => {
  test.each(OUTCOMES)("after a login, exactly one session read and no token fetch: %s", async (_name, outcome, place, unanswered) => {
    const { fake, endpoints } = await loadShell(
      { [SESSION]: [signedOut, outcome], [CSRF]: [answer.csrf("tok-pre", null)], [LOGIN]: [ok] },
      { path: "/login" },
    );
    await waitFor(() => expect(loginFormShown()).toBe(true));
    await endpoints.login({ username: "ada", password: "pw" });
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    // The state that the server did not answer stays where the person is.
    await waitFor(() => expect(location()).toBe(unanswered ? "/login" : place));
    expect(unansweredShown()).toBe(unanswered);
    await quietFor();
    expect(fake.requests.map(routeOf)).toEqual([SESSION, CSRF, LOGIN, SESSION]);
  });

  test.each(OUTCOMES)("after a password change, exactly one session read and no token fetch: %s", async (_name, outcome, place, unanswered) => {
    const { fake, endpoints } = await loadShell(
      { [SESSION]: [restricted(), outcome], [CSRF]: [answer.csrf("tok-a", "u-a")], [PASSWORD]: [ok] },
      { path: "/password" },
    );
    await waitFor(() => expect(shownScreen()).toBe("/password"));
    await endpoints.changePassword({ old_password: "a", new_password: "b" });
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    await waitFor(() => expect(location()).toBe(unanswered ? "/password" : place));
    expect(unansweredShown()).toBe(unanswered);
    await quietFor();
    expect(fake.requests.map(routeOf)).toEqual([SESSION, CSRF, PASSWORD, SESSION]);
  });
});

describe("the public /privacy", () => {
  test.each([
    ["a signed-out direct load", signedOut],
    ["a session read without an answer", answer.reject()],
    ["a session read refused with another code", answer.problem(503, "internal_error")],
  ])("%s stays on the page with the signed-out chrome: no login form, no unanswered state, no loop", async (_name, first) => {
    const { fake } = await loadShell({ [SESSION]: [first] }, { path: "/privacy" });
    await waitFor(() => expect(shownScreen()).toBe("/privacy"));
    expect(location()).toBe("/privacy");
    expect(unansweredShown()).toBe(false);
    expect(menuShown()).toBe(false);
    await quietFor();
    expect(fake.requests.map(routeOf)).toEqual([SESSION]);
    expect(location()).toBe("/privacy");
  });

  test("a full session stays on the page with its chrome", async () => {
    await loadShell({ [SESSION]: [live()] }, { path: "/privacy" });
    await waitFor(() => expect(menuShown()).toBe(true));
    expect(shownScreen()).toBe("/privacy");
  });

  test("a restricted session goes to /password", async () => {
    await loadShell({ [SESSION]: [restricted()] }, { path: "/privacy" });
    await waitFor(() => expect(location()).toBe("/password"));
  });

  test("the footer's privacy entry, while signed out, leads to the page and it stays", async () => {
    const { fake } = await loadShell({ [SESSION]: [signedOut] }, { path: "/login" });
    await waitFor(() => expect(loginFormShown()).toBe(true));
    fireEvent.click(screen.getByRole("link", { name: "Privacy notice" }));
    await waitFor(() => expect(shownScreen()).toBe("/privacy"));
    await quietFor();
    expect(location()).toBe("/privacy");
    expect(count(fake, SESSION)).toBe(1);
  });

  test("a next or return parameter in the address changes no destination", async () => {
    await loadShell({ [SESSION]: [live()] }, { path: "/nowhere?next=/staff&return=/staff" });
    await waitFor(() => expect(location()).toBe("/"));
    expect(shownScreen()).toBe("/");
  });
});

describe("the user menu (PLAN-T13-005, 011)", () => {
  async function openMenu() {
    await waitFor(() => expect(menuShown()).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    return screen.getByRole("menu");
  }

  test("holds the voluntary change and log out; its trigger keeps its own name and shows the username the session serves (PLAN-T13-005, 011)", async () => {
    await loadShell({ [SESSION]: [live("u-a", { username: "res.mueller" })] });
    const menu = await openMenu();
    expect(within(menu).getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Change password", "Log out"]);
    expect(screen.getByRole("button", { name: /^Account/ })).toHaveTextContent("res.mueller");
  });

  test("log out sends one request, disables its control while busy, and leaves nothing of the session on screen", async () => {
    const held = answer.deferred();
    const { fake } = await loadShell({ [SESSION]: [live()], [CSRF]: [answer.csrf("tok-a", "u-a")], [LOGOUT]: [held.answer] });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(fake, LOGOUT)).toBe(1));
    // A menu's item stays in reach of the keyboard while it is off, and pressing it sends nothing more.
    const item = within(menu).getByRole("menuitem", { name: "Log out" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(item);
    held.resolve(ok());
    await waitFor(() => expect(location()).toBe("/login"));
    expect(menuShown()).toBe(false);
    expect(shownScreen()).toBe("/login");
    expect(count(fake, LOGOUT)).toBe(1);
    expect(count(fake, SESSION)).toBe(1);
  });

  test("under a hold its items are off: they open nothing and send nothing", async () => {
    const reread = answer.deferred();
    const { fake } = await loadShell({
      [SESSION]: [live(), reread.answer],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [answer.problem(401, "session_invalid")],
    });
    const menu = await openMenu();
    const item = (name: string) => within(menu).getByRole("menuitem", { name });
    fireEvent.click(item("Log out"));
    await waitFor(() => expect(item("Change password")).toHaveAttribute("aria-disabled", "true"));
    expect(item("Log out")).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(item("Change password"));
    fireEvent.click(item("Log out"));
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(within(menu).queryByRole("alert")).toBeNull();
    expect(count(fake, LOGOUT)).toBe(1);
  });

  test("a log out refused with a session code enters the hold, and the fresh read decides", async () => {
    const { fake } = await loadShell({
      [SESSION]: [live(), signedOut],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [answer.problem(401, "session_invalid")],
    });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(location()).toBe("/login"));
    expect(count(fake, SESSION)).toBe(2);
  });

  test.each([
    ["refused otherwise", answer.problem(500, "internal_error"), "Request ID req-internal_error"],
    ["left without an answer", answer.reject(), null],
  ])("a log out %s shows the generic message in the open menu, keeps the page, and one read started after it decides", async (_name, refusal, requestId) => {
    const stale = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live(), stale.answer, live()],
      [AGGREGATE]: [ok],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [refusal],
    });
    const menu = await openMenu();
    await client.request("GET", "/dashboard/player");
    expect(count(fake, SESSION)).toBe(2);
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(within(menu).getByRole("alert")).toHaveTextContent(GENERIC));
    if (requestId === null) expect(within(menu).queryByText(/Request ID/)).toBeNull();
    else expect(within(menu).getByText(requestId)).toBeInTheDocument();
    expect(within(menu).getByRole("menuitem", { name: "Log out" })).toHaveAttribute("aria-disabled", "true");
    stale.resolve(staff()());
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    await waitFor(() => expect(within(menu).getByRole("menuitem", { name: "Log out" })).not.toHaveAttribute("aria-disabled", "true"));
    expect(location()).toBe("/");
    expect(shownScreen()).toBe("/");
    expect(count(fake, LOGOUT)).toBe(1);
  });
});

// Rulings of M4 Task 16: 002, 012 and 018 (the owner holds or reads on an authenticated answer only
// while its view is live), 024 (a log out's state belongs to the account that began it) and 025
// (the owner's epoch is published).
describe("the owner acts on an answer only while its view is live (PLAN-T16-002, 012, 018)", () => {
  const START = "POST /api/v1/challenges/c1/start";
  const TERMINALS: Array<[string, Answer, string, boolean]> = [
    ["signed out", signedOut, "/login", false],
    ["unanswered", answer.reject(), "/", true],
  ];
  const LATE: Array<[string, Answer]> = [
    ["a success", ok],
    ["an ordinary refusal", answer.problem(503, "internal_error")],
    ["a session code", answer.problem(401, "session_invalid")],
  ];
  const CASES = TERMINALS.flatMap(([terminal, landing, place, unanswered]) =>
    LATE.map(([late, outcome]) => [`${late} after the view is ${terminal}`, landing, place, unanswered, outcome] as const),
  );
  const FAILURES = TERMINALS.flatMap(([terminal, landing, place, unanswered]) =>
    [
      ["refused", () => answer.problem(500, "internal_error")()],
      ["left without an answer", () => Promise.reject(new TypeError("network down"))],
    ].map(([failure, outcome]) => [`${failure as string} after the view is ${terminal}`, landing, place, unanswered, outcome as () => Response | Promise<Response>] as const),
  );

  // A live page, and the session read that a second aggregate read refused with a session code
  // starts, answered with `landing`.
  async function ended(landing: Answer, extra: Record<string, Answer[]> = {}) {
    const shell = await loadShell({
      [SESSION]: [live(), landing],
      [AGGREGATE]: [answer.problem(401, "session_invalid")],
      ...extra,
    });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    return shell;
  }
  async function end(shell: Awaited<ReturnType<typeof ended>>, place: string, unanswered: boolean) {
    await shell.client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, SESSION)).toBe(2));
    await settle();
    await waitFor(() => expect(location()).toBe(place));
    expect(unansweredShown()).toBe(unanswered);
  }
  async function nothingMore(shell: Awaited<ReturnType<typeof ended>>, place: string, unanswered: boolean) {
    await settle();
    await settle();
    expect(count(shell.fake, SESSION)).toBe(2);
    expect(location()).toBe(place);
    expect(unansweredShown()).toBe(unanswered);
    await quietFor();
    expect(count(shell.fake, SESSION)).toBe(2);
  }
  async function logOut() {
    await waitFor(() => expect(menuShown()).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    fireEvent.click(within(screen.getByRole("menu")).getByRole("menuitem", { name: "Log out" }));
  }

  test.each(CASES)("an aggregate answer held across the session's end starts nothing: %s", async (_name, landing, place, unanswered, outcome) => {
    const held = answer.deferred();
    const shell = await ended(landing, { [AGGREGATE]: [held.answer, answer.problem(401, "session_invalid")] });
    const late = shell.client.request("GET", "/dashboard/player").catch(() => undefined);
    await end(shell, place, unanswered);
    held.resolve(outcome());
    await late;
    await nothingMore(shell, place, unanswered);
  });

  test("an aggregate answer held across a log out starts nothing", async () => {
    const held = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live()],
      [AGGREGATE]: [held.answer],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [ok],
    });
    const late = client.request("GET", "/dashboard/player").catch(() => undefined);
    await logOut();
    await waitFor(() => expect(location()).toBe("/login"));
    held.resolve(answer.problem(401, "session_invalid")());
    await late;
    await settle();
    await quietFor();
    expect(count(fake, SESSION)).toBe(1);
    expect(location()).toBe("/login");
  });

  test("an aggregate answer in the signed-out view starts no read", async () => {
    const { fake, client } = await loadShell({ [SESSION]: [signedOut], [AGGREGATE]: [ok] });
    await waitFor(() => expect(location()).toBe("/login"));
    await client.request("GET", "/dashboard/player");
    await quietFor();
    expect(count(fake, SESSION)).toBe(1);
  });

  test.each(CASES.filter(([name]) => !name.startsWith("a success")))(
    "a start held across the session's end, then answered, starts nothing: %s",
    async (_name, landing, place, unanswered, outcome) => {
      const held = answer.deferred();
      const shell = await ended(landing, { [CSRF]: [answer.csrf("tok-a", "u-a")], [START]: [held.answer] });
      const late = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
      await waitFor(() => expect(count(shell.fake, START)).toBe(1));
      await end(shell, place, unanswered);
      held.resolve(outcome());
      await late;
      await nothingMore(shell, place, unanswered);
    },
  );

  test.each(TERMINALS)("a token fetch held across the session's end, then refused with a session code, starts nothing: %s", async (_name, landing, place, unanswered) => {
    const held = answer.deferred();
    const shell = await ended(landing, { [CSRF]: [held.answer], [START]: [ok] });
    const late = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await end(shell, place, unanswered);
    held.resolve(answer.problem(401, "session_invalid")());
    await late;
    await nothingMore(shell, place, unanswered);
    expect(count(shell.fake, START)).toBe(0);
  });

  test.each(FAILURES)("a log out held across the session's end and then failed starts no read: %s", async (_name, landing, place, unanswered, outcome) => {
    const held = answer.deferred();
    const shell = await ended(landing, { [CSRF]: [answer.csrf("tok-a", "u-a")], [LOGOUT]: [held.answer] });
    await logOut();
    await waitFor(() => expect(count(shell.fake, LOGOUT)).toBe(1));
    await end(shell, place, unanswered);
    held.resolve(outcome());
    await nothingMore(shell, place, unanswered);
  });

  test.each(TERMINALS)("a log out whose token fetch is held across the session's end, then refused with a session code, starts no read: %s", async (_name, landing, place, unanswered) => {
    const held = answer.deferred();
    const shell = await ended(landing, { [CSRF]: [held.answer], [LOGOUT]: [ok] });
    await logOut();
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await end(shell, place, unanswered);
    held.resolve(answer.problem(401, "session_invalid")());
    await nothingMore(shell, place, unanswered);
    expect(count(shell.fake, LOGOUT)).toBe(0);
  });
});

describe("a log out belongs to the account that began it (PLAN-T16-024)", () => {
  async function openMenu() {
    await waitFor(() => expect(menuShown()).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    return screen.getByRole("menu");
  }
  const refuse = () => answer.problem(500, "internal_error")();

  test("a failure that arrives after another account is shown stays out of that account's menu", async () => {
    const held = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live("u-a"), live("u-b")],
      [AGGREGATE]: [answer.problem(401, "session_invalid")],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [held.answer],
    });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(fake, LOGOUT)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    // The menu is keyed by the session's user (PLAN-T15-018): the next account's is a new one,
    // and it reads the owner's log out state, which the change of account ended.
    await waitFor(() => expect(screen.getByRole("button", { name: /^Account/ })).toHaveTextContent("name-of-u-b"));
    const other = await openMenu();
    expect(within(other).getByRole("menuitem", { name: "Log out" })).not.toHaveAttribute("aria-disabled", "true");
    held.resolve(refuse());
    await settle();
    await settle();
    expect(within(other).queryByRole("alert")).toBeNull();
    expect(within(other).getByRole("menuitem", { name: "Log out" })).not.toHaveAttribute("aria-disabled", "true");
  });

  test("the same holds through an unanswered state and through a return to the first account", async () => {
    const held = answer.deferred();
    const { fake, client } = await loadShell({
      [SESSION]: [live("u-a"), answer.reject(), live("u-b"), live("u-a")],
      [AGGREGATE]: [answer.problem(401, "session_invalid"), answer.problem(401, "session_invalid")],
      [CSRF]: [answer.csrf("tok-a", "u-a")],
      [LOGOUT]: [held.answer],
    });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(fake, LOGOUT)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(unansweredShown()).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(menuShown()).toBe(true));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(fake, SESSION)).toBe(4));
    held.resolve(refuse());
    await settle();
    await settle();
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    const again = screen.getByRole("menu");
    expect(within(again).queryByRole("alert")).toBeNull();
    expect(within(again).getByRole("menuitem", { name: "Log out" })).not.toHaveAttribute("aria-disabled", "true");
  });
});

// M4 Task 16: the owner acts only on an answer of its current epoch. The view stays live through a
// hold, so "only while its view is live" lets an answer of an older epoch hold or read again.
describe("the owner acts only on an answer of its current epoch", () => {
  const START = "POST /api/v1/challenges/c1/start";
  const code = answer.problem(401, "session_invalid");
  const LATE: Array<[string, Answer]> = [
    ["a success", ok],
    ["an ordinary refusal", answer.problem(503, "internal_error")],
    ["a session code", code],
  ];

  // A live page with one hold begun by a second aggregate read, refused with a session code; the
  // session read that hold starts is answered by `deciding`.
  async function held(extra: Record<string, Answer[]>, deciding: Answer = live()) {
    const shell = await loadShell({ [SESSION]: [live(), deciding, live()], [AGGREGATE]: [code], ...extra });
    await waitFor(() => expect(menuShown()).toBe(true));
    return {
      ...shell,
      hold: async () => {
        await shell.client.request("GET", "/dashboard/player").catch(() => undefined);
        await waitFor(() => expect(count(shell.fake, SESSION)).toBe(2));
      },
    };
  }
  async function noThirdRead(fake: Parameters<typeof count>[0]) {
    await settle();
    await quietFor();
    expect(count(fake, SESSION)).toBe(2);
    expect(menuShown()).toBe(true);
  }

  test.each(LATE)("a loot read sent before the hold, %s answered after it has cleared, starts nothing", async (_name, outcome) => {
    const late = answer.deferred();
    const shell = await held({ [REWARDS]: [late.answer] });
    const sent = shell.endpoints.readTeamRewards().catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, REWARDS)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await outcome()) as Response);
    await sent;
    await noThirdRead(shell.fake);
  });

  test.each(LATE)("%s sent before the hold and answered under it starts nothing", async (_name, outcome) => {
    const late = answer.deferred();
    const deciding = answer.deferred();
    const shell = await held({ [AGGREGATE]: [late.answer, code] }, deciding.answer);
    const sent = shell.client.request("GET", "/dashboard/player").catch(() => undefined);
    await shell.hold();
    late.resolve((await outcome()) as Response);
    await sent;
    deciding.resolve((await live()()) as Response);
    await noThirdRead(shell.fake);
  });

  test.each(LATE)("%s sent before the hold and answered after it has cleared starts nothing", async (_name, outcome) => {
    const late = answer.deferred();
    const shell = await held({ [AGGREGATE]: [late.answer, code] });
    const sent = shell.client.request("GET", "/dashboard/player").catch(() => undefined);
    await shell.hold();
    await settle();
    late.resolve((await outcome()) as Response);
    await sent;
    await noThirdRead(shell.fake);
  });

  test("a start sent before the hold and then refused with a session code starts nothing", async () => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [answer.csrf("tok-a", "u-a")], [START]: [late.answer] });
    const sent = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, START)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await code()) as Response);
    await sent;
    await noThirdRead(shell.fake);
  });

  test("a token fetch sent before the hold and then refused with a session code starts nothing", async () => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [late.answer], [START]: [ok] });
    const sent = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await code()) as Response);
    await sent;
    await noThirdRead(shell.fake);
    expect(count(shell.fake, START)).toBe(0);
  });

  // A password change and a log out answered with success have changed the session, and the read a
  // hold started before them may not know: both are acted on whatever their epoch.
  test("a password change that a hold has overtaken, answered with success, still reads the session", async () => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [answer.csrf("tok-a", "u-a")], [PASSWORD]: [late.answer] });
    const sent = shell.client.request("POST", "/auth/password", { body: {} });
    await waitFor(() => expect(count(shell.fake, PASSWORD)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await ok()) as Response);
    await sent;
    await waitFor(() => expect(count(shell.fake, SESSION)).toBe(3));
  });

  test("a password change that a hold has overtaken, refused with a session code, starts nothing", async () => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [answer.csrf("tok-a", "u-a")], [PASSWORD]: [late.answer] });
    const sent = shell.client.request("POST", "/auth/password", { body: {} }).catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, PASSWORD)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await code()) as Response);
    await sent;
    await noThirdRead(shell.fake);
  });

  test("a log out that a hold has overtaken, answered with success, still leaves nothing of the session", async () => {
    const late = answer.deferred();
    const shell = await held({ [AGGREGATE]: [answer.problem(403, "role_denied")], [CSRF]: [answer.csrf("tok-a", "u-a")], [LOGOUT]: [late.answer] });
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    fireEvent.click(within(screen.getByRole("menu")).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(shell.fake, LOGOUT)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await ok()) as Response);
    await waitFor(() => expect(location()).toBe("/login"));
    expect(menuShown()).toBe(false);
  });

  // A token carries the epoch of its fetch: an older one is refused without a hold, whoever it
  // names, and a request called after the hold fetches its own.
  test("a token fetched before the hold, naming the account the page showed then, is refused and starts nothing", async () => {
    const late = answer.deferred();
    const shell = await held({ [SESSION]: [live("u-a"), live("u-b"), live("u-b")], [CSRF]: [late.answer], [START]: [ok] });
    const sent = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await answer.csrf("tok-a", "u-a")()) as Response);
    await sent;
    await noThirdRead(shell.fake);
    expect(count(shell.fake, START)).toBe(0);
  });

  test("a start called after a hold fetches its own token, not the one held from before it", async () => {
    const shell = await held({ [CSRF]: [answer.csrf("tok-1", "u-a"), answer.csrf("tok-2", "u-a")], [START]: [ok] });
    await shell.endpoints.startChallenge("c1", "k-1");
    await shell.hold();
    await settle();
    await shell.endpoints.startChallenge("c1", "k-2");
    expect(sent(shell.fake, START).map((request) => request.headers["x-csrf-token"])).toEqual(["tok-1", "tok-2"]);
  });

  test("a start called after a hold that joins an older token fetch is sent with a token of its own", async () => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [late.answer, answer.csrf("tok-2", "u-a")], [START]: [ok] });
    const older = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await shell.hold();
    await settle();
    const newer = shell.endpoints.startChallenge("c1", "k-2");
    late.resolve((await answer.csrf("tok-1", "u-a")()) as Response);
    await older;
    await newer;
    expect(sent(shell.fake, START).map((request) => request.headers["x-csrf-token"])).toEqual(["tok-2"]);
    expect(count(shell.fake, SESSION)).toBe(2);
  });

  test.each([
    ["the same account", "u-a"],
    ["another account", "u-b"],
  ])("a log out a second hold has overtaken while it waited on an older fetch fetches no token of its own: the read shows %s", async (_name, second) => {
    const late = answer.deferred();
    const shell = await held({
      [SESSION]: [live("u-a"), live("u-a"), live(second)],
      [CSRF]: [late.answer, answer.csrf("tok-2", second)],
      [START]: [ok],
      [LOGOUT]: [ok],
    });
    const older = shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await shell.hold();
    await settle();
    logOut();
    await shell.client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, SESSION)).toBe(3));
    await settle();
    late.resolve((await answer.csrf("tok-1", "u-a")()) as Response);
    await older;
    await settle();
    await quietFor();
    expect(count(shell.fake, CSRF)).toBe(1);
    expect(count(shell.fake, START)).toBe(0);
    expect(count(shell.fake, LOGOUT)).toBe(0);
    expect(count(shell.fake, SESSION)).toBe(3);
  });

  // A log out that never left reads nothing after a hold came between; one that was sent and failed
  // still reads once, since it may have ended the session.
  const logOut = () => {
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    fireEvent.click(within(screen.getByRole("menu")).getByRole("menuitem", { name: "Log out" }));
  };

  test.each([
    ["refused with a session code", code],
    ["refused otherwise", answer.problem(500, "internal_error")],
    ["left without an answer", answer.reject()],
  ] as Array<[string, Answer]>)("a log out whose token fetch a hold has overtaken, %s, reads nothing", async (_name, outcome) => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [late.answer], [LOGOUT]: [ok] });
    logOut();
    await waitFor(() => expect(count(shell.fake, CSRF)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve(Promise.resolve().then(outcome));
    await waitFor(() => expect(within(screen.getByRole("menu")).getByRole("alert")).toBeInTheDocument());
    await noThirdRead(shell.fake);
    expect(count(shell.fake, LOGOUT)).toBe(0);
  });

  test.each([
    ["refused", answer.problem(500, "internal_error")],
    ["left without an answer", answer.reject()],
  ] as Array<[string, Answer]>)("a log out that left before a hold and is then %s still reads once", async (_name, outcome) => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [answer.csrf("tok-a", "u-a")], [LOGOUT]: [late.answer] });
    logOut();
    await waitFor(() => expect(count(shell.fake, LOGOUT)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve(Promise.resolve().then(outcome));
    await waitFor(() => expect(count(shell.fake, SESSION)).toBe(3));
    await settle();
    await quietFor();
    expect(count(shell.fake, SESSION)).toBe(3);
  });

  // Its refusal with a session code is a late session code like any other: the hold's read decides.
  test("a log out that left before a hold and is then refused with a session code reads nothing more", async () => {
    const late = answer.deferred();
    const shell = await held({ [CSRF]: [answer.csrf("tok-a", "u-a")], [LOGOUT]: [late.answer] });
    logOut();
    await waitFor(() => expect(count(shell.fake, LOGOUT)).toBe(1));
    await shell.hold();
    await settle();
    late.resolve((await code()) as Response);
    await noThirdRead(shell.fake);
  });

  test("a token fetch sent after an earlier hold and refused with a session code still holds", async () => {
    const shell = await held({ [CSRF]: [code], [START]: [ok] });
    await shell.hold();
    await settle();
    await shell.endpoints.startChallenge("c1", "k-1").catch(() => undefined);
    await waitFor(() => expect(count(shell.fake, SESSION)).toBe(3));
  });
});

describe("the owner publishes its epoch (PLAN-T16-025)", () => {
  test("it rises with a hold and with nothing else", async () => {
    const { client } = await loadShell(
      { [SESSION]: [live()], [AGGREGATE]: [ok, answer.problem(401, "session_invalid")] },
      {
        screens: ({ session }) => {
          function Epoch() {
            const { epoch } = session.useSession();
            return <div data-testid="epoch" data-epoch={String(epoch)} />;
          }
          return { "/": () => <Epoch /> };
        },
      },
    );
    await waitFor(() => expect(screen.getByTestId("epoch")).toBeInTheDocument());
    const epoch = () => Number(screen.getByTestId("epoch").getAttribute("data-epoch"));
    const first = epoch();
    expect(Number.isInteger(first)).toBe(true);
    await client.request("GET", "/dashboard/player");
    await settle();
    expect(epoch()).toBe(first);
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(epoch()).toBe(first + 1));
  });
});

// A loot answer names its reader, and the session may have changed under it: the owner reads the
// session for it as it does for the aggregate (api-surface.md §2.7; M4 Task 17).
describe("a loot read is a reason to read the session", () => {
  async function shell(rewards: Answer[], session: Answer[] = [live()]) {
    const loaded = await loadShell({ [SESSION]: session, [REWARDS]: rewards });
    await waitFor(() => expect(menuShown()).toBe(true));
    return { ...loaded, read: () => loaded.endpoints.readTeamRewards().catch(() => undefined) };
  }

  test.each([
    ["a success", ok],
    ["an ordinary refusal", answer.problem(409, "run_not_running", { run_status: "created" })],
  ])("%s reads it once", async (_name, outcome) => {
    const { fake, read } = await shell([outcome]);
    await read();
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    await quietFor();
    expect(count(fake, SESSION)).toBe(2);
  });

  test("a refusal that names the session holds, and the deciding read decides", async () => {
    const { fake, read } = await shell([answer.problem(403, "session_restricted")], [live(), restricted()]);
    await read();
    await waitFor(() => expect(location()).toBe("/password"));
    expect(count(fake, SESSION)).toBe(2);
  });

  test("a second answer while that read is out sends no second one", async () => {
    const deciding = answer.deferred();
    const { fake, read } = await shell([ok], [live(), deciding.answer, live()]);
    await read();
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await read();
    deciding.resolve((await live()()) as Response);
    await settle();
    await quietFor();
    expect(count(fake, SESSION)).toBe(2);
  });
});
