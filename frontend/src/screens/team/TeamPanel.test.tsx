import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer } from "../../test/fetch";
import { AGGREGATE } from "../../test/play";
import { count, live, settle } from "../../test/shell";
import {
  ANNA,
  CAPTAIN,
  ERASED,
  RETO,
  SANDRA,
  captain,
  member,
  mountCaptain,
  panel,
  rowOf,
  shownPanel,
  teamOf,
  withTeam,
  type Member,
  type Team,
} from "../../test/team";

const SESSION = "GET /api/v1/auth/session";
const rename = () => within(panel()).queryByRole("button", { name: "Rename team" });
const issueFor = (name: string) => within(rowOf(name)).queryByRole("button", { name: "Issue access code" });
const actions = () => within(panel()).queryAllByRole("button");

async function show(team: Team = teamOf(), session = captain()) {
  const mounted = await mountCaptain({ [SESSION]: [session], [AGGREGATE]: [withTeam(team)] });
  await shownPanel();
  // The session read the aggregate's answer brings has landed.
  await settle();
  return mounted;
}

describe("the team block (inventory #41–43)", () => {
  test("the served name and each member as the roster has them", async () => {
    await show(teamOf([CAPTAIN, ANNA, RETO]));
    expect(within(panel()).getByText("Hornusser")).toBeInTheDocument();
    expect(rowOf("Res Müller")).toHaveTextContent("res.mueller");
    expect(within(rowOf("Res Müller")).getByText("Captain")).toBeInTheDocument();
    expect(within(rowOf("Res Müller")).getByText("Activated")).toBeInTheDocument();
    expect(within(rowOf("Anna Meier")).queryByText("Captain")).toBeNull();
    expect(within(rowOf("Anna Meier")).getByText("Activated")).toBeInTheDocument();
    expect(within(rowOf("Reto Keller")).getByText("Not activated")).toBeInTheDocument();
  });

  test("a member without a display name is shown by the username, once", async () => {
    await show(teamOf([CAPTAIN, member("u-m", { display_name: null, username: "reto.keller" })]));
    expect(within(rowOf("reto.keller")).getAllByText("reto.keller")).toHaveLength(1);
  });

  test.each([false, true])("an erased member shows as a deleted user with no action (activated: %s)", async (activated) => {
    await show(teamOf([CAPTAIN, RETO, { ...ERASED, activated }]));
    const row = rowOf("Deleted user");
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).not.toHaveTextContent("u-g");
  });

  test("names that look like markup are text", async () => {
    const markup = "<img src=x onerror=alert(1)>";
    await show(teamOf([CAPTAIN, member("u-m", { display_name: "<u>Reto</u>", username: markup })], { name: "<em>Horn</em>" }));
    expect(within(panel()).getByText("<em>Horn</em>")).toBeInTheDocument();
    expect(within(panel()).getByText("<u>Reto</u>")).toBeInTheDocument();
    expect(within(panel()).getByText(markup)).toBeInTheDocument();
    expect(panel().querySelector("img, u, em")).toBeNull();
  });
});

describe("the captain's two actions", () => {
  test("the rename, and a code for each member who is neither activated nor the captain", async () => {
    await show(teamOf([CAPTAIN, ANNA, RETO, SANDRA]));
    expect(rename()).toBeInTheDocument();
    expect(issueFor("Reto Keller")).toBeInTheDocument();
    expect(issueFor("Sandra Frei")).toBeInTheDocument();
    expect(issueFor("Anna Meier")).toBeNull();
    expect(issueFor("Res Müller")).toBeNull();
  });

  test("a captain who has not activated is offered no code for themselves", async () => {
    await show(teamOf([{ ...CAPTAIN, activated: false }, RETO]));
    expect(issueFor("Res Müller")).toBeNull();
    expect(issueFor("Reto Keller")).toBeInTheDocument();
  });

  test("a player is offered neither", async () => {
    await show(teamOf([{ ...CAPTAIN, is_captain: false }, member("u-c", { is_captain: true }), RETO]), live("u-a"));
    expect(actions()).toHaveLength(0);
  });

  const nobody: [string, Member[]][] = [
    ["a team of one", [CAPTAIN]],
    ["everybody activated", [CAPTAIN, ANNA]],
    ["only an erased member beside the captain", [CAPTAIN, ERASED]],
  ];
  test.each(nobody)("%s: the rename stays and no code is offered", async (_name, roster) => {
    await show(teamOf(roster));
    expect(rename()).toBeInTheDocument();
    expect(within(panel()).queryByRole("button", { name: "Issue access code" })).toBeNull();
  });

  // The session and the served team are two reads: both have to say it (PLAN-T18-013).
  test.each<[string, Parameters<typeof captain>[0], Member[]]>([
    ["the session says the person is no captain", { is_captain: false }, [CAPTAIN, RETO]],
    ["the session names another team", { team_id: "t-2" }, [CAPTAIN, RETO]],
    ["the roster does not mark the person as captain", {}, [{ ...CAPTAIN, is_captain: false }, RETO]],
  ])("no action where %s", async (_name, session, roster) => {
    await show(teamOf(roster), captain(session));
    expect(actions()).toHaveLength(0);
  });

  test("a captaincy that moves takes the actions and an open dialog with it, and gives back no dialog", async () => {
    const moved = teamOf([{ ...CAPTAIN, is_captain: false }, { ...RETO, is_captain: true, activated: true }]);
    const { fake } = await mountCaptain({
      [SESSION]: [captain(), captain(), captain({ is_captain: false }), captain()],
      [AGGREGATE]: [withTeam(), withTeam(moved), withTeam()],
    });
    await shownPanel();
    fireEvent.click(await screen.findByRole("button", { name: "Rename team" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(rename()).toBeNull());
    expect(actions()).toHaveLength(0);
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => expect(rename()).toBeInTheDocument());
    expect(count(fake, AGGREGATE)).toBeGreaterThanOrEqual(3);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  test("a session naming another team closes an open dialog, though the page keeps the old team", async () => {
    await mountCaptain({
      [SESSION]: [captain(), captain(), captain({ team_id: "t-2" })],
      [AGGREGATE]: [withTeam(), answer.problem(503, "internal_error")],
    });
    fireEvent.click(await screen.findByRole("button", { name: "Rename team" }));
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(within(panel()).getByText("Hornusser")).toBeInTheDocument();
    expect(actions()).toHaveLength(0);
  });
});
