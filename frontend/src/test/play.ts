// What the player page's tests are built from (H9): the aggregate as the schema has it, an entry in
// each state, the shell mounted with the shipped screens, and a fake clock that fakes timers alone.
// Nothing here is shipped.
import { act } from "@testing-library/react";
import { vi } from "vitest";
import type { PlayerDashboard } from "../api/endpoints";
import { answer, type Answer } from "./fetch";
import { AGGREGATE, API, CSRF, SESSION, live, loadShell } from "./shell";

export { AGGREGATE, API, CSRF, SESSION };
export const START = (id: string) => `POST ${API}/challenges/${id}/start`;
export const FLAG = (id: string) => `POST ${API}/challenges/${id}/flag`;
export const csrf = () => answer.csrf("tok-a", "u-a");

export type Entry = PlayerDashboard["challenges"][number];

// An entry as the server serves it for `state`, with the fields that state carries (api-surface.md
// §2.7); a test overrides what it is about.
export function entry(order: number, state: Entry["state"] = "locked", over: Record<string, unknown> = {}): Entry {
  const base: Record<string, unknown> = {
    id: `c${order}`,
    order,
    title: { en: `Challenge ${order}` },
    game_title: { en: `Game ${order}` },
    points: 100 + order,
    hint_cost: 0,
    hint_cap: null,
    requires: [],
    offered: false,
    state,
  };
  if (state === "provisioning" || state === "provision_failed") base.text = { en: `Text of ${order}` };
  if (state === "active") Object.assign(base, { text: { en: `Text of ${order}` }, accepts_flag: true });
  if (state === "solved") Object.assign(base, { text: { en: `Text of ${order}` }, solved_at: "2026-12-24T14:32:00Z" });
  return { ...base, ...over } as unknown as Entry;
}

export function dashboard(over: Partial<PlayerDashboard> = {}, run: Record<string, unknown> = {}): PlayerDashboard {
  return {
    user_id: "u-a",
    event: {
      definition: { name: { en: "The Event" }, story: { en: "Once upon a time." } },
      run: {
        id: "r-1",
        status: "running",
        language_default: "en",
        definition_revision: 1,
        gamemaster_enabled: false,
        scheduled_start: null,
        scheduled_end: null,
        theme_ref: null,
        ...run,
      },
    },
    challenges: [],
    team: { id: "t-1", name: "Hornusser", roster: [] },
    active_challenge_id: null,
    ...over,
  } as PlayerDashboard;
}

export const served = (body: PlayerDashboard): Answer => answer.json(body);

// The shell with the shipped screens, the full table of six routes and a live participant.
export async function mount(routes: Record<string, Answer[]>, options: Parameters<typeof loadShell>[1] = {}) {
  return loadShell({ [SESSION]: [live()], ...routes }, { screens: ({ shipped }) => shipped.SCREENS, ...options });
}

// A clock that moves only when a test moves it, for the timers and the date alone: the promises the
// shell waits on stay real, and a test pumps them with `tick(0)`.
export function fakeClock() {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
}
export const tick = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

export function visibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  Object.defineProperty(document, "hidden", { configurable: true, get: () => state === "hidden" });
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
}
export function focusWindow() {
  act(() => {
    window.dispatchEvent(new Event("focus"));
  });
}
