import { useSyncExternalStore } from "react";

// What the player page tells the top bar (RULING-011, 018, N9): the event's title and the run's
// status as the aggregate served them, and the team's name. The bar sits beside the routed screen,
// not under it, so the page publishes here and clears on leaving; the bar holds nothing of its own.
export type RunStatus = "created" | "running" | "paused" | "finished";
export type Bar = { title: string | undefined; titleLang: string | undefined; status: RunStatus | null; team: string | null };

let current: Bar | null = null;
const listeners = new Set<() => void>();

export function publishBar(next: Bar | null) {
  current = next;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useBar(): Bar | null {
  return useSyncExternalStore(subscribe, () => current);
}
