import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer } from "../../test/fetch";
import { PRIVACY, count, live, settle } from "../../test/shell";
import { AGGREGATE, SESSION, START, csrf, dashboard, entry, mount, served } from "../../test/play";

const rowOf = (title: string) => screen.getByText(title).closest("li") as HTMLElement;
const shown = (title: string | RegExp) => waitFor(() => expect(screen.getByText(title)).toBeInTheDocument());

// Step 2 of M4 Task 16: what is rendered, from what was served.
describe("a served entry is shown as served", () => {
  test("the title is the served one, whatever the entry's order says", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(3, "locked", { title: { en: "Challenge 9" } })] }))] });
    await shown("Challenge 9");
    expect(screen.queryByText("Challenge 3")).toBeNull();
  });

  test("an entry without text shows no text and no stand-in for it", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(4, "startable"), entry(5, "locked")] }))] });
    await shown("Challenge 4");
    for (const title of ["Challenge 4", "Challenge 5"]) {
      const row = rowOf(title);
      expect(row.querySelector("details")).toBeNull();
      expect(within(row).queryByText(/text/i)).toBeNull();
    }
  });

  test("the requires of an entry", async () => {
    const needs = [{ order: 3, title: { en: "Challenge 9" } }];
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(5, "locked", { requires: needs })] }))] });
    await shown("Challenge 5");
    expect(rowOf("Challenge 5")).toHaveTextContent("Requires: Challenge 9");
  });

  test("the game title of an entry", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(5, "locked", { game_title: { en: "Game Seven" } })] }))] });
    await shown("Challenge 5");
    expect(rowOf("Challenge 5")).toHaveTextContent("Game: Game Seven");
  });

  test("the points of an entry", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(5, "locked", { points: 777 })] }))] });
    await shown("Challenge 5");
    expect(within(rowOf("Challenge 5")).getByText("777")).toBeInTheDocument();
  });

  test.each([
    ["locked", "Locked"],
    ["startable", "Startable"],
    ["provisioning", "Being prepared"],
    ["active", "Active"],
    ["provision_failed", "Failed"],
    ["solved", "Solved"],
  ] as const)("the state %s reads %s", async (state, label) => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(5, state)] }))] });
    await shown("Challenge 5");
    expect(within(rowOf("Challenge 5")).getByText(label)).toBeInTheDocument();
  });

  test("the solve time of a solved entry is the served one", async () => {
    const solved = entry(5, "solved", { solved_at: "2026-12-24T09:05:00Z" });
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [solved] }))] });
    await shown("Challenge 5");
    expect(within(rowOf("Challenge 5")).getByText(/^solved/).closest("time")).toHaveAttribute("datetime", "2026-12-24T09:05:00Z");
  });

  test("a solved entry's text is behind a closed disclosure that opens", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(5, "solved")] }))] });
    await shown("Challenge 5");
    const details = rowOf("Challenge 5").querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(within(details).getByText("Text of 5")).toBeInTheDocument();
    fireEvent.click(within(details).getByText("Show text"));
    expect(details.open).toBe(true);
  });

  test("the text of an active, a preparing and a failed entry shows with it, and a failed one says to tell staff", async () => {
    const entries = [entry(1, "active"), entry(2, "provisioning"), entry(3, "provision_failed")];
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: entries }))] });
    await shown("Challenge 1");
    for (const order of [1, 2, 3]) expect(within(rowOf(`Challenge ${order}`)).getByText(`Text of ${order}`)).toBeInTheDocument();
    expect(within(rowOf("Challenge 3")).getByRole("alert")).toHaveTextContent("Preparing this challenge failed. Tell a member of staff.");
    expect(within(rowOf("Challenge 1")).queryByRole("alert")).toBeNull();
  });
});

describe("solved x of y", () => {
  test.each([
    [[entry(1, "solved"), entry(2, "solved"), entry(3, "active"), entry(4, "locked"), entry(5, "locked")], "2/5"],
    [[entry(1, "solved"), entry(2, "startable"), entry(3, "locked")], "1/3"],
  ])("follows the served states: %#", async (entries, expected) => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: entries }))] });
    const rail = await screen.findByRole("complementary");
    expect(within(rail).getByText(expected)).toBeInTheDocument();
    expect(within(rail).getByText("Solved")).toBeInTheDocument();
  });
});

describe("the story and the rows hold no link and name no host", () => {
  test("no element under the story or a challenge is a link, a text with an address stays text", async () => {
    const story = { en: "Read https://example.org/hint and mail ops@example.org" };
    const active = entry(2, "active", { text: { en: "Go to http://game.example.org now" } });
    const base = dashboard({ challenges: [active, entry(3, "locked")] });
    base.event.definition = { name: { en: "E" }, story };
    await mount({ [AGGREGATE]: [served(base)] });
    await shown("Challenge 2");
    expect(within(screen.getByRole("region", { name: "The story" })).queryAllByRole("link")).toEqual([]);
    expect(within(screen.getByRole("region", { name: "Challenges" })).queryAllByRole("link")).toEqual([]);
    expect(screen.getByText(/Read https:\/\/example.org\/hint/)).toBeInTheDocument();
  });

  test("nothing the framework builds names a host label or an instance hostname, and a substituted TCP host and port show as served", async () => {
    const active = entry(2, "active", {
      text: { en: "Connect to 203.0.113.9 port 24022" },
      minigame_host_label: "SENTINEL-HOST-LABEL",
      hostname: "sentinel-instance.event.invalid",
    });
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [active] }))] });
    await shown("Challenge 2");
    expect(screen.getByText("Connect to 203.0.113.9 port 24022")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("SENTINEL-HOST-LABEL");
    expect(document.body.textContent).not.toContain("sentinel-instance");
  });
});

describe("Start is offered where the entry says so (PLAN-035)", () => {
  test("two entries in the same state with opposite offered: Start on the served true alone", async () => {
    const entries = [entry(3, "startable", { offered: false }), entry(6, "startable", { offered: true })];
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: entries }))] });
    await shown("Challenge 6");
    expect(within(rowOf("Challenge 6")).getByRole("button", { name: "Start" })).toBeInTheDocument();
    expect(within(rowOf("Challenge 3")).queryByRole("button", { name: "Start" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Start" })).toHaveLength(1);
  });

  test("an offered entry beside an occupying one keeps its Start", async () => {
    const entries = [entry(2, "active"), entry(4, "startable", { offered: true })];
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: entries }))] });
    await shown("Challenge 4");
    expect(within(rowOf("Challenge 4")).getByRole("button", { name: "Start" })).toBeInTheDocument();
    expect(within(rowOf("Challenge 2")).queryByRole("button", { name: "Start" })).toBeNull();
  });
});

describe("the language of the story (Q13, PLAN-012)", () => {
  const story = { en: "An English story.", de: "Eine Geschichte. Verbindung: 203.0.113.9 Port 24022." };

  test("the connection instruction in the German story shows while the active challenge's text is German alone", async () => {
    const base = dashboard({ challenges: [entry(2, "active", { text: { de: "Text auf Deutsch" } })], active_challenge_id: "c2" });
    base.event.definition = { name: { en: "The Event" }, story };
    await mount({ [AGGREGATE]: [served(base)] });
    await shown("Text auf Deutsch");
    expect(screen.getByText(/Verbindung: 203.0.113.9 Port 24022/)).toBeInTheDocument();
    expect(screen.queryByText("An English story.")).toBeNull();
    expect(screen.getByText("The Event")).toBeInTheDocument();
  });

  test("with no active text the story follows the caller's language, then the run's", async () => {
    const base = dashboard({ challenges: [entry(2, "locked")] });
    base.event.definition = { name: { en: "The Event" }, story };
    await mount({ [AGGREGATE]: [served(base)] });
    await shown("An English story.");
    expect(screen.queryByText(/Verbindung/)).toBeNull();
  });

  test("a person whose language differs from the run's reads their own", async () => {
    const base = dashboard({ challenges: [entry(2, "locked")] });
    base.event.definition = { name: { en: "The Event", de: "Das Ereignis" }, story };
    await mount({ [SESSION]: [live("u-a", { preferred_language: "de" })], [AGGREGATE]: [served(base)] });
    await shown(/Eine Geschichte/);
    expect(screen.getByText("Das Ereignis")).toBeInTheDocument();
    expect(screen.queryByText("An English story.")).toBeNull();
  });
});

describe("the page's own states", () => {
  test("a participant without a team: one line, no story, no title or status in the bar", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ team: null }))] });
    await shown("You are not in a team yet. Ask a member of staff.");
    expect(screen.queryByText("Once upon a time.")).toBeNull();
    expect(screen.queryByText("The Event")).toBeNull();
    expect(screen.queryByText(/^Event /)).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  test("a first read answering 404 object_not_found: the no-event page", async () => {
    await mount({ [AGGREGATE]: [answer.problem(404, "object_not_found")] });
    await shown("No event was found. Ask a member of staff.");
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  test("a team without rows: the story and one line, the way to the loot, the team block and no counter, the status in the bar", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [] }, { status: "created" }))] });
    await shown("Once upon a time.");
    expect(screen.getByText("The challenges appear when the event begins.")).toBeInTheDocument();
    const rail = screen.getByRole("complementary");
    // The loot's card holds its link alone.
    expect(within(rail).getByRole("link", { name: "Team loot" }).parentElement?.textContent).toBe("Team loot");
    expect(within(rail).getByRole("region", { name: "Team" })).toBeInTheDocument();
    expect(within(rail).queryByText("Solved")).toBeNull();
    expect(screen.getByText("Event created")).toBeInTheDocument();
  });

  test("the rail holds the counter and, under it, the team block with the served name", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(1, "solved"), entry(2, "locked")] }))] });
    await shown("Challenge 1");
    const rail = screen.getByRole("complementary");
    expect(within(rail).getByText("1/2")).toBeInTheDocument();
    expect(within(within(rail).getByRole("region", { name: "Team" })).getByText("Hornusser")).toBeInTheDocument();
  });

  test("without a team there is no rail and no team block", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ team: null }))] });
    await shown("You are not in a team yet. Ask a member of staff.");
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(screen.queryByRole("region", { name: "Team" })).toBeNull();
  });

  test.each(["created", "running", "paused", "finished"])("the run's status %s is one chip in the bar of this page alone", async (status) => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(1, "locked")] }, { status }))] });
    await shown(`Event ${status}`);
    expect(screen.getByText("The Event")).toBeInTheDocument();
    expect(within(screen.getByRole("banner")).getByText("Hornusser")).toBeInTheDocument();
  });

  // A later read that is refused keeps the page and says what happened (Q33, point 4; RULING-003),
  // whichever view the page keeps.
  test.each([
    ["without a team", served(dashboard({ team: null })), "You are not in a team yet. Ask a member of staff."],
    ["without an event", answer.problem(404, "object_not_found"), "No event was found. Ask a member of staff."],
    ["without rows", served(dashboard({ challenges: [] })), "The challenges appear when the event begins."],
  ])("a refused later read keeps the page %s and says what happened", async (_name, first, line) => {
    await mount({ [AGGREGATE]: [first, answer.problem(503, "internal_error")] });
    await shown(line);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Request ID req-internal_error"));
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.getByText("You see the last state it showed.")).toBeInTheDocument();
  });

  // The refusal's sentence holds the run's status, on the first read as on a later one.
  test.each([
    ["the first read", []],
    ["a later read", [served(dashboard({ challenges: [entry(1, "locked")] }))]],
  ])("%s refused with run_not_running names the run's status", async (_name, before) => {
    await mount({ [AGGREGATE]: [...before, answer.problem(409, "run_not_running", { run_status: "paused" })] });
    if (before.length > 0) {
      await shown("Challenge 1");
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    }
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("The event is paused right now."));
    expect(document.body.textContent).not.toContain("{{");
  });

  // The mock draws it inside the challenges panel, under its heading (player-play.html): on the
  // page's own background the request id misses the contrast H8's scan asks for.
  test("the failure of a later read stands inside the challenges panel", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(1, "locked")] })), answer.problem(503, "internal_error")] });
    await shown("Challenge 1");
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    const panel = screen.getByRole("region", { name: "Challenges" });
    await waitFor(() => expect(within(panel).getByRole("alert")).toHaveTextContent("Request ID req-internal_error"));
    expect(within(panel).getByText("You see the last state it showed.")).toBeInTheDocument();
  });

  test("the bar of another page holds no title and no status", async () => {
    await mount({ [AGGREGATE]: [served(dashboard({ challenges: [entry(1, "locked")] }))], [PRIVACY]: [answer.problem(404, "object_not_found")] }, { path: "/privacy" });
    await waitFor(() => expect(screen.getByText(/no privacy notice/)).toBeInTheDocument());
    expect(screen.queryByText("The Event")).toBeNull();
    expect(screen.queryByText(/^Event /)).toBeNull();
  });
});

// Step 3: Start, its keys, its refusals.
describe("Start", () => {
  const startable = (extra: Record<string, unknown> = {}) => entry(3, "startable", { offered: true, ...extra });
  const clickStart = () => fireEvent.click(within(rowOf("Challenge 3")).getByRole("button", { name: "Start" }));

  test("two quick clicks are one request", async () => {
    const held = answer.deferred();
    const { fake } = await mount({
      [AGGREGATE]: [served(dashboard({ challenges: [startable()] })), served(dashboard({ challenges: [entry(3, "provisioning")] }))],
      [START("c3")]: [held.answer],
      ["GET /api/v1/auth/csrf"]: [csrf()],
    });
    await shown("Challenge 3");
    const button = within(rowOf("Challenge 3")).getByRole("button", { name: "Start" });
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(count(fake, START("c3"))).toBe(1));
    expect(within(rowOf("Challenge 3")).getByRole("button", { name: "Starting" })).toBeDisabled();
    held.resolve(answer.json({ state: "provisioning" })());
    await waitFor(() => expect(within(rowOf("Challenge 3")).getByText("Being prepared")).toBeInTheDocument());
    expect(count(fake, START("c3"))).toBe(1);
  });

  test("a start answered with success is followed by one re-read", async () => {
    const { fake } = await mount({
      [AGGREGATE]: [served(dashboard({ challenges: [startable()] })), served(dashboard({ challenges: [entry(3, "provisioning")] }))],
      [START("c3")]: [answer.json({ state: "provisioning" })],
      ["GET /api/v1/auth/csrf"]: [csrf()],
    });
    await shown("Challenge 3");
    clickStart();
    await waitFor(() => expect(within(rowOf("Challenge 3")).getByText("Being prepared")).toBeInTheDocument());
    expect(count(fake, AGGREGATE)).toBe(2);
  });

  test("two start intents carry two keys, and a repeat of one that got no answer the same key", async () => {
    const { fake } = await mount({
      [AGGREGATE]: [served(dashboard({ challenges: [startable()] }))],
      [START("c3")]: [answer.reject(), answer.problem(409, "challenge_not_offered"), answer.problem(409, "challenge_not_offered")],
      ["GET /api/v1/auth/csrf"]: [csrf()],
    });
    await shown("Challenge 3");
    const keys = () => fake.requests.filter((r) => r.method === "POST" && r.url.endsWith("/start")).map((r) => r.headers["idempotency-key"]);
    clickStart();
    await waitFor(() => expect(keys()).toHaveLength(1));
    await settle();
    await waitFor(() => expect(screen.getByRole("button", { name: "Start" })).toBeEnabled());
    clickStart();
    await waitFor(() => expect(keys()).toHaveLength(2));
    await settle();
    await waitFor(() => expect(screen.getByRole("button", { name: "Start" })).toBeEnabled());
    clickStart();
    await waitFor(() => expect(keys()).toHaveLength(3));
    const [first, second, third] = keys();
    expect(second).toBe(first);
    expect(third).not.toBe(first);
    expect(first).toMatch(/^[A-Za-z0-9._~-]{1,255}$/);
  });

  test.each([
    ["run_not_running", { run_status: "paused" }, "The event is paused right now. The list was reloaded."],
    ["team_occupied", { challenge_id: "c1", challenge_state: "active" }, "Your team is already working on «Challenge 1» (active). The list was reloaded."],
    ["challenge_not_offered", {}, "This challenge cannot be started now. The list was reloaded."],
  ])("a start refused %s is shown from its code and members, after one re-read, until the person's next action", async (code, members, message) => {
    const reread = dashboard({ challenges: [entry(1, "active"), entry(3, "startable", { offered: false })] });
    const { fake } = await mount({
      [AGGREGATE]: [served(dashboard({ challenges: [entry(1, "active"), startable()] })), served(reread)],
      [START("c3")]: [answer.problem(409, code, members)],
      ["GET /api/v1/auth/csrf"]: [csrf()],
    });
    await shown("Challenge 3");
    clickStart();
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(message));
    await waitFor(() => expect(count(fake, AGGREGATE)).toBe(2));
    await settle();
    expect(within(rowOf("Challenge 3")).queryByRole("button", { name: "Start" })).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(count(fake, AGGREGATE)).toBe(3));
    await waitFor(() => expect(screen.queryByText(message)).toBeNull());
  });
});
