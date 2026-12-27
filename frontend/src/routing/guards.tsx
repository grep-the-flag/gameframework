import { Fragment, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Navigate, useLocation } from "react-router";
import type { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { usePageTitle } from "@/layout/usePageTitle";
import { useSession } from "@/session/useSession";
import { destination, type Route } from "./routes";

export type Screens = Readonly<Record<string, () => ReactNode>>;

export function SessionLoading() {
  const { t } = useTranslation("auth");
  return (
    <>
      <h1 className="sr-only">{t("session.loading")}</h1>
      <div role="status" aria-label={t("session.loading")} className="mx-auto mt-16 size-8 animate-spin rounded-full border-2 border-border border-t-primary motion-reduce:animate-none" />
    </>
  );
}

// The state that the server did not answer (Q33, point 4): the generic message, a way to try
// again, no login form. The session is read again on the person's action alone.
function SessionUnanswered({ problem }: { problem: ApiProblem }) {
  const { t } = useTranslation("auth");
  const { retry } = useSession();
  usePageTitle(t("session.unansweredTitle"));
  return (
    <Panel id="session-unanswered" level={1} title={t("session.unansweredTitle")} className="mx-auto mt-10 w-full max-w-[560px]">
      <div className="grid gap-3 p-5">
        <ProblemNotice problem={problem} />
        <p className="text-muted-foreground">{t("session.unansweredBody")}</p>
        <button type="button" className={button({ className: "w-full" })} onClick={retry}>
          {t("session.tryAgain")}
        </button>
      </div>
    </Panel>
  );
}

// Each route shows its screen to the sessions its audience admits and sends every other session to
// its landing. A public route keeps its page when the session read is refused or unanswered.
export function Guard({ table, screens }: { table: readonly Route[]; screens: Screens }) {
  const { view } = useSession();
  const { pathname } = useLocation();
  if (view.status === "loading") return <SessionLoading />;
  const route = table.find((candidate) => candidate.path === pathname);
  if (view.status === "unanswered" && route?.audience !== "public") return <SessionUnanswered problem={view.problem} />;
  const place = destination(view.status === "live" ? view.session : null, pathname, table);
  if (place !== pathname) return <Navigate to={place} replace />;
  // Every screen is keyed by the session's user (PLAN-T15-018; Q33 point 1): a change of account on
  // the same route unmounts the screen and mounts a new one, so typed fields, a refusal and any
  // answer still in flight of the old one are dropped and never shown. The same user keeps the
  // screen, and with it what was typed.
  const user = view.status === "live" ? view.session.user_id : "none";
  return <Fragment key={user}>{screens[pathname]?.() ?? null}</Fragment>;
}
