import { useTranslation } from "react-i18next";
import logo from "@/assets/GrepTheFlagLogo.png";
import { useSession } from "@/session/useSession";
import { ModeToggle } from "@/theme/ModeToggle";
import { UserMenu } from "./UserMenu";

// The top bar of the layout source (`ui-mocks/player.html:135-153`). The user menu shows for a live
// session alone: a signed-out person, and a page whose session read went unanswered, get the bar
// without it.
export function TopBar() {
  const { t } = useTranslation();
  const { view } = useSession();
  return (
    <header className="sticky top-0 z-10 flex items-center gap-3.5 border-b border-border bg-card px-6 py-2.5">
      <img src={logo} alt={t("shell.logo")} width={34} height={34} className="size-[34px] rounded-full" />
      <span className="flex-1" />
      <ModeToggle />
      {/* A restricted session has no menu: the server refuses its log out (409 session_restricted). */}
      {view.status === "live" && !view.session.must_change_password && <UserMenu />}
    </header>
  );
}
