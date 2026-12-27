import { useEffect, useState, type FormEvent, type RefObject } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "react-router";
import { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Modal, ModalFoot } from "@/components/Modal";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { useWait } from "@/i18n/errors";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { useSession } from "@/session/useSession";
import { Field } from "../auth/Field";
import { refusalOf, type FieldName, type Mark, type Refusal } from "./refusals";

// The voluntary change (Q33 point 3; `ui-mocks/player-auth.html`, `auth.change-voluntary*`): a
// dialog from the user menu, for participants and staff alike, with a way back that closes it
// with nothing sent. The success shows in the dialog where the session read leaves the person on
// the same route; where it sends them elsewhere the landing wins (RULING-013). Its state belongs
// to the user it opened for: the menu is keyed by the session's user (PLAN-T15-016).
const NONE: Refusal = { marks: {}, banner: null };
const OFFERED: FieldName[] = ["current", "next"];

export function ChangePasswordDialog({ onClose, finalFocus }: { onClose: () => void; finalFocus?: RefObject<HTMLElement | null> }) {
  const { t } = useTranslation("auth");
  const { voluntaryChange } = useSession();
  const { pathname } = useLocation();
  const [openedAt] = useState(pathname);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [refusal, setRefusal] = useState<Refusal>(NONE);
  const wait = useWait(refusal.banner?.retryAfter ?? null);
  const { box, sending } = useReturnedFocus<HTMLDivElement>(busy);

  // Where the read after the change sends the person elsewhere, the dialog is gone with the route.
  useEffect(() => {
    if (pathname !== openedAt) onClose();
  }, [pathname, openedAt, onClose]);

  const text = (mark: Mark | undefined): string | null => {
    if (mark === undefined) return null;
    return mark === "currentWrong" ? t("password.currentWrong") : t("password.fieldInvalid");
  };

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    sending();
    setBusy(true);
    setRefusal(NONE);
    try {
      await voluntaryChange({ current, next });
      setDone(true);
    } catch (error) {
      const refused = error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
      setRefusal(refusalOf(refused, OFFERED));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal title={t("dialog.title")} onClose={onClose} finalFocus={finalFocus}>
      <div ref={box} tabIndex={-1}>
        {/* There before it is said, so that it is announced. */}
        <p role="status" className={done ? "rounded-lg border border-ok-border px-3 py-2.5 text-[13px] text-ok" : "sr-only"}>
          {done ? t("dialog.done") : ""}
        </p>
        {done ? (
          <ModalFoot>
            <button type="button" className={button({ kind: "ghost", size: "small" })} onClick={onClose}>
              {t("dialog.close")}
            </button>
          </ModalFoot>
        ) : (
          <form onSubmit={(event) => void submit(event)}>
            {refusal.banner !== null && (
              <div className="mb-3">
                <ProblemNotice problem={refusal.banner} message={refusal.banner.code === "source_blocked" ? t("password.sourceBlocked", { wait }) : undefined} />
              </div>
            )}
            <Field label={t("dialog.current")} type="password" value={current} onChange={setCurrent} autoComplete="current-password" error={text(refusal.marks.current)} />
            <Field label={t("dialog.new")} type="password" value={next} onChange={setNext} autoComplete="new-password" hint={t("password.newHint")} error={text(refusal.marks.next)} />
            <ModalFoot>
              <button type="button" className={button({ kind: "ghost" })} onClick={onClose}>
                {t("dialog.cancel")}
              </button>
              <button type="submit" disabled={busy} aria-busy={busy} className={button()}>
                {busy ? t("dialog.saving") : t("dialog.save")}
              </button>
            </ModalFoot>
          </form>
        )}
      </div>
    </Modal>
  );
}
