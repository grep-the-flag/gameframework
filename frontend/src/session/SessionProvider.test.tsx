import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, routeOf, type Answer } from "../test/fetch";
import {
  AGGREGATE,
  CSRF,
  LOGIN,
  LOGOUT,
  PASSWORD,
  SESSION,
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
const menuShown = () => screen.queryByRole("button", { name: "Account" }) !== null;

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
    const { fake, client } = await loadShell({ [SESSION]: [held.answer, live()], [AGGREGATE]: [ok] });
    await client.request("GET", "/dashboard/player");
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
    fireEvent.click(screen.getByRole("button", { name: "Account" }));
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
    const { fake, client, endpoints } = await loadShell(
      { [SESSION]: [signedOut, stale.answer, fresh.answer], [AGGREGATE]: [ok], [CSRF]: [answer.csrf("tok-pre", null)], [LOGIN]: [ok] },
      { path: "/login" },
    );
    await waitFor(() => expect(loginFormShown()).toBe(true));
    await client.request("GET", "/dashboard/player");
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
    fireEvent.click(screen.getByRole("button", { name: "Account" }));
    return screen.getByRole("menu");
  }

  test("holds log out alone, and its trigger carries a key of its own and no name", async () => {
    await loadShell({ [SESSION]: [live("u-a")] });
    const menu = await openMenu();
    expect(within(menu).getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Log out"]);
    expect(screen.queryByText(/u-a/)).toBeNull();
  });

  test("log out sends one request, disables its control while busy, and leaves nothing of the session on screen", async () => {
    const held = answer.deferred();
    const { fake } = await loadShell({ [SESSION]: [live()], [CSRF]: [answer.csrf("tok-a", "u-a")], [LOGOUT]: [held.answer] });
    const menu = await openMenu();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(fake, LOGOUT)).toBe(1));
    expect(within(menu).getByRole("menuitem", { name: "Log out" })).toBeDisabled();
    held.resolve(ok());
    await waitFor(() => expect(location()).toBe("/login"));
    expect(menuShown()).toBe(false);
    expect(shownScreen()).toBe("/login");
    expect(count(fake, LOGOUT)).toBe(1);
    expect(count(fake, SESSION)).toBe(1);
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
    expect(within(menu).getByRole("menuitem", { name: "Log out" })).toBeDisabled();
    stale.resolve(staff()());
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    await waitFor(() => expect(within(menu).getByRole("menuitem", { name: "Log out" })).toBeEnabled());
    expect(location()).toBe("/");
    expect(shownScreen()).toBe("/");
    expect(count(fake, LOGOUT)).toBe(1);
  });
});
