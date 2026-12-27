import { ChevronLeft, Shield } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import { readPrivacyNotice } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { AuthoredText } from "@/content/AuthoredText";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { usePageTitle } from "@/layout/usePageTitle";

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
  usePageTitle(t("shell.privacy"));
  const { box, sending } = useReturnedFocus<HTMLElement>(view.status === "reading");
  function tryAgain() {
    sending();
    setView({ status: "reading" });
    setAttempt((previous) => previous + 1);
  }
  return (
    <div className="mx-auto flex w-full max-w-[900px] flex-col gap-3">
      <Link to="/" className="inline-flex items-center gap-1 self-start text-[13px] font-semibold text-accent-text underline-offset-2 hover:underline">
        <ChevronLeft aria-hidden="true" className="size-4" />
        {t("shell.back")}
      </Link>
      <Panel ref={box} id="privacy-heading" level={1} title={t("shell.privacy")} icon={<Shield aria-hidden="true" />}>
        <div className="p-5">
          {view.status === "reading" && (
            <div
              role="status"
              aria-label={t("shell.loading")}
              className="mx-auto my-6 size-8 animate-spin rounded-full border-2 border-border border-t-primary motion-reduce:animate-none"
            />
          )}
          {view.status === "notice" && (
            <div className="max-w-[80ch] text-[14.5px] leading-relaxed break-words text-story-ink">
              <AuthoredText text={view.text} />
            </div>
          )}
          {view.status === "none" && <p className="text-muted-foreground">{t("shell.privacyNone")}</p>}
          {view.status === "failed" && (
            <ProblemNotice problem={view.problem}>
              <button type="button" className={button({ kind: "ghost", size: "small" })} onClick={tryAgain}>
                {t("shell.tryAgain")}
              </button>
            </ProblemNotice>
          )}
        </div>
      </Panel>
    </div>
  );
}
