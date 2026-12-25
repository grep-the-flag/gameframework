import { Dialog } from "@base-ui/react/dialog";
import { useEffect, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "react-router";
import { ApiProblem } from "@/api/problem";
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

export function ChangePasswordDialog({ onClose }: { onClose: () => void }) {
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
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-20 bg-black/50" />
        <Dialog.Popup className="fixed top-1/2 left-1/2 z-30 w-[min(92vw,26rem)] -translate-x-1/2 -translate-y-1/2 rounded-lg border border-border bg-card p-6 shadow-lg">
          <Dialog.Title className="mb-3 text-lg font-bold">{t("dialog.title")}</Dialog.Title>
          {done ? (
            <div>
              <p className="mb-4">{t("dialog.done")}</p>
              <button type="button" className="w-full rounded-md bg-primary px-4 py-2 text-primary-foreground" onClick={onClose}>
                {t("dialog.close")}
              </button>
            </div>
          ) : (
            <form onSubmit={(event) => void submit(event)}>
              {refusal.banner !== null && (
                <ProblemNotice problem={refusal.banner} message={refusal.banner.code === "source_blocked" ? t("password.sourceBlocked", { wait }) : undefined} />
              )}
              <div className="mt-3">
                <Field label={t("dialog.current")} type="password" value={current} onChange={setCurrent} autoComplete="current-password" error={text(refusal.marks.current)} />
                <Field label={t("dialog.new")} type="password" value={next} onChange={setNext} autoComplete="new-password" error={text(refusal.marks.next)} />
              </div>
              <div className="flex justify-end gap-2">
                <button type="button" className="rounded-md border border-border px-4 py-2" onClick={onClose}>
                  {t("dialog.cancel")}
                </button>
                <button type="submit" disabled={busy} aria-busy={busy} className="rounded-md bg-primary px-4 py-2 text-primary-foreground disabled:opacity-60">
                  {busy ? t("dialog.saving") : t("dialog.save")}
                </button>
              </div>
            </form>
          )}
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
