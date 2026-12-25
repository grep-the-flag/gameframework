import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, test, vi } from "vitest";
import "../i18n";
import { ModeToggle } from "./ModeToggle";
import { ThemeProvider } from "./ThemeProvider";
import { useTheme } from "./useTheme";

function system(scheme: "light" | "dark") {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === `(prefers-color-scheme: ${scheme})`,
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.className = "";
});

describe("the mode toggle", () => {
  test("it has an accessible name from a key, and shows the icon of the mode the page is in", () => {
    system("dark");
    const { container } = render(
      <ThemeProvider>
        <ModeToggle />
      </ThemeProvider>,
    );
    const button = screen.getByRole("button", { name: "Switch between light and dark mode" });
    expect(container.querySelector(".lucide-moon")).not.toBeNull();
    expect(container.querySelector(".lucide-sun")).toBeNull();
    fireEvent.click(button);
    expect(container.querySelector(".lucide-sun")).not.toBeNull();
    expect(container.querySelector(".lucide-moon")).toBeNull();
    expect(container.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
  });

  test("a hook used outside the provider says so", () => {
    function Bare() {
      useTheme();
      return null;
    }
    const quiet = vi.spyOn(console, "error").mockImplementation(() => undefined);
    expect(() => render(<Bare />)).toThrow("useTheme() outside ThemeProvider");
    quiet.mockRestore();
  });
});
