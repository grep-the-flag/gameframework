import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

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
    <section aria-labelledby="splash-title" className="mx-auto mt-16 max-w-lg rounded-lg border border-border bg-card p-6">
      <h1 id="splash-title" className="mb-3 text-lg font-bold">
        {title}
      </h1>
      {body !== null && <p className="mb-4 text-muted-foreground">{body}</p>}
      {target !== null && !ended && (
        <>
          <p className="mb-3">{t("splash.startsAt", { when })}</p>
          <div
            role="timer"
            aria-label={t("splash.timerLabel", {
              days: t("splash.dayCount", { count: days }),
              hours: t("splash.hourCount", { count: hours }),
              minutes: t("splash.minuteCount", { count: minutes }),
              seconds: t("splash.secondCount", { count: seconds }),
            })}
            className="mb-4 flex gap-4"
          >
            {cells.map(({ value, unit }) => (
              <div key={unit} className="text-center">
                <div className="font-mono text-2xl font-bold">{t("splash.digits", { value: pad(value) })}</div>
                <div className="text-xs text-muted-foreground">{unit}</div>
              </div>
            ))}
          </div>
        </>
      )}
      <button type="button" className="w-full rounded-md border border-border px-4 py-2" onClick={onBack}>
        {t("splash.back")}
      </button>
    </section>
  );
}
