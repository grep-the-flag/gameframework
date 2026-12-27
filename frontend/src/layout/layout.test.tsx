import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { AGGREGATE, SESSION, live, loadShell, ok, restricted, shownScreen, signedOut } from "../test/shell";

const TOGGLE = "Switch between light and dark mode";

// The width and height in a PNG data URL's IHDR chunk: big-endian, at bytes 16 to 23.
function pngSize(dataUrl: string): { width: number; height: number } {
  const bytes = Uint8Array.from(atob(dataUrl.slice(dataUrl.indexOf(",") + 1)), (char) => char.charCodeAt(0));
  const header = new DataView(bytes.buffer);
  return { width: header.getUint32(16), height: header.getUint32(20) };
}

describe("the top bar (`ui-mocks/player.html:135-153`)", () => {
  test("a signed-out person sees the logo, with its alternative text from a key, and the mode toggle, and no menu", async () => {
    await loadShell({ [SESSION]: [signedOut] });
    await waitFor(() => expect(shownScreen()).toBe("/login"));
    const logo = screen.getByRole("img", { name: "grep-the-flag" });
    expect(logo.getAttribute("src")).toMatch(/GrepTheFlagLogo.*\.png$/);
    expect(screen.getByRole("button", { name: TOGGLE })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Account/ })).toBeNull();
  });

  // The logo ships at twice its displayed size (ruled during Steps 5 and 6): the PNG's own header
  // says how large it is, read from the asset as the bundler serves it.
  test("the logo's intrinsic size is twice the size the bar displays it at", async () => {
    await loadShell({ [SESSION]: [signedOut] });
    await waitFor(() => expect(shownScreen()).toBe("/login"));
    const shown = screen.getByRole("img", { name: "grep-the-flag" });
    const displayed = Number(shown.getAttribute("width"));
    expect(displayed).toBeGreaterThan(0);
    const { default: shipped } = await import("../assets/GrepTheFlagLogo.png?inline");
    expect(pngSize(shipped)).toEqual({ width: 2 * displayed, height: 2 * displayed });
  });

  test("the size reader reads a PNG's header (its control)", () => {
    const onePixel = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    expect(pngSize(onePixel)).toEqual({ width: 1, height: 1 });
  });

  // CODE-001: the server refuses a restricted session's log out (409 session_restricted), so the
  // menu that offers it is not shown to one.
  test.each([
    ["a restricted participant", restricted()],
    ["a restricted member of staff", live("s-1", { role: "admin", team_id: null, must_change_password: true })],
  ])("%s sees no account menu", async (_name, session) => {
    await loadShell({ [SESSION]: [session] });
    // The session landed where a restricted one belongs, so the read is answered and shown.
    await waitFor(() => expect(shownScreen()).toBe("/password"));
    expect(screen.getByRole("img", { name: "grep-the-flag" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: TOGGLE })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Account/ })).toBeNull();
  });

  test("a session that turns restricted while the page is open loses the menu", async () => {
    const { client } = await loadShell({ [SESSION]: [live(), restricted()], [AGGREGATE]: [ok] });
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Account/ })).not.toBeNull());
    await client.request("GET", "/dashboard/player");
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Account/ })).toBeNull());
  });

  test("a live session adds the user menu, which holds the voluntary change and log out, and no language entry (Q13)", async () => {
    await loadShell({ [SESSION]: [live()] });
    await waitFor(() => expect(shownScreen()).toBe("/"));
    expect(screen.getByRole("img", { name: "grep-the-flag" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: TOGGLE })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Account/ }));
    expect(within(screen.getByRole("menu")).getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Change password", "Log out"]);
  });

  test("the menu's trigger shows the username as served text (PLAN-T13-011)", async () => {
    await loadShell({ [SESSION]: [live("u-a", { username: "anna" })] });
    await waitFor(() => expect(screen.getByRole("button", { name: /^Account/ })).toHaveTextContent("anna"));
  });

  test("a username that is markup shows as text and makes no element", async () => {
    await loadShell({ [SESSION]: [live("u-a", { username: "<b>bold</b>" })] });
    await waitFor(() => expect(screen.getByRole("button", { name: /^Account/ })).toHaveTextContent("<b>bold</b>"));
    expect(screen.getByRole("button", { name: /^Account/ }).querySelector("b")).toBeNull();
  });

  // Sequencing decision 4: the line break shows which component renders. `AuthoredText` keeps it as
  // one; a plain string in a text node does not.
  test("the trigger shows the username through the one renderer of such text", async () => {
    await loadShell({ [SESSION]: [live("u-a", { username: "anna\nmeier" })] });
    const trigger = await screen.findByRole("button", { name: /^Account/ });
    expect(trigger.querySelectorAll("br")).toHaveLength(1);
  });
});

describe("the footer (`ui-mocks/player.html:290-293`)", () => {
  test("its privacy entry is a link to /privacy, beside the framework's name", async () => {
    await loadShell({ [SESSION]: [signedOut] });
    await waitFor(() => expect(shownScreen()).toBe("/login"));
    expect(screen.getByRole("link", { name: "Privacy notice" })).toHaveAttribute("href", "/privacy");
    expect(within(screen.getByRole("contentinfo")).getByText("powered by Gameframework")).toBeInTheDocument();
  });
});
