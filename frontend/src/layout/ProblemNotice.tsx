import type { ReactNode } from "react";
import type { ApiProblem } from "@/api/problem";
import { useProblemText } from "@/i18n/errors";

// A refusal as the person sees it: the message its code maps to, and the request id when the answer
// carried one (Q8, point 5). Never the `detail`. What the refusal leaves to do stands inside it
// (`ui-mocks/player-auth.html`, `.banner`).
export function ProblemNotice({ problem, message: own, children }: { problem: ApiProblem; message?: string; children?: ReactNode }) {
  const { message, requestId } = useProblemText(problem);
  return (
    <div role="alert" className="grid justify-items-start gap-1.5 rounded-lg border border-destructive bg-err-bg px-3 py-2.5 text-[13px] break-words text-err">
      <span>{own ?? message}</span>
      {requestId !== null && <span className="font-mono text-[11px] break-all text-muted-foreground">{requestId}</span>}
      {children}
    </div>
  );
}
