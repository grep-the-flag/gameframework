import type { ApiProblem } from "@/api/problem";
import { useProblemText } from "@/i18n/errors";

// A refusal as the person sees it: the message its code maps to, and the request id when the answer
// carried one (Q8, point 5). Never the `detail`.
export function ProblemNotice({ problem, message: own }: { problem: ApiProblem; message?: string }) {
  const { message, requestId } = useProblemText(problem);
  return (
    <div role="alert" className="mt-2 flex flex-wrap gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm">
      <span>{own ?? message}</span>
      {requestId !== null && <span className="font-mono text-xs text-muted-foreground">{requestId}</span>}
    </div>
  );
}
