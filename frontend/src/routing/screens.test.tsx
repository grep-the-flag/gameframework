import { screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import type { Answer } from "../test/fetch";
import { AGGREGATE, SESSION, dashboard, entry, served } from "../test/play";
import { count, live, loadShell, location, quietFor, restricted, settle, signedOut, staff } from "../test/shell";
import shipped from "./routes.json";
import type { Route } from "./routes";

// `/` as the shipped build serves it: the shipped table and the screens it maps to, not the default
// six-route table of the shell's tests. A live, unrestricted participant alone has the page there;
// every other session is sent to its own landing, and nothing reads the aggregate (PLAN-T16-001,
// 010; PLAN-T13-004).
const TABLE = shipped as readonly Route[];

const open = (session: Answer) =>
  loadShell({ [SESSION]: [session], [AGGREGATE]: [served(dashboard({ challenges: [entry(1, "locked")] }))] }, { table: TABLE, screens: ({ shipped: modules }) => modules.SCREENS });

describe("the screen at / on the shipped table", () => {
  test.each([
    ["a signed-out person", signedOut, "/login"],
    ["a restricted player", restricted(), "/password"],
    ["a restricted captain", live("u-a", { role: "captain", must_change_password: true }), "/password"],
    ["a staff session", staff(), "/staff"],
  ])("%s is sent to its own landing, and no read of the aggregate leaves", async (_name, session, place) => {
    const { fake } = await open(session);
    await waitFor(() => expect(location()).toBe(place));
    await settle();
    await quietFor();
    expect(count(fake, AGGREGATE)).toBe(0);
    expect(screen.queryByRole("region", { name: "The story" })).toBeNull();
  });

  test.each([
    ["a player", live()],
    ["a captain", live("u-a", { role: "captain", is_captain: true })],
  ])("%s gets the page, and its read", async (_name, session) => {
    const { fake } = await open(session);
    expect(await screen.findByRole("region", { name: "The story" })).toBeInTheDocument();
    await waitFor(() => expect(count(fake, AGGREGATE)).toBeGreaterThanOrEqual(1));
    expect(location()).toBe("/");
  });
});
