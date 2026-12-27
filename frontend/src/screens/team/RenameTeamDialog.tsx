import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Modal, ModalFoot } from "@/components/Modal";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { ProblemNotice } from "@/layout/ProblemNotice";
import type { Renamed } from "@/play/usePlayerDashboard";
import { Field } from "../auth/Field";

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
  const { box, sending } = useReturnedFocus<HTMLFormElement>(busy);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || held) return;
    sending();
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
    <Modal title={t("rename.title")} onClose={onClose}>
      <form ref={box} tabIndex={-1} onSubmit={(event) => void submit(event)}>
        {refusal !== null && (
          <div className="mb-3">
            <ProblemNotice problem={refusal} />
          </div>
        )}
        <Field label={t("rename.name")} value={typed} onChange={setTyped} autoComplete="off" error={marked ? t("rename.fieldInvalid") : null} />
        <ModalFoot>
          <button type="button" className={button({ kind: "ghost" })} onClick={onClose}>
            {t("rename.cancel")}
          </button>
          <button type="submit" disabled={busy || held} aria-busy={busy} className={button()}>
            {busy ? t("rename.saving") : t("rename.save")}
          </button>
        </ModalFoot>
      </form>
    </Modal>
  );
}
