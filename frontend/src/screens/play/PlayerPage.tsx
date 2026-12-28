import { ChevronRight, Gift } from "lucide-react";
import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import type { PlayerDashboard } from "@/api/endpoints";
import type { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { pick } from "@/i18n/content";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { usePageTitle } from "@/layout/usePageTitle";
import { publishBar, type RunStatus } from "@/play/bar";
import { usePlayerDashboard } from "@/play/usePlayerDashboard";
import { useRunNotRunning } from "@/play/useRunNotRunning";
import { SessionLoading } from "@/routing/guards";
import { useSession } from "@/session/useSession";
import { TeamPanel } from "../team/TeamPanel";
import { ChallengeList } from "./ChallengeList";
import { StoryPanel } from "./StoryPanel";

const RUN_STATUSES: readonly RunStatus[] = ["created", "running", "paused", "finished"];
const runStatus = (value: string): RunStatus | null => RUN_STATUSES.find((status) => status === value) ?? null;

// The card of a page that has no team to show. Its level-one heading stands hidden: there is no
// event's name in the top bar to be it.
function StateCard({ actions, children }: { actions?: React.ReactNode; children: React.ReactNode }) {
  const { t } = useTranslation("play");
  return (
    <>
      <h1 className="sr-only">{t("page.title")}</h1>
      <Panel id="page-heading" title={t("page.title")} actions={actions} className="mx-auto w-full max-w-[560px]">
        <div className="grid justify-items-start gap-3 p-5">{children}</div>
      </Panel>
    </>
  );
}

type KeptProps = { problem: ApiProblem | null; refreshing: boolean; onRefresh: () => void; className?: string };

// What a later read that failed says, beside the page it keeps, with the way to read again
// (Q33, point 4; RULING-003).
function Kept({ problem, refreshing, onRefresh, className }: KeptProps) {
  const { t } = useTranslation("play");
  const status = useRunNotRunning(problem);
  if (problem === null) return null;
  return (
    <div className={className}>
      <ProblemNotice problem={problem} message={status}>
        <p>{t("page.kept")}</p>
        <Again label={t("page.refresh")} refreshing={refreshing} onClick={onRefresh} />
      </ProblemNotice>
    </div>
  );
}

function Again({ label, refreshing, onClick }: { label: string; refreshing: boolean; onClick: () => void }) {
  const { t } = useTranslation("play");
  return (
    <button type="button" disabled={refreshing} className={button({ kind: "ghost", size: "small" })} onClick={onClick}>
      {refreshing ? t("page.refreshing") : label}
    </button>
  );
}

// The player page (api-surface.md §2.15; M4 Task 16): the story, the team's challenges and where
// they stand, from the one aggregate. The top bar's title and status come from it too; the page
// publishes them for the bar and withdraws them on leaving (RULING-011, 018).
export function PlayerPage() {
  const { t } = useTranslation("play");
  const { view } = useSession();
  const { page, refreshing, starting, refusal, held, refresh, start, submit, submitting, flagRefusal, unread, renaming, issuing, rename, issue } =
    usePlayerDashboard();
  const shown = page.status === "shown" ? page.dashboard : null;
  const languages = [view.status === "live" ? view.session.preferred_language : null, shown?.event.run.language_default];
  const withTeam = shown !== null && shown.team !== null;
  const name = withTeam ? pick(shown.event.definition.name, languages) : undefined;
  const title = name?.text;
  const titleLang = name?.lang;
  const status = withTeam ? runStatus(shown.event.run.status) : null;
  const team = withTeam ? shown.team?.name ?? null : null;
  useEffect(() => {
    publishBar(withTeam ? { title, titleLang, status, team } : null);
    return () => publishBar(null);
  }, [withTeam, title, titleLang, status, team]);
  usePageTitle(page.status === "loading" ? undefined : (title ?? t("page.title")));
  const failedStatus = useRunNotRunning(page.status === "failed" ? page.problem : null);
  // The page's own reads: each state stands in this one box, which outlives the button pressed.
  const { box, sending } = useReturnedFocus<HTMLDivElement>(refreshing);
  const again = () => {
    sending();
    refresh();
  };

  if (page.status === "loading") return <SessionLoading />;
  if (page.status === "no-run") {
    return (
      <div ref={box} tabIndex={-1}>
        <StateCard actions={<Again label={t("page.refresh")} refreshing={refreshing} onClick={again} />}>
          <p>{t("page.noRun")}</p>
          <Kept problem={page.failure} refreshing={refreshing} onRefresh={again} />
        </StateCard>
      </div>
    );
  }
  if (page.status === "failed") {
    return (
      <div ref={box} tabIndex={-1}>
        <StateCard>
          <ProblemNotice problem={page.problem} message={failedStatus}>
            <Again label={t("page.tryAgain")} refreshing={refreshing} onClick={again} />
          </ProblemNotice>
        </StateCard>
      </div>
    );
  }
  const { dashboard, failure } = page;
  if (dashboard.team === null) {
    return (
      <div ref={box} tabIndex={-1}>
        <StateCard actions={<Again label={t("page.refresh")} refreshing={refreshing} onClick={again} />}>
          <p>{t("page.noTeam")}</p>
          <Kept problem={failure} refreshing={refreshing} onRefresh={again} />
        </StateCard>
      </div>
    );
  }
  const entries = dashboard.challenges;
  const active = entries.find((entry) => entry.id === dashboard.active_challenge_id);
  const activeText = active !== undefined && "text" in active ? active.text : undefined;
  return (
    <div ref={box} tabIndex={-1} className="grid gap-5 min-[921px]:grid-cols-[1fr_350px]">
      {/* The top bar carries the heading; an event without a name in any language leaves it here. */}
      {title === undefined && <h1 className="sr-only">{t("page.title")}</h1>}
      <div className="flex min-w-0 flex-col gap-4">
        <StoryPanel story={dashboard.event.definition.story} active={activeText} languages={languages} />
        {entries.length === 0 ? (
          <section className="grid justify-items-start gap-3 rounded-[10px] border border-border bg-card p-5">
            <p>{t("page.noRows")}</p>
            <Kept problem={failure} refreshing={refreshing} onRefresh={again} />
            {failure === null && <Again label={t("page.refresh")} refreshing={refreshing} onClick={again} />}
          </section>
        ) : (
          <ChallengeList
            entries={entries}
            languages={languages}
            starting={starting}
            refusal={refusal}
            refreshing={refreshing}
            held={held}
            notice={<Kept problem={failure} refreshing={refreshing} onRefresh={again} className="mx-4 my-2" />}
            onStart={start}
            onRefresh={refresh}
            flags={{ submitting, refusal: flagRefusal, onSubmit: submit }}
            unread={unread}
          />
        )}
      </div>
      <aside className="flex min-w-0 flex-col gap-4">
        <Rail entries={entries} unread={unread} />
        <TeamPanel key={dashboard.team.id} team={dashboard.team} actions={{ held, renaming, issuing, rename, issue }} />
      </aside>
    </div>
  );
}

// "Solved x of y", counted from the served states where there are rows, and the way to the team's
// loot, there for every page with a team (Q16).
function Rail({ entries, unread }: { entries: PlayerDashboard["challenges"]; unread: string | null }) {
  const { t } = useTranslation("play");
  const solved = entries.filter((entry) => entry.state === "solved" || entry.id === unread).length;
  return (
    <>
      {entries.length > 0 && (
        <div className="rounded-[10px] border border-border bg-card px-4 py-3.5 text-center">
          <div className="font-mono text-[22px] font-semibold text-accent-text">{t("rail.count", { solved, total: entries.length })}</div>
          <div className="text-[10.5px] tracking-[.1em] text-muted-foreground uppercase">{t("rail.solved")}</div>
        </div>
      )}
      <div className="overflow-hidden rounded-[10px] border border-border bg-card">
        <Link to="/loot" className="flex min-h-11 items-center gap-2.5 px-4 py-3 text-[13px] font-semibold -outline-offset-2 hover:bg-muted">
          <Gift aria-hidden="true" className="size-4 shrink-0 text-accent-text" />
          <span className="flex-1">{t("rail.loot")}</span>
          <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
        </Link>
      </div>
    </>
  );
}
