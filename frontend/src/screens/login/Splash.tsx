import { Clock } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { usePageTitle } from "@/layout/usePageTitle";

// The mission-briefing splash (Concept §1; api-surface.md §2.2, `run_not_started`; Q17, PLAN-062):
// the pre-event state a participant's login is answered with, counting down to `scheduled_start`,
// showing no countdown when there is none, and offering the way back to the form at any time. It
// sends no request, at the countdown's end or ever.
const SECOND = 1000;
const pad = (value: number) => String(value).padStart(2, "0");

function startOf(scheduledStart: string | null): number | null {
  if (scheduledStart === null) return null;
  const parsed = Date.parse(scheduledStart);
  return Number.isNaN(parsed) ? null : parsed;
}

export function Splash({ scheduledStart, onBack }: { scheduledStart: string | null; onBack: () => void }) {
  const { t, i18n } = useTranslation("auth");
  const target = startOf(scheduledStart);
  const [now, setNow] = useState(() => Date.now());
  const ended = target !== null && now >= target;
  useEffect(() => {
    if (target === null || ended) return;
    const tick = setInterval(() => setNow(Date.now()), SECOND);
    return () => clearInterval(tick);
  }, [target, ended]);

  let title = t("splash.notBegunTitle");
  let body: string | null = t("splash.notBegunBody");
  if (target !== null && ended) {
    title = t("splash.endedTitle");
    body = t("splash.endedBody");
  } else if (target !== null) {
    title = t("splash.soonTitle");
    body = null;
  }

  usePageTitle(title);

  const left = target === null ? 0 : Math.max(0, Math.floor((target - now) / SECOND));
  const days = Math.floor(left / 86_400);
  const hours = Math.floor((left % 86_400) / 3_600);
  const minutes = Math.floor((left % 3_600) / 60);
  const seconds = left % 60;
  const cells = [
    { value: days, unit: t("splash.days") },
    { value: hours, unit: t("splash.hours") },
    { value: minutes, unit: t("splash.minutes") },
    { value: seconds, unit: t("splash.seconds") },
  ];
  const when =
    target === null
      ? ""
      : new Intl.DateTimeFormat(i18n.language, { weekday: "long", day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" }).format(
          new Date(target),
        );

  return (
    <Panel id="splash-title" level={1} title={title} icon={<Clock aria-hidden="true" />} className="mx-auto mt-10 w-full max-w-[430px]">
      <div className="grid gap-4 p-5 text-center">
        {body !== null && <p className="text-muted-foreground">{body}</p>}
        {target !== null && !ended && (
          <>
            <p className="text-[13px] text-muted-foreground">{t("splash.startsAt", { when })}</p>
            <div
              role="timer"
              aria-label={t("splash.timerLabel", {
                days: t("splash.dayCount", { count: days }),
                hours: t("splash.hourCount", { count: hours }),
                minutes: t("splash.minuteCount", { count: minutes }),
                seconds: t("splash.secondCount", { count: seconds }),
              })}
              className="flex flex-wrap justify-center gap-5"
            >
              {cells.map(({ value, unit }) => (
                <div key={unit}>
                  <div className="font-mono text-[28px] font-semibold text-accent-text">{t("splash.digits", { value: pad(value) })}</div>
                  <div className="text-[10.5px] tracking-[.1em] text-muted-foreground uppercase">{unit}</div>
                </div>
              ))}
            </div>
          </>
        )}
        <button type="button" className={button({ kind: "ghost", className: "w-full" })} onClick={onBack}>
          {t("splash.back")}
        </button>
      </div>
    </Panel>
  );
}
