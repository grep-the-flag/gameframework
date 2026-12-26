import { Fragment } from "react";
import { useTranslation } from "react-i18next";
import type { PlayerDashboard } from "@/api/endpoints";
import { AuthoredText } from "@/content/AuthoredText";
import { pickText, type Languages } from "@/i18n/content";
import { ActiveChallenge } from "./ActiveChallenge";
import type { FlagControl } from "./FlagForm";

export type Entry = PlayerDashboard["challenges"][number];
export type RowProps = {
  entry: Entry;
  languages: Languages;
  busy: boolean;
  held?: boolean;
  onStart: (challengeId: string) => void;
  flag?: FlagControl;
  // The flag route has answered that this challenge is solved and no read has shown it yet
  // (RULING-022): the row says solved over everything else as it was served.
  unread?: boolean;
};

const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });

// One served entry as served (api-surface.md §2.7): its title and game title, what it requires, its
// points, its state and, once solved, when. Start stands where the entry says `offered` and nowhere
// else: nothing here derives an offer, a title or a state.
export function ChallengeRow({ entry, languages, busy, held = false, onStart, flag, unread = false }: RowProps) {
  const { t } = useTranslation("play");
  const state = unread ? "solved" : entry.state;
  const title = pickText(entry.title, languages);
  const game = pickText(entry.game_title, languages);
  const requires = entry.requires.flatMap((required) => pickText(required.title, languages) ?? []);
  const solvedAt = "solved_at" in entry ? entry.solved_at : undefined;
  const solvedText = entry.state === "solved" && "text" in entry ? pickText(entry.text, languages) : undefined;
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-border px-4 py-3 first:border-t-0" data-state={state}>
      <div className="min-w-0 flex-1">
        <div className="font-bold">{title !== undefined && <AuthoredText text={title} />}</div>
        <div className="flex flex-wrap gap-x-3 text-sm text-muted-foreground">
          {requires.length > 0 && (
            <span>
              {t("row.requires")}{" "}
              {requires.map((required, index) => (
                <Fragment key={index}>
                  {index > 0 && ", "}
                  <AuthoredText text={required} />
                </Fragment>
              ))}
            </span>
          )}
          {game !== undefined && (
            <span>
              {t("row.game")} <AuthoredText text={game} />
            </span>
          )}
          {solvedAt !== undefined && <time dateTime={solvedAt}>{t("row.solved", { time: clock.format(new Date(solvedAt)) })}</time>}
        </div>
      </div>
      <span className="font-mono text-sm">{entry.points}</span>
      <span className="rounded border border-border px-2 py-0.5 text-xs uppercase tracking-wide">{t(`state.${state}`)}</span>
      {entry.offered && (
        <button
          type="button"
          disabled={busy || held}
          className="rounded-md bg-primary px-3 py-1.5 text-sm text-primary-foreground disabled:opacity-50"
          onClick={() => onStart(entry.id)}
        >
          {busy ? t("row.starting") : t("row.start")}
        </button>
      )}
      {unread ? null : solvedText === undefined ? (
        <ActiveChallenge entry={entry} languages={languages} flag={flag} />
      ) : (
        <details className="basis-full text-sm">
          <summary className="cursor-pointer">{t("row.showText")}</summary>
          <p className="mt-2">
            <AuthoredText text={solvedText} />
          </p>
        </details>
      )}
    </li>
  );
}
