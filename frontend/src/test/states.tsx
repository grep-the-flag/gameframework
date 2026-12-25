// H9's way into each registered screen state (`routing/states.json`), and the marked rendering of
// Q21: every state rendered once under a catalogue whose every string is marked, where any visible
// text, label or placeholder that is neither marked nor served content fails. Nothing here ships.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { i18n as I18n } from "i18next";
import { expect } from "vitest";
import states from "../routing/states.json";
import type { PlayerDashboard } from "../api/endpoints";
import { answer } from "./fetch";
import { AGGREGATE, dashboard, entry, served as aggregate } from "./play";
import { PRIVACY, SESSION, live, loadShell, signedOut } from "./shell";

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

// What is visible or user-facing under `root` and neither marked nor a line of the served content
// the state declares.
export function unmarked(root: HTMLElement, served: readonly string[]): string[] {
  const lines = new Set(served.flatMap((text) => text.split(/\r\n|\n|\r/).map((line) => line.trim())));
  const found: string[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
    const text = (node.textContent ?? "").trim();
    if (text === "" || node.parentElement?.closest(IGNORED) || isMarked(text) || lines.has(text)) continue;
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
    const page = (await screen.findByRole("heading", { level: 1 })).closest("section");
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
};

// Every authored string and number of an aggregate, as the lines the marked scan may see unmarked.
function servedOf(body: PlayerDashboard): string[] {
  const maps = [body.event.definition.name, body.event.definition.story];
  const lines: string[] = [body.team?.name ?? ""];
  for (const item of body.challenges) {
    maps.push(item.title, item.game_title, ..."text" in item ? [item.text] : [], ...item.requires.map((required) => required.title));
    lines.push(String(item.points));
  }
  return [...lines, ...maps.flatMap((map) => Object.values(map))].filter((line) => line !== "");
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
      return { served: [] };
    },
    "play.first-read-failed": async (state) => {
      await open(state, { [SESSION]: [live()], [AGGREGATE]: [answer.problem(503, "internal_error")] });
      await screen.findByRole("button", { name: /Try again/ });
      return { served: [] };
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
