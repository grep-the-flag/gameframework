import { LogIn } from "lucide-react";
import { useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { usePageTitle } from "@/layout/usePageTitle";
import { useSession } from "@/session/useSession";
import { Field } from "../auth/Field";
import { Splash } from "./Splash";

// The one login form for all four roles (api-surface.md §2.2; `ui-mocks/player-auth.html`,
// `auth.login-*`). Each answer is rendered from its code; a login answered with success is
// followed by the owner's one session read, which decides the landing, so this screen moves
// nobody itself. A participant before the run's start gets the splash (Q17).
export function LoginScreen() {
  const { t } = useTranslation("auth");
  const { view, login } = useSession();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<ApiProblem | null>(null);
  // The splash holds the run's `scheduled_start`, null when it has none.
  const [splash, setSplash] = useState<{ start: string | null } | null>(null);
  // The splash names the page itself while it stands.
  usePageTitle(splash === null ? t("login.title") : undefined);
  const { box, sending } = useReturnedFocus<HTMLElement>(busy);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    sending();
    setBusy(true);
    setProblem(null);
    try {
      await login(username, password);
      // Answered with success, the password leaves the form at once: the read that follows may find
      // no session and leave the form standing. The owner holds its own copy for the forced change.
      setPassword("");
    } catch (error) {
      const refused = error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
      if (refused.code === "run_not_started") {
        // The password is dropped when the splash is shown, the username stays (PLAN-062).
        const start = refused.extensions.scheduled_start;
        setPassword("");
        setSplash({ start: typeof start === "string" ? start : null });
      } else {
        setProblem(refused);
      }
    } finally {
      setBusy(false);
    }
  }

  if (splash !== null) return <Splash scheduledStart={splash.start} onBack={() => setSplash(null)} />;
  const ended = view.status === "signed-out" && view.ended;
  return (
    <Panel ref={box} id="login-title" level={1} title={t("login.title")} icon={<LogIn aria-hidden="true" />} className="mx-auto mt-10 w-full max-w-[430px]">
      <form className="p-5" onSubmit={(event) => void submit(event)}>
        {ended && (
          <p role="status" className="mb-3 rounded-lg border border-border bg-muted px-3 py-2.5 text-[13px]">
            {t("login.sessionEnded")}
          </p>
        )}
        {problem !== null && (
          <div className="mb-3">
            <ProblemNotice problem={problem} />
          </div>
        )}
        <Field label={t("login.username")} value={username} onChange={setUsername} autoComplete="username" />
        <Field label={t("login.password")} type="password" value={password} onChange={setPassword} autoComplete="current-password" />
        <button type="submit" disabled={busy} aria-busy={busy} className={button({ className: "w-full" })}>
          {busy ? t("login.busy") : t("login.submit")}
        </button>
      </form>
    </Panel>
  );
}
