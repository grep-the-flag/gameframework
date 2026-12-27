import { useState } from "react";
import { useTranslation } from "react-i18next";
import { AuthoredText } from "@/content/AuthoredText";
import { ChangePasswordDialog } from "@/screens/password/ChangePasswordDialog";
import { useSession } from "@/session/useSession";
import { ProblemNotice } from "./ProblemNotice";

// The user menu (`ui-mocks/player-auth.html`, `shell.user-menu-open`): the voluntary change, a
// dialog, and log out. Its trigger keeps a name of its own beside the username the session serves
// (PLAN-T13-005, 011). No language entry (Q13). Both actions are mutations and are offered only
// while no hold is up. TopBar keys this component by the session's user, so a change of account
// drops the menu and the dialog with what was typed in it (PLAN-T15-016).
export function UserMenu() {
  const { t } = useTranslation("auth");
  const { view, held, logoutState, logout } = useSession();
  const [open, setOpen] = useState(false);
  const [changing, setChanging] = useState(false);
  const username = view.status === "live" ? view.session.username : "";
  return (
    <div className="relative">
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={t("menu.trigger", { name: username })}
        className="flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-sm"
        onClick={() => setOpen((was) => !was)}
      >
        <AuthoredText text={username} />
        <svg viewBox="0 0 24 24" aria-hidden="true" className="size-3.5 fill-none stroke-current stroke-2">
          <path d="m6 9 6 6 6-6" />
        </svg>
      </button>
      {open && (
        <div role="menu" className="absolute right-0 mt-1.5 min-w-56 rounded-md border border-border bg-popover p-1.5 shadow-lg">
          <button
            type="button"
            role="menuitem"
            disabled={held}
            className="w-full rounded px-2.5 py-2 text-left text-sm hover:bg-muted disabled:opacity-50"
            onClick={() => {
              setOpen(false);
              setChanging(true);
            }}
          >
            {t("menu.changePassword")}
          </button>
          <button
            type="button"
            role="menuitem"
            disabled={held || logoutState.busy}
            className="w-full rounded px-2.5 py-2 text-left text-sm hover:bg-muted disabled:opacity-50"
            onClick={() => void logout()}
          >
            {t("menu.logout")}
          </button>
          {logoutState.failed !== null && <ProblemNotice problem={logoutState.failed} />}
        </div>
      )}
      {changing && <ChangePasswordDialog onClose={() => setChanging(false)} />}
    </div>
  );
}
