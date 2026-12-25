import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { AGGREGATE, SESSION, count, live, loadApp, location, signedOut } from "../../test/shell";

// The staff's named placeholder page (Task 15; `ui-mocks/staff-placeholder.html`, `staff.placeholder`;
// Concept §1: staff "reach their interface regardless" of the run's state). The aggregate is not
// read: the page holds a heading, the account's role, one sentence and the user menu.

describe("the staff placeholder", () => {
  test.each([
    ["admin", "Admin"],
    ["gameadmin", "Gameadmin"],
  ])("shows the heading, the role of a %s and one sentence", async (role, shown) => {
    await loadApp({ [SESSION]: [live("s-1", { role, team_id: null })] }, { path: "/staff" });
    const main = await screen.findByRole("main");
    await within(main).findByRole("heading", { name: "Staff area" });
    expect(within(main).getByText(shown)).toBeInTheDocument();
    expect(within(main).getByText("Until the admin interface arrives, staff work through the API.")).toBeInTheDocument();
  });

  test("reads no aggregate and offers the user menu", async () => {
    const { fake } = await loadApp({ [SESSION]: [live("s-1", { role: "admin", team_id: null, username: "gameadmin.keller" })] }, { path: "/staff" });
    await screen.findByRole("heading", { name: "Staff area" });
    expect(screen.getByRole("button", { name: /^Account/ })).toHaveTextContent("gameadmin.keller");
    expect(count(fake, AGGREGATE)).toBe(0);
  });

  test("a participant is sent to the page, and staff to the placeholder from the page's own address", async () => {
    await loadApp({ [SESSION]: [live()] }, { path: "/staff" });
    await waitFor(() => expect(location()).toBe("/"));
    expect(screen.queryByRole("heading", { name: "Staff area" })).toBeNull();
  });

  test("a signed-out person is sent to the sign-in form", async () => {
    await loadApp({ [SESSION]: [signedOut] }, { path: "/staff" });
    await waitFor(() => expect(location()).toBe("/login"));
  });
});
