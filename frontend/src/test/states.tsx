// H9's way into each registered screen state (`routing/states.json`), and the marked rendering of
// Q21: every state rendered once under a catalogue whose every string is marked, where any visible
// text, label or placeholder that is neither marked nor served content fails. Nothing here ships.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { i18n as I18n } from "i18next";
import { expect } from "vitest";
import states from "../routing/states.json";
import type { PlayerDashboard } from "../api/endpoints";
import { answer } from "./fetch";
import { AGGREGATE, FLAG, dashboard, entry, served as aggregate } from "./play";
import { CSRF, LOGIN, PASSWORD, PRIVACY, REWARDS, SESSION, live, loadApp, loadShell, ok, restricted, signedOut, staff } from "./shell";
import { ANNA, ERASED, OTP, RENAME, RETO, captain as captainSession, issued, member, teamOf, type Member } from "./team";

export type State = { id: string; route: string };
export type Way = (state: State) => Promise<{ served: readonly string[] }>;

export const registry: readonly State[] = states;

export const NOTICE = "Verantwortlich ist die IT-Abteilung.\nDie Daten werden sieben Tage nach dem Event gelöscht.\nFragen an: it-events@example.org";

const OPEN = "⟦";
const CLOSE = "⟧";
const NAMESPACES = ["common", "auth", "play", "team", "errors"];

function markAll(value: unknown): unknown {
  if (typeof value === "string") return `${OPEN}${value}${CLOSE}`;
  if (typeof value === "object" && value !== null) return Object.fromEntries(Object.entries(value).map(([key, inner]) => [key, markAll(inner)]));
  return value;
}

// Every string of the English catalogue, marked; interpolation stays inside the mark.
export function mark(i18n: I18n) {
  for (const namespace of NAMESPACES) i18n.addResourceBundle("en", namespace, markAll(i18n.getResourceBundle("en", namespace)), true, true);
}

export const isMarked = (text: string) => text.includes(OPEN) && text.includes(CLOSE);

// The user-facing attributes of Q21's closed list.
const ATTRIBUTES = ["alt", "title", "placeholder", "label", "aria-label", "aria-description", "aria-roledescription", "aria-valuetext", "aria-placeholder"];
const IGNORED = "script, style, noscript, [hidden], [data-testid='location']";

// A translated sentence that holds a component (`Trans`) reaches the page as more than one text
// node: one opens the mark, the component follows, another closes it. What stands from the opening
// to the closing among one element's own text is the sentence's.
function inSentence(node: Node): boolean {
  let open = false;
  for (const sibling of node.parentNode?.childNodes ?? []) {
    if (sibling.nodeType !== Node.TEXT_NODE) continue;
    const text = sibling.textContent ?? "";
    const marked = text.includes(OPEN) || text.includes(CLOSE);
    const opens = marked && text.lastIndexOf(OPEN) > text.lastIndexOf(CLOSE);
    if (sibling === node) return open || opens;
    if (marked) open = opens;
  }
  return false;
}

// What is visible or user-facing under `root` and neither marked nor a line of the served content
// the state declares.
export function unmarked(root: HTMLElement, served: readonly string[]): string[] {
  const lines = new Set(served.flatMap((text) => text.split(/\r\n|\n|\r/).map((line) => line.trim())));
  const found: string[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
    const text = (node.textContent ?? "").trim();
    if (text === "" || node.parentElement?.closest(IGNORED) || isMarked(text) || inSentence(node) || lines.has(text)) continue;
    found.push(`text: ${text}`);
  }
  for (const element of root.querySelectorAll("*")) {
    if (element.closest(IGNORED)) continue;
    for (const name of ATTRIBUTES) {
      const value = element.getAttribute(name);
      if (value !== null && !isMarked(value) && !lines.has(value)) found.push(`${name}: ${value}`);
    }
  }
  return found;
}

const open = (state: State, routes: Parameters<typeof loadShell>[0]) =>
  loadShell(routes, { path: state.route, beforeRender: mark, screens: ({ shipped }) => shipped.SCREENS });

// The auth screens' ways in run the shipped app, on the shipped table and screens, from `path`.
const app = (routes: Parameters<typeof loadShell>[0], path: string) => loadApp(routes, { path, beforeRender: mark });
const PRE = answer.csrf("pre", null);
const CAPTAIN = restricted("u-a", { role: "player", is_captain: true });
// Under the marked catalogue every string is wrapped, so the ways find elements by pattern.
const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

// A player who is no captain, so asked for an access code.
const PLAYER = restricted("u-a", { role: "player", is_captain: false });

// The login answered `run_not_started` with `scheduledStart`, which the splash is drawn from.
const splash =
  (scheduledStart: string | null, title: RegExp): Way =>
  async () => {
    const refused = answer.problem(409, "run_not_started", { scheduled_start: scheduledStart });
    await app({ [SESSION]: [signedOut], [CSRF]: [PRE], [LOGIN]: [refused] }, "/login");
    await screen.findByRole("heading", { name: /Sign in/ });
    type(/Username/, "anna");
    type(/Password/, "typed-secret");
    fireEvent.click(screen.getByRole("button", { name: /Sign in/ }));
    await screen.findByRole("heading", { name: title });
    return { served: [] };
  };
const DAY = 86_400_000;

// The voluntary change's dialog, opened from the menu of a live participant over the player page;
// what that page and the menu show from the server is returned, for the marked scan.
async function openDialog(state: State, routes: Parameters<typeof loadShell>[0]): Promise<string[]> {
  const body = dashboard({ challenges: [entry(1, "locked")] });
  await open(state, { [SESSION]: [live()], [CSRF]: [answer.csrf("tok", "u-a")], [AGGREGATE]: [aggregate(body)], ...routes });
  await screen.findByRole("region", { name: /The story/ });
  fireEvent.click(screen.getByRole("button", { name: /Account/ }));
  fireEvent.click(screen.getByRole("menuitem", { name: /Change password/ }));
  await screen.findByRole("dialog", { name: /Change password/ });
  return servedOf(body);
}

export const ways: Record<string, Way> = {
  "shell.session-loading": async (state) => {
    await open(state, { [SESSION]: [answer.deferred().answer] });
    await screen.findByRole("status", { name: /Loading/ });
    return { served: [] };
  },
  "shell.session-unanswered": async (state) => {
    await open(state, { [SESSION]: [answer.reject()] });
    await screen.findByRole("alert");
    return { served: [] };
  },
  "shell.privacy-loading": async (state) => {
    await open(state, { [SESSION]: [signedOut], [PRIVACY]: [answer.deferred().answer] });
    // The session guard's spinner reads the same; the page's own heading says it is the page's.
    const page = (await screen.findByRole("heading", { level: 1, name: /Privacy notice/ })).closest("section");
    expect(page).not.toBeNull();
    expect(within(page as HTMLElement).getByRole("status", { name: /Loading/ })).toBeTruthy();
    return { served: [] };
  },
  "shell.privacy-with-notice": async (state) => {
    await open(state, { [SESSION]: [signedOut], [PRIVACY]: [answer.json({ privacy_notice_md: NOTICE })] });
    await screen.findByText(/Verantwortlich/);
    return { served: [NOTICE] };
  },
  "shell.privacy-without-notice": async (state) => {
    await open(state, { [SESSION]: [signedOut], [PRIVACY]: [answer.problem(404, "object_not_found")] });
    await screen.findByText(/This event has no privacy notice/);
    return { served: [] };
  },
  "shell.privacy-failed": async (state) => {
    await open(state, { [SESSION]: [signedOut], [PRIVACY]: [answer.problem(503, "internal_error")] });
    await screen.findByRole("alert");
    return { served: [] };
  },
  // The login form, drawn with one refusal (the fields stay with every refusal).
  "auth.login-form": async () => {
    await app({ [SESSION]: [signedOut], [CSRF]: [PRE], [LOGIN]: [answer.problem(401, "invalid_credentials")] }, "/login");
    await screen.findByRole("heading", { name: /Sign in/ });
    type(/Username/, "anna");
    type(/Password/, "typed-secret");
    fireEvent.click(screen.getByRole("button", { name: /Sign in/ }));
    await screen.findByRole("alert");
    return { served: [] };
  },
  "auth.login-session-ended": async () => {
    await app({ [SESSION]: [answer.problem(401, "session_invalid")] }, "/login");
    await screen.findByText(/Your session has ended/);
    return { served: [] };
  },
  // A captain or a member of staff, the password typed at login held: the new password alone,
  // drawn with `request_invalid` at the field.
  "auth.change-forced-plain": async () => {
    await app(
      {
        [SESSION]: [signedOut, CAPTAIN],
        [CSRF]: [PRE, answer.csrf("tok", "u-a")],
        [LOGIN]: [ok],
        [PASSWORD]: [answer.problem(422, "request_invalid", { fields: [{ field: "body.new_password", message: "FIELD-PROSE" }] })],
      },
      "/login",
    );
    await screen.findByRole("heading", { name: /Sign in/ });
    type(/Username/, "anna");
    type(/Password/, "typed-secret");
    fireEvent.click(screen.getByRole("button", { name: /Sign in/ }));
    await screen.findByRole("heading", { name: /Set a new password/ });
    type(/New password/, "x");
    fireEvent.click(screen.getByRole("button", { name: /Save password/ }));
    await screen.findByText(/This input is not accepted/);
    return { served: [] };
  },
  // The same after a reload: nothing is held, so the current password is asked for too.
  "auth.change-forced-plain-current": async () => {
    await app(
      { [SESSION]: [CAPTAIN], [CSRF]: [answer.csrf("tok", "u-a")], [PASSWORD]: [answer.problem(401, "invalid_credentials")] },
      "/password",
    );
    await screen.findByRole("heading", { name: /Set a new password/ });
    type(/Current password/, "wrong");
    type(/New password/, "x");
    fireEvent.click(screen.getByRole("button", { name: /Save password/ }));
    await screen.findByText(/The current password is wrong/);
    return { served: [] };
  },
  "auth.splash-countdown": splash(new Date(Date.now() + 2 * DAY).toISOString(), /The event starts soon/),
  "auth.splash-no-countdown": splash(null, /The event has not begun/),
  "auth.splash-countdown-ended": splash(new Date(Date.now() - DAY).toISOString(), /The event should have begun/),
  // A player signing in, the password held: the access code and the new password, the code refused.
  "auth.change-forced-code": async () => {
    await app(
      {
        [SESSION]: [signedOut, PLAYER],
        [CSRF]: [PRE, answer.csrf("tok", "u-a")],
        [LOGIN]: [ok],
        [PASSWORD]: [answer.problem(403, "otp_invalid")],
      },
      "/login",
    );
    await screen.findByRole("heading", { name: /Sign in/ });
    type(/Username/, "anna");
    type(/Password/, "typed-secret");
    fireEvent.click(screen.getByRole("button", { name: /Sign in/ }));
    await screen.findByRole("heading", { name: /Set a new password/ });
    type(/Access code/, "wrong-code");
    type(/New password/, "x");
    fireEvent.click(screen.getByRole("button", { name: /Save password/ }));
    await screen.findByText(/This access code is wrong/);
    return { served: [] };
  },
  // The same after a reload: the current password is asked for too.
  "auth.change-forced-code-current": async () => {
    await app({ [SESSION]: [PLAYER], [CSRF]: [answer.csrf("tok", "u-a")], [PASSWORD]: [answer.problem(401, "invalid_credentials")] }, "/password");
    await screen.findByRole("heading", { name: /Set a new password/ });
    type(/Access code/, "a-code");
    type(/Current password/, "wrong");
    type(/New password/, "x");
    fireEvent.click(screen.getByRole("button", { name: /Save password/ }));
    await screen.findByText(/The current password is wrong/);
    return { served: [] };
  },
  "auth.change-voluntary": async (state) => {
    const served = await openDialog(state, { [PASSWORD]: [answer.problem(401, "invalid_credentials")] });
    type(/Current password/, "wrong");
    type(/New password/, "x");
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    await screen.findByText(/The current password is wrong/);
    return { served };
  },
  "auth.change-voluntary-success": async (state) => {
    const served = await openDialog(state, { [PASSWORD]: [ok] });
    type(/Current password/, "right");
    type(/New password/, "x");
    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    await screen.findByText(/Your password has been changed/);
    return { served };
  },
  "staff.placeholder": async () => {
    await app({ [SESSION]: [staff()] }, "/staff");
    await screen.findByRole("heading", { name: /Staff area/ });
    return { served: ["name-of-s-1"] };
  },
  "shell.user-menu-open": async (state) => {
    const body = dashboard({ challenges: [entry(1, "locked")] });
    await open(state, { [SESSION]: [live()], [AGGREGATE]: [aggregate(body)] });
    const trigger = await waitFor(() => {
      const found = document.querySelector<HTMLElement>('[aria-haspopup="menu"]');
      if (found === null) throw new Error("the menu's trigger is not shown yet");
      return found;
    });
    fireEvent.click(trigger);
    await screen.findByRole("menu");
    return { served: servedOf(body) };
  },
  ...playWays(),
  ...lootWays(),
  ...teamWays(),
};

// The states of the team block and its dialogs (M4 Task 18). The roster's names are served content;
// each dialog is reached with what it also has to show: the rename's refused field, the refused
// replacement above the standing code, the code whose time has passed.
function teamWays(): Record<string, Way> {
  const own = member("u-a", { username: "res.mueller", display_name: "Res Müller", is_captain: true, activated: true });
  const CODE = "K7QM4X2P";
  const captain = async (state: State, roster: Member[], routes: Parameters<typeof loadShell>[0] = {}) => {
    const body = dashboard({ team: teamOf(roster) });
    await open(state, { [SESSION]: [captainSession()], [CSRF]: [answer.csrf("tok", "u-a")], [AGGREGATE]: [aggregate(body)], ...routes });
    await screen.findByRole("region", { name: /⟦Team⟧/ });
    return servedOf(body);
  };
  const issue = async (state: State, routes: Parameters<typeof loadShell>[0]) => {
    const served = await captain(state, [own, RETO], routes);
    fireEvent.click(await screen.findByRole("button", { name: /Issue access code/ }));
    return served;
  };
  return {
    "team.panel-player": async (state) => {
      const body = dashboard({ team: teamOf([member("u-c", { is_captain: true, activated: true }), { ...own, is_captain: false }, ERASED]) });
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [aggregate(body)] });
      await screen.findByText(/Deleted user/);
      expect(screen.queryByRole("button", { name: /Rename team/ })).toBeNull();
      return { served: servedOf(body) };
    },
    "team.panel-captain": async (state) => {
      const served = await captain(state, [own, ANNA, RETO, ERASED]);
      await screen.findByRole("button", { name: /Issue access code/ });
      return { served };
    },
    "team.panel-captain-no-eligible-member": async (state) => {
      const served = await captain(state, [own, ANNA, ERASED]);
      await screen.findByRole("button", { name: /Rename team/ });
      expect(screen.queryByRole("button", { name: /Issue access code/ })).toBeNull();
      return { served };
    },
    "team.rename-dialog": async (state) => {
      const refused = answer.problem(422, "request_invalid", { fields: [{ field: "body.name", message: "Value error" }] });
      const served = await captain(state, [own, RETO], { [RENAME()]: [refused] });
      fireEvent.click(await screen.findByRole("button", { name: /Rename team/ }));
      fireEvent.click(await screen.findByRole("button", { name: /Save/ }));
      await screen.findByText(/This input is not accepted/);
      return { served };
    },
    "team.otp-dialog-issued": async (state) => {
      const routes = { [OTP]: [issued(CODE, "2999-01-01T16:42:00Z"), answer.problem(404, "object_not_found")] };
      const served = await issue(state, routes);
      fireEvent.click(await screen.findByRole("button", { name: /Issue a new code/ }));
      await screen.findByRole("alert");
      expect(screen.getByText(CODE)).toBeInTheDocument();
      return { served: [...served, CODE] };
    },
    "team.otp-dialog-expired": async (state) => {
      const served = await issue(state, { [OTP]: [issued(CODE, "2000-01-01T00:00:00Z")] });
      await screen.findByText(/has expired/);
      return { served };
    },
  };
}

// The caller's username as `live()` serves it, which the user menu's trigger shows.
const USERNAME = "name-of-u-a";

// Every authored string and number of an aggregate, as the lines the marked scan may see unmarked,
// and the username beside the player page.
function servedOf(body: PlayerDashboard): string[] {
  const maps = [body.event.definition.name, body.event.definition.story];
  const lines: string[] = [USERNAME, body.team?.name ?? ""];
  for (const person of body.team?.roster ?? []) lines.push(person.display_name ?? "", person.username ?? "");
  for (const item of body.challenges) {
    maps.push(item.title, item.game_title, ..."text" in item ? [item.text] : [], ...item.requires.map((required) => required.title));
    lines.push(String(item.points));
  }
  return [...lines, ...maps.flatMap((map) => Object.values(map))].filter((line) => line !== "");
}

// A flag typed into the one field shown, and submitted.
async function submitFlag() {
  fireEvent.change(await screen.findByRole("textbox", { name: /Flag/ }), { target: { value: "not-a-flag" } });
  fireEvent.click(screen.getByRole("button", { name: /Submit/ }));
}
const submitting = (answered: ReturnType<typeof answer.json>) => ({ [CSRF]: [answer.csrf("tok", "u-a")],[FLAG("c3")]: [answered] });

// The loot view's states (M4 Task 17), each served as the rewards read answers.
function lootWays(): Record<string, Way> {
  const items = [
    { challenge_id: "c1", name: "terminal_flag", type: "token", value: "gf_synthetic" },
    { challenge_id: "c2", name: "stall_door", type: "ssh_keypair", value: { private_key: "private half", public_key: "public half" } },
  ];
  const lines = items.flatMap((item) => [item.name, ...(typeof item.value === "string" ? [item.value] : Object.entries(item.value).flat())]);
  const on =
    (rewards: ReturnType<typeof answer.json>, wait: () => Promise<unknown>, served: string[] = []): Way =>
    async (state) => {
      await open(state, { [SESSION]: [live()], [REWARDS]: [rewards] });
      await wait();
      return { served: [USERNAME, ...served] };
    };
  return {
    "loot.items": on(answer.json({ user_id: "u-a", items }), () => screen.findByText("gf_synthetic"), lines),
    "loot.empty": on(answer.json({ user_id: "u-a", items: [] }), () => screen.findByText(/no loot yet/)),
    "loot.read-failed": on(answer.problem(409, "run_not_running", { run_status: "created" }), () => screen.findByRole("alert")),
  };
}

// The states of the player page (M4 Task 16): each served as the aggregate, reached through the
// shipped screens, with the strings the page shows from the aggregate declared.
function playWays(): Record<string, Way> {
  const on = (body: PlayerDashboard, wait: () => Promise<unknown>, more: Record<string, ReturnType<typeof answer.json>[]> = {}): Way => {
    return async (state) => {
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [aggregate(body)], ...more });
      await wait();
      return { served: servedOf(body) };
    };
  };
  const rows = (...entries: PlayerDashboard["challenges"]) => dashboard({ challenges: entries });
  const row = (title: string) => () => screen.findByText(title);
  const solvedOf = (...states: Array<"solved" | "active" | "locked">) => states.map((s, index) => entry(index + 1, s));
  return {
    "play.story": on(rows(entry(1, "locked")), () => screen.findByRole("region", { name: /The story/ })),
    "play.row-locked": on(rows(entry(5, "locked", { requires: [{ order: 3, title: { en: "Challenge 3" } }] })), row("Challenge 5")),
    "play.row-startable-offered": on(rows(entry(3, "active"), entry(4, "startable", { offered: true })), () => screen.findByRole("button", { name: /Start/ })),
    "play.row-startable-not-offered": on(rows(entry(4, "startable")), row("Challenge 4")),
    "play.row-provisioning": on(rows(entry(3, "provisioning")), row("Challenge 3")),
    "play.row-provision-failed": on(rows(entry(3, "provision_failed")), () => screen.findByRole("alert")),
    "play.row-active": on(rows(entry(3, "active", { accepts_flag: false })), row("Challenge 3")),
    "play.row-solved": on(rows(entry(1, "solved")), row("Challenge 1")),
    // The field, drawn with a refusal at it.
    "play.row-active-flag-field": async (state) => {
      const body = rows(entry(3, "active"));
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [aggregate(body)], ...submitting(answer.problem(422, "flag_incorrect")) });
      await submitFlag();
      await screen.findByText(/That is not the right flag/);
      return { served: servedOf(body) };
    },
    // Solved by the answer to the flag, and the read that follows it failed.
    "play.row-solved-unread": async (state) => {
      const body = rows(entry(3, "active"));
      await open(state, {
        [SESSION]: [live()],
        [AGGREGATE]: [aggregate(body), answer.problem(503, "internal_error")],
        ...submitting(answer.json({ state: "solved" })),
      });
      await submitFlag();
      await screen.findByRole("alert");
      expect(screen.queryByRole("textbox")).toBeNull();
      return { served: servedOf(body) };
    },
    "play.row-solved-open": async (state) => {
      const body = rows(entry(1, "solved"));
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [aggregate(body)] });
      const summary = await screen.findByText(/Show text/);
      fireEvent.click(summary);
      await waitFor(() => expect(summary.closest("details")?.open).toBe(true));
      return { served: servedOf(body) };
    },
    "play.no-rows": on(dashboard({ challenges: [] }, { status: "created" }), () => screen.findByText(/challenges appear when the event begins/)),
    "play.run-status": on(rows(entry(1, "locked")), () => screen.findByText(/Event ⟦/)),
    "play.rail": on(rows(...solvedOf("solved", "solved", "active", "locked", "locked")), () => screen.findByRole("complementary")),
    "play.no-team": on(dashboard({ team: null }), () => screen.findByText(/not in a team yet/)),
    "play.no-run": async (state) => {
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [answer.problem(404, "object_not_found")] });
      await screen.findByText(/No event was found/);
      return { served: [USERNAME] };
    },
    "play.first-read-failed": async (state) => {
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [answer.problem(503, "internal_error")] });
      await screen.findByRole("button", { name: /Try again/ });
      return { served: [USERNAME] };
    },
    "play.read-refused-keeps-page": async (state) => {
      const body = rows(entry(1, "locked"));
      await open(state, { [SESSION]: [live(), live(), live()], [AGGREGATE]: [aggregate(body), answer.problem(503, "internal_error")] });
      fireEvent.click(await screen.findByRole("button", { name: /Refresh/ }));
      await screen.findByRole("alert");
      return { served: servedOf(body) };
    },
    "play.start-refused": async (state) => {
      const before = rows(entry(1, "active"), entry(2, "startable", { offered: true }));
      const after = rows(entry(1, "active"), entry(2, "startable"));
      await open(state, {
        [SESSION]: [live()],
        [AGGREGATE]: [aggregate(before), aggregate(after)],
        "GET /api/v1/auth/csrf": [answer.csrf("tok-a", "u-a")],
        "POST /api/v1/challenges/c2/start": [answer.problem(409, "challenge_not_offered")],
      });
      fireEvent.click(await screen.findByRole("button", { name: /Start/ }));
      await screen.findByRole("alert");
      await waitFor(() => expect(screen.queryByRole("button", { name: /Start/ })).toBeNull());
      return { served: servedOf(before) };
    },
  };
}
