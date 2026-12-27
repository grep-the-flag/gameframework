// The behaviour the polish against the layout source adds (M4 Task 21, rows A1 to A13, L13, L15).
// What only a real browser computes (tokens, type, layout) is asserted by the browser suite,
// whose scan holds every state to WCAG 2.1 AA.
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import indexHtml from "../index.html?raw";
import { answer } from "./test/fetch";
import { AGGREGATE, CSRF, FLAG, START, csrf, dashboard, entry, mount, served } from "./test/play";
import { LOGIN, PASSWORD, PRIVACY, REWARDS, SESSION, live, loadApp, loadShell, restricted, signedOut, staff } from "./test/shell";

const never = () => new Promise<Response>(() => undefined);
const page = (over: Parameters<typeof dashboard>[0] = {}) => served(dashboard({ challenges: [entry(1, "locked")], ...over }));
const headings = () => screen.queryAllByRole("heading", { level: 1 }).map((node) => node.textContent);
const press = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", { name }));
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
// A browser drops the focus of a control it disables; jsdom keeps it, so the test drops it.
const dropFocus = () => (document.activeElement as HTMLElement).blur();
// The person at the control: focused, then pressed.
function operate(control: HTMLElement) {
  control.focus();
  fireEvent.click(control);
}

describe("A1: the page's level-one heading", () => {
  test("the player page's is the event's name in the top bar", async () => {
    await mount({ [AGGREGATE]: [page()] });
    await waitFor(() => expect(headings()).toEqual(["The Event"]));
    expect(within(screen.getByRole("banner")).getByRole("heading", { level: 1 })).toHaveTextContent("The Event");
  });

  test("a session read in flight carries one", async () => {
    await loadShell({ [SESSION]: [never] });
    expect(headings()).toEqual(["Loading"]);
  });

  test("the unanswered state's is its No answer", async () => {
    await loadShell({ [SESSION]: [answer.problem(500, "internal_error")] });
    await waitFor(() => expect(headings()).toEqual(["No answer"]));
  });
});

describe("A10: the document's title is the page's heading and the app's name", () => {
  test.each([
    ["the player page", "/", { [SESSION]: [live()], [AGGREGATE]: [page()] }, "The Event"],
    ["a player page without a team", "/", { [SESSION]: [live()], [AGGREGATE]: [page({ team: null })] }, "Your page"],
    ["the sign-in form", "/login", { [SESSION]: [signedOut] }, "Sign in"],
    ["the privacy page", "/privacy", { [SESSION]: [signedOut], [PRIVACY]: [never] }, "Privacy notice"],
    ["the loot", "/loot", { [SESSION]: [live()], [REWARDS]: [answer.json({ user_id: "u-a", items: [] })] }, "Team loot"],
    ["the staff page", "/staff", { [SESSION]: [staff()] }, "Staff area"],
    ["the forced change", "/password", { [SESSION]: [restricted()] }, "Set a new password"],
  ])("%s", async (_name, path, routes, heading) => {
    await loadShell(routes, { path, screens: ({ shipped }) => shipped.SCREENS });
    await waitFor(() => expect(document.title).toBe(`${heading} · Gameframework`));
  });
});

test("A11: each authored text says which language it is in", async () => {
  const text = { en: "Once upon a time.", de: "Es war einmal." };
  const definition = { name: { en: "The Event", de: "Der Anlass" }, story: text };
  await mount({
    [SESSION]: [live("u-a", { preferred_language: "de" })],
    [AGGREGATE]: [page({ event: { ...dashboard().event, definition }, challenges: [entry(1, "active", { title: { de: "Aufgabe" } })] })],
  });
  expect((await screen.findByText("Es war einmal.")).closest("[lang]:not(html)")).toHaveAttribute("lang", "de");
  expect(screen.getByText("Der Anlass").closest("[lang]:not(html)")).toHaveAttribute("lang", "de");
  expect(screen.getByText("Aufgabe").closest("[lang]:not(html)")).toHaveAttribute("lang", "de");
  expect(screen.getByText("Text of 1").closest("[lang]:not(html)")).toHaveAttribute("lang", "en");
});

test("A12: the mode toggle is named for the mode its pressed state turns on", async () => {
  await loadShell({ [SESSION]: [signedOut] });
  expect(screen.getByRole("button", { name: "Dark mode" })).toHaveAttribute("aria-pressed", "false");
});

test.each([
  ["the forced change", { [SESSION]: [restricted()] }],
  ["the voluntary change", { [SESSION]: [live()] }],
])("A13: %s says its one rule under the new password", async (name, routes) => {
  await loadApp(routes);
  if (name === "the voluntary change") {
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Change password" }));
  }
  expect(await screen.findByLabelText("New password")).toHaveAccessibleDescription("It must differ from your current password.");
});

describe("A9: what happened is announced", () => {
  const said = () => screen.queryAllByRole("status", { hidden: true }).map((node) => node.textContent);

  test("a changed password", async () => {
    await loadApp({ [SESSION]: [live()], [CSRF]: [csrf()], [PASSWORD]: [answer.json({})] });
    fireEvent.click(await screen.findByRole("button", { name: /^Account/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Change password" }));
    expect(said()).toContain("");
    type("Current password", "typed-current");
    type("New password", "typed-next");
    press("Save");
    await waitFor(() => expect(said()).toContain("Your password has been changed."));
  });

  test("a copied value", async () => {
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: () => Promise.resolve() } });
    const item = { challenge_id: "c1", name: "terminal_flag", type: "token", value: "gf_synthetic" };
    await mount({ [REWARDS]: [answer.json({ user_id: "u-a", items: [item] })] }, { path: "/loot" });
    fireEvent.click(await screen.findByRole("button", { name: "Copy" }));
    await waitFor(() => expect(said()).toContain("Copied"));
  });

  test("a solved flag", async () => {
    const reread = answer.deferred();
    const active = page({ challenges: [entry(1, "active")], active_challenge_id: "c1" });
    await mount({ [CSRF]: [csrf()], [AGGREGATE]: [active, reread.answer], [FLAG("c1")]: [answer.json({})] });
    await screen.findByLabelText("Flag");
    expect(said()).toContain("");
    type("Flag", "gf_synthetic");
    press("Submit");
    await waitFor(() => expect(said()).toContain("Challenge solved"));
  });
});

describe("A7 and A8: the user menu", () => {
  async function opened() {
    await loadApp({ [SESSION]: [live()] });
    const trigger = await screen.findByRole("button", { name: /^Account/ });
    operate(trigger);
    await screen.findByRole("menu");
    return trigger;
  }
  const item = (name: string) => screen.getByRole("menuitem", { name });

  test("opening it moves the focus in", async () => {
    const trigger = await opened();
    await waitFor(() => expect(screen.getByRole("menu").contains(document.activeElement)).toBe(true));
    expect(trigger).not.toHaveFocus();
  });

  test("its arrow keys move between the items", async () => {
    await opened();
    await waitFor(() => expect(screen.getByRole("menu").contains(document.activeElement)).toBe(true));
    act(() => item("Change password").focus());
    fireEvent.keyDown(item("Change password"), { key: "ArrowDown" });
    await waitFor(() => expect(item("Log out")).toHaveFocus());
  });

  test("Escape closes it and gives the trigger the focus back", async () => {
    const trigger = await opened();
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  // Where the focus is after a press needs a browser's pointer and layout: H8's test_polish.py.
  test("a press outside closes it", async () => {
    await opened();
    fireEvent.pointerDown(document.body, { pointerType: "mouse" });
    fireEvent.mouseDown(document.body);
    fireEvent.click(document.body);
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  });

  test("closing the password dialog puts the focus on the trigger", async () => {
    const trigger = await opened();
    operate(item("Change password"));
    await screen.findByRole("dialog");
    press("Cancel");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
  });
});

describe("A6: the focus a disabled control lost comes back with the answer", () => {
  test("to the sign-in button after a refusal", async () => {
    const login = answer.deferred();
    await loadApp({ [SESSION]: [signedOut], [LOGIN]: [login.answer] });
    await screen.findByRole("heading", { name: "Sign in" });
    type("Username", "ada");
    type("Password", "typed");
    const send = screen.getByRole("button", { name: "Sign in" });
    operate(send);
    act(dropFocus);
    await act(async () => login.resolve(await answer.problem(401, "invalid_credentials")()));
    await waitFor(() => expect(send).toHaveFocus());
  });

  test("to the marked field after a refused flag", async () => {
    const flag = answer.deferred();
    const active = page({ challenges: [entry(1, "active")], active_challenge_id: "c1" });
    await mount({ [CSRF]: [csrf()], [AGGREGATE]: [active], [FLAG("c1")]: [flag.answer] });
    await screen.findByLabelText("Flag");
    type("Flag", "wrong");
    operate(screen.getByRole("button", { name: "Submit" }));
    act(dropFocus);
    await act(async () => flag.resolve(await answer.problem(422, "flag_incorrect")()));
    await waitFor(() => expect(screen.getByLabelText("Flag")).toHaveFocus());
  });

  test("to the row whose Start is gone", async () => {
    const start = answer.deferred();
    const offered = page({ challenges: [entry(1, "startable", { offered: true })] });
    const running = page({ challenges: [entry(1, "active")], active_challenge_id: "c1" });
    await mount({ [CSRF]: [csrf()], [AGGREGATE]: [offered, running], [START("c1")]: [start.answer] });
    const button = await screen.findByRole("button", { name: "Start" });
    const row = button.closest("li");
    operate(button);
    act(dropFocus);
    await act(async () => start.resolve(await answer.json({})()));
    await waitFor(() => expect(row).toHaveFocus());
  });

  test("to Refresh after its read", async () => {
    const read = answer.deferred();
    await mount({ [AGGREGATE]: [page(), read.answer] });
    const button = await screen.findByRole("button", { name: "Refresh" });
    operate(button);
    act(dropFocus);
    await act(async () => read.resolve(await page()()));
    await waitFor(() => expect(button).toHaveFocus());
  });
});

describe("L9: a later read that failed offers its retry where it says so", () => {
  test.each([
    ["rows", page()],
    ["no rows", page({ challenges: [] })],
    ["no team", page({ team: null })],
  ])("with %s", async (_name, shown) => {
    await mount({ [AGGREGATE]: [shown, answer.problem(500, "internal_error"), shown] });
    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("You see the last state it showed.");
    fireEvent.click(within(alert).getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });
});

describe("L13: the privacy page has a way back", () => {
  test.each([
    ["while it reads", never],
    ["with a notice", answer.json({ privacy_notice_md: "Responsible: the IT department." })],
    ["without one", answer.problem(404, "object_not_found")],
    ["after a failure", answer.problem(500, "internal_error")],
  ])("%s", async (_name, notice) => {
    await loadShell({ [SESSION]: [signedOut], [PRIVACY]: [notice] }, { path: "/privacy", screens: ({ shipped }) => shipped.SCREENS });
    expect(await screen.findByRole("link", { name: "Back to the page" })).toHaveAttribute("href", "/");
  });
});

test("L15: the tab's icon is the product's logo", () => {
  const icon = new DOMParser().parseFromString(indexHtml, "text/html").querySelector("link[rel=icon]");
  expect(icon?.getAttribute("href")).toBe("/src/assets/GrepTheFlagLogo.png");
});
