import { ChevronLeft, Gift } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router";
import { readTeamRewards } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { button } from "@/components/button";
import { Panel } from "@/components/Panel";
import { useReturnedFocus } from "@/components/useReturnedFocus";
import { ProblemNotice } from "@/layout/ProblemNotice";
import { usePageTitle } from "@/layout/usePageTitle";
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
  const { t: shell } = useTranslation();
  const back = shell("shell.back");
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
  usePageTitle(t("loot.heading"));
  const { box, sending } = useReturnedFocus<HTMLElement>(busy);
  if (loading) return <SessionLoading />;
  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-3">
      <Link to="/" className="inline-flex items-center gap-1 self-start text-[13px] font-semibold text-accent-text underline-offset-2 hover:underline">
        <ChevronLeft aria-hidden="true" className="size-4" />
        {back}
      </Link>
      <Panel ref={box} id="loot-heading" level={1} title={t("loot.heading")} icon={<Gift aria-hidden="true" />}>
        {items === null && failure !== null ? (
          <div className="p-4">
            <ProblemNotice problem={failure} message={status}>
              <button
                type="button"
                disabled={busy || held}
                aria-busy={busy}
                className={button({ kind: "ghost", size: "small" })}
                onClick={() => {
                  sending();
                  read();
                }}
              >
                {busy ? t("loot.retrying") : t("page.tryAgain")}
              </button>
            </ProblemNotice>
          </div>
        ) : items?.length === 0 ? (
          <p className="p-5">{t("loot.empty")}</p>
        ) : (
          <ul>
            {items?.map((item) => (
              <LootItem key={`${item.challenge_id}/${item.name}`} item={item} />
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
