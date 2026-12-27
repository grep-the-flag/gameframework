import { Flag, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { AuthoredText } from "@/content/AuthoredText";
import { messageOf, useProblemText } from "@/i18n/errors";
import { pick, type Languages } from "@/i18n/content";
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
    const title = pick(entries.find((entry) => entry.id === challengeId)?.title ?? {}, languages);
    const label = t(`state.${state}`).toLocaleLowerCase();
    message =
      title === undefined ? (
        errors("teamOccupiedUnnamed", { state: label })
      ) : (
        <Trans t={errors} i18nKey="teamOccupied" values={{ state: label }} components={{ title: <AuthoredText text={title.text} lang={title.lang} /> }} />
      );
  } else if (key === "challengeNotOffered") {
    message = errors("challengeNotOffered");
  } else {
    message = errors("generic");
    reloaded = false;
  }
  return (
    <div role="alert" className="mx-4 my-2 flex flex-wrap gap-x-2 rounded-lg border border-destructive bg-err-bg px-3 py-2.5 text-[13px] text-err">
      <span>{message}</span> {reloaded && <span>{t("challenges.reloaded")}</span>}{" "}
      {requestId !== null && <span className="font-mono text-[11px] text-muted-foreground">{requestId}</span>}
    </div>
  );
}

export function ChallengeList(props: ListProps) {
  const { entries, languages, starting, refusal, refreshing, held = false, notice, onStart, onRefresh, flags, unread = null } = props;
  const { t } = useTranslation("play");
  const { box, sending } = useReturnedFocus<HTMLElement>(refreshing);
  // A solve is announced, and stays said until the next submission: the read that shows the row
  // solved clears `unread` at once.
  const [heard, setHeard] = useState(false);
  const solved = (flags?.submitting.size ?? 0) === 0 && (unread !== null || heard);
  if (solved !== heard) setHeard(solved);
  return (
    <Panel
      ref={box}
      id="challenges-heading"
      title={t("challenges.heading")}
      icon={<Flag aria-hidden="true" />}
      actions={
        <button
          type="button"
          disabled={refreshing}
          className={button({ kind: "ghost", size: "small" })}
          onClick={() => {
            sending();
            onRefresh();
          }}
        >
          <RefreshCw aria-hidden="true" />
          {refreshing ? t("page.refreshing") : t("page.refresh")}
        </button>
      }
    >
      {notice}
      {refusal !== null && <StartRefusal problem={refusal.problem} entries={entries} languages={languages} />}
      <p role="status" className="sr-only">
        {solved ? t("flag.solved") : ""}
      </p>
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
    </Panel>
  );
}
