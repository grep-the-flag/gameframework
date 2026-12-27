import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { answer, sent, type Answer, type Fake } from "../../test/fetch";
import { count, live, quietFor, settle } from "../../test/shell";
import { AGGREGATE, CSRF, FLAG, SESSION, START, csrf, dashboard, entry, fakeClock, focusWindow, mount, served, tick } from "../../test/play";

afterEach(() => {
  vi.useRealTimers();
});

const SUBMIT = FLAG("c3");
const correct = answer.json({ state: "solved" });
const wrong = answer.problem(422, "flag_incorrect");
const WRONG = "That is not the right flag.";
const GENERIC = "That did not work. Please try again.";

const active = (over: Record<string, unknown> = {}) => entry(3, "active", over);
const page = (...challenges: ReturnType<typeof entry>[]) => served(dashboard({ challenges, active_challenge_id: "c3" }));
const activePage = () => page(active());
const solvedPage = () => served(dashboard({ challenges: [entry(3, "solved")] }));

const rowOf = (title = "Challenge 3") => within(screen.getByText(title).closest("li") as HTMLElement);
const field = () => screen.queryByRole("textbox", { name: "Flag" }) as HTMLInputElement | null;
const type = (value: string) => fireEvent.change(field() as HTMLInputElement, { target: { value } });
const press = () => fireEvent.click(screen.getByRole("button", { name: "Submit" }));
const enter = (value: string) => {
  type(value);
  press();
};
const values = (fake: Fake) => sent(fake, SUBMIT).map((request) => (JSON.parse(request.body ?? "{}") as { flag: string }).flag);
const empty = () => waitFor(() => expect(field()?.value).toBe(""));

async function open(routes: Record<string, Answer[]>) {
  const shell = await mount({ [CSRF]: [csrf()], ...routes });
  await waitFor(() => expect(screen.getByText("Challenge 3")).toBeInTheDocument());
  return shell;
}

// The page after one answered submission and the read that follows it.
async function submitted(flag: Answer, reads: Answer[] = [activePage()]) {
  const shell = await open({ [AGGREGATE]: reads, [SUBMIT]: [flag] });
  enter("gf_synthetic");
  await waitFor(() => expect(count(shell.fake, AGGREGATE)).toBe(2));
  await settle();
  return shell;
}

describe("the field stands where the entry says a flag is taken", () => {
  test("an active challenge that takes one has the field and its button", async () => {
    await open({ [AGGREGATE]: [activePage()] });
    expect(field()).toBeInTheDocument();
    expect(field()?.getAttribute("name")).toBeNull();
    expect(field()?.getAttribute("autocomplete")).toBe("off");
    expect(field()?.getAttribute("maxlength")).toBeNull();
    expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
  });

  test.each([
    ["false", { accepts_flag: false }],
    ["missing", { accepts_flag: undefined }],
    ["a text that only looks true", { accepts_flag: "true" }],
  ])("where `accepts_flag` is %s there is none, and no stand-in", async (_name, over) => {
    await open({ [AGGREGATE]: [page(active(over))] });
    expect(rowOf().getByText("Text of 3")).toBeInTheDocument();
    expect(field()).toBeNull();
    expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
  });
});

describe("one submission per intent, as typed", () => {
  test("two quick submits, the first held open, are one, and the control says it is busy", async () => {
    const held = answer.deferred();
    const { fake } = await open({ [AGGREGATE]: [activePage()], [SUBMIT]: [held.answer] });
    enter("gf_synthetic");
    fireEvent.submit(field()?.closest("form") as HTMLFormElement);
    await waitFor(() => expect(count(fake, SUBMIT)).toBe(1));
    const busy = screen.getByRole("button", { name: "Submitting" });
    expect(busy).toBeDisabled();
    expect(busy).toHaveAttribute("aria-busy", "true");
    expect(field()).toHaveAttribute("readonly");
    expect(field()?.value).toBe("gf_synthetic");
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
    held.resolve(wrong());
    await empty();
    expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
    expect(field()).not.toHaveAttribute("readonly");
    expect(count(fake, SUBMIT)).toBe(1);
  });

  test.each(["  gf spaced flag  ", "", "gf_%2F&=#?"])("the body carries the value as typed: %j", async (typed) => {
    const { fake } = await open({ [AGGREGATE]: [activePage()], [SUBMIT]: [wrong] });
    enter(typed);
    await waitFor(() => expect(count(fake, SUBMIT)).toBe(1));
    expect(values(fake)).toEqual([typed]);
    expect(sent(fake, SUBMIT)[0].url).toBe("/api/v1/challenges/c3/flag");
  });

  test("after an incorrect answer the field is empty and a second deliberate attempt is a second submission", async () => {
    const { fake } = await submitted(wrong);
    await empty();
    enter("gf_second");
    await waitFor(() => expect(count(fake, SUBMIT)).toBe(2));
    expect(values(fake)).toEqual(["gf_synthetic", "gf_second"]);
    await empty();
  });

  test.each([
    ["left without an answer", answer.reject()],
    ["answered by something that is no Problem", answer.text(502, "<p>PROXY-PROSE</p>")],
  ])("a submission %s empties the field, shows the generic message without a request id, and reads nothing", async (_name, outcome) => {
    const { fake } = await open({ [AGGREGATE]: [activePage()], [SUBMIT]: [outcome] });
    enter("gf_synthetic");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(GENERIC));
    await empty();
    expect(screen.queryByText(/Request ID/)).toBeNull();
    expect(document.body.textContent).not.toMatch(/PROSE/);
    await quietFor();
    expect(count(fake, AGGREGATE)).toBe(1);
    expect(count(fake, SUBMIT)).toBe(1);
  });
});

describe("a correct answer", () => {
  const two = () => page(active(), entry(4, "locked"));
  const counter = () => within(screen.getByRole("complementary")).getByText(/^\d+\/\d+$/).textContent;

  test("marks the row solved over its served data and reads once; no field, no text, no time", async () => {
    const reread = answer.deferred();
    const { fake } = await open({ [AGGREGATE]: [two(), reread.answer], [SUBMIT]: [correct] });
    expect(counter()).toBe("0/2");
    enter("gf_synthetic");
    await waitFor(() => expect(rowOf().getByText("Solved")).toBeInTheDocument());
    expect(field()).toBeNull();
    expect(rowOf().queryByText("Text of 3")).toBeNull();
    expect(rowOf().queryByText("Show text")).toBeNull();
    expect(screen.getByText("Challenge 3").closest("li")?.querySelector("time")).toBeNull();
    expect(rowOf().getByText("103")).toBeInTheDocument();
    expect(screen.getByText("Challenge 3").closest("li")).toHaveAttribute("data-state", "solved");
    expect(counter()).toBe("1/2");
    reread.resolve(await served(dashboard({ challenges: [entry(3, "solved"), entry(4, "locked")] }))());
    await waitFor(() => expect(rowOf().getByText("Show text")).toBeInTheDocument());
    expect(screen.getByText("Challenge 3").closest("li")?.querySelector("time")).not.toBeNull();
    expect(counter()).toBe("1/2");
    await quietFor();
    expect(count(fake, AGGREGATE)).toBe(2);
    expect(count(fake, SUBMIT)).toBe(1);
  });

  test.each([
    ["refused", answer.problem(500, "internal_error"), "Request ID req-internal_error"],
    ["left without an answer", answer.reject(), null],
  ])("whose following read is %s keeps the mark beside the failure and the refresh", async (_name, failure, requestId) => {
    const { fake } = await open({ [AGGREGATE]: [two(), failure, two()], [SUBMIT]: [correct] });
    enter("gf_synthetic");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(GENERIC));
    if (requestId !== null) expect(screen.getByText(requestId)).toBeInTheDocument();
    expect(rowOf().getByText("Solved")).toBeInTheDocument();
    expect(field()).toBeNull();
    expect(rowOf().queryByText("Text of 3")).toBeNull();
    expect(counter()).toBe("1/2");
    fireEvent.click(within(screen.getByRole("alert")).getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(rowOf().getByText("Active")).toBeInTheDocument());
    expect(field()?.value).toBe("");
    expect(count(fake, AGGREGATE)).toBe(3);
  });

  test("a read begun before it and answered after it is discarded", async () => {
    const older = answer.deferred();
    const newer = answer.deferred();
    const { fake } = await open({ [AGGREGATE]: [activePage(), older.answer, newer.answer], [SUBMIT]: [correct] });
    focusWindow();
    await waitFor(() => expect(count(fake, AGGREGATE)).toBe(2));
    enter("gf_synthetic");
    await waitFor(() => expect(count(fake, AGGREGATE)).toBe(3));
    older.resolve(await activePage()());
    await settle();
    await quietFor();
    expect(rowOf().getByText("Solved")).toBeInTheDocument();
    expect(field()).toBeNull();
    newer.resolve(await solvedPage()());
    await waitFor(() => expect(rowOf().getByText("Show text")).toBeInTheDocument());
  });
});

describe("each refusal is said from its code, and the page is read again", () => {
  const AT_FIELD: Array<[string, Answer, string]> = [
    ["flag_incorrect", wrong, WRONG],
    ["request_invalid naming the flag", answer.problem(422, "request_invalid", { fields: [{ field: "body.flag", message: "FIELD-PROSE" }] }), "This input is not accepted."],
  ];
  test.each(AT_FIELD)("%s is marked at the field", async (_name, refusal, message) => {
    const { fake } = await submitted(refusal);
    expect(field()).toHaveAttribute("aria-invalid", "true");
    expect(field()).toHaveAccessibleDescription(message);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(document.body.textContent).not.toMatch(/FIELD-PROSE/);
    await quietFor();
    expect(count(fake, AGGREGATE)).toBe(2);
  });

  const ABOVE: Array<[string, Answer, string]> = [
    ["rate_limited, 30 s", answer.problem(429, "rate_limited", {}, { "retry-after": "30" }), "Too many attempts. Try again in 30 s."],
    ["rate_limited, 90 s", answer.problem(429, "rate_limited", {}, { "retry-after": "90" }), "Too many attempts. Try again in 1 min 30 s."],
    ["rate_limited without a wait", answer.problem(429, "rate_limited"), "Too many attempts. Try again in a moment."],
    ["run_paused", answer.problem(503, "run_paused", { run_status: "paused" }), "The event is paused."],
    ["run_not_running", answer.problem(409, "run_not_running", { run_status: "created" }), "The event is created right now."],
    ["run_not_running with a status of its own making", answer.problem(409, "run_not_running", { run_status: "STATUS-PROSE" }), GENERIC],
    ["challenge_not_active", answer.problem(409, "challenge_not_active"), "This challenge is no longer active."],
    ["solve_mode_mismatch", answer.problem(409, "solve_mode_mismatch"), "This challenge is not solved with a flag."],
    ["request_invalid naming something else", answer.problem(422, "request_invalid", { fields: [{ field: "path.challenge_id", message: "FIELD-PROSE" }] }), GENERIC],
    ["object_not_found", answer.problem(404, "object_not_found", { detail: "DETAIL-PROSE" }), GENERIC],
  ];
  test.each(ABOVE)("%s stands above the form", async (_name, refusal, message) => {
    await submitted(refusal);
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(field()).not.toHaveAttribute("aria-invalid");
    expect(field()?.value).toBe("");
    expect(document.body.textContent).not.toMatch(/PROSE|\{\{/);
  });

  test("a refusal that carries a request id shows it", async () => {
    await submitted(answer.problem(409, "challenge_not_active"));
    expect(screen.getByText("Request ID req-challenge_not_active")).toBeInTheDocument();
  });
});

describe("how long a refusal stays", () => {
  const offered = () => page(active(), entry(4, "startable", { offered: true }));
  async function refused(extra: Record<string, Answer[]> = {}) {
    const shell = await open({ [AGGREGATE]: [offered()], [SUBMIT]: [wrong], ...extra });
    enter("gf_synthetic");
    await waitFor(() => expect(count(shell.fake, AGGREGATE)).toBe(2));
    await settle();
    expect(field()).toHaveAccessibleDescription(WRONG);
    return shell;
  }
  const gone = () => waitFor(() => expect(screen.queryByText(WRONG)).toBeNull());

  test("cleared by Refresh", async () => {
    await refused();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await gone();
  });

  test("cleared by the window focused again", async () => {
    await refused();
    focusWindow();
    await gone();
  });

  test("cleared by the next submission", async () => {
    const held = answer.deferred();
    await refused({ [SUBMIT]: [wrong, held.answer] });
    enter("gf_second");
    await gone();
  });

  test("cleared by a Start", async () => {
    const held = answer.deferred();
    await refused({ [START("c4")]: [held.answer] });
    fireEvent.click(rowOf("Challenge 4").getByRole("button", { name: "Start" }));
    await gone();
  });

  test("a refused Start is cleared by a submission", async () => {
    await open({ [AGGREGATE]: [offered()], [START("c4")]: [answer.problem(409, "challenge_not_offered")], [SUBMIT]: [wrong] });
    fireEvent.click(rowOf("Challenge 4").getByRole("button", { name: "Start" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("This challenge cannot be started now."));
    enter("gf_synthetic");
    await waitFor(() => expect(screen.queryByText("This challenge cannot be started now.")).toBeNull());
  });

  test("gone with its form when a teammate has solved the challenge", async () => {
    await submitted(wrong, [activePage(), solvedPage()]);
    await waitFor(() => expect(rowOf().getByText("Solved")).toBeInTheDocument());
    expect(field()).toBeNull();
    expect(screen.queryByText(WRONG)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("gone with its form, and not back when the form is", async () => {
    fakeClock();
    const pump = async () => {
      for (let pass = 0; pass < 6; pass += 1) await tick(0);
    };
    const preparing = () => page(entry(3, "provisioning"));
    const { fake } = await mount({
      [CSRF]: [csrf()],
      [AGGREGATE]: [activePage(), preparing(), activePage()],
      [SUBMIT]: [answer.problem(409, "challenge_not_active")],
    });
    await pump();
    enter("gf_synthetic");
    await pump();
    expect(rowOf().getByText("Being prepared")).toBeInTheDocument();
    await tick(2_000);
    await pump();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(field()).toBeInTheDocument();
    expect(screen.queryByText("This challenge is no longer active.")).toBeNull();
  });
});

// PLAN-003: through the real client and session owner.
describe("the session hold and the epoch", () => {
  test("a submission refused for the token is sent once; nothing leaves under the hold; the person's next attempt works", async () => {
    const deciding = answer.deferred();
    const { fake } = await open({
      [SESSION]: [live(), live(), deciding.answer, live()],
      [CSRF]: [csrf(), answer.csrf("tok-b", "u-a")],
      [AGGREGATE]: [activePage()],
      [SUBMIT]: [answer.problem(403, "csrf_token_invalid"), correct],
    });
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    enter("gf_synthetic");
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    await empty();
    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
    type("gf_second");
    fireEvent.submit(field()?.closest("form") as HTMLFormElement);
    await quietFor();
    expect(count(fake, SUBMIT)).toBe(1);
    expect(field()?.value).toBe("gf_second");
    expect(count(fake, AGGREGATE)).toBe(1);
    expect(screen.queryByRole("alert")).toBeNull();
    deciding.resolve(await live()());
    await waitFor(() => expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled());
    press();
    await waitFor(() => expect(count(fake, SUBMIT)).toBe(2));
    expect(values(fake)).toEqual(["gf_synthetic", "gf_second"]);
    expect(sent(fake, SUBMIT)[1].headers["x-csrf-token"]).toBe("tok-b");
  });

  test.each([
    ["a success", correct],
    ["a refusal", wrong],
  ])("%s held across a hold that returned the same user changes nothing", async (_name, outcome) => {
    const held = answer.deferred();
    const { fake, client } = await open({
      [AGGREGATE]: [activePage(), answer.problem(401, "session_invalid"), activePage()],
      [SUBMIT]: [held.answer],
    });
    enter("gf_synthetic");
    await waitFor(() => expect(count(fake, SUBMIT)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await settle();
    await quietFor();
    const reads = count(fake, AGGREGATE);
    held.resolve(await outcome());
    await empty();
    await quietFor();
    expect(count(fake, AGGREGATE)).toBe(reads);
    expect(rowOf().getByText("Active")).toBeInTheDocument();
    expect(screen.queryByText(WRONG)).toBeNull();
  });

  test.each([
    ["a success", correct],
    ["a refusal", wrong],
  ])("%s held across a change of account changes nothing on the next account's page", async (_name, outcome) => {
    const held = answer.deferred();
    const theirs = served(dashboard({ user_id: "u-b", challenges: [active()], active_challenge_id: "c3" }));
    const { fake, client } = await open({
      [SESSION]: [live("u-a"), live("u-a"), live("u-b")],
      [AGGREGATE]: [activePage(), answer.problem(401, "session_invalid"), theirs],
      [SUBMIT]: [held.answer],
    });
    enter("gf_synthetic");
    await waitFor(() => expect(count(fake, SUBMIT)).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(count(fake, AGGREGATE)).toBe(3));
    await empty();
    held.resolve(await outcome());
    await settle();
    await quietFor();
    expect(count(fake, AGGREGATE)).toBe(3);
    expect(rowOf().getByText("Active")).toBeInTheDocument();
    expect(screen.queryByText(WRONG)).toBeNull();
    expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled();
  });
});
