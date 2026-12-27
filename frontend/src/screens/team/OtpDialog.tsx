import { useEffect, useRef, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Modal, ModalFoot } from "@/components/Modal";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { AuthoredText } from "@/content/AuthoredText";
import { ProblemNotice } from "@/layout/ProblemNotice";
import type { Issued } from "@/play/usePlayerDashboard";

type Code = { otp: string; expiresAt: string };
type Shown = {
  code: Code | null;
  // The code that stood has passed its time; it is held no longer.
  expired: boolean;
  problem: ApiProblem | null;
  // A replacement was not answered: whether a new code was issued is unknown.
  unknown: boolean;
};
const NOTHING: Shown = { code: null, expired: false, problem: null, unknown: false };

// Never left the page, so nothing on the server changed.
const NEVER_SENT = new Set<string>(["session_held", "csrf_unavailable"]);
// May have been issued all the same: no answer, an answer that is no Problem, and a `500`, since
// the server may have superseded the old code before what followed it failed (RULING-021, 027;
// PLAN-T18-006).
const MAY_HAVE_ISSUED = new Set<string>(["no_answer", "not_a_problem", "internal_error"]);

const passed = (expiresAt: string) => Date.parse(expiresAt) <= Date.now();
const clock = (iso: string) => new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(new Date(iso));

// What the dialog shows after an answer. A refusal leaves a standing code with its expiry, since a
// new code supersedes the old only when it is issued; a replacement that may have been issued takes
// it away.
function after(was: Shown, answer: Issued): Shown {
  if (!("problem" in answer)) return passed(answer.expiresAt) ? { ...NOTHING, expired: true } : { ...NOTHING, code: answer };
  const { problem } = answer;
  if (NEVER_SENT.has(problem.code)) return { ...was, problem };
  const replacing = was.code !== null || was.expired || was.unknown;
  if (replacing && MAY_HAVE_ISSUED.has(problem.code)) return { ...NOTHING, problem, unknown: true };
  return { ...was, problem, unknown: false };
}

// A member's access code (`ui-mocks/player-play.html`, `team.otp-dialog-*`): issued as the dialog
// opens, shown once, held by this dialog alone and gone with it. Where an answer belongs to an
// earlier time of the page, `onIssue` answers null and the dialog closes.
export function OtpDialog({
  member,
  eligible,
  busy,
  held,
  onIssue,
  onClose,
}: {
  member: string;
  eligible: boolean;
  busy: boolean;
  held: boolean;
  onIssue: () => Promise<Issued | null>;
  onClose: () => void;
}) {
  const { t } = useTranslation("team");
  const [shown, setShown] = useState<Shown>(NOTHING);
  const { code, expired, problem, unknown } = shown;
  const { box, sending } = useReturnedFocus<HTMLDivElement>(busy);

  function ask() {
    void onIssue().then((answer) => {
      if (answer === null) onClose();
      else setShown((was) => after(was, answer));
    });
  }

  // Opening the dialog is the one intent to issue: it asks once.
  const asked = useRef(false);
  useEffect(() => {
    if (asked.current) return;
    asked.current = true;
    ask();
  });

  // The clock is read every second rather than once at the expiry, so that a page that slept does
  // not keep a code past its time.
  const expiresAt = code?.expiresAt ?? null;
  useEffect(() => {
    if (expiresAt === null) return;
    const timer = setInterval(() => {
      if (passed(expiresAt)) setShown((was) => (was.code?.expiresAt === expiresAt ? { ...was, code: null, expired: true } : was));
    }, 1_000);
    return () => clearInterval(timer);
  }, [expiresAt]);

  const offersAnother = busy || (eligible && (code !== null || expired || unknown));
  return (
    <Modal title={<Trans t={t} i18nKey="otp.title" components={{ name: <AuthoredText text={member} /> }} />} onClose={onClose}>
      {/* The box holds the foot too: the button that asks for another code gets its focus back. */}
      <div ref={box} tabIndex={-1}>
        <div className="grid gap-3">
          {problem !== null && <ProblemNotice problem={problem} message={problem.code === "object_not_found" ? t("otp.notInTeam") : undefined} />}
          {unknown && <p>{t("otp.unknown")}</p>}
          {code !== null && (
            <>
              <p className="rounded-lg border border-border bg-background py-3 text-center font-mono text-[30px] tracking-[.22em] break-all text-accent-text">{code.otp}</p>
              <p className="text-center text-[13px] text-muted-foreground">{t("otp.shown", { time: clock(code.expiresAt) })}</p>
            </>
          )}
          {expired && !unknown && <p>{t("otp.expired")}</p>}
        </div>
        <ModalFoot>
          <button type="button" className={button({ kind: "ghost" })} onClick={onClose}>
            {t("otp.close")}
          </button>
          {offersAnother && (
            <button
              type="button"
              disabled={busy || held}
              aria-busy={busy}
              className={button()}
              onClick={() => {
                sending();
                ask();
              }}
            >
              {busy ? t("otp.issuing") : unknown ? t("otp.retry") : t("otp.again")}
            </button>
          )}
        </ModalFoot>
      </div>
    </Modal>
  );
}
