import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import type { PlayerDashboard } from "@/api/endpoints";
import type { ApiProblem } from "@/api/problem";
import { pickText } from "@/i18n/content";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { publishBar, type RunStatus } from "@/play/bar";
import { usePlayerDashboard } from "@/play/usePlayerDashboard";
import { SessionLoading } from "@/routing/guards";
import { useSession } from "@/session/useSession";
import { TeamPanel } from "../team/TeamPanel";
import { ChallengeList } from "./ChallengeList";
import { StoryPanel } from "./StoryPanel";

const RUN_STATUSES: readonly RunStatus[] = ["created", "running", "paused", "finished"];
const runStatus = (value: string): RunStatus | null => RUN_STATUSES.find((status) => status === value) ?? null;

function Panel({ children }: { children: React.ReactNode }) {
  const { t } = useTranslation("play");
  return (
    <section aria-labelledby="page-heading" className="rounded-lg border border-border bg-card p-5">
      <h1 id="page-heading" className="mb-3 text-lg font-bold">
        {t("page.title")}
      </h1>
      {children}
    </section>
  );
}

// What a later read that failed says, beside the page it keeps (Q33, point 4; RULING-003). It stands
// on a panel: on the page's own background the request id would miss the contrast H8 asks for.
function Kept({ problem, className }: { problem: ApiProblem | null; className?: string }) {
  const { t } = useTranslation("play");
  if (problem === null) return null;
  return (
    <div className={className}>
      <ProblemNotice problem={problem} />
      <p className="mt-1 text-sm text-muted-foreground">{t("page.kept")}</p>
    </div>
  );
}

function Again({ label, refreshing, onClick }: { label: string; refreshing: boolean; onClick: () => void }) {
  const { t } = useTranslation("play");
  return (
    <button type="button" disabled={refreshing} className="rounded-md border border-border px-3 py-1.5 text-sm disabled:opacity-50" onClick={onClick}>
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
  const title = withTeam ? pickText(shown.event.definition.name, languages) : undefined;
  const status = withTeam ? runStatus(shown.event.run.status) : null;
  const team = withTeam ? shown.team?.name ?? null : null;
  useEffect(() => {
    publishBar(withTeam ? { title, status, team } : null);
    return () => publishBar(null);
  }, [withTeam, title, status, team]);

  if (page.status === "loading") return <SessionLoading />;
  if (page.status === "no-run") {
    return (
      <Panel>
        <p>{t("page.noRun")}</p>
        <Kept problem={page.failure} />
        <Again label={t("page.refresh")} refreshing={refreshing} onClick={refresh} />
      </Panel>
    );
  }
  if (page.status === "failed") {
    return (
      <Panel>
        <ProblemNotice problem={page.problem} />
        <Again label={t("page.tryAgain")} refreshing={refreshing} onClick={refresh} />
      </Panel>
    );
  }
  const { dashboard, failure } = page;
  if (dashboard.team === null) {
    return (
      <Panel>
        <p>{t("page.noTeam")}</p>
        <Kept problem={failure} />
        <Again label={t("page.refresh")} refreshing={refreshing} onClick={refresh} />
      </Panel>
    );
  }
  const entries = dashboard.challenges;
  const active = entries.find((entry) => entry.id === dashboard.active_challenge_id);
  const activeText = active !== undefined && "text" in active ? active.text : undefined;
  return (
    <div className="grid gap-5 lg:grid-cols-[1fr_320px]">
      <div className="flex flex-col gap-4">
        <StoryPanel story={dashboard.event.definition.story} active={activeText} languages={languages} />
        {entries.length === 0 ? (
          <section className="rounded-lg border border-border bg-card p-5">
            <p>{t("page.noRows")}</p>
            <Kept problem={failure} />
            <Again label={t("page.refresh")} refreshing={refreshing} onClick={refresh} />
          </section>
        ) : (
          <ChallengeList
            entries={entries}
            languages={languages}
            starting={starting}
            refusal={refusal}
            refreshing={refreshing}
            held={held}
            notice={<Kept problem={failure} className="mx-4 my-2" />}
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
    <div className="rounded-lg border border-border bg-card p-5">
      {entries.length > 0 && (
        <>
          <div className="text-2xl font-bold">{t("rail.count", { solved, total: entries.length })}</div>
          <div className="text-xs uppercase tracking-wide text-muted-foreground">{t("rail.solved")}</div>
        </>
      )}
      <Link to="/loot" className="mt-3 block text-sm underline">
        {t("rail.loot")}
      </Link>
    </div>
  );
}
