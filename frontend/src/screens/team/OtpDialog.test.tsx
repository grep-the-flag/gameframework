import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { answer, sent, type Answer } from "../../test/fetch";
import { AGGREGATE, CSRF, csrf, dashboard, entry, fakeClock, focusWindow, served, tick, visibility } from "../../test/play";
import { count, live, settle } from "../../test/shell";
import {
  CAPTAIN,
  ERASED,
  OTP,
  RETO,
  captain,
  flush,
  inMinutes,
  issued,
  member,
  mountCaptain,
  panel,
  rowOf,
  shownPanel,
  teamOf,
  withTeam,
} from "../../test/team";

afterEach(() => {
  vi.useRealTimers();
  visibility("visible");
});

const SESSION = "GET /api/v1/auth/session";
const CODE = "K7QM4X2P";
const NEXT = "Z3NW8HVD";
const FAR = "2999-01-01T00:00:00Z";
const ended = answer.problem(401, "session_invalid");

const dialog = () => screen.getByRole("dialog");
const button = (name: string | RegExp) => within(dialog()).queryByRole("button", { name });
const press = (name: string) => fireEvent.click(within(dialog()).getByRole("button", { name }));
const inRow = () => within(rowOf("Reto Keller")).getByRole("button", { name: /^Issu/, hidden: true });
const issue = () => fireEvent.click(inRow());
const clock = (iso: string) => new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(new Date(iso));
const validUntil = (iso: string) => `Valid until ${clock(iso)}. Shown once: read it out or hand it over in person. It is gone when you close this dialog.`;
const UNKNOWN = "It is unknown whether a new code was issued.";
const EXPIRED = "This access code has expired.";

// Everything the document holds that a person or a script reads: its text, every attribute and
// every field's value.
function held(): string {
  const elements = Array.from(document.body.querySelectorAll("*"));
  const attributes = elements.flatMap((element) => Array.from(element.attributes, (attribute) => attribute.value));
  const values = elements.map((element) => (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement ? element.value : ""));
  return [document.body.textContent, ...attributes, ...values].join("\n");
}
// The code is nowhere in the document.
function nowhere(code: string) {
  expect(held().includes(code)).toBe(false);
}

// The page with the captain's block on a clock that moves only when the test moves it.
async function start(routes: Parameters<typeof mountCaptain>[0]) {
  fakeClock();
  const mounted = await mountCaptain({ [AGGREGATE]: [withTeam()], ...routes });
  await flush();
  return mounted;
}

describe("issuing an access code (inventory #45, #46)", () => {
  test("one click is one request naming the member, busy until it is answered", async () => {
    const pending = answer.deferred();
    const { fake } = await start({ [OTP]: [pending.answer] });
    issue();
    await flush();
    expect(within(dialog()).getByRole("heading", { name: "Access code for Reto Keller" })).toBeInTheDocument();
    for (const control of [inRow(), within(dialog()).getByRole("button", { name: "Issuing …" })]) {
      expect(control).toBeDisabled();
      expect(control).toHaveAttribute("aria-busy", "true");
    }
    expect(inRow()).toHaveTextContent("Issuing …");
    const expiry = inMinutes(30);
    pending.resolve(issued(CODE, expiry)());
    await flush();
    expect(within(dialog()).getAllByText(CODE)).toHaveLength(1);
    expect(within(dialog()).getByText(validUntil(expiry))).toBeInTheDocument();
    expect(JSON.parse(sent(fake, OTP)[0].body as string)).toEqual({ user_id: "u-r" });
    focusWindow();
    await flush();
    expect(count(fake, OTP)).toBe(1);
  });

  // Sequencing decision 4: the line break shows which component renders. `AuthoredText` keeps it as
  // one; a plain string in a text node does not.
  test("the heading shows the member's name through the one renderer of such text", async () => {
    const named = member("u-r", { display_name: "Reto\nKeller" });
    await start({ [AGGREGATE]: [withTeam(teamOf([CAPTAIN, named]))], [OTP]: [issued(CODE, FAR)] });
    const [, row] = within(panel()).getAllByRole("listitem");
    fireEvent.click(within(row).getByRole("button", { name: /^Issu/ }));
    await flush();
    expect(within(dialog()).getByRole("heading").querySelectorAll("br")).toHaveLength(1);
  });

  test.each([10, 95])("the expiry shown is the served one (%s minutes on)", async (minutes) => {
    const expiry = inMinutes(minutes);
    await start({ [OTP]: [issued(CODE, expiry)] });
    issue();
    await flush();
    expect(within(dialog()).getByText(validUntil(expiry))).toBeInTheDocument();
  });

  test("a second code replaces the code and its expiry together", async () => {
    const first = inMinutes(10);
    const second = inMinutes(25);
    await start({ [OTP]: [issued(CODE, first), issued(NEXT, second)] });
    issue();
    await flush();
    press("Issue a new code");
    await flush();
    nowhere(CODE);
    expect(within(dialog()).getByText(NEXT)).toBeInTheDocument();
    expect(within(dialog()).getByText(validUntil(second))).toBeInTheDocument();
    expect(within(dialog()).queryByText(validUntil(first))).toBeNull();
  });

  test("the focus comes back to the button that asked for another code", async () => {
    const second = answer.deferred();
    await start({ [OTP]: [issued(CODE, inMinutes(10)), second.answer] });
    issue();
    await flush();
    const again = within(dialog()).getByRole("button", { name: "Issue a new code" });
    again.focus();
    fireEvent.click(again);
    // A browser drops the focus of a control it disables; jsdom keeps it, so the test drops it.
    act(() => again.blur());
    await act(async () => second.resolve(await issued(NEXT, inMinutes(25))()));
    await flush();
    expect(again).toHaveFocus();
  });

  test("closing takes the code out of the page, and a reopened dialog shows none of it", async () => {
    const pending = answer.deferred();
    await start({ [OTP]: [issued(CODE, inMinutes(30)), pending.answer] });
    issue();
    await flush();
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    press("Close");
    await flush();
    expect(screen.queryByRole("dialog")).toBeNull();
    nowhere(CODE);
    issue();
    await flush();
    nowhere(CODE);
    expect(button("Issuing …")).toBeDisabled();
  });

  test("once the expiry has passed the dialog says so, holds the code no longer and offers a new one", async () => {
    await start({ [OTP]: [issued(CODE, inMinutes(10))] });
    issue();
    await flush();
    await tick(10 * 60_000 - 2_000);
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    await tick(3_000);
    expect(within(dialog()).getByText(EXPIRED)).toBeInTheDocument();
    nowhere(CODE);
    expect(button("Issue a new code")).toBeEnabled();
  });

  test("an answer already expired never shows its code", async () => {
    const pending = answer.deferred();
    await start({ [OTP]: [pending.answer] });
    issue();
    await flush();
    let appeared = false;
    const watch = new MutationObserver(() => {
      appeared ||= held().includes(CODE);
    });
    watch.observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true });
    pending.resolve(issued(CODE, inMinutes(-1))());
    await flush();
    watch.disconnect();
    expect(appeared).toBe(false);
    expect(within(dialog()).getByText(EXPIRED)).toBeInTheDocument();
  });

  test("a code that expires while its replacement is on the way goes; the replacement then shows", async () => {
    const pending = answer.deferred();
    await start({ [OTP]: [issued(CODE, inMinutes(1)), pending.answer] });
    issue();
    await flush();
    press("Issue a new code");
    await tick(61_000);
    nowhere(CODE);
    expect(within(dialog()).getByText(EXPIRED)).toBeInTheDocument();
    expect(button("Issuing …")).toBeDisabled();
    pending.resolve(issued(NEXT, inMinutes(30))());
    await flush();
    expect(within(dialog()).getByText(NEXT)).toBeInTheDocument();
    expect(within(dialog()).queryByText(EXPIRED)).toBeNull();
  });

  test("the expiry of the replaced code does not end the new one", async () => {
    await start({ [OTP]: [issued(CODE, inMinutes(1)), issued(NEXT, inMinutes(10))] });
    issue();
    await flush();
    await tick(30_000);
    press("Issue a new code");
    await flush();
    await tick(2 * 60_000);
    expect(within(dialog()).getByText(NEXT)).toBeInTheDocument();
    expect(within(dialog()).queryByText(EXPIRED)).toBeNull();
  });
});

describe("a refused or unanswered code (RULING-021, RULING-027)", () => {
  test.each([
    ["otp_not_applicable", 409, "This account needs no access code."],
    ["object_not_found", 404, "This member is not in your team."],
    ["rate_limited", 429, "Too many attempts. Try again in a moment."],
    ["internal_error", 500, "That did not work. Please try again."],
  ])("a first issue refused with %s: the refusal, no code, and one read", async (code, status, message) => {
    const { fake } = await start({ [OTP]: [answer.problem(status, code)] });
    const reads = count(fake, AGGREGATE);
    issue();
    await flush();
    const alert = within(dialog()).getByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(alert).toHaveTextContent(`Request ID req-${code}`);
    expect(within(dialog()).queryByText(/Valid until/)).toBeNull();
    expect(button(/^Issu/)).toBeNull();
    expect(button("Close")).toBeEnabled();
    expect(within(dialog()).queryByText(UNKNOWN)).toBeNull();
    expect(count(fake, AGGREGATE)).toBe(reads + 1);
  });

  test("a first issue left without an answer: the generic message and no read", async () => {
    const { fake } = await start({ [OTP]: [answer.reject()] });
    const reads = count(fake, AGGREGATE);
    issue();
    await flush();
    expect(within(dialog()).getByRole("alert")).toHaveTextContent("That did not work. Please try again.");
    expect(within(dialog()).queryByText(UNKNOWN)).toBeNull();
    expect(count(fake, AGGREGATE)).toBe(reads);
  });

  test.each([
    ["object_not_found", 404, "This member is not in your team."],
    ["otp_not_applicable", 409, "This account needs no access code."],
    ["rate_limited", 429, "Too many attempts. Try again in a moment."],
  ])("a replacement refused with %s: the standing code stays with its expiry, the refusal above it", async (code, status, message) => {
    const expiry = inMinutes(10);
    const { fake } = await start({ [OTP]: [issued(CODE, expiry), answer.problem(status, code)] });
    issue();
    await flush();
    const reads = count(fake, AGGREGATE);
    press("Issue a new code");
    await flush();
    expect(within(dialog()).getByRole("alert")).toHaveTextContent(message);
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    expect(within(dialog()).getByText(validUntil(expiry))).toBeInTheDocument();
    expect(count(fake, AGGREGATE)).toBe(reads + 1);
    // The refusal does not keep the code past its time.
    await tick(11 * 60_000);
    nowhere(CODE);
  });

  test.each([
    ["no answer", answer.reject(), null, 0],
    ["a proxy's 502", answer.text(502, "<html>"), null, 0],
    ["a success that cannot be read", answer.text(200, "<html>"), null, 0],
    ["a 500", answer.problem(500, "internal_error"), "Request ID req-internal_error", 1],
  ])("a replacement answered by %s takes the code away and offers to issue again", async (_name, result, requestId, reads) => {
    const { fake } = await start({ [OTP]: [issued(CODE, inMinutes(10)), result, issued(NEXT, inMinutes(20))] });
    issue();
    await flush();
    const before = count(fake, AGGREGATE);
    press("Issue a new code");
    await flush();
    nowhere(CODE);
    const alert = within(dialog()).getByRole("alert");
    expect(alert).toHaveTextContent("That did not work. Please try again.");
    if (requestId === null) expect(alert).not.toHaveTextContent("Request ID");
    else expect(alert).toHaveTextContent(requestId);
    expect(within(dialog()).getByText(UNKNOWN)).toBeInTheDocument();
    expect(count(fake, AGGREGATE)).toBe(before + reads);
    expect(count(fake, OTP)).toBe(2);
    press("Issue again");
    await flush();
    expect(within(dialog()).getByText(NEXT)).toBeInTheDocument();
    expect(within(dialog()).queryByText(UNKNOWN)).toBeNull();
    expect(count(fake, OTP)).toBe(3);
  });

  test("an unknown outcome followed by a refusal no longer claims that a code may be on the way", async () => {
    await start({ [OTP]: [issued(CODE, FAR), answer.reject(), answer.problem(409, "otp_not_applicable")] });
    issue();
    await flush();
    press("Issue a new code");
    await flush();
    press("Issue again");
    await flush();
    expect(within(dialog()).getByRole("alert")).toHaveTextContent("This account needs no access code.");
    expect(within(dialog()).queryByText(UNKNOWN)).toBeNull();
    expect(button(/^Issu/)).toBeNull();
  });

  // The token from before a hold is not used again: a replacement whose new token cannot be fetched
  // never left, and the standing code still holds.
  test("a replacement that was never sent leaves the standing code", async () => {
    const { fake, client } = await start({
      [CSRF]: [csrf(), answer.problem(503, "internal_error")],
      [AGGREGATE]: [withTeam(), ended, withTeam()],
      [OTP]: [issued(CODE, FAR)],
    });
    issue();
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    const reads = count(fake, AGGREGATE);
    press("Issue a new code");
    await flush();
    expect(count(fake, OTP)).toBe(1);
    expect(within(dialog()).getByRole("alert")).toHaveTextContent("That did not work. Please try again.");
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    expect(within(dialog()).queryByText(UNKNOWN)).toBeNull();
    expect(count(fake, AGGREGATE)).toBe(reads);
  });
});

describe("a request outliving its dialog (PLAN-T18-003)", () => {
  test("the member's button stays busy; the answer shows nowhere and is read for once", async () => {
    const pending = answer.deferred();
    const { fake } = await start({ [OTP]: [pending.answer] });
    issue();
    await flush();
    press("Close");
    await flush();
    expect(inRow()).toBeDisabled();
    expect(inRow()).toHaveAttribute("aria-busy", "true");
    issue();
    await flush();
    expect(count(fake, OTP)).toBe(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    const reads = count(fake, AGGREGATE);
    pending.resolve(issued(CODE, FAR)());
    await flush();
    expect(screen.queryByRole("dialog")).toBeNull();
    nowhere(CODE);
    expect(count(fake, AGGREGATE)).toBe(reads + 1);
    expect(inRow()).toBeEnabled();
    expect(inRow()).toHaveTextContent("Issue access code");
  });

  test("closing during a replacement: neither code shows anywhere", async () => {
    const pending = answer.deferred();
    await start({ [OTP]: [issued(CODE, FAR), pending.answer] });
    issue();
    await flush();
    press("Issue a new code");
    press("Close");
    pending.resolve(issued(NEXT, FAR)());
    await flush();
    nowhere(CODE);
    nowhere(NEXT);
  });
});

// An answer of an earlier epoch closes the code dialog, and nothing is read for it.
describe("a code and the session's epoch", () => {
  test("a refusal that raises the hold itself closes the dialog with no retry and no read", async () => {
    const { fake } = await start({ [OTP]: [ended] });
    const reads = count(fake, AGGREGATE);
    issue();
    await flush();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(count(fake, OTP)).toBe(1);
    expect(count(fake, AGGREGATE)).toBe(reads);
  });

  test("an answer held across a session code closes the dialog and its code shows nowhere", async () => {
    const pending = answer.deferred();
    const { fake, client } = await start({ [AGGREGATE]: [withTeam(), ended], [OTP]: [pending.answer] });
    issue();
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    const reads = count(fake, AGGREGATE);
    pending.resolve(issued(CODE, FAR)());
    await flush();
    expect(screen.queryByRole("dialog")).toBeNull();
    nowhere(CODE);
    expect(count(fake, AGGREGATE)).toBe(reads);
  });

  test("while the session is held no new code is asked for, and the one shown stays", async () => {
    const deciding = answer.deferred();
    const { fake, client } = await start({
      [SESSION]: [captain(), captain(), deciding.answer],
      [AGGREGATE]: [withTeam(), ended],
      [OTP]: [issued(CODE, FAR)],
    });
    issue();
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    expect(button("Issue a new code")).toBeDisabled();
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    const reads = count(fake, AGGREGATE);
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(reads);
    expect(count(fake, OTP)).toBe(1);
  });

  test("another account: the code goes with the first", async () => {
    const theirs = dashboard({ user_id: "u-b", team: teamOf([{ ...CAPTAIN, user_id: "u-b" }, RETO], { name: "Bees" }) });
    const { client } = await start({
      [SESSION]: [captain(), captain(), live("u-b", { is_captain: true })],
      [AGGREGATE]: [withTeam(), ended, served(theirs)],
      [OTP]: [issued(CODE, FAR)],
    });
    issue();
    await flush();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    expect(within(panel()).getByText("Bees")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    nowhere(CODE);
  });
});

// A dashboard answer that names another user is news of the session: the page shows nothing of
// what it holds while a session read decides (CODE-T18-001). The session is read once when the
// shell loads and once after each answered dashboard, the second of which follows the issue; the
// one the other user's answer starts is out before the hold, whose own read is the fifth.
describe("a dashboard answer that names another user", () => {
  const rows = [entry(1, "locked")];
  const mine = served(dashboard({ team: teamOf(), challenges: rows }));
  const theirs = served(dashboard({ user_id: "u-b", team: teamOf([member("u-b", { is_captain: true, activated: true })], { name: "Bees" }) }));

  async function withCode(sessions: Answer[], aggregates: Answer[]) {
    const mounted = await start({ [SESSION]: sessions, [AGGREGATE]: aggregates, [OTP]: [issued(CODE, FAR)] });
    issue();
    await flush();
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    expect(within(panel()).getByText("Reto Keller")).toBeInTheDocument();
    expect(screen.getByText("Challenge 1")).toBeInTheDocument();
    return mounted;
  }
  async function answers() {
    focusWindow();
    await flush();
  }
  function hidden() {
    nowhere(CODE);
    for (const text of ["Reto Keller", "Hornusser", "Challenge 1", "Once upon a time.", "The Event", "Bees"]) {
      expect(held().includes(text), text).toBe(false);
    }
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("status", { name: "Loading" })).toBeInTheDocument();
  }

  test("hides the page until the session read decides, and starts no read of its own", async () => {
    const deciding = answer.deferred();
    const { fake } = await withCode([captain(), captain(), captain(), captain(), deciding.answer, live("u-b", { is_captain: true })], [mine, mine, theirs]);
    await answers();
    hidden();
    expect(count(fake, SESSION)).toBe(5);
    const reads = [count(fake, AGGREGATE), count(fake, SESSION)];
    await tick(60_000);
    expect([count(fake, AGGREGATE), count(fake, SESSION)]).toEqual(reads);
    deciding.resolve(live("u-b", { is_captain: true })());
    await flush();
    expect(within(panel()).getByText("Bees")).toBeInTheDocument();
    nowhere(CODE);
  });

  test("where the session read says it is the same user, the page comes back without the code and on no read", async () => {
    const deciding = answer.deferred();
    const { fake } = await withCode([captain(), captain(), captain(), captain(), deciding.answer], [mine, mine, theirs]);
    await answers();
    hidden();
    const reads = count(fake, AGGREGATE);
    deciding.resolve(captain()());
    await flush();
    await tick(60_000);
    expect(within(panel()).getByText("Reto Keller")).toBeInTheDocument();
    expect(screen.getByText("Challenge 1")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    nowhere(CODE);
    expect(count(fake, AGGREGATE)).toBe(reads);
  });

  test("a session read that was out before the answer does not decide", async () => {
    const earlier = answer.deferred();
    const deciding = answer.deferred();
    const { fake } = await withCode([captain(), captain(), earlier.answer, deciding.answer, live("u-b", { is_captain: true })], [mine, mine, theirs]);
    await answers();
    hidden();
    earlier.resolve(captain()());
    await flush();
    hidden();
    expect(count(fake, SESSION)).toBe(4);
    deciding.resolve(live("u-b", { is_captain: true })());
    await flush();
    expect(within(panel()).getByText("Bees")).toBeInTheDocument();
    expect(screen.queryByText("Reto Keller")).toBeNull();
  });

  test("one of an earlier epoch hides it too while the session read is out", async () => {
    const late = answer.deferred();
    const deciding = answer.deferred();
    const { client } = await withCode([captain(), captain(), captain(), deciding.answer], [mine, mine, late.answer, ended]);
    await answers();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await flush();
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
    late.resolve(theirs());
    await flush();
    hidden();
    deciding.resolve(captain()());
    await flush();
    expect(within(panel()).getByText("Reto Keller")).toBeInTheDocument();
    nowhere(CODE);
  });

  // The page's first read is still out, and the window's focus has started a second one.
  async function twoReadsOut(aggregates: Answer[], sessions: Answer[]) {
    const mounted = await start({ [SESSION]: sessions, [AGGREGATE]: aggregates });
    await answers();
    expect(count(mounted.fake, AGGREGATE)).toBe(2);
    return mounted;
  }

  test("on a page still loading it voids the read still out, and one read follows the session's decision", async () => {
    const first = answer.deferred();
    const deciding = answer.deferred();
    const { fake } = await twoReadsOut([first.answer, theirs, mine], [captain(), captain(), deciding.answer, captain()]);
    hidden();
    first.resolve(mine());
    await flush();
    hidden();
    expect(count(fake, AGGREGATE)).toBe(2);
    deciding.resolve(captain()());
    await flush();
    expect(within(panel()).getByText("Reto Keller")).toBeInTheDocument();
    expect(screen.getByText("Challenge 1")).toBeInTheDocument();
    expect(count(fake, AGGREGATE)).toBe(3);
  });

  test("where the read that follows names another user too, the page ends in Try again", async () => {
    const first = answer.deferred();
    const deciding = answer.deferred();
    const { fake } = await twoReadsOut([first.answer, theirs, theirs, mine], [captain(), captain(), deciding.answer, captain()]);
    first.resolve(mine());
    await flush();
    deciding.resolve(captain()());
    await flush();
    await tick(60_000);
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
    expect(screen.queryByText("Bees")).toBeNull();
    expect(screen.queryByText("Reto Keller")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await flush();
    expect(within(panel()).getByText("Reto Keller")).toBeInTheDocument();
  });

  test("a voided read that names another user does not leave the page loading", async () => {
    const first = answer.deferred();
    const deciding = answer.deferred();
    const { fake } = await twoReadsOut([first.answer, theirs, mine], [captain(), captain(), deciding.answer, captain()]);
    deciding.resolve(captain()());
    await flush();
    expect(count(fake, AGGREGATE)).toBe(2);
    first.resolve(theirs());
    await flush();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(within(panel()).getByText("Reto Keller")).toBeInTheDocument();
  });
});

// Real timers: the second read is the one the answered issue brings, the third the focused window's.
describe("what the dialog is about", () => {
  async function withCode(routes: Parameters<typeof mountCaptain>[0]) {
    const mounted = await mountCaptain({ [OTP]: [issued(CODE, FAR)], ...routes });
    await shownPanel();
    await settle();
    issue();
    await waitFor(() => expect(within(dialog()).getByText(CODE)).toBeInTheDocument());
    return mounted;
  }

  test("a member who has activated meanwhile is offered no new code; the one shown stays", async () => {
    await withCode({ [AGGREGATE]: [withTeam(), withTeam(teamOf([CAPTAIN, { ...RETO, activated: true }]))] });
    await waitFor(() => expect(button("Issue a new code")).toBeNull());
    expect(within(dialog()).getByText(CODE)).toBeInTheDocument();
  });

  test.each([
    ["has left the roster", teamOf([CAPTAIN])],
    ["has been erased", teamOf([CAPTAIN, { ...ERASED, user_id: "u-r" }])],
  ])("a member who %s takes the dialog along", async (_name, after) => {
    await withCode({ [AGGREGATE]: [withTeam(), withTeam(), withTeam(after)] });
    focusWindow();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    nowhere(CODE);
  });

  test("a captaincy that moves closes the dialog and its code", async () => {
    const moved = teamOf([{ ...CAPTAIN, is_captain: false }, RETO]);
    await withCode({
      [SESSION]: [captain(), captain(), captain(), captain({ is_captain: false })],
      [AGGREGATE]: [withTeam(), withTeam(), withTeam(moved)],
    });
    focusWindow();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    nowhere(CODE);
  });
});
