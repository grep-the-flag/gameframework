import { useTranslation } from "react-i18next";
import logo from "@/assets/GrepTheFlagLogo.png";
import { AuthoredText } from "@/content/AuthoredText";
import { useBar, type RunStatus } from "@/play/bar";
import { useSession } from "@/session/useSession";
import { ModeToggle } from "@/theme/ModeToggle";
import { UserMenu } from "./UserMenu";

// The dot of the run's chip; the status is said by the words beside it.
const DOT: Record<RunStatus, string> = {
  created: "bg-muted-foreground",
  running: "bg-ok",
  paused: "bg-primary",
  finished: "bg-muted-foreground",
};

function Chip({ dot, children }: { dot: string; children: React.ReactNode }) {
  return (
    <span className="inline-flex max-w-full min-w-0 items-center gap-1.5 rounded-full border border-border px-3 py-1 text-[12.5px] break-words text-muted-foreground">
      <span aria-hidden="true" className={`size-[7px] shrink-0 rounded-full ${dot}`} />
      <span className="min-w-0">{children}</span>
    </span>
  );
}

// The top bar of the layout source (`ui-mocks/player.html:135-153`). On the player page the event's
// name is the page's heading. The user menu shows for a live session alone: a signed-out person,
// and a page whose session read went unanswered, get the bar without it.
export function TopBar() {
  const { t } = useTranslation();
  const { t: play } = useTranslation("play");
  const { view } = useSession();
  const bar = useBar();
  const chip = bar?.status == null ? null : play("run.chip", { status: play(`run.status.${bar.status}`) });
  return (
    <header className="sticky top-0 z-10 flex flex-wrap items-center gap-3.5 border-b border-border bg-card px-6 py-2.5">
      <img src={logo} alt={t("shell.logo")} width={34} height={34} className="size-[34px] shrink-0 rounded-full" />
      {/* The player page's own: the event's title, the run's status and the team, as the aggregate served them. */}
      {bar !== null && bar.title !== undefined && (
        <div className="min-w-0 break-words">
          <h1 className="font-mono text-[14.5px] font-semibold">
            <AuthoredText text={bar.title} lang={bar.titleLang} />
          </h1>
          <div className="text-[10.5px] tracking-[.1em] text-muted-foreground uppercase">{t("shell.logo")}</div>
        </div>
      )}
      {bar !== null && bar.status !== null && <Chip dot={DOT[bar.status]}>{chip}</Chip>}
      {bar !== null && bar.team !== null && (
        <Chip dot="bg-primary">
          <AuthoredText text={bar.team} />
        </Chip>
      )}
      <div className="ml-auto flex max-w-full min-w-0 items-center gap-2">
        <ModeToggle />
        {/* A restricted session has no menu: the server refuses its log out (409 session_restricted). */}
        {/* Keyed by the session's user: a change of account drops the menu and its dialog (PLAN-T15-016). */}
        {view.status === "live" && !view.session.must_change_password && <UserMenu key={view.session.user_id} />}
      </div>
    </header>
  );
}
