import { Trans, useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { AuthoredText } from "@/content/AuthoredText";
import { messageOf, useProblemText } from "@/i18n/errors";
import { pickText, type Languages } from "@/i18n/content";
import { ChallengeRow, type Entry } from "./ChallengeRow";

export type ListProps = {
  entries: readonly Entry[];
  languages: Languages;
  starting: ReadonlySet<string>;
  refusal: { problem: ApiProblem; challengeId: string } | null;
  refreshing: boolean;
  // The session is held: no authenticated action is offered (PLAN-T16-013).
  held?: boolean;
  // What stands under the heading, above the rows: the failure of a later read.
  notice?: React.ReactNode;
  onStart: (challengeId: string) => void;
  onRefresh: () => void;
  // The flag submissions of the page's hook, and the challenge answered solved and not yet read.
  flags?: {
    submitting: ReadonlySet<string>;
    refusal: { problem: ApiProblem; challengeId: string } | null;
    onSubmit: (challengeId: string, flag: string) => Promise<void> | null;
  };
  unread?: string | null;
};

const RUN_STATUSES = ["created", "running", "paused", "finished"] as const;
const OCCUPYING = ["provisioning", "active", "provision_failed"] as const;
const isOneOf = <T extends string>(values: readonly T[], value: unknown): value is T => values.includes(value as T);

// The refusal of a start, from its code and its members (api-surface.md §2.7): one line above the
// rows, which stays after the re-read that follows until the person's next action. A code the map
// gives no sentence of its own, and a member that is not one of the documented values, show the
// generic message with the request id (Q8).
function StartRefusal({ problem, entries, languages }: { problem: ApiProblem; entries: readonly Entry[]; languages: Languages }) {
  const { t } = useTranslation("play");
  const { t: errors } = useTranslation("errors");
  const { key } = messageOf(problem);
  const { requestId } = useProblemText(problem);
  const { run_status: runStatus, challenge_id: challengeId, challenge_state: state } = problem.extensions;
  let message;
  let reloaded = true;
  if (key === "runNotRunning" && isOneOf(RUN_STATUSES, runStatus)) {
    message = errors("runNotRunning", { status: t(`run.status.${runStatus}`) });
  } else if (key === "teamOccupied" && isOneOf(OCCUPYING, state)) {
    const title = pickText(entries.find((entry) => entry.id === challengeId)?.title ?? {}, languages);
    const label = t(`state.${state}`).toLocaleLowerCase();
    message =
      title === undefined ? (
        errors("teamOccupiedUnnamed", { state: label })
      ) : (
        <Trans t={errors} i18nKey="teamOccupied" values={{ state: label }} components={{ title: <AuthoredText text={title} /> }} />
      );
  } else if (key === "challengeNotOffered") {
    message = errors("challengeNotOffered");
  } else {
    message = errors("generic");
    reloaded = false;
  }
  return (
    <div role="alert" className="mx-4 my-2 flex flex-wrap gap-x-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm">
      <span>{message}</span> {reloaded && <span>{t("challenges.reloaded")}</span>}{" "}
      {requestId !== null && <span className="font-mono text-xs text-muted-foreground">{requestId}</span>}
    </div>
  );
}

export function ChallengeList(props: ListProps) {
  const { entries, languages, starting, refusal, refreshing, held = false, notice, onStart, onRefresh, flags, unread = null } = props;
  const { t } = useTranslation("play");
  return (
    <section aria-labelledby="challenges-heading" className="rounded-lg border border-border bg-card">
      <div className="flex items-center gap-3 px-4 py-3">
        <h2 id="challenges-heading" className="flex-1 text-lg font-bold">
          {t("challenges.heading")}
        </h2>
        <button type="button" disabled={refreshing} className="rounded-md border border-border px-3 py-1.5 text-sm disabled:opacity-50" onClick={onRefresh}>
          {refreshing ? t("page.refreshing") : t("page.refresh")}
        </button>
      </div>
      {notice}
      {refusal !== null && <StartRefusal problem={refusal.problem} entries={entries} languages={languages} />}
      <ul>
        {entries.map((entry) => (
          <ChallengeRow
            key={entry.id}
            entry={entry}
            languages={languages}
            busy={starting.has(entry.id)}
            held={held}
            onStart={onStart}
            unread={entry.id === unread}
            flag={
              flags && {
                busy: flags.submitting.has(entry.id),
                held,
                refusal: flags.refusal?.challengeId === entry.id ? flags.refusal.problem : null,
                onSubmit: (flag) => flags.onSubmit(entry.id, flag),
              }
            }
          />
        ))}
      </ul>
    </section>
  );
}
