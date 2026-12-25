import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import "../i18n";
import { ModeToggle } from "./ModeToggle";
import { ThemeProvider } from "./ThemeProvider";

type Scheme = "light" | "dark";

// The system setting, as `matchMedia` answers it; the other scheme's query does not match.
function system(scheme: Scheme) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === `(prefers-color-scheme: ${scheme})`,
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

const other = (scheme: Scheme): Scheme => (scheme === "dark" ? "light" : "dark");
const shown = (): Scheme => (document.documentElement.classList.contains("dark") ? "dark" : "light");
const toggle = () => screen.getByRole("button", { name: "Switch between light and dark mode" });
const mount = () =>
  render(
    <ThemeProvider>
      <ModeToggle />
    </ThemeProvider>,
  );

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  document.documentElement.className = "";
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("the mode (Q19)", () => {
  test.each<Scheme>(["dark", "light"])("with no choice made, the default follows the system setting: %s", (scheme) => {
    system(scheme);
    mount();
    expect(shown()).toBe(scheme);
    expect(toggle()).toHaveAttribute("aria-pressed", String(scheme === "dark"));
  });

  test("nothing is stored before the first toggle: no key, nothing in session storage, no cookie", () => {
    system("dark");
    mount();
    expect(localStorage).toHaveLength(0);
    expect(sessionStorage).toHaveLength(0);
    expect(document.cookie).toBe("");
  });

  test.each<Scheme>(["dark", "light"])("the toggle flips the mode, both ways: from %s", (scheme) => {
    system(scheme);
    mount();
    fireEvent.click(toggle());
    expect(shown()).toBe(other(scheme));
    expect(toggle()).toHaveAttribute("aria-pressed", String(other(scheme) === "dark"));
    fireEvent.click(toggle());
    expect(shown()).toBe(scheme);
  });

  test.each<Scheme>(["dark", "light"])("after a toggle storage holds exactly the one key gf-theme, with the mode now shown: from %s", (scheme) => {
    system(scheme);
    mount();
    fireEvent.click(toggle());
    expect(localStorage).toHaveLength(1);
    expect(localStorage.getItem("gf-theme")).toBe(other(scheme));
    fireEvent.click(toggle());
    expect(localStorage).toHaveLength(1);
    expect(localStorage.getItem("gf-theme")).toBe(scheme);
    expect(sessionStorage).toHaveLength(0);
    expect(document.cookie).toBe("");
  });

  test.each<Scheme>(["dark", "light"])("a mode toggled away from the system setting holds across a reload: %s", (choice) => {
    system(other(choice));
    const first = mount();
    expect(shown()).toBe(other(choice));
    fireEvent.click(toggle());
    expect(shown()).toBe(choice);
    first.unmount();
    document.documentElement.className = "";
    mount();
    expect(shown()).toBe(choice);
  });

  test.each(["blue", "", "Dark", "null"])("a stored value that is neither light nor dark is ignored: %j", (value) => {
    system("light");
    localStorage.setItem("gf-theme", value);
    mount();
    expect(shown()).toBe("light");
    fireEvent.click(toggle());
    expect(localStorage.getItem("gf-theme")).toBe("dark");
  });

  test("storage that refuses a read leaves the system setting in force", () => {
    system("dark");
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("denied", "SecurityError");
    });
    mount();
    expect(shown()).toBe("dark");
  });

  test("storage that refuses a write still lets the toggle flip the mode", () => {
    system("dark");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("denied", "SecurityError");
    });
    mount();
    expect(shown()).toBe("dark");
    fireEvent.click(toggle());
    expect(shown()).toBe("light");
  });
});
