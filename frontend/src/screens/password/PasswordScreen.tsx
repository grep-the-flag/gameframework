import { KeyRound } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { useWait } from "@/i18n/errors";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { usePageTitle } from "@/layout/usePageTitle";
import { useSession } from "@/session/useSession";
import { Field } from "../auth/Field";
import { refusalOf, type FieldName, type Mark, type Refusal } from "./refusals";

// The forced change inside the restricted session (api-surface.md §2.2; ADR-0007, "Onboarding,
// initial password and OTP"; `ui-mocks/player-auth.html`, `auth.change-forced-*`). A player is
// asked for the access code, a captain and a member of staff are not, each from the session's own
// fields, read when the screen is shown and again after a refusal (Q33, PLAN-021). The form asks
// for the current password unless the one typed at login is held for this user (Q20, PLAN-071).
// There is no way out: the session ends by itself (Q20).
const NONE: Refusal = { marks: {}, banner: null };

export function PasswordScreen() {
  const { t } = useTranslation("auth");
  const { t: errors } = useTranslation("errors");
  const { view, heldFor, retry, forcedChange } = useSession();
  const session = view.status === "live" ? view.session : null;
  const asksCode = session !== null && session.role === "player" && !session.is_captain;
  const asksCurrent = session === null || heldFor !== session.user_id;

  const [otp, setOtp] = useState("");
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<Refusal>(NONE);
  const wait = useWait(refusal.banner?.retryAfter ?? null);
  usePageTitle(t("password.title"));
  const { box, sending } = useReturnedFocus<HTMLElement>(busy);

  // The session is read when the screen is shown.
  useEffect(() => {
    retry();
  }, [retry]);
  // A captaincy that moved while the form was open: the form without the code, the refusal and the
  // typed code dropped, the held password kept (RULING-001 to 014, Q33 point 2).
  const [asked, setAsked] = useState(asksCode);
  if (asked !== asksCode) {
    setAsked(asksCode);
    if (!asksCode) {
      setOtp("");
      setRefusal(NONE);
    }
  }

  const offered: FieldName[] = [...(asksCode ? (["otp"] as const) : []), ...(asksCurrent ? (["current"] as const) : []), "next"];
  const text = (mark: Mark | undefined): string | null => {
    if (mark === undefined) return null;
    if (mark === "otpInvalid") return errors("otpInvalid");
    return mark === "currentWrong" ? t("password.currentWrong") : t("password.fieldInvalid");
  };

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    sending();
    setBusy(true);
    setRefusal(NONE);
    try {
      // A change answered with success is never sent again; the owner's one read decides the landing.
      await forcedChange({ current, next, ...(asksCode ? { otp } : {}) });
    } catch (error) {
      const refused = error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
      setRefusal(refusalOf(refused, offered));
      // The read after a refusal: a captaincy that moved decides whether the code is asked for.
      retry();
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel ref={box} id="password-title" level={1} title={t("password.title")} icon={<KeyRound aria-hidden="true" />} className="mx-auto mt-10 w-full max-w-[430px]">
      <div className="p-5">
        <p className="mb-3 text-[13px] text-muted-foreground">{t("password.intro")}</p>
        <form onSubmit={(event) => void submit(event)}>
          {refusal.banner !== null && (
            <div className="mb-3">
              <ProblemNotice problem={refusal.banner} message={refusal.banner.code === "source_blocked" ? t("password.sourceBlocked", { wait }) : undefined} />
            </div>
          )}
          {asksCode && <Field label={t("password.otp")} value={otp} onChange={setOtp} mono autoComplete="one-time-code" error={text(refusal.marks.otp)} />}
          {asksCurrent && (
            <Field label={t("password.current")} type="password" value={current} onChange={setCurrent} autoComplete="current-password" error={text(refusal.marks.current)} />
          )}
          <Field label={t("password.new")} type="password" value={next} onChange={setNext} autoComplete="new-password" hint={t("password.newHint")} error={text(refusal.marks.next)} />
          <button type="submit" disabled={busy} aria-busy={busy} className={button({ className: "w-full" })}>
            {busy ? t("password.saving") : t("password.save")}
          </button>
        </form>
      </div>
    </Panel>
  );
}
