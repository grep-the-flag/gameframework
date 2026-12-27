import { Moon, Sun } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useTheme } from "./useTheme";

// The light/dark button of the top bar (`ui-mocks/player.html:141-144`): it shows the mode the
// page is in, and one press switches to the other.
export function ModeToggle() {
  const { t } = useTranslation();
  const { mode, toggle } = useTheme();
  return (
    <button
      type="button"
      aria-label={t("shell.modeToggle")}
      aria-pressed={mode === "dark"}
      className="grid size-[34px] shrink-0 place-items-center rounded-full border border-border bg-muted"
      onClick={toggle}
    >
      {mode === "dark" ? <Moon aria-hidden="true" className="size-4" /> : <Sun aria-hidden="true" className="size-4" />}
    </button>
  );
}
