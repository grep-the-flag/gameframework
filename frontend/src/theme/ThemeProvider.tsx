import { useLayoutEffect, useState, type ReactNode } from "react";
import { ThemeContext, type Mode } from "./useTheme";

// The one key the client writes for the mode, in `localStorage` alone (Q19): `light` or `dark`,
// absent until the first toggle.
const KEY = "gf-theme";

// The remembered choice; a value that is neither mode, and storage that refuses the read, are no
// choice at all.
function remembered(): Mode | null {
  try {
    const value = localStorage.getItem(KEY);
    return value === "light" || value === "dark" ? value : null;
  } catch {
    return null;
  }
}

// The system setting, read as the layout source reads it (`ui-mocks/player.html:297-298`): light
// when the system asks for light, dark otherwise.
function systemMode(): Mode {
  return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}

// The mode the page shows is the token set of ADR-0015 its root carries: `.dark` is Alpnacht, and
// without it the root is Alptag.
export function ThemeProvider({ children }: { children: ReactNode }) {
  const [mode, setMode] = useState<Mode>(() => remembered() ?? systemMode());
  useLayoutEffect(() => {
    document.documentElement.classList.toggle("dark", mode === "dark");
  }, [mode]);
  function toggle() {
    const next: Mode = mode === "dark" ? "light" : "dark";
    setMode(next);
    try {
      localStorage.setItem(KEY, next);
    } catch {
      // Storage that refuses the write: the mode still switches for this page.
    }
  }
  return <ThemeContext value={{ mode, toggle }}>{children}</ThemeContext>;
}
