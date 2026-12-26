import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, sent } from "../../test/fetch";
import { CSRF, LOGIN, LOGOUT, SESSION, count, live, loadApp, location, ok, quietFor, restricted, settle, signedOut, staff } from "../../test/shell";

// The login's answers (Task 15 Step 2; api-surface.md §2.2; Q8, Q33 points 4 and 5, PLAN-059,
// PLAN-069). Each test drives the shipped app as a person does: the form, the owner, the guard.

const GENERIC = "That did not work. Please try again.";
const PRE = answer.csrf("pre-token", null);

async function open(routes: Parameters<typeof loadApp>[0] = {}) {
  const loaded = await loadApp({ [SESSION]: [signedOut], [CSRF]: [PRE], ...routes }, { path: "/login" });
  await screen.findByRole("heading", { name: "Sign in" });
  return loaded;
}

function signIn(username = "anna", password = "typed-secret") {
  fireEvent.change(screen.getByLabelText("Username"), { target: { value: username } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: password } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

describe("each refusal of the login, from its code", () => {
  test("invalid_credentials: the wrong-credentials line", async () => {
    await open({ [LOGIN]: [answer.problem(401, "invalid_credentials")] });
    signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent("Username or password is wrong.");
  });

  test("activation_required: the line that sends the player to a captain or an admin", async () => {
    await open({ [LOGIN]: [answer.problem(409, "activation_required")] });
    signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Your account is not activated yet. Ask your captain or an admin for an access code.",
    );
  });

  test("account_deactivated: the deactivated line", async () => {
    await open({ [LOGIN]: [answer.problem(409, "account_deactivated")] });
    signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent("This account has been deactivated.");
  });

  test("source_blocked: what is left of the block, from Retry-After", async () => {
    await open({ [LOGIN]: [answer.problem(429, "source_blocked", {}, { "Retry-After": "252" })] });
    signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent("Too many attempts from this address. Try again in 4 min 12 s.");
  });

  test("source_blocked with less than a minute left says seconds alone", async () => {
    await open({ [LOGIN]: [answer.problem(429, "source_blocked", {}, { "Retry-After": "45" })] });
    signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again in 45 s.");
  });

  test("a code the map sends to the generic message shows it with the request id", async () => {
    await open({ [LOGIN]: [answer.problem(500, "internal_error")] });
    signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent(`${GENERIC}Request ID req-internal_error`);
  });

  test("nothing but the generic message shows for such a code: not the detail, not a field's message", async () => {
    await open({
      [LOGIN]: [answer.problem(500, "internal_error", { detail: "DETAIL-PROSE", fields: [{ field: "body.username", message: "FIELD-PROSE" }] })],
    });
    signIn();
    await screen.findByRole("alert");
    expect(document.body.textContent).not.toMatch(/DETAIL-PROSE|FIELD-PROSE/);
  });

  test("a client-made code, the request left without an answer, shows the generic message without a request id", async () => {
    await open({ [LOGIN]: [answer.reject()] });
    signIn();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(GENERIC);
    expect(alert).not.toHaveTextContent("Request ID");
  });

  test("the fields stay with a refusal", async () => {
    await open({ [LOGIN]: [answer.problem(401, "invalid_credentials")] });
    signIn("anna", "typed-secret");
    await screen.findByRole("alert");
    expect(screen.getByLabelText("Username")).toHaveValue("anna");
    expect(screen.getByLabelText("Password")).toHaveValue("typed-secret");
  });

  test("while the request is in flight the control is disabled and labelled busy", async () => {
    const held = answer.deferred();
    await open({ [LOGIN]: [held.answer] });
    signIn();
    expect(await screen.findByRole("button", { name: "Signing in …" })).toBeDisabled();
  });
});

describe("the session's end is said for session_invalid alone (RULING-004)", () => {
  test("session_invalid: one line above the form", async () => {
    await loadApp({ [SESSION]: [answer.problem(401, "session_invalid")] }, { path: "/login" });
    expect(await screen.findByText("Your session has ended. Please sign in again.")).toBeInTheDocument();
  });

  test.each(["session_required", "session_cookie_ambiguous"])("%s: the plain form, with no such line", async (code) => {
    await loadApp({ [SESSION]: [answer.problem(401, code)] }, { path: "/login" });
    await screen.findByRole("heading", { name: "Sign in" });
    expect(screen.queryByText("Your session has ended. Please sign in again.")).toBeNull();
  });

  test("a deliberate log out shows the plain form, not the line", async () => {
    await loadApp({ [SESSION]: [live()], [CSRF]: [answer.csrf("t", "u-a")], [LOGOUT]: [ok] });
    await waitFor(() => expect(location()).toBe("/"));
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    await screen.findByRole("heading", { name: "Sign in" });
    expect(screen.queryByText("Your session has ended. Please sign in again.")).toBeNull();
  });
});

describe("a login refused csrf_token_invalid, retried once and refused again (Q33 point 4, PLAN-059)", () => {
  const REFUSED = answer.problem(403, "csrf_token_invalid");

  // The initial read, then the one that follows the refused login. The forced change reads the
  // session again when it is shown (Step 4, Q33 point 2), so a restricted landing counts that read
  // too: three in all, and no other.
  test.each([
    ["a participant's live session lands on the page", live(), "/", 2],
    ["a restricted session lands on /password", restricted(), "/password", 3],
    ["a member of staff's live session lands on /staff", staff(), "/staff", 2],
  ])("exactly one session read follows, and %s", async (_name, session, place, reads) => {
    const { fake } = await open({ [LOGIN]: [REFUSED], [SESSION]: [signedOut, session] });
    signIn();
    await waitFor(() => expect(location()).toBe(place));
    await settle();
    expect(count(fake, SESSION)).toBe(reads);
    expect(count(fake, LOGIN)).toBe(2);
  });

  test("a session code on that read ends the chain on the form, with nothing sent again by itself", async () => {
    const { fake } = await open({ [LOGIN]: [REFUSED], [SESSION]: [signedOut, signedOut] });
    signIn();
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await settle();
    const before = fake.requests.length;
    await quietFor();
    expect(fake.requests.length).toBe(before);
    expect(location()).toBe("/login");
  });
});

describe("a login answered with success (Q33 point 5, PLAN-069)", () => {
  test("is followed by one session read and no token fetch, and that read decides the landing", async () => {
    const { fake } = await open({ [LOGIN]: [ok], [SESSION]: [signedOut, restricted()] });
    signIn();
    await waitFor(() => expect(location()).toBe("/password"));
    await settle();
    // The initial read, the one that follows the login, and the forced change's own on being shown.
    expect(count(fake, SESSION)).toBe(3);
    expect(count(fake, CSRF)).toBe(1);
    expect(count(fake, LOGIN)).toBe(1);
  });

  test("a landing that shows no screen of its own read counts exactly one session read after the login", async () => {
    const { fake } = await open({ [LOGIN]: [ok], [SESSION]: [signedOut, live()] });
    signIn();
    await waitFor(() => expect(location()).toBe("/"));
    await settle();
    expect(count(fake, SESSION)).toBe(2);
    expect(count(fake, CSRF)).toBe(1);
  });

  test("the login is never sent again when the next mutating request's token fetch is refused", async () => {
    const { fake } = await open({
      [LOGIN]: [ok],
      [SESSION]: [signedOut, live()],
      [CSRF]: [PRE, answer.problem(503, "internal_error")],
      [LOGOUT]: [ok],
    });
    signIn();
    await waitFor(() => expect(location()).toBe("/"));
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    await waitFor(() => expect(count(fake, CSRF)).toBe(2));
    await settle();
    expect(count(fake, LOGIN)).toBe(1);
    expect(count(fake, LOGOUT)).toBe(0);
  });

  test("the same when the token fetch is left without an answer: the request fails before it is sent", async () => {
    const { fake } = await open({
      [LOGIN]: [ok],
      [SESSION]: [signedOut, live()],
      [CSRF]: [PRE, answer.reject()],
      [LOGOUT]: [ok],
    });
    signIn();
    await waitFor(() => expect(location()).toBe("/"));
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Log out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(GENERIC);
    expect(sent(fake, LOGOUT)).toHaveLength(0);
    expect(count(fake, LOGIN)).toBe(1);
  });
});

// A login answered with success whose deciding read finds no session leaves the form standing, and
// whoever sits at the browser next finds no password in it (M4 Task 15, CODE-015).
describe("a successful login whose read finds no session", () => {
  test.each(["session_required", "session_invalid", "session_cookie_ambiguous"])("%s: the password has left the form, and is not sent again", async (code) => {
    const { fake } = await open({ [SESSION]: [signedOut, answer.problem(401, code)], [LOGIN]: [ok] });
    signIn("anna", "first-persons-secret");
    await waitFor(() => expect(count(fake, SESSION)).toBe(2));
    await act(settle);
    // Lengths and a boolean alone, so a failure prints no password.
    expect(screen.getByLabelText<HTMLInputElement>("Password").value.length).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(count(fake, LOGIN)).toBe(2));
    expect(String(sent(fake, LOGIN)[1].body).includes("first-persons-secret")).toBe(false);
  });
});

describe("who sees the form", () => {
  test("a live session is sent to its landing and never sees the sign-in form", async () => {
    await loadApp({ [SESSION]: [live()] }, { path: "/login" });
    await waitFor(() => expect(location()).toBe("/"));
    expect(screen.queryByRole("heading", { name: "Sign in" })).toBeNull();
  });
});
