import { Check, Circle, Clock, Lock, TriangleAlert, type LucideIcon } from "lucide-react";
import { Fragment } from "react";
import { useTranslation } from "react-i18next";
import type { PlayerDashboard } from "@/api/endpoints";
import { button } from "@/components/button";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { AuthoredText } from "@/content/AuthoredText";
import { pick, type Languages } from "@/i18n/content";
import { cn } from "@/lib/utils";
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

// Each state's icon and colours (`ui-mocks/player.html`, `.row`); the state is said by its chip.
const NEUTRAL = "border-border text-muted-foreground";
const ACTIVE = { icon: Clock, tint: "text-accent-text", chip: "border-accent-dim text-accent-text" };
const LOOK: Record<Entry["state"], { icon: LucideIcon; tint: string; chip: string }> = {
  locked: { icon: Lock, tint: "text-muted-foreground", chip: NEUTRAL },
  startable: { icon: Circle, tint: "text-muted-foreground", chip: NEUTRAL },
  provisioning: ACTIVE,
  active: ACTIVE,
  solved: { icon: Check, tint: "text-ok", chip: "border-ok-border text-ok" },
  provision_failed: { icon: TriangleAlert, tint: "text-err", chip: "border-destructive text-err" },
};

// One served entry as served (api-surface.md §2.7): its title and game title, what it requires, its
// points, its state and, once solved, when. Start stands where the entry says `offered` and nowhere
// else: nothing here derives an offer, a title or a state.
export function ChallengeRow({ entry, languages, busy, held = false, onStart, flag, unread = false }: RowProps) {
  const { t } = useTranslation("play");
  const state = unread ? "solved" : entry.state;
  const title = pick(entry.title, languages);
  const game = pick(entry.game_title, languages);
  const requires = entry.requires.flatMap((required) => pick(required.title, languages) ?? []);
  const solvedAt = "solved_at" in entry ? entry.solved_at : undefined;
  const solvedText = entry.state === "solved" && "text" in entry ? pick(entry.text, languages) : undefined;
  const { box, sending } = useReturnedFocus<HTMLLIElement>(busy || (flag?.busy ?? false));
  const { icon: Icon, tint, chip } = LOOK[state];
  return (
    <li
      ref={box}
      tabIndex={-1}
      className={cn(
        "flex flex-wrap items-center gap-x-3.5 gap-y-2 border-b border-l-[3px] border-border border-l-transparent px-4 py-[13px] last:border-b-0",
        state === "active" && "border-l-primary bg-primary/6",
      )}
      data-state={state}
    >
      <Icon aria-hidden="true" className={cn("size-[17px] shrink-0", tint)} />
      <div className="min-w-0 flex-1 basis-40">
        <div className={cn("font-mono text-[13.5px] font-semibold break-words", state === "locked" && "text-muted-foreground")}>
          {title !== undefined && <AuthoredText text={title.text} lang={title.lang} />}
        </div>
        <div className="flex flex-wrap gap-x-3 text-xs break-words text-muted-foreground">
          {requires.length > 0 && (
            <span>
              {t("row.requires")}{" "}
              {requires.map((required, index) => (
                <Fragment key={index}>
                  {index > 0 && ", "}
                  <AuthoredText text={required.text} lang={required.lang} />
                </Fragment>
              ))}
            </span>
          )}
          {game !== undefined && (
            <span>
              {t("row.game")} <AuthoredText text={game.text} lang={game.lang} />
            </span>
          )}
          {solvedAt !== undefined && <time dateTime={solvedAt}>{t("row.solved", { time: clock.format(new Date(solvedAt)) })}</time>}
        </div>
      </div>
      <span className={cn("font-mono text-[12.5px]", state === "solved" ? "text-ok" : "text-muted-foreground")}>{entry.points}</span>
      <span className={cn("rounded border px-2 py-[3px] font-mono text-[10.5px] tracking-wide uppercase", chip)}>{t(`state.${state}`)}</span>
      {entry.offered && (
        <button
          type="button"
          disabled={busy || held}
          className={button({ size: "small" })}
          onClick={() => {
            sending();
            onStart(entry.id);
          }}
        >
          {busy ? t("row.starting") : t("row.start")}
        </button>
      )}
      {unread ? null : solvedText === undefined ? (
        <ActiveChallenge
          entry={entry}
          languages={languages}
          flag={
            flag && {
              ...flag,
              onSubmit: (value) => {
                sending();
                return flag.onSubmit(value);
              },
            }
          }
        />
      ) : (
        <details className="basis-full text-[13.5px]">
          <summary className="cursor-pointer text-xs font-semibold text-muted-foreground">{t("row.showText")}</summary>
          <p className="mt-1 rounded-[8px] border border-border bg-muted px-3.5 py-3 break-words text-story-ink">
            <AuthoredText text={solvedText.text} lang={solvedText.lang} />
          </p>
        </details>
      )}
    </li>
  );
}
