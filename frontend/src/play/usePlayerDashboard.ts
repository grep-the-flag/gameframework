import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { readPlayerDashboard, startChallenge, submitFlag, type PlayerDashboard } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { useSession } from "@/session/useSession";

export type Entry = PlayerDashboard["challenges"][number];
export type PageState =
  | { status: "loading" }
  // The first read answered `404 object_not_found` (RULING-003): a later one keeps the page.
  | { status: "no-run"; failure: ApiProblem | null }
  // The first read failed otherwise: nothing to keep.
  | { status: "failed"; problem: ApiProblem }
  | { status: "shown"; dashboard: PlayerDashboard; failure: ApiProblem | null };
export type Refusal = { problem: ApiProblem; challengeId: string };

const POLL_MS = 2_000;
const WINDOW_MS = 30_000;
// The codes of the client's own: an answer the server never gave.
const UNANSWERED = new Set<string>(["no_answer", "not_a_problem", "csrf_unavailable", "session_held"]);

const asProblem = (error: unknown) => (error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" }));

// The one read of the player page and what goes with it (api-surface.md §2.15; Q18, Q32, Q33).
//
// Reads: every 2 s while a challenge is being prepared or the window is open — one interval, one
// 30 s deadline for the window — otherwise on the person's own action, once after an answered
// start, and when the window is focused again. An answer is published only for the user the owner
// shows and under the epoch the read began in (PLAN-T16-019, 025); one that a newer read has
// already overtaken is discarded, and a failure ends every read that was out (PLAN-T16-029). A
// failed or unanswered read ends the polling: the next read is the person's.
export function usePlayerDashboard() {
  const { view, held, epoch } = useSession();
  const userId = view.status === "live" ? view.session.user_id : null;

  const [page, setPage] = useState<PageState>({ status: "loading" });
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [flagRefusal, setFlagRefusal] = useState<Refusal | null>(null);
  const [submitting, setSubmitting] = useState<ReadonlySet<string>>(new Set());
  // The challenge the flag route answered solved and no read has shown yet (RULING-022).
  const [unread, setUnread] = useState<string | null>(null);
  const [starting, setStarting] = useState<ReadonlySet<string>>(new Set());
  const [refreshing, setRefreshing] = useState(false);
  const [stopped, setStopped] = useState(false);
  const [focusOpen, setFocusOpen] = useState(false);
  const [visible, setVisible] = useState(() => document.visibilityState !== "hidden");
  const [nudge, setNudge] = useState(0);

  const now = useRef({ userId, held, epoch });
  useLayoutEffect(() => {
    now.current = { userId, held, epoch };
  });
  const alive = useRef(false);
  const started = useRef(0);
  const rendered = useRef(0);
  const floor = useRef(0);
  const inflight = useRef(0);
  const person = useRef(0);
  const keys = useRef(new Map<string, string>());
  const busy = useRef(new Set<string>());
  const sending = useRef(new Set<string>());
  const deadline = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  // The answer belongs to the page's own time: the user the owner shows, and no session boundary
  // since the read began.
  const current = useCallback((began: { userId: string | null; epoch: number }) => {
    return alive.current && now.current.userId === began.userId && now.current.epoch === began.epoch;
  }, []);

  const read = useCallback(
    (own: boolean) => {
      const began = { userId: now.current.userId, epoch: now.current.epoch };
      if (began.userId === null || now.current.held) return;
      started.current += 1;
      inflight.current += 1;
      const seq = started.current;
      if (own) {
        person.current = seq;
        setRefreshing(true);
      }
      const settle = () => {
        inflight.current -= 1;
        if (own && person.current === seq) setRefreshing(false);
      };
      readPlayerDashboard().then(
        (body) => {
          settle();
          if (!current(began) || body.user_id !== began.userId) {
            // A read that a session boundary made void leaves the page to read again.
            if (alive.current && body.user_id === now.current.userId) setNudge((n) => n + 1);
            return;
          }
          if (seq <= floor.current || seq < rendered.current) return;
          rendered.current = seq;
          setStopped(false);
          setUnread(null);
          // A flag's refusal goes with its form: a challenge read as anything but active has none.
          setFlagRefusal((was) => (body.challenges.some((entry) => entry.id === was?.challengeId && entry.state === "active") ? was : null));
          setPage({ status: "shown", dashboard: body, failure: null });
        },
        (error: unknown) => {
          settle();
          if (!current(began)) {
            if (alive.current) setNudge((n) => n + 1);
            return;
          }
          if (seq <= floor.current || seq < rendered.current) return;
          const problem = asProblem(error);
          floor.current = started.current;
          setStopped(true);
          setPage((was) => {
            if (was.status === "shown" || was.status === "no-run") return { ...was, failure: problem };
            return problem.code === "object_not_found" ? { status: "no-run", failure: null } : { status: "failed", problem };
          });
        },
      );
    },
    [current],
  );

  // The person's own read: the refresh action, an action of their own, the window focused again. Only
  // the refresh action shows itself busy.
  const personal = useCallback(
    (busyLabel: boolean) => {
      setRefusal(null);
      setFlagRefusal(null);
      setStopped(false);
      read(busyLabel);
    },
    [read],
  );
  const refresh = useCallback(() => personal(true), [personal]);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      clearTimeout(deadline.current);
    };
  }, []);

  // The first read, and the read that replaces one a session boundary made void.
  const loading = page.status === "loading";
  useEffect(() => {
    if (userId !== null && !held && loading && inflight.current === 0) read(false);
  }, [userId, held, loading, epoch, nudge, read]);

  // The window focused again: a read now, then reads for thirty seconds. A focus and a visibility
  // event that arrive together are one.
  useEffect(() => {
    let pending = false;
    const focused = () => {
      if (document.visibilityState === "hidden" || pending) return;
      pending = true;
      queueMicrotask(() => {
        pending = false;
        if (!alive.current || now.current.held) return;
        personal(false);
        setFocusOpen(true);
        clearTimeout(deadline.current);
        deadline.current = setTimeout(() => setFocusOpen(false), WINDOW_MS);
      });
    };
    const shown = () => {
      setVisible(document.visibilityState !== "hidden");
      focused();
    };
    window.addEventListener("focus", focused);
    document.addEventListener("visibilitychange", shown);
    return () => {
      window.removeEventListener("focus", focused);
      document.removeEventListener("visibilitychange", shown);
    };
  }, [personal]);

  const preparing = page.status === "shown" && page.dashboard.challenges.some((entry) => entry.state === "provisioning");
  const polling = userId !== null && !held && visible && !stopped && (preparing || focusOpen);
  useEffect(() => {
    if (!polling) return;
    // A page that has just been hidden is not read for: the effect that ends the interval runs after
    // the render that follows the event, which a tick can overtake.
    const interval = setInterval(() => {
      if (document.visibilityState !== "hidden") read(false);
    }, POLL_MS);
    return () => clearInterval(interval);
  }, [polling, read]);

  // One start per intent. The key of an intent that got no answer is the person's repeat's; any
  // other answer ends the intent (Q32, PLAN-023).
  const start = useCallback(
    (challengeId: string) => {
      const began = { userId: now.current.userId, epoch: now.current.epoch };
      if (began.userId === null || now.current.held || busy.current.has(challengeId)) return;
      setRefusal(null);
      setFlagRefusal(null);
      setStopped(false);
      const key = keys.current.get(challengeId) ?? crypto.randomUUID();
      keys.current.set(challengeId, key);
      busy.current.add(challengeId);
      setStarting(new Set(busy.current));
      const done = (problem: ApiProblem | null) => {
        busy.current.delete(challengeId);
        if (!alive.current) return;
        setStarting(new Set(busy.current));
        if (problem?.code !== "no_answer") keys.current.delete(challengeId);
        // What a session boundary made void shows nothing and sends nothing (PLAN-T16-028).
        if (!current(began)) return;
        if (problem !== null) setRefusal({ problem, challengeId });
        if (problem === null || !UNANSWERED.has(problem.code)) read(false);
      };
      startChallenge(challengeId, key).then(
        () => done(null),
        (error: unknown) => done(asProblem(error)),
      );
    },
    [current, read],
  );

  // One submission per challenge at a time. The flag is passed on as typed and kept nowhere here.
  // Null where nothing was sent. A success ends every read begun before it, which would show the
  // row as it was, and every answered submission is followed by one read (RULING-022).
  const submit = useCallback(
    (challengeId: string, flag: string): Promise<void> | null => {
      const began = { userId: now.current.userId, epoch: now.current.epoch };
      if (began.userId === null || now.current.held || sending.current.has(challengeId)) return null;
      setRefusal(null);
      setFlagRefusal(null);
      setStopped(false);
      sending.current.add(challengeId);
      setSubmitting(new Set(sending.current));
      const done = (problem: ApiProblem | null) => {
        sending.current.delete(challengeId);
        if (!alive.current) return;
        setSubmitting(new Set(sending.current));
        if (!current(began)) return;
        if (problem === null) {
          floor.current = started.current;
          setUnread(challengeId);
        } else setFlagRefusal({ problem, challengeId });
        if (problem === null || !UNANSWERED.has(problem.code)) read(false);
      };
      return submitFlag(challengeId, { flag }).then(
        () => done(null),
        (error: unknown) => done(asProblem(error)),
      );
    },
    [current, read],
  );

  return { page, refreshing, starting, refusal, held, refresh, start, submit, submitting, flagRefusal, unread };
}
