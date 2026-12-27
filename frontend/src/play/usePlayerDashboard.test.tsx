import { fireEvent, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { answer } from "../test/fetch";
import { count, live, settle } from "../test/shell";
import { AGGREGATE, SESSION, START, csrf, dashboard, entry, fakeClock, focusWindow, mount, served, tick, visibility } from "../test/play";
import { RENAME, mountCaptain, panel, renamed, withTeam } from "../test/team";

afterEach(() => {
  vi.useRealTimers();
  visibility("visible");
});

// Lets the promises the shell waits on run, on a clock that does not move by itself.
async function flush() {
  for (let pass = 0; pass < 6; pass += 1) await tick(0);
}
const provisioning = () => served(dashboard({ challenges: [entry(3, "provisioning")] }));
const active = () => served(dashboard({ challenges: [entry(3, "active")] }));
const solved = () => served(dashboard({ challenges: [entry(3, "solved")] }));
const startable = () => served(dashboard({ challenges: [entry(3, "startable", { offered: true })] }));
const stateOf = () => within(screen.getByText("Challenge 3").closest("li") as HTMLElement);
const refresh = () => fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

// Step 3 of M4 Task 16 and Q18: the one read and its polling.
describe("polling", () => {
  test("a read every two seconds while a challenge is being prepared, and none once it has left that state", async () => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [provisioning(), provisioning(), active()] });
    await flush();
    expect(count(fake, AGGREGATE)).toBe(1);
    await tick(1_999);
    expect(count(fake, AGGREGATE)).toBe(1);
    await tick(1);
    await flush();
    expect(count(fake, AGGREGATE)).toBe(2);
    await tick(2_000);
    await flush();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(stateOf().getByText("Active")).toBeInTheDocument();
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(3);
  });

  test("no read while the page is hidden, and the reads go on when it shows again", async () => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [provisioning()] });
    await flush();
    visibility("hidden");
    await tick(20_000);
    expect(count(fake, AGGREGATE)).toBe(1);
    visibility("visible");
    await flush();
    await tick(2_000);
    await flush();
    expect(count(fake, AGGREGATE)).toBeGreaterThanOrEqual(3);
  });

  test("a focused window reads now, then every two seconds for thirty, and nothing after", async () => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [startable()] });
    await flush();
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(1);
    focusWindow();
    await flush();
    expect(count(fake, AGGREGATE)).toBe(2);
    await tick(31_000);
    await flush();
    const ended = count(fake, AGGREGATE);
    expect(ended - 2).toBeGreaterThanOrEqual(14);
    expect(ended - 2).toBeLessThanOrEqual(15);
    await tick(120_000);
    expect(count(fake, AGGREGATE)).toBe(ended);
  });

  test("a focus and a visibility event together are one read", async () => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [startable()] });
    await flush();
    visibility("hidden");
    visibility("visible");
    focusWindow();
    await flush();
    expect(count(fake, AGGREGATE)).toBe(2);
  });

  test("one interval serves both reasons to read: a window opened over a preparing challenge, and a preparing one over the window's end", async () => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [provisioning()] });
    await flush();
    focusWindow();
    await flush();
    const afterFocus = count(fake, AGGREGATE);
    await tick(10_000);
    await flush();
    expect(count(fake, AGGREGATE) - afterFocus).toBe(5);
    await tick(40_000);
    await flush();
    expect(count(fake, AGGREGATE) - afterFocus).toBe(25);
  });

  test("the refresh action is one read of the person's", async () => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [startable()] });
    await flush();
    refresh();
    await flush();
    expect(count(fake, AGGREGATE)).toBe(2);
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(2);
  });
});

describe("answers that overlap", () => {
  test("a preparing answer that arrives after an active one has been rendered is discarded", async () => {
    fakeClock();
    const late = answer.deferred();
    const { fake } = await mount({ [AGGREGATE]: [provisioning(), late.answer, active()] });
    await flush();
    await tick(2_000);
    await flush();
    await tick(2_000);
    await flush();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(stateOf().getByText("Active")).toBeInTheDocument();
    late.resolve(provisioning()());
    await flush();
    expect(stateOf().getByText("Active")).toBeInTheDocument();
  });

  test("an active answer that arrives after a solved one has been rendered is discarded", async () => {
    fakeClock();
    const late = answer.deferred();
    await mount({ [AGGREGATE]: [startable(), late.answer, solved()] });
    await flush();
    focusWindow();
    await flush();
    refresh();
    await flush();
    expect(stateOf().getByText("Solved")).toBeInTheDocument();
    late.resolve(active()());
    await flush();
    expect(stateOf().getByText("Solved")).toBeInTheDocument();
  });

  test("a focus refresh that is newer than the read after an action wins over it", async () => {
    fakeClock();
    const after = answer.deferred();
    await mount({
      [AGGREGATE]: [startable(), after.answer, solved()],
      [START("c3")]: [answer.json({ state: "provisioning" })],
      ["GET /api/v1/auth/csrf"]: [csrf()],
    });
    await flush();
    fireEvent.click(stateOf().getByRole("button", { name: "Start" }));
    await flush();
    focusWindow();
    await flush();
    expect(stateOf().getByText("Solved")).toBeInTheDocument();
    after.resolve(provisioning()());
    await flush();
    expect(stateOf().getByText("Solved")).toBeInTheDocument();
  });
});

describe("a read that is refused or left without an answer (Q33, point 4)", () => {
  test.each([
    ["refused", answer.problem(503, "internal_error"), "Request ID req-internal_error"],
    ["left without an answer", answer.reject(), null],
  ])("ends the polling, keeps the page, says what happened and offers the refresh: %s", async (_name, failure, requestId) => {
    fakeClock();
    const { fake } = await mount({ [AGGREGATE]: [provisioning(), failure, active()] });
    await flush();
    await tick(2_000);
    await flush();
    expect(count(fake, AGGREGATE)).toBe(2);
    expect(stateOf().getByText("Being prepared")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("That did not work. Please try again.");
    if (requestId !== null) expect(screen.getByText(requestId)).toBeInTheDocument();
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(2);
    fireEvent.click(within(screen.getByRole("alert")).getByRole("button", { name: "Refresh" }));
    await flush();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(stateOf().getByText("Active")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("a read already issued when another failed does not start the polling again (PLAN-T16-029)", async () => {
    fakeClock();
    const first = answer.deferred();
    const second = answer.deferred();
    const { fake } = await mount({ [AGGREGATE]: [provisioning(), first.answer, second.answer, provisioning()] });
    await flush();
    await tick(2_000);
    await tick(2_000);
    await flush();
    expect(count(fake, AGGREGATE)).toBe(3);
    first.resolve(answer.problem(503, "internal_error")());
    await flush();
    second.resolve(provisioning()());
    await flush();
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  test("a failure that has been superseded does not undo a newer result", async () => {
    fakeClock();
    const first = answer.deferred();
    const second = answer.deferred();
    await mount({ [AGGREGATE]: [provisioning(), first.answer, second.answer, active()] });
    await flush();
    await tick(2_000);
    await tick(2_000);
    await flush();
    second.resolve(active()());
    await flush();
    first.resolve(answer.problem(503, "internal_error")());
    await flush();
    expect(stateOf().getByText("Active")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the owner's epoch and identity (PLAN-T16-003, 019, 025, 030)", () => {
  const refused = answer.problem(401, "session_invalid");

  test("an answer held across a session code that returned the same user is discarded, and a stale preparing one starts no polling", async () => {
    fakeClock();
    const late = answer.deferred();
    const { fake, client } = await mount({ [AGGREGATE]: [startable(), late.answer, refused] });
    await flush();
    const reads = count(fake, SESSION);
    refresh();
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    expect(count(fake, SESSION)).toBe(reads + 1);
    late.resolve(provisioning()());
    await flush();
    expect(stateOf().getByText("Startable")).toBeInTheDocument();
    await tick(30_000);
    expect(count(fake, AGGREGATE)).toBe(3);
  });

  test("a first read held across a session code is discarded, and the page reads again to leave its loading state", async () => {
    fakeClock();
    const late = answer.deferred();
    const { fake, client } = await mount({ [AGGREGATE]: [late.answer, refused, startable()] });
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    late.resolve(provisioning()());
    await flush();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(stateOf().getByText("Startable")).toBeInTheDocument();
  });

  test("an answer for another user than the one shown is not published", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ user_id: "u-b" }))] });
    await settle();
    await settle();
    expect(screen.queryByText("Once upon a time.")).toBeNull();
    expect(screen.queryByText("The Event")).toBeNull();
  });

  test("a change of account while a read is held drops the first account's page and its answer", async () => {
    const late = answer.deferred();
    const { client } = await mount({
      // The owner reads the session after the first aggregate answer, then after the refusal.
      [SESSION]: [live("u-a"), live("u-a"), live("u-b")],
      [AGGREGATE]: [served(dashboard({ challenges: [entry(3, "locked", { title: { en: "A's challenge" } })] })), late.answer, refused, served(dashboard({ user_id: "u-b", challenges: [entry(3, "locked", { title: { en: "B's challenge" } })] }))],
    });
    await screen.findByText("A's challenge");
    refresh();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await screen.findByText("B's challenge");
    late.resolve(served(dashboard({ challenges: [entry(3, "locked", { title: { en: "A again" } })] }))());
    await settle();
    await settle();
    expect(screen.queryByText("A's challenge")).toBeNull();
    expect(screen.queryByText("A again")).toBeNull();
    expect(screen.getByText("B's challenge")).toBeInTheDocument();
  });

  test("a change of account after a failed refresh keeps nothing of the first account on screen", async () => {
    const { client } = await mount({
      // The owner reads the session after each aggregate answer, the refused one's decides.
      [SESSION]: [live("u-a"), live("u-a"), live("u-a"), live("u-b")],
      [AGGREGATE]: [served(dashboard({ challenges: [entry(3, "locked", { title: { en: "A's challenge" } })] })), answer.problem(503, "internal_error"), refused, answer.reject()],
    });
    await screen.findByText("A's challenge");
    refresh();
    await screen.findByRole("alert");
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await settle();
    await settle();
    expect(screen.queryByText("A's challenge")).toBeNull();
    expect(screen.queryByText("Once upon a time.")).toBeNull();
    expect(screen.queryByText("The Event")).toBeNull();
  });
});

describe("while the session is held (PLAN-T16-013)", () => {
  test("no poll and no Start while the deciding session read is outstanding, and both again after it lands on the same user", async () => {
    fakeClock();
    const deciding = answer.deferred();
    const { fake, client } = await mount({
      [SESSION]: [live(), live(), deciding.answer],
      [AGGREGATE]: [served(dashboard({ challenges: [entry(3, "provisioning"), entry(4, "startable", { offered: true })] })), answer.problem(401, "session_invalid"), provisioning()],
    });
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    const before = count(fake, AGGREGATE);
    await tick(20_000);
    expect(count(fake, AGGREGATE)).toBe(before);
    expect(within(screen.getByText("Challenge 4").closest("li") as HTMLElement).getByRole("button", { name: "Start" })).toBeDisabled();
    deciding.resolve(live()());
    await flush();
    await tick(2_000);
    await flush();
    expect(count(fake, AGGREGATE)).toBeGreaterThan(before);
  });
});

// Task 18's one mutation that publishes what it was answered: a read begun before the answer may
// still carry the old name, and lands while the read after the answer is still out (PLAN-T18-014).
describe("a rename's answer and the reads around it", () => {
  const names = () => [within(panel()).queryByText("Die Adler"), within(screen.getByRole("banner")).queryByText("Die Adler")];

  async function renameBesideARead() {
    const older = answer.deferred();
    const follow = answer.deferred();
    const { fake } = await mountCaptain({ [AGGREGATE]: [withTeam(), older.answer, follow.answer], [RENAME()]: [renamed("Die Adler")] });
    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }));
    fireEvent.click(screen.getByRole("button", { name: "Rename team" }));
    fireEvent.change(screen.getByLabelText("Team name"), { target: { value: "die adler" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await vi.waitFor(() => expect(count(fake, AGGREGATE)).toBe(3));
    await settle();
    return { older, follow };
  }

  test("a read begun before the answer is dropped, and a failed read after it keeps the answered name", async () => {
    const { older, follow } = await renameBesideARead();
    older.resolve(withTeam()());
    await settle();
    await settle();
    for (const name of names()) expect(name).toBeInTheDocument();
    follow.resolve(answer.problem(503, "internal_error")());
    expect(await screen.findByRole("alert")).toHaveTextContent("Request ID req-internal_error");
    for (const name of names()) expect(name).toBeInTheDocument();
  });

  test("the failure of a read begun before the answer is dropped too", async () => {
    const { older, follow } = await renameBesideARead();
    older.resolve(answer.problem(503, "internal_error")());
    await settle();
    await settle();
    expect(screen.queryByRole("alert")).toBeNull();
    follow.resolve(withTeam(undefined)());
    await settle();
    await settle();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
