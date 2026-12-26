import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, sent } from "../../test/fetch";
import { AGGREGATE, CSRF, dashboard, served } from "../../test/play";
import { count, live, settle } from "../../test/shell";
import { CAPTAIN, RENAME, RETO, captain, mountCaptain, panel, renamed, shownPanel, teamOf, withTeam } from "../../test/team";

const SESSION = "GET /api/v1/auth/session";
const dialog = () => screen.getByRole("dialog");
const field = () => within(dialog()).getByLabelText("Team name") as HTMLInputElement;
const save = () => within(dialog()).getByRole("button", { name: /^Sav/ });
const bar = () => screen.getByRole("banner");

async function open() {
  fireEvent.click(await screen.findByRole("button", { name: "Rename team" }));
  return screen.findByRole("dialog");
}
function submit(name: string) {
  fireEvent.change(field(), { target: { value: name } });
  fireEvent.click(save());
}
const closed = () => waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

describe("renaming the team (inventory #44)", () => {
  test("the field opens with the served name, and nothing leaves before the person saves", async () => {
    const { fake } = await mountCaptain({ [AGGREGATE]: [withTeam()] });
    await open();
    expect(field().value).toBe("Hornusser");
    fireEvent.change(field(), { target: { value: "Adler" } });
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    await closed();
    await open();
    expect(field().value).toBe("Hornusser");
    expect(count(fake, RENAME())).toBe(0);
  });

  test("the typed name is sent as typed; the panel and the bar show what the route answered", async () => {
    const { fake } = await mountCaptain({
      [AGGREGATE]: [withTeam(), answer.problem(503, "internal_error")],
      [RENAME()]: [renamed("Die Adler")],
    });
    await open();
    submit("  die adler  ");
    await closed();
    expect(JSON.parse(sent(fake, RENAME())[0].body as string)).toEqual({ name: "  die adler  " });
    expect(within(panel()).getByText("Die Adler")).toBeInTheDocument();
    expect(within(bar()).getByText("Die Adler")).toBeInTheDocument();
    expect(screen.queryByText("Hornusser")).toBeNull();
  });

  test("a refusal of the name marks the field, keeps what was typed and reads once", async () => {
    const fields = [{ field: "body.name", message: "Value error" }];
    const { fake } = await mountCaptain({
      [AGGREGATE]: [withTeam()],
      [RENAME()]: [answer.problem(422, "request_invalid", { fields }), renamed("Adler")],
    });
    await open();
    submit("   ");
    await waitFor(() => expect(field()).toHaveAttribute("aria-invalid", "true"));
    expect(within(dialog()).getByText("This input is not accepted.")).toBeInTheDocument();
    expect(within(dialog()).queryByRole("alert")).toBeNull();
    expect(within(dialog()).queryByText("Value error")).toBeNull();
    expect(field().value).toBe("   ");
    await settle();
    expect(count(fake, AGGREGATE)).toBe(2);
    submit("Adler");
    await closed();
  });

  test.each([
    ["run_destroyed", 409, "This event no longer exists."],
    ["object_not_found", 404, "That did not work. Please try again."],
    ["internal_error", 500, "That did not work. Please try again."],
    ["request_invalid", 422, "That did not work. Please try again."],
  ])("%s stands above the form with its request id, and the page reads once", async (code, status, message) => {
    const { fake } = await mountCaptain({ [AGGREGATE]: [withTeam()], [RENAME()]: [answer.problem(status, code)] });
    await open();
    submit("Adler");
    const alert = await within(dialog()).findByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(alert).toHaveTextContent(`Request ID req-${code}`);
    expect(field()).not.toHaveAttribute("aria-invalid");
    await settle();
    expect(count(fake, AGGREGATE)).toBe(2);
    expect(within(panel()).getByText("Hornusser")).toBeInTheDocument();
  });

  test.each([
    ["no answer", answer.reject()],
    ["an answer that is no Problem", answer.text(502, "<html>")],
  ])("%s: the generic message without a request id, and no read", async (_name, result) => {
    const { fake } = await mountCaptain({ [AGGREGATE]: [withTeam()], [RENAME()]: [result] });
    await open();
    submit("Adler");
    const alert = await within(dialog()).findByRole("alert");
    expect(alert).toHaveTextContent("That did not work. Please try again.");
    expect(alert).not.toHaveTextContent("Request ID");
    await settle();
    expect(count(fake, AGGREGATE)).toBe(1);
    expect(count(fake, RENAME())).toBe(1);
  });

  test("a token that cannot be fetched: the generic message, nothing sent and nothing read", async () => {
    const { fake } = await mountCaptain({ [CSRF]: [answer.problem(503, "internal_error")], [AGGREGATE]: [withTeam()] });
    await open();
    submit("Adler");
    expect(await within(dialog()).findByRole("alert")).toHaveTextContent("That did not work. Please try again.");
    await settle();
    expect(count(fake, RENAME())).toBe(0);
    expect(count(fake, AGGREGATE)).toBe(1);
  });

  test("while the request is in flight the button is disabled and busy, in a reopened dialog too", async () => {
    const pending = answer.deferred();
    const after = withTeam(teamOf(undefined, { name: "Adler" }));
    const { fake } = await mountCaptain({ [AGGREGATE]: [withTeam(), after], [RENAME()]: [pending.answer] });
    await open();
    submit("Adler");
    await waitFor(() => expect(save()).toBeDisabled());
    expect(save()).toHaveAttribute("aria-busy", "true");
    expect(save()).toHaveTextContent("Saving …");
    fireEvent.submit(field().closest("form") as HTMLFormElement);
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    await closed();
    await open();
    expect(save()).toBeDisabled();
    pending.resolve(renamed("Adler")());
    await waitFor(() => expect(within(panel()).getByText("Adler")).toBeInTheDocument());
    // The answer to the dialog that was closed does not close the one opened since.
    await settle();
    expect(dialog()).toBeInTheDocument();
    expect(save()).toBeEnabled();
    expect(count(fake, RENAME())).toBe(1);
  });
});

// An answer of an earlier epoch leaves the dialog as it was before the send, the typed name in it,
// and reads nothing (ruled at the section review).
describe("a rename and the session's epoch", () => {
  const ended = answer.problem(401, "session_invalid");

  test("a refusal that raises the hold itself: no message, no retry, no read, and the name stays typed", async () => {
    const { fake } = await mountCaptain({ [AGGREGATE]: [withTeam()], [RENAME()]: [ended] });
    await open();
    submit("Adler");
    // The session read at the mount, the one the aggregate's answer brought, and the hold's.
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
    await settle();
    await waitFor(() => expect(save()).toBeEnabled());
    expect(field().value).toBe("Adler");
    expect(within(dialog()).queryByRole("alert")).toBeNull();
    expect(count(fake, AGGREGATE)).toBe(1);
    expect(count(fake, RENAME())).toBe(1);
  });

  test("an answer held across a session code that returned the same user shows nothing and reads nothing", async () => {
    const late = answer.deferred();
    const { fake, client } = await mountCaptain({ [AGGREGATE]: [withTeam(), ended], [RENAME()]: [late.answer] });
    await open();
    submit("Adler");
    await waitFor(() => expect(count(fake, RENAME())).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await settle();
    late.resolve(renamed("Adler")());
    await waitFor(() => expect(save()).toBeEnabled());
    await settle();
    expect(field().value).toBe("Adler");
    expect(within(panel()).getByText("Hornusser")).toBeInTheDocument();
    expect(count(fake, AGGREGATE)).toBe(2);
  });

  test("while the session is held the button is disabled and nothing is sent", async () => {
    const deciding = answer.deferred();
    const { fake, client } = await mountCaptain({
      [SESSION]: [captain(), captain(), deciding.answer],
      [AGGREGATE]: [withTeam(), ended],
    });
    await open();
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await waitFor(() => expect(save()).toBeDisabled());
    fireEvent.submit(field().closest("form") as HTMLFormElement);
    await settle();
    expect(count(fake, RENAME())).toBe(0);
    deciding.resolve(captain()());
    await waitFor(() => expect(save()).toBeEnabled());
  });

  test("another account: the dialog and the late answer are gone with the first", async () => {
    const late = answer.deferred();
    const theirs = dashboard({ user_id: "u-b", team: teamOf([{ ...CAPTAIN, user_id: "u-b" }, RETO], { name: "Bees" }) });
    const { fake, client } = await mountCaptain({
      [SESSION]: [captain(), captain(), live("u-b", { is_captain: true })],
      [AGGREGATE]: [withTeam(), ended, served(theirs)],
      [RENAME()]: [late.answer],
    });
    await open();
    submit("Adler");
    await waitFor(() => expect(count(fake, RENAME())).toBe(1));
    await client.request("GET", "/dashboard/player").catch(() => undefined);
    await shownPanel();
    await waitFor(() => expect(within(panel()).getByText("Bees")).toBeInTheDocument());
    late.resolve(renamed("Adler")());
    await settle();
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("Adler")).toBeNull();
    expect(within(panel()).getByText("Bees")).toBeInTheDocument();
  });

  test("another team under the same user: the dialog closes and the earlier answer renames nothing", async () => {
    const late = answer.deferred();
    await mountCaptain({
      [SESSION]: [captain(), captain(), captain({ team_id: "t-2" })],
      [AGGREGATE]: [withTeam(), withTeam(teamOf(undefined, { id: "t-2", name: "Zwei" }))],
      [RENAME()]: [late.answer],
    });
    await open();
    submit("Adler");
    window.dispatchEvent(new Event("focus"));
    await closed();
    await waitFor(() => expect(within(panel()).getByText("Zwei")).toBeInTheDocument());
    late.resolve(renamed("Adler")());
    await settle();
    await settle();
    expect(within(panel()).getByText("Zwei")).toBeInTheDocument();
    expect(screen.queryByText("Adler")).toBeNull();
    await open();
    expect(field().value).toBe("Zwei");
  });
});
