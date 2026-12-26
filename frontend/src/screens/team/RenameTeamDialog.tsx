import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { ProblemNotice } from "@/layout/ProblemNotice";
import type { Renamed } from "@/play/usePlayerDashboard";
import { Field } from "../auth/Field";
import { TeamDialog } from "./TeamDialog";

// The captain's rename (`ui-mocks/player-play.html`, `team.rename-dialog`). The name is sent as
// typed and no rule of the client's is applied to it (inventory ruling F8): a refusal of it marks
// the field. Where the answer belongs to an earlier time of the page, `onRename` answers null and
// the form stays as it was before the send, the typed name in it.
export function RenameTeamDialog({
  name,
  busy,
  held,
  onRename,
  onClose,
}: {
  name: string;
  busy: boolean;
  held: boolean;
  onRename: (name: string) => Promise<Renamed | null>;
  onClose: () => void;
}) {
  const { t } = useTranslation("team");
  const [typed, setTyped] = useState(name);
  const [marked, setMarked] = useState(false);
  const [refusal, setRefusal] = useState<ApiProblem | null>(null);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || held) return;
    setMarked(false);
    setRefusal(null);
    const answered = await onRename(typed);
    if (answered === null) return;
    const { problem } = answered;
    if (problem === null) onClose();
    else if (problem.code === "request_invalid" && problem.fields.some(({ field }) => field === "body.name")) setMarked(true);
    else setRefusal(problem);
  }

  return (
    <TeamDialog title={t("rename.title")} onClose={onClose}>
      <form onSubmit={(event) => void submit(event)}>
        {refusal !== null && <ProblemNotice problem={refusal} />}
        <div className="mt-3">
          <Field label={t("rename.name")} value={typed} onChange={setTyped} autoComplete="off" error={marked ? t("rename.fieldInvalid") : null} />
        </div>
        <div className="flex justify-end gap-2">
          <button type="button" className="rounded-md border border-border px-4 py-2" onClick={onClose}>
            {t("rename.cancel")}
          </button>
          <button type="submit" disabled={busy || held} aria-busy={busy} className="rounded-md bg-primary px-4 py-2 text-primary-foreground disabled:opacity-60">
            {busy ? t("rename.saving") : t("rename.save")}
          </button>
        </div>
      </form>
    </TeamDialog>
  );
}
