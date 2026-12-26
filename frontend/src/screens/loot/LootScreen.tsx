import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import { readTeamRewards } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { useRunNotRunning } from "@/play/useRunNotRunning";
import { SessionLoading } from "@/routing/guards";
import { useSession } from "@/session/useSession";
import { LootItem, type Reward } from "./LootItem";

// An answer the page cannot use as this account's, and one that never came, are said alike.
const unanswered = () => new ApiProblem({ status: 0, code: "no_answer" });

// The team's loot (api-surface.md §2.7; M4 Task 17): one read, the person's to repeat. The answer
// names its reader, and it is shown only when that is the account on screen and the session has not
// been held since the read began (PLAN-T16-019, 025); otherwise nothing of it is kept.
export function LootScreen() {
  const { t } = useTranslation("play");
  const { view, held, epoch } = useSession();
  const userId = view.status === "live" ? view.session.user_id : null;
  const [items, setItems] = useState<Reward[] | null>(null);
  const [failure, setFailure] = useState<ApiProblem | null>(null);
  const [busy, setBusy] = useState(false);
  const [nudge, setNudge] = useState(0);

  const now = useRef({ userId, held, epoch });
  useLayoutEffect(() => {
    now.current = { userId, held, epoch };
  });
  const alive = useRef(false);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const reading = useRef(false);
  const read = useCallback(() => {
    const began = { userId: now.current.userId, epoch: now.current.epoch };
    if (began.userId === null || now.current.held || reading.current) return;
    reading.current = true;
    setBusy(true);
    // Whether the answer belongs to the view's own time.
    const settle = () => {
      reading.current = false;
      if (!alive.current) return false;
      setBusy(false);
      if (now.current.userId === began.userId && now.current.epoch === began.epoch) return true;
      // A read that a session boundary made void leaves the view to read again.
      setFailure(null);
      setNudge((n) => n + 1);
      return false;
    };
    readTeamRewards().then(
      (body) => {
        if (!settle()) return;
        if (body.user_id !== began.userId) {
          setFailure(unanswered());
          return;
        }
        setFailure(null);
        setItems(body.items);
      },
      (error: unknown) => {
        if (settle()) setFailure(error instanceof ApiProblem ? error : unanswered());
      },
    );
  }, []);

  // The first read, and the one that replaces a read a session boundary made void. After an answer
  // nothing is read again by itself.
  const loading = items === null && failure === null;
  useEffect(() => {
    if (loading) read();
  }, [loading, userId, held, epoch, nudge, read]);

  const status = useRunNotRunning(failure);
  if (loading) return <SessionLoading />;
  return (
    <div className="mx-auto flex max-w-3xl flex-col gap-3">
      <Link to="/" className="self-start text-sm underline">
        {t("loot.back")}
      </Link>
      <section aria-labelledby="loot-heading" className="rounded-lg border border-border bg-card">
        <h1 id="loot-heading" className="px-4 py-3 text-lg font-bold">
          {t("loot.heading")}
        </h1>
        {items === null && failure !== null ? (
          <div className="px-4 pb-4">
            <ProblemNotice problem={failure} message={status} />
            <button type="button" disabled={busy || held} aria-busy={busy} className="mt-3 rounded-md border border-border px-3 py-1.5 text-sm disabled:opacity-50" onClick={read}>
              {busy ? t("loot.retrying") : t("page.tryAgain")}
            </button>
          </div>
        ) : items?.length === 0 ? (
          <p className="px-4 pb-4">{t("loot.empty")}</p>
        ) : (
          <ul>
            {items?.map((item) => (
              <LootItem key={`${item.challenge_id}/${item.name}`} item={item} />
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
