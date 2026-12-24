import { createContext, useContext } from "react";

// The mode is a client-only preference (api-surface.md §4, decision 4): one of the two token sets
// of ADR-0015, shown now, and the person's one action on it.
export type Mode = "light" | "dark";
export type Theme = { mode: Mode; toggle: () => void };

export const ThemeContext = createContext<Theme | null>(null);

export function useTheme(): Theme {
  const theme = useContext(ThemeContext);
  if (theme === null) throw new TypeError("useTheme() outside ThemeProvider");
  return theme;
}
