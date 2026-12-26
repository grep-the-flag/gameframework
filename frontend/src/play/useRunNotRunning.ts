import { useTranslation } from "react-i18next";
import type { ApiProblem } from "@/api/problem";
import { messageOf } from "@/i18n/errors";

const STATUSES = ["created", "running", "paused", "finished"] as const;

// The sentence of a `run_not_running` refusal names the run's status, from the answer's
// `run_status` (api-surface.md §2.7); a value that is none of the documented ones leaves the
// generic message. Any other code: undefined, so the notice takes the map's own sentence.
export function useRunNotRunning(problem: ApiProblem | null): string | undefined {
  const { t } = useTranslation("play");
  const { t: errors } = useTranslation("errors");
  if (problem === null || messageOf(problem).key !== "runNotRunning") return undefined;
  const status = STATUSES.find((candidate) => candidate === problem.extensions.run_status);
  return status === undefined ? errors("generic") : errors("runNotRunning", { status: t(`run.status.${status}`) });
}
