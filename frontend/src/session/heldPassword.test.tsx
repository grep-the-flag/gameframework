import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, sent, type Answer } from "../test/fetch";
import { AGGREGATE, CSRF, LOGIN, PASSWORD, SESSION, ask, asking, count, live, loadApp, loadShell, location, ok, restricted, settle, signedOut } from "../test/shell";

// The password typed at login (Q20, PLAN-037, PLAN-071; PLAN-T15-002, 011, 012): held in module
// state of the running page, settled by the first session read after a login. A live restricted
// read binds it to that read's user; any other outcome drops it. A bound one is dropped when the
// change has succeeded, when a later read shows another user or no session, and a refused login
// drops it at once. It is written nowhere.

const PRE = answer.csrf("pre-token", null);
const A = restricted("u-a", { role: "player", is_captain: true });
const B = restricted("u-b", { role: "player", is_captain: true });
type Routes = Record<string, Answer[]>;

async function signIn(routes: Routes, password = "typed-secret") {
  const loaded = await loadApp({ [CSRF]: [PRE, answer.csrf("tok", "u-a"), answer.csrf("tok-b", "u-b")], [LOGIN]: [ok], [AGGREGATE]: [ok], ...routes }, { path: "/login", ...asking });
  await screen.findByRole("heading", { name: "Sign in" });
  fireEvent.change(screen.getByLabelText("Username"), { target: { value: "anna" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: password } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  return loaded;
}

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const bodies = (fake: Parameters<typeof sent>[0]) => sent(fake, PASSWORD).map((request) => request.body ?? "");

describe("the first read after a login settles the held password", () => {
  test("a live restricted read binds it: the form asks for no current password and sends the held one", async () => {
    const { fake } = await signIn({ [SESSION]: [signedOut, A], [PASSWORD]: [ok] });
    await screen.findByRole("heading", { name: "Set a new password" });
    expect(screen.queryByLabelText("Current password")).toBeNull();
    type("New password", "a-new");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    expect(JSON.parse(bodies(fake)[0])).toEqual({ old_password: "typed-secret", new_password: "a-new" });
  });

  test("a full session on that read drops it: a later restricted session asks for the current password", async () => {
    const { client } = await signIn({ [SESSION]: [signedOut, live(), A] });
    await waitFor(() => expect(location()).toBe("/"));
    await client.request("GET", "/dashboard/player");
    await screen.findByRole("heading", { name: "Set a new password" });
    expect(screen.getByLabelText("Current password")).toBeInTheDocument();
  });

  test("no answer on that read drops it: after trying again the form asks for the current password", async () => {
    await signIn({ [SESSION]: [signedOut, answer.reject(), A] });
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByRole("heading", { name: "Set a new password" });
    expect(screen.getByLabelText("Current password")).toBeInTheDocument();
  });

  test("a session code on that read drops it: a later restricted session asks for the current password", async () => {
    await signIn({ [SESSION]: [signedOut, signedOut, A] });
    await settle();
    // Signed out, an aggregate answer starts no read (PLAN-T16-002): the owner is asked for one.
    act(() => ask());
    await waitFor(() => expect(location()).toBe("/password"));
    expect(screen.getByLabelText("Current password")).toBeInTheDocument();
  });
});

describe("a bound password is dropped", () => {
  test("when a later read shows another user: the form of that user asks, and never sends the login's", async () => {
    // The token the change fetches names B: a token for A would be refused at dispatch.
    const { fake, client } = await signIn({
      [SESSION]: [signedOut, A, A, B],
      [CSRF]: [PRE, answer.csrf("tok-b", "u-b")],
      [PASSWORD]: [ok],
    });
    await screen.findByRole("heading", { name: "Set a new password" });
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(screen.getByLabelText("Current password")).toBeInTheDocument());
    await settle();
    type("Current password", "b-current");
    type("New password", "b-new");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    expect(JSON.parse(bodies(fake)[0])).toEqual({ old_password: "b-current", new_password: "b-new" });
    expect(bodies(fake).join()).not.toContain("typed-secret");
  });

  test("when a later read shows no session: a session that comes back restricted asks for the current password", async () => {
    const { client } = await signIn({ [SESSION]: [signedOut, A, A, signedOut, A] });
    await screen.findByRole("heading", { name: "Set a new password" });
    await client.request("GET", "/dashboard/player");
    await screen.findByRole("heading", { name: "Sign in" });
    act(() => ask());
    await screen.findByRole("heading", { name: "Set a new password" });
    expect(screen.getByLabelText("Current password")).toBeInTheDocument();
  });

  test("when the change has succeeded: a restricted session after it asks for the current password", async () => {
    const { client } = await signIn({ [SESSION]: [signedOut, A, A, live(), A], [PASSWORD]: [ok] });
    await screen.findByRole("heading", { name: "Set a new password" });
    type("New password", "a-new");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    await waitFor(() => expect(location()).toBe("/"));
    await client.request("GET", "/dashboard/player");
    await screen.findByRole("heading", { name: "Set a new password" });
    expect(screen.getByLabelText("Current password")).toBeInTheDocument();
  });
});

// Two ways to sign in on one page, as a form left while its login is pending and mounted again
// is: the screens' own form holds back a second submit only while it stays mounted.
async function twoLogins(routes: Routes) {
  const refused: string[] = [];
  const loaded = await loadShell(
    { [CSRF]: [PRE, answer.csrf("tok", "u-a")], [AGGREGATE]: [ok], ...routes },
    {
      path: "/login",
      screens: ({ session, shipped }) => {
        function TwoLogins() {
          const { login } = session.useSession();
          const signInAs = (name: string) =>
            void login(name, `${name}-secret`).catch((error: unknown) => {
              refused.push((error as { code: string }).code);
            });
          return (
            <>
              <button onClick={() => signInAs("anna")}>Anna</button>
              <button onClick={() => signInAs("ben")}>Ben</button>
            </>
          );
        }
        // The guard calls a screen as a function, so the hooks need an element of their own.
        return { ...shipped.SCREENS, "/login": () => <TwoLogins /> };
      },
    },
  );
  return { ...loaded, refused };
}

describe("one login at a time (M4 Task 15, CODE-001)", () => {
  test("a second login while one is pending is not sent, and the first's password is the one held", async () => {
    const first = answer.deferred();
    const { fake, refused } = await twoLogins({ [SESSION]: [signedOut, A], [LOGIN]: [first.answer, ok], [PASSWORD]: [ok] });
    fireEvent.click(await screen.findByRole("button", { name: "Anna" }));
    await waitFor(() => expect(count(fake, LOGIN)).toBe(1));
    fireEvent.click(screen.getByRole("button", { name: "Ben" }));
    await settle();
    first.resolve(ok());
    await settle();
    await screen.findByRole("heading", { name: "Set a new password" });
    type("New password", "a-new");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    expect.soft(count(fake, LOGIN)).toBe(1);
    expect.soft(refused).toEqual(["session_held"]);
    expect(JSON.parse(bodies(fake)[0])).toEqual({ old_password: "anna-secret", new_password: "a-new" });
  });

  test("once the pending login is answered, a refusal included, the next one is sent", async () => {
    const { fake, refused } = await twoLogins({ [SESSION]: [signedOut], [LOGIN]: [answer.problem(401, "invalid_credentials"), ok] });
    fireEvent.click(await screen.findByRole("button", { name: "Anna" }));
    await waitFor(() => expect(refused).toEqual(["invalid_credentials"]));
    fireEvent.click(screen.getByRole("button", { name: "Ben" }));
    await waitFor(() => expect(count(fake, LOGIN)).toBe(2));
  });
});

describe("the held password is written nowhere (Global Constraints)", () => {
  test("not into storage, the address or the history, through a login and a change", async () => {
    const { fake } = await signIn({ [SESSION]: [signedOut, A], [PASSWORD]: [ok] }, "typed-secret");
    await screen.findByRole("heading", { name: "Set a new password" });
    type("New password", "a-new-secret");
    fireEvent.click(screen.getByRole("button", { name: "Save password" }));
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    const kept = [JSON.stringify({ ...localStorage }), JSON.stringify({ ...sessionStorage }), window.location.href, JSON.stringify(window.history.state)].join();
    expect(kept).not.toMatch(/typed-secret|a-new-secret/);
  });

  test("the app never reads or writes document.cookie", async () => {
    const descriptor = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
    let touched = 0;
    Object.defineProperty(Document.prototype, "cookie", {
      configurable: true,
      get() {
        touched += 1;
        return descriptor?.get?.call(this) as string;
      },
      set(value: string) {
        touched += 1;
        descriptor?.set?.call(this, value);
      },
    });
    try {
      const { fake } = await signIn({ [SESSION]: [signedOut, A], [PASSWORD]: [ok] });
      await screen.findByRole("heading", { name: "Set a new password" });
      type("New password", "a-new-secret");
      fireEvent.click(screen.getByRole("button", { name: "Save password" }));
      await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
      expect(touched).toBe(0);
    } finally {
      if (descriptor !== undefined) Object.defineProperty(Document.prototype, "cookie", descriptor);
    }
  });
});
