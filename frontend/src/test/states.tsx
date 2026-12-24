// H9's way into each registered screen state (`routing/states.json`), and the marked rendering of
// Q21: every state rendered once under a catalogue whose every string is marked, where any visible
// text, label or placeholder that is neither marked nor served content fails. Nothing here ships.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { i18n as I18n } from "i18next";
import { expect } from "vitest";
import states from "../routing/states.json";
import { answer } from "./fetch";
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
    await open(state, { [SESSION]: [live()] });
    const trigger = await waitFor(() => {
      const found = document.querySelector<HTMLElement>('[aria-haspopup="menu"]');
      if (found === null) throw new Error("the menu's trigger is not shown yet");
      return found;
    });
    fireEvent.click(trigger);
    await screen.findByRole("menu");
    return { served: [] };
  },
};
