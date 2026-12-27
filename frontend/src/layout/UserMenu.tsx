import { Menu } from "@base-ui/react/menu";
import { ChevronDown, Lock, LogOut } from "lucide-react";
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { AuthoredText } from "@/content/AuthoredText";
import { ChangePasswordDialog } from "@/screens/password/ChangePasswordDialog";
import { useSession } from "@/session/useSession";
import { ProblemNotice } from "./ProblemNotice";

const ITEM =
  "flex w-full cursor-default items-center gap-2 rounded-md px-2.5 py-2 text-left text-[13px] select-none data-[disabled]:opacity-60 data-[highlighted]:bg-muted [&>svg]:size-[15px] [&>svg]:text-muted-foreground";

// The user menu (`ui-mocks/player-auth.html`, `shell.user-menu-open`): the voluntary change, a
// dialog, and log out. Its trigger keeps a name of its own beside the username the session serves
// (PLAN-T13-005, 011). No language entry (Q13). Both actions are mutations and are offered only
// while no hold is up. TopBar keys this component by the session's user, so a change of account
// drops the menu and the dialog with what was typed in it (PLAN-T15-016). The menu stays modal, the
// library's default: otherwise the scan of the open menu (H8) fails on the library's own focus
// guards (`aria-hidden-focus`).
export function UserMenu() {
  const { t } = useTranslation("auth");
  const { view, held, logoutState, logout } = useSession();
  const [changing, setChanging] = useState(false);
  // The dialog is opened from an item the closing menu takes with it: it hands the focus back here.
  const trigger = useRef<HTMLButtonElement>(null);
  const username = view.status === "live" ? view.session.username : "";
  return (
    <>
      <Menu.Root>
        <Menu.Trigger
          ref={trigger}
          aria-label={t("menu.trigger", { name: username })}
          className="flex min-h-[34px] max-w-full min-w-0 items-center gap-1.5 rounded-full border border-border bg-muted px-3.5 text-[13px] font-semibold"
        >
          <span className="min-w-0 break-all">
            <AuthoredText text={username} />
          </span>
          <ChevronDown aria-hidden="true" className="size-3.5 shrink-0" />
        </Menu.Trigger>
        <Menu.Portal>
          <Menu.Positioner align="end" sideOffset={6} className="z-20">
            <Menu.Popup className="max-w-[min(92vw,20rem)] min-w-[190px] rounded-lg border border-border bg-popover p-1.5 text-popover-foreground shadow-lg">
              <Menu.Item disabled={held} className={ITEM} onClick={() => setChanging(true)}>
                <Lock aria-hidden="true" />
                {t("menu.changePassword")}
              </Menu.Item>
              {/* The menu stays open on it: a refused log out is said here. */}
              <Menu.Item disabled={held || logoutState.busy} closeOnClick={false} className={ITEM} onClick={() => void logout()}>
                <LogOut aria-hidden="true" />
                {t("menu.logout")}
              </Menu.Item>
              {logoutState.failed !== null && <ProblemNotice problem={logoutState.failed} />}
            </Menu.Popup>
          </Menu.Positioner>
        </Menu.Portal>
      </Menu.Root>
      {changing && <ChangePasswordDialog finalFocus={trigger} onClose={() => setChanging(false)} />}
    </>
  );
}
