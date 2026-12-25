import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { readPrivacyNotice } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { AuthoredText } from "@/content/AuthoredText";
import { ProblemNotice } from "@/layout/ProblemNotice";

// The privacy page (Q14; `ui-mocks/player-auth.html`, `shell.privacy-*`): the served notice as
// authored text, the page of a run without one, and the failure that replaces the whole view with
// a way to try again. Only `object_not_found` says that there is no notice.
type View =
  | { status: "reading" }
  | { status: "notice"; text: string }
  | { status: "none" }
  | { status: "failed"; problem: ApiProblem };

export function PrivacyScreen() {
  const { t } = useTranslation();
  const [attempt, setAttempt] = useState(0);
  const [view, setView] = useState<View>({ status: "reading" });
  useEffect(() => {
    let current = true;
    readPrivacyNotice().then(
      (body) => {
        if (current) setView({ status: "notice", text: body.privacy_notice_md });
      },
      (error: unknown) => {
        if (!current) return;
        const problem = error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
        setView(problem.code === "object_not_found" ? { status: "none" } : { status: "failed", problem });
      },
    );
    return () => {
      current = false;
    };
  }, [attempt]);
  function tryAgain() {
    setView({ status: "reading" });
    setAttempt((previous) => previous + 1);
  }
  return (
    <section className="mx-auto w-full max-w-[900px] rounded-lg border border-border bg-card">
      <h1 className="border-b border-border px-4 py-3 text-base font-bold">{t("shell.privacy")}</h1>
      <div className="p-4">
        {view.status === "reading" && (
          <div
            role="status"
            aria-label={t("shell.loading")}
            className="mx-auto my-6 size-8 animate-spin rounded-full border-2 border-border border-t-primary motion-reduce:animate-none"
          />
        )}
        {view.status === "notice" && (
          <div className="max-w-[80ch] text-[14.5px] leading-relaxed">
            <AuthoredText text={view.text} />
          </div>
        )}
        {view.status === "none" && <p className="text-muted-foreground">{t("shell.privacyNone")}</p>}
        {view.status === "failed" && (
          <div>
            <ProblemNotice problem={view.problem} />
            <button type="button" className="mt-3 rounded-md border border-border px-3 py-1.5 text-sm" onClick={tryAgain}>
              {t("shell.tryAgain")}
            </button>
          </div>
        )}
      </div>
    </section>
  );
}
