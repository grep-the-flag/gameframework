import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, sent, type Answer } from "../../test/fetch";
import { CSRF, LOGIN, LOGOUT, PASSWORD, SESSION, count, live, loadApp, location, ok, restricted, settle, signedOut } from "../../test/shell";

// The forced change (Task 15 Step 4; Q20, Q33, PLAN-021, PLAN-037, PLAN-069, PLAN-071; ADR-0007,
// "Onboarding, initial password and OTP"). Each test drives the shipped app as a person does.

const GENERIC = "That did not work. Please try again.";
const PRE = answer.csrf("pre-token", null);
const PLAYER = restricted("u-a", { role: "player", is_captain: false });
const CAPTAIN = restricted("u-a", { role: "player", is_captain: true });
const STAFF = live("s-1", { role: "admin", team_id: null, must_change_password: true });
type Routes = Record<string, Answer[]>;

// A person who signs in with `typed-secret` and lands on the forced change by the login's one
// session read: the password typed at login is held by the running page.
async function viaLogin(session: Answer, extra: Routes = {}, userId = "u-a") {
  const loaded = await loadApp(
    { [SESSION]: [signedOut, session], [CSRF]: [PRE, answer.csrf("tok", userId)], [LOGIN]: [ok], ...extra },
    { path: "/login" },
  );
  await screen.findByRole("heading", { name: "Sign in" });
  fireEvent.change(screen.getByLabelText("Username"), { target: { value: "anna" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "typed-secret" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  await screen.findByRole("heading", { name: "Set a new password" });
  return loaded;
}

// The form reached by a reload: nothing is held.
async function reloaded(session: Answer, extra: Routes = {}, userId = "u-a") {
  const loaded = await loadApp({ [SESSION]: [session], [CSRF]: [answer.csrf("tok", userId)], ...extra }, { path: "/password" });
  await screen.findByRole("heading", { name: "Set a new password" });
  return loaded;
}

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () => fireEvent.click(screen.getByRole("button", { name: "Save password" }));
const body = (fake: { requests: Parameters<typeof sent>[0]["requests"] }, index = 0) =>
  JSON.parse(sent(fake as Parameters<typeof sent>[0], PASSWORD)[index].body ?? "null") as Record<string, unknown>;

describe("who is asked for the access code, from the session's own fields", () => {
  test("a player is asked for the code", async () => {
    await reloaded(PLAYER);
    expect(screen.getByLabelText("Access code")).toBeInTheDocument();
  });

  test("a captain is not", async () => {
    await reloaded(CAPTAIN);
    expect(screen.queryByLabelText("Access code")).toBeNull();
  });

  test("a member of staff is not", async () => {
    await reloaded(STAFF, {}, "s-1");
    expect(screen.queryByLabelText("Access code")).toBeNull();
  });

  test("the screen reads the session when it is shown, and again after a refusal", async () => {
    const { fake } = await reloaded(CAPTAIN, { [PASSWORD]: [answer.problem(500, "internal_error")] });
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    type("Current password", "x");
    type("New password", "y");
    save();
    await screen.findByRole("alert");
    await waitFor(() => expect(count(fake, SESSION)).toBe(3));
  });

  test("a captaincy that moved while the form was open decides whether the code is asked for", async () => {
    await viaLogin(PLAYER, {
      [SESSION]: [signedOut, PLAYER, PLAYER, CAPTAIN, live()],
      [PASSWORD]: [answer.problem(403, "otp_invalid"), ok],
    });
    type("Access code", "ABCDEFGH");
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(screen.queryByLabelText("Access code")).toBeNull());
    // The refusal and the typed code are gone, and the next try sends the held password, no code.
    expect(screen.queryByRole("alert")).toBeNull();
    save();
    await waitFor(() => expect(location()).toBe("/"));
  });

  test("the captain's try after the move carries the held password and no code", async () => {
    const { fake } = await viaLogin(PLAYER, {
      [SESSION]: [signedOut, PLAYER, PLAYER, CAPTAIN],
      [PASSWORD]: [answer.problem(403, "otp_invalid"), ok],
    });
    type("Access code", "ABCDEFGH");
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(screen.queryByLabelText("Access code")).toBeNull());
    save();
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(2));
    expect(body(fake, 1)).toEqual({ old_password: "typed-secret", new_password: "a-new-secret" });
  });
});

describe("the password typed at login (Q20, PLAN-071)", () => {
  test("reaches the form from the running page alone: no current-password field, and it is what is sent", async () => {
    const { fake } = await viaLogin(CAPTAIN, { [PASSWORD]: [ok] });
    expect(screen.queryByLabelText("Current password")).toBeNull();
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    expect(body(fake)).toEqual({ old_password: "typed-secret", new_password: "a-new-secret" });
  });

  test("after a reload the form asks for the current password", async () => {
    const { fake } = await reloaded(CAPTAIN, { [PASSWORD]: [ok] });
    type("Current password", "from-the-person");
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    expect(body(fake)).toEqual({ old_password: "from-the-person", new_password: "a-new-secret" });
  });

  test("a refused login leaves nothing held: the form reached by the read that follows asks, and never sends what the login typed", async () => {
    const { fake } = await loadApp(
      {
        [SESSION]: [signedOut, CAPTAIN],
        [CSRF]: [PRE, answer.csrf("tok", "u-a")],
        [LOGIN]: [answer.problem(403, "csrf_token_invalid")],
        [PASSWORD]: [ok],
      },
      { path: "/login" },
    );
    await screen.findByRole("heading", { name: "Sign in" });
    type("Username", "anna");
    type("Password", "typed-secret");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByRole("heading", { name: "Set a new password" });
    type("Current password", "from-the-person");
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    expect(body(fake).old_password).toBe("from-the-person");
    expect(sent(fake, PASSWORD).map((request) => request.body).join()).not.toContain("typed-secret");
  });

  test("a wrong code keeps the session, the form and the held password, and the next try sends it again (PLAN-037)", async () => {
    const { fake } = await viaLogin(PLAYER, { [PASSWORD]: [answer.problem(403, "otp_invalid"), ok] });
    type("Access code", "WRONGCOD");
    type("New password", "a-new-secret");
    save();
    await screen.findByText("This access code is wrong, expired or already used.");
    expect(screen.getByRole("heading", { name: "Set a new password" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Current password")).toBeNull();
    type("Access code", "RIGHTCOD");
    save();
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(2));
    expect(body(fake, 0).old_password).toBe("typed-secret");
    expect(body(fake, 1)).toEqual({ old_password: "typed-secret", otp: "RIGHTCOD", new_password: "a-new-secret" });
  });
});

describe("the screen offers no way out", () => {
  test("it says that the session ends by itself, and shows no account menu", async () => {
    await reloaded(CAPTAIN);
    expect(screen.getByText(/the session ends by itself/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Account/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Log out" })).toBeNull();
  });
});

describe("after the change, answered with success (Q33 point 5, PLAN-069)", () => {
  test.each([
    ["a captain", CAPTAIN, "u-a", "/"],
    ["a player", PLAYER, "u-a", "/"],
    ["a member of staff", STAFF, "s-1", "/staff"],
  ])("no token is fetched at once and one session read decides the landing: %s", async (_name, session, userId, place) => {
    const next = place === "/staff" ? live("s-1", { role: "admin", team_id: null }) : live(userId);
    const { fake } = await viaLogin(session, { [SESSION]: [signedOut, session, session, next], [PASSWORD]: [ok] }, userId);
    if (session === PLAYER) type("Access code", "ABCDEFGH");
    type("New password", "a-new-secret");
    const tokens = count(fake, CSRF);
    const reads = count(fake, SESSION);
    save();
    await waitFor(() => expect(location()).toBe(place));
    expect(count(fake, SESSION)).toBe(reads + 1);
    // The change fetched its own token before it was sent; nothing fetched another after it.
    expect(count(fake, CSRF)).toBe(tokens + 1);
    expect(count(fake, PASSWORD)).toBe(1);
  });

  test("a change is not sent again when the next mutating request's token fetch is refused or left without an answer", async () => {
    const { fake } = await viaLogin(CAPTAIN, {
      [SESSION]: [signedOut, CAPTAIN, CAPTAIN, live()],
      [CSRF]: [PRE, answer.csrf("tok", "u-a"), answer.reject()],
      [PASSWORD]: [ok],
      [LOGOUT]: [ok],
    });
    type("New password", "a-new-secret");
    save();
    await waitFor(() => expect(location()).toBe("/"));
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(GENERIC);
    expect(count(fake, PASSWORD)).toBe(1);
    expect(count(fake, LOGOUT)).toBe(0);
  });
});

describe("each refusal of the change, from its code", () => {
  async function refused(problem: Answer, session: Answer = PLAYER) {
    await viaLogin(session, { [PASSWORD]: [problem] });
    if (session === PLAYER) type("Access code", "ABCDEFGH");
    type("New password", "a-new-secret");
    save();
  }

  test("otp_invalid: at the code, the field marked", async () => {
    await refused(answer.problem(403, "otp_invalid"));
    await screen.findByText("This access code is wrong, expired or already used.");
    expect(screen.getByLabelText("Access code")).toBeInvalid();
  });

  test("invalid_credentials: at the current password, once the form asks for it", async () => {
    await reloaded(CAPTAIN, { [PASSWORD]: [answer.problem(401, "invalid_credentials")] });
    type("Current password", "wrong");
    type("New password", "a-new-secret");
    save();
    await screen.findByText("The current password is wrong.");
    expect(screen.getByLabelText("Current password")).toBeInvalid();
  });

  test("request_invalid: each field it names is marked with one generic text, and no message of the server's shows", async () => {
    await refused(
      answer.problem(422, "request_invalid", {
        fields: [
          { field: "body.new_password", message: "FIELD-PROSE" },
          { field: "body.otp", message: "FIELD-PROSE" },
        ],
      }),
    );
    await waitFor(() => expect(screen.getAllByText("This input is not accepted.")).toHaveLength(2));
    expect(screen.getByLabelText("New password")).toBeInvalid();
    expect(screen.getByLabelText("Access code")).toBeInvalid();
    expect(document.body.textContent).not.toContain("FIELD-PROSE");
  });

  test("source_blocked on the code submission: what is left of the block", async () => {
    await refused(answer.problem(429, "source_blocked", {}, { "Retry-After": "252" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many attempts with the access code. Try again in 4 min 12 s.");
  });

  test("any other code: the generic message with the request id", async () => {
    await refused(answer.problem(500, "internal_error"));
    expect(await screen.findByRole("alert")).toHaveTextContent(`${GENERIC}Request ID req-internal_error`);
  });

  test("a client-made code: the generic message without a request id", async () => {
    await viaLogin(CAPTAIN, { [CSRF]: [PRE, answer.reject()], [PASSWORD]: [ok] });
    type("New password", "a-new-secret");
    save();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(GENERIC);
    expect(alert).not.toHaveTextContent("Request ID");
  });

  test("the control is disabled and labelled busy while the request is in flight", async () => {
    const held = answer.deferred();
    await viaLogin(CAPTAIN, { [PASSWORD]: [held.answer] });
    type("New password", "a-new-secret");
    save();
    expect(await screen.findByRole("button", { name: "Saving …" })).toBeDisabled();
    await settle();
  });
});
