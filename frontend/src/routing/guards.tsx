import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Navigate, useLocation } from "react-router";
import type { ApiProblem } from "@/api/problem";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { useSession } from "@/session/useSession";
import { destination, type Route } from "./routes";

export type Screens = Readonly<Record<string, () => ReactNode>>;

export function SessionLoading() {
  const { t } = useTranslation("auth");
  return <div role="status" aria-label={t("session.loading")} className="mx-auto mt-16 size-8 animate-spin rounded-full border-2 border-border border-t-primary motion-reduce:animate-none" />;
}

// The state that the server did not answer (Q33, point 4): the generic message, a way to try
// again, no login form. The session is read again on the person's action alone.
function SessionUnanswered({ problem }: { problem: ApiProblem }) {
  const { t } = useTranslation("auth");
  const { retry } = useSession();
  return (
    <section aria-labelledby="session-unanswered" className="mx-auto mt-16 max-w-lg rounded-lg border border-border bg-card p-6">
      <h2 id="session-unanswered" className="mb-3 text-lg font-bold">
        {t("session.unansweredTitle")}
      </h2>
      <ProblemNotice problem={problem} />
      <p className="my-3 text-muted-foreground">{t("session.unansweredBody")}</p>
      <button type="button" className="rounded-md bg-primary px-4 py-2 text-primary-foreground" onClick={retry}>
        {t("session.tryAgain")}
      </button>
    </section>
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
  return screens[pathname]?.() ?? null;
}
