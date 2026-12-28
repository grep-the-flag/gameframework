import { act, screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, type Answer } from "../test/fetch";
import { AGGREGATE, dashboard, mount, served } from "../test/play";
import { REWARDS, SESSION, count, live, location, signedOut } from "../test/shell";

// A page the browser kept whole and brings back holds what it held when it was left (M4 security
// gate, F-2). What the browser then fires is dispatched here over a rendered page. The assertions
// inside `act` run within the event itself: the browser paints what it brought back right after it,
// so what a later render would take away has been shown by then.

const TOKEN = "gf_synthetic_token_7Qe2";
const loot = answer.json({ user_id: "u-a", items: [{ challenge_id: "c1", name: "terminal_flag", type: "token", value: TOKEN }] });
const comesBack = (persisted: boolean) => new PageTransitionEvent("pageshow", { persisted });
const holds = (text: string) => document.body.textContent?.includes(text) ?? false;

async function onTheLoot(sessions: Answer[]) {
  const shell = await mount({ [SESSION]: sessions, [REWARDS]: [loot] }, { path: "/loot" });
  await waitFor(() => expect(screen.getByText(TOKEN)).toBeInTheDocument());
  // The loot's answer names its reader, so the session has been read once more since the first.
  await waitFor(() => expect(count(shell.fake, SESSION)).toBe(2));
  return shell;
}

describe("a page brought back from the browser's memory", () => {
  test("shows nothing of the loot before a session read of now has decided", async () => {
    const read = answer.deferred();
    const { fake } = await onTheLoot([live(), live(), read.answer]);

    act(() => {
      window.dispatchEvent(comesBack(true));
      expect(holds(TOKEN)).toBe(false);
      expect(screen.queryByRole("button", { name: /^Account/ })).toBeNull();
    });

    expect(screen.getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(count(fake, SESSION)).toBe(3);
    read.resolve(signedOut());
    await waitFor(() => expect(location()).toBe("/login"));
    expect(holds(TOKEN)).toBe(false);
    expect(count(fake, REWARDS)).toBe(1);
  });

  test("takes the player page's bar with it: the event and the team", async () => {
    const read = answer.deferred();
    const aggregate = served(dashboard({}, { status: "running" }));
    await mount({ [SESSION]: [live(), live(), read.answer], [AGGREGATE]: [aggregate] }, { path: "/" });
    await waitFor(() => expect(holds("Hornusser")).toBe(true));
    expect(holds("The Event")).toBe(true);

    act(() => {
      window.dispatchEvent(comesBack(true));
      expect(holds("Hornusser")).toBe(false);
      expect(holds("The Event")).toBe(false);
    });
  });

  test("of a session that still lives is read anew and shown again", async () => {
    const { fake } = await onTheLoot([live()]);

    act(() => {
      window.dispatchEvent(comesBack(true));
    });

    await waitFor(() => expect(count(fake, REWARDS)).toBe(2));
    await waitFor(() => expect(screen.getByText(TOKEN)).toBeInTheDocument());
  });

  test("a page that was loaded, not brought back, is left alone", async () => {
    const { fake } = await onTheLoot([live()]);

    act(() => {
      window.dispatchEvent(comesBack(false));
      expect(holds(TOKEN)).toBe(true);
    });

    expect(count(fake, SESSION)).toBe(2);
  });
});
