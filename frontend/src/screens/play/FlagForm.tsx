import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { messageOf } from "@/i18n/errors";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { useRunNotRunning } from "@/play/useRunNotRunning";
import { Field } from "@/screens/auth/Field";

export type FlagControl = {
  busy: boolean;
  // The session is held: nothing is sent (PLAN-T16-013).
  held: boolean;
  refusal: ApiProblem | null;
  // Null where nothing was sent; otherwise settles when the submission does, whatever its outcome.
  onSubmit: (flag: string) => Promise<void> | null;
};

// The flag field of an active challenge that takes one (api-surface.md §2.7; the mock's
// `play.row-active-flag-field`). What is typed is sent as typed, once, and the field is emptied
// when that submission settles. The client has no rule of its own about a flag: a refusal is the
// server's, said from its code, at the field where it is about what was typed and above the form
// otherwise.
export function FlagForm({ busy, held, refusal, onSubmit }: FlagControl) {
  const { t } = useTranslation("play");
  const { t: errors } = useTranslation("errors");
  const [flag, setFlag] = useState("");
  const status = useRunNotRunning(refusal);
  let atField: string | null = null;
  if (refusal?.code === "flag_incorrect") atField = errors(messageOf(refusal).key);
  else if (refusal?.code === "request_invalid" && refusal.fields.some(({ field }) => field === "body.flag")) atField = t("flag.notAccepted");

  function submit(event: FormEvent) {
    event.preventDefault();
    void onSubmit(flag)?.then(() => setFlag(""));
  }

  return (
    <form className="mt-3" onSubmit={submit}>
      {refusal !== null && atField === null && (
        <div className="mb-3">
          <ProblemNotice problem={refusal} message={status} />
        </div>
      )}
      <Field label={t("flag.label")} value={flag} onChange={setFlag} error={atField} mono autoComplete="off" readOnly={busy} />
      <button type="submit" disabled={busy || held} aria-busy={busy} className="rounded-md bg-primary px-3 py-1.5 text-sm text-primary-foreground disabled:opacity-50">
        {busy ? t("flag.submitting") : t("flag.submit")}
      </button>
    </form>
  );
}
