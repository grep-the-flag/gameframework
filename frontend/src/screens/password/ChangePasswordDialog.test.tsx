import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, sent, type Answer } from "../../test/fetch";
import { AGGREGATE, CSRF, LOGOUT, PASSWORD, SESSION, count, live, loadApp, location, ok, restricted, settle, staff } from "../../test/shell";

// The voluntary change (Task 15 Steps 4 and 5; Q33 points 3 and 5, PLAN-021, PLAN-069,
// PLAN-T15-016): a dialog from the user menu, for participants and for staff alike, while
// /password stays the restricted session's route alone.

const GENERIC = "That did not work. Please try again.";
type Routes = Record<string, Answer[]>;

async function openDialog(session: Answer = live(), extra: Routes = {}, userId = "u-a") {
  const loaded = await loadApp({ [SESSION]: [session], [CSRF]: [answer.csrf("tok-1", userId), answer.csrf("tok-2", userId)], ...extra });
  await waitFor(() => expect(location()).not.toBe("/login"));
  fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Change password" }));
  const dialog = await screen.findByRole("dialog", { name: "Change password" });
  return { ...loaded, dialog };
}

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () => fireEvent.click(screen.getByRole("button", { name: "Save" }));
const body = (fake: Parameters<typeof sent>[0], index = 0) => JSON.parse(sent(fake, PASSWORD)[index].body ?? "null") as Record<string, unknown>;

describe("opening and leaving the dialog", () => {
  test.each([
    ["a participant", live(), "u-a"],
    ["a member of staff", staff(), "s-1"],
  ])("it opens from the menu for %s", async (_name, session, userId) => {
    const { dialog } = await openDialog(session, {}, userId);
    expect(within(dialog).getByLabelText("Current password")).toBeInTheDocument();
    expect(within(dialog).getByLabelText("New password")).toBeInTheDocument();
  });

  test("its way back closes it with nothing sent", async () => {
    const { fake } = await openDialog();
    type("Current password", "typed-current");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(count(fake, PASSWORD)).toBe(0);
    expect(count(fake, CSRF)).toBe(0);
  });

  test("a restricted session has no menu and so no dialog: /password is its route alone", async () => {
    await loadApp({ [SESSION]: [restricted()] });
    await screen.findByRole("heading", { name: "Set a new password" });
    expect(screen.queryByRole("button", { name: /^Account/ })).toBeNull();
  });
});

describe("each refusal of the voluntary change, from its code", () => {
  test("invalid_credentials: at the current password, the fields kept", async () => {
    await openDialog(live(), { [PASSWORD]: [answer.problem(401, "invalid_credentials")] });
    type("Current password", "wrong");
    type("New password", "a-new-secret");
    save();
    await screen.findByText("The current password is wrong.");
    expect(screen.getByLabelText("Current password")).toBeInvalid();
    expect(screen.getByLabelText("New password")).toHaveValue("a-new-secret");
  });

  test("request_invalid: the field it names is marked with one generic text", async () => {
    await openDialog(live(), { [PASSWORD]: [answer.problem(422, "request_invalid", { fields: [{ field: "body.new_password", message: "FIELD-PROSE" }] })] });
    type("Current password", "c");
    type("New password", "");
    save();
    await screen.findByText("This input is not accepted.");
    expect(screen.getByLabelText("New password")).toBeInvalid();
    expect(document.body.textContent).not.toContain("FIELD-PROSE");
  });

  test("any other code: the generic message with the request id", async () => {
    await openDialog(live(), { [PASSWORD]: [answer.problem(500, "internal_error")] });
    type("Current password", "c");
    type("New password", "n");
    save();
    expect(await screen.findByRole("alert")).toHaveTextContent(`${GENERIC}Request ID req-internal_error`);
  });

  test("a client-made code: the generic message without a request id", async () => {
    await openDialog(live(), { [CSRF]: [answer.reject()] });
    type("Current password", "c");
    type("New password", "n");
    save();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(GENERIC);
    expect(alert).not.toHaveTextContent("Request ID");
  });

  test("the control is disabled and labelled busy while the request is in flight", async () => {
    const held = answer.deferred();
    await openDialog(live(), { [PASSWORD]: [held.answer] });
    type("Current password", "c");
    type("New password", "n");
    save();
    expect(await screen.findByRole("button", { name: "Saving …" })).toBeDisabled();
    await settle();
  });
});

describe("after a voluntary change answered with success (Q33 points 3 and 5)", () => {
  test("the success shows in the dialog where the session read leaves the person on the same route", async () => {
    await openDialog(live(), { [PASSWORD]: [ok] });
    type("Current password", "typed-current");
    type("New password", "a-new-secret");
    save();
    expect(await screen.findByText("Your password has been changed.")).toBeInTheDocument();
  });

  test("the request carried the typed current password, never a held one, and the typed new one", async () => {
    const { fake } = await openDialog(live(), { [PASSWORD]: [ok] });
    type("Current password", "typed-current");
    type("New password", "a-new-secret");
    save();
    await screen.findByText("Your password has been changed.");
    expect(body(fake)).toEqual({ old_password: "typed-current", new_password: "a-new-secret" });
  });

  test("where the read sends the person elsewhere, the landing wins and the dialog is gone", async () => {
    await openDialog(live(), { [SESSION]: [live(), restricted()], [PASSWORD]: [ok] });
    type("Current password", "typed-current");
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(location()).toBe("/password"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("Your password has been changed.")).toBeNull();
  });

  test("the next request runs on a token fetched for the new session", async () => {
    const { fake } = await openDialog(live(), { [PASSWORD]: [ok], [LOGOUT]: [ok] });
    type("Current password", "typed-current");
    type("New password", "a-new-secret");
    save();
    await screen.findByText("Your password has been changed.");
    expect(count(fake, CSRF)).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(fake, LOGOUT)).toBe(1));
    expect(count(fake, CSRF)).toBe(2);
    expect(sent(fake, LOGOUT)[0].headers["x-csrf-token"]).toBe("tok-2");
  });

  test("the change is not sent again when the next request's token fetch is refused", async () => {
    const { fake } = await openDialog(live(), {
      [CSRF]: [answer.csrf("tok-1", "u-a"), answer.problem(503, "internal_error")],
      [PASSWORD]: [ok],
      [LOGOUT]: [ok],
    });
    type("Current password", "typed-current");
    type("New password", "a-new-secret");
    save();
    await screen.findByText("Your password has been changed.");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(GENERIC);
    expect(count(fake, PASSWORD)).toBe(1);
    expect(count(fake, LOGOUT)).toBe(0);
  });
});

// The dialog's fields, refusal, success and answers in flight belong to the user it opened for.
describe("a change of account while the dialog is open (PLAN-T15-016)", () => {
  test("drops the dialog and what was typed in it; a dialog opened afterwards is empty and the new account's", async () => {
    const { client } = await openDialog(live("u-a"), { [SESSION]: [live("u-a"), live("u-b")], [AGGREGATE]: [ok] }, "u-a");
    type("Current password", "typed-by-a");
    type("New password", "typed-by-a-too");
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(screen.getByRole("button", { name: /^Account/ })).toHaveTextContent("name-of-u-b"));
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Change password" }));
    await screen.findByRole("dialog", { name: "Change password" });
    expect(screen.getByLabelText("Current password")).toHaveValue("");
    expect(screen.getByLabelText("New password")).toHaveValue("");
  });
});
