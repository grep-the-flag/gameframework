import { useTranslation } from "react-i18next";
import logo from "@/assets/GrepTheFlagLogo.png";
import { AuthoredText } from "@/content/AuthoredText";
import { useBar } from "@/play/bar";
import { useSession } from "@/session/useSession";
import { ModeToggle } from "@/theme/ModeToggle";
import { UserMenu } from "./UserMenu";

// The top bar of the layout source (`ui-mocks/player.html:135-153`). The user menu shows for a live
// session alone: a signed-out person, and a page whose session read went unanswered, get the bar
// without it.
export function TopBar() {
  const { t } = useTranslation();
  const { t: play } = useTranslation("play");
  const { view } = useSession();
  const bar = useBar();
  const chip = bar?.status == null ? null : play("run.chip", { status: play(`run.status.${bar.status}`) });
  return (
    <header className="sticky top-0 z-10 flex items-center gap-3.5 border-b border-border bg-card px-6 py-2.5">
      <img src={logo} alt={t("shell.logo")} width={34} height={34} className="size-[34px] rounded-full" />
      {/* The player page's own: the event's title, the run's status and the team, as the aggregate served them. */}
      {bar !== null && bar.title !== undefined && (
        <span className="font-bold">
          <AuthoredText text={bar.title} />
        </span>
      )}
      {bar !== null && bar.status !== null && (
        <span className="rounded-full border border-border px-3 py-1 text-xs">
          {chip}
        </span>
      )}
      {bar !== null && bar.team !== null && (
        <span className="rounded-full border border-border px-3 py-1 text-xs">
          <AuthoredText text={bar.team} />
        </span>
      )}
      <span className="flex-1" />
      <ModeToggle />
      {/* A restricted session has no menu: the server refuses its log out (409 session_restricted). */}
      {/* Keyed by the session's user: a change of account drops the menu and its dialog (PLAN-T15-016). */}
      {view.status === "live" && !view.session.must_change_password && <UserMenu key={view.session.user_id} />}
    </header>
  );
}
