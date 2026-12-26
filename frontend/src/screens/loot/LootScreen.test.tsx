import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, type Answer } from "../../test/fetch";
import { AGGREGATE, SESSION, dashboard, mount, served } from "../../test/play";
import { REWARDS, count, live, location, quietFor, restricted, settle, signedOut, staff } from "../../test/shell";

const GENERIC = "That did not work. Please try again.";
// Synthetic values: a one-line token, and an object whose private half ends in a newline.
const TOKEN = "gf_synthetic_token_7Qe2";
const PRIVATE = "-----BEGIN SYNTHETIC KEY-----\nc3ludGhldGlj\n  indented\n-----END SYNTHETIC KEY-----\n";
const PUBLIC = "ssh-ed25519 AAAAsynthetic stall@synthetic";

const token = { challenge_id: "c1", name: "terminal_flag", type: "token", value: TOKEN };
const keys = { challenge_id: "c2", name: "stall_door", type: "ssh_keypair", value: { private_key: PRIVATE, public_key: PUBLIC } };
const loot = (items: unknown[] = [token, keys], userId: string = "u-a") => answer.json({ user_id: userId, items });

const open = (rewards: Answer[], extra: Record<string, Answer[]> = {}, path = "/loot") => mount({ [REWARDS]: rewards, ...extra }, { path });
const shown = (text: string) => waitFor(() => expect(screen.getByText(text)).toBeInTheDocument());
const failed = () => waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
const absent = (...parts: string[]) => {
  for (const part of parts) expect(document.body.textContent).not.toContain(part);
};
const FIRSTS = [TOKEN, "c3ludGhldGlj", "AAAAsynthetic", "terminal_flag", "stall_door"];
const nothingOfTheLoot = () => {
  absent(...FIRSTS);
  expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
};

describe("the view lists what the read answers", () => {
  test("every item, in the served order", async () => {
    await open([loot()]);
    await shown(TOKEN);
    expect(screen.getByRole("heading", { name: "Team loot" })).toBeInTheDocument();
    expect(screen.getAllByRole("heading", { level: 2 }).map((node) => node.textContent)).toEqual(["terminal_flag", "stall_door"]);
  });

  test("a team without loot is told so", async () => {
    await open([loot([])]);
    await shown("Your team has no loot yet.");
    expect(screen.queryByRole("list")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the way there and back (Q16)", () => {
  test.each(["running", "paused", "finished"])("in a %s run the rail leads to the loot and the loot leads back", async (status) => {
    const { fake } = await open([loot()], { [AGGREGATE]: [served(dashboard({}, { status }))] }, "/");
    await waitFor(() => expect(screen.getByRole("link", { name: "Team loot" })).toBeInTheDocument());
    expect(count(fake, REWARDS)).toBe(0);
    fireEvent.click(screen.getByRole("link", { name: "Team loot" }));
    await shown(TOKEN);
    expect(location()).toBe("/loot");
    fireEvent.click(screen.getByRole("link", { name: "Back to the page" }));
    await waitFor(() => expect(location()).toBe("/"));
    expect(screen.queryByText(TOKEN)).toBeNull();
    expect(count(fake, REWARDS)).toBe(1);
    expect(count(fake, AGGREGATE)).toBe(2);
  });

  test.each([
    ["signed out", signedOut, "/login"],
    ["restricted", restricted(), "/password"],
    ["staff", staff(), "/staff"],
  ])("a %s session reads no loot", async (_name, session, place) => {
    const { fake } = await open([loot()], { [SESSION]: [session] });
    await waitFor(() => expect(location()).toBe(place));
    await quietFor();
    expect(count(fake, REWARDS)).toBe(0);
  });
});

describe("a read that is refused or left without an answer (F17)", () => {
  test.each([
    ["the event is not running", answer.problem(409, "run_not_running", { run_status: "created" }), "The event is created right now.", "Request ID req-run_not_running"],
    ["another code", answer.problem(404, "object_not_found", { detail: "DETAIL-PROSE" }), GENERIC, "Request ID req-object_not_found"],
    ["no answer", answer.reject(), GENERIC, null],
  ])("%s is said in the view, with the way back and a way to try again", async (_name, refusal, message, requestId) => {
    await open([refusal]);
    await failed();
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    if (requestId === null) expect(screen.queryByText(/Request ID/)).toBeNull();
    else expect(screen.getByText(requestId)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/PROSE|\{\{/);
    expect(screen.getByRole("link", { name: "Back to the page" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
  });

  test("trying again is one read, its control busy while it is out, and its answer is shown", async () => {
    const held = answer.deferred();
    const { fake } = await open([answer.reject(), held.answer]);
    await failed();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    const busy = screen.getByRole("button", { name: "Trying again" });
    expect(busy).toBeDisabled();
    expect(busy).toHaveAttribute("aria-busy", "true");
    fireEvent.click(busy);
    held.resolve(await loot()());
    await shown(TOKEN);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(count(fake, REWARDS)).toBe(2);
  });
});

// PLAN-001: the answer names its reader.
describe("the loot is shown only to the account on screen", () => {
  test.each([
    ["names another reader", loot([token, keys], "u-b")],
    ["names no reader", answer.json({ items: [token, keys] })],
  ])("an answer that %s shows the generic failure and nothing of it, and is not read again by itself", async (_name, rewards) => {
    const { fake } = await open([rewards]);
    await failed();
    expect(screen.getByRole("alert")).toHaveTextContent(GENERIC);
    expect(screen.queryByText(/Request ID/)).toBeNull();
    nothingOfTheLoot();
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await quietFor();
    expect(count(fake, REWARDS)).toBe(1);
    nothingOfTheLoot();
  });

  test("a mismatch while a session read is already out still leaves loading, and the person can try again", async () => {
    const deciding = answer.deferred();
    const { fake } = await open([answer.reject(), loot([token], "u-b"), loot([token])], { [SESSION]: [live(), deciding.answer, live()] });
    await failed();
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(count(fake, REWARDS)).toBe(2));
    await settle();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    nothingOfTheLoot();
    expect(count(fake, SESSION)).toBe(2);
    deciding.resolve(await live()());
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await shown(TOKEN);
  });

  test("an answer held across a hold that returned the same user is ignored, and the view reads once more", async () => {
    const older = answer.deferred();
    const { fake, client } = await open([older.answer, loot([keys])], { [AGGREGATE]: [answer.problem(401, "session_invalid")] });
    await waitFor(() => expect(count(fake, REWARDS)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    older.resolve(await loot([token])());
    await waitFor(() => expect(screen.getByRole("heading", { name: "stall_door" })).toBeInTheDocument());
    absent(TOKEN);
    await quietFor();
    expect(count(fake, REWARDS)).toBe(2);
  });

  test("an answer released while the session is still held is ignored too, and the one read follows the hold", async () => {
    const older = answer.deferred();
    const deciding = answer.deferred();
    const { fake, client } = await open([older.answer, loot([keys])], {
      [AGGREGATE]: [answer.problem(401, "session_invalid")],
      [SESSION]: [live(), deciding.answer, live()],
    });
    await waitFor(() => expect(count(fake, REWARDS)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    older.resolve(await loot([token])());
    await quietFor();
    absent(TOKEN);
    expect(count(fake, REWARDS)).toBe(1);
    deciding.resolve(await live()());
    await waitFor(() => expect(screen.getByRole("heading", { name: "stall_door" })).toBeInTheDocument());
    expect(count(fake, REWARDS)).toBe(2);
  });

  test("after a change of account the first account's answer shows nothing on the next one's view", async () => {
    const older = answer.deferred();
    const theirs = { ...token, name: "their_flag", value: "gf_theirs" };
    const { fake, client } = await open([older.answer, loot([theirs], "u-b")], {
      [AGGREGATE]: [answer.problem(401, "session_invalid")],
      [SESSION]: [live("u-a"), live("u-b")],
    });
    await waitFor(() => expect(count(fake, REWARDS)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await shown("gf_theirs");
    older.resolve(await loot([token, keys])());
    await quietFor();
    absent(...FIRSTS);
    expect(count(fake, REWARDS)).toBe(2);
  });
});
