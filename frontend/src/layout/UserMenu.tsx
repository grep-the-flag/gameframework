import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useSession } from "@/session/useSession";
import { ProblemNotice } from "./ProblemNotice";

// The user menu holds log out alone until Task 15 adds the voluntary change (PLAN-T13-005); its
// trigger carries a key of its own and no name until the session serves one (PLAN-T13-011). No
// language entry (Q13). Log out is offered only while no hold is up.
export function UserMenu() {
  const { t } = useTranslation("auth");
  const { held, logoutState, logout } = useSession();
  const [open, setOpen] = useState(false);
  return (
    <div className="relative">
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        className="rounded-md border border-border px-3 py-1.5 text-sm"
        onClick={() => setOpen((was) => !was)}
      >
        {t("menu.trigger")}
      </button>
      {open && (
        <div role="menu" className="absolute right-0 mt-1.5 min-w-56 rounded-md border border-border bg-popover p-1.5 shadow-lg">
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
    </div>
  );
}
