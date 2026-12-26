import { useEffect, useState, type ReactNode } from "react";
import { attachSession, type SessionHooks } from "@/api/client";
import { logout as sendLogout, readSession } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { isKnownRole } from "./roles";
import { OwnerContext } from "./useSession";

// The session owner (Q33, PLAN-021, PLAN-T13-001 to 025): it reads `GET /auth/session`, decides
// what the page shows, and tells the default client which mutation may leave.

export type Session = Awaited<ReturnType<typeof readSession>>;
export type SessionView =
  | { status: "loading" }
  | { status: "signed-out" }
  | { status: "unanswered"; problem: ApiProblem }
  | { status: "live"; session: Session };
type LogoutState = { busy: boolean; failed: ApiProblem | null };
// `epoch` counts the events after which no earlier read may decide; a page that reads on its own
// records it when a read starts and discards an answer that arrives under another (PLAN-T16-025).
type State = { view: SessionView; held: boolean; logoutState: LogoutState; epoch: number };

// The codes that name the session or the role (Q33; Task 12's ruling on `csrf_token_invalid`).
const NAMES_SESSION: ReadonlySet<string> = new Set([
  "session_required",
  "session_invalid",
  "session_cookie_ambiguous",
  "session_restricted",
  "csrf_token_invalid",
  "role_denied",
]);
// The codes with which a session read says that there is no session.
const NO_SESSION: ReadonlySet<string> = new Set(["session_required", "session_invalid", "session_cookie_ambiguous"]);
const SESSION_ROUTE = "/auth/session";
const LOGIN = "/auth/login";
const AGGREGATE = "/dashboard/player";

function asProblem(error: unknown): ApiProblem {
  return error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
}

function createOwner() {
  let state: State = { view: { status: "loading" }, held: false, logoutState: { busy: false, failed: null }, epoch: 0 };
  const listeners = new Set<() => void>();
  // `epoch` counts the events after which no earlier read may decide: a code that names the
  // session, a login, a password change or a log out. `generation` counts the changes of the
  // account the page shows; `identity` is that account's user id, null when it shows none.
  let epoch = 0;
  let generation = 0;
  let identity: string | null = null;
  // The epoch the read in flight started at, and whether a read must follow it.
  let inFlight: number | null = null;
  let wanted = false;

  function publish(next: Partial<State>) {
    state = { ...state, ...next, epoch };
    for (const listener of listeners) listener();
  }

  // A change of the account the page shows ends a log out begun under the earlier one: its busy
  // state and its failure belong to that account, not to the next (PLAN-T16-024). Published by the
  // caller's own `publish`, which follows every call.
  function show(userId: string | null) {
    if (userId !== identity) {
      identity = userId;
      generation += 1;
      state = { ...state, logoutState: { busy: false, failed: null } };
    }
  }

  // Every authenticated answer is the owner's business only while its view is live and only when
  // its request was sent in the current epoch: after a log out, a session code or a session read
  // without an answer, a late answer starts nothing (PLAN-T16-002, 012, 018), and neither does one
  // that a hold has overtaken, during which the view stays live. The login keeps its own handling,
  // since it answers a signed-out page. A password change or a log out answered with success has
  // changed the session, which the read a hold started before it may not know: it is acted on
  // whatever its epoch.
  const isLive = () => state.view.status === "live";
  const isCurrent = (sentIn: number) => isLive() && sentIn === epoch;

  // Session reads in flight are one. A read started before the latest epoch decides nothing: when
  // it lands, one fresh read starts, if a read is wanted (PLAN-T13-001, 016).
  function read() {
    if (inFlight !== null) {
      if (inFlight !== epoch) wanted = true;
      return;
    }
    const startedAt = epoch;
    inFlight = startedAt;
    readSession().then(
      (session) => land(startedAt, session, null),
      (error: unknown) => land(startedAt, null, asProblem(error)),
    );
  }

  function land(startedAt: number, session: Session | null, problem: ApiProblem | null) {
    inFlight = null;
    if (startedAt !== epoch) {
      if (wanted) {
        wanted = false;
        read();
      }
      return;
    }
    wanted = false;
    // A role that is none of the four is a session the page does not understand: the state that
    // the server did not answer, never a participant's page.
    if (session !== null && !isKnownRole(session.role)) {
      show(null);
      publish({ view: { status: "unanswered", problem: new ApiProblem({ status: 0, code: "no_answer" }) }, held: false });
    } else if (session !== null) {
      show(session.user_id);
      publish({ view: { status: "live", session }, held: false });
    } else if (problem !== null && NO_SESSION.has(problem.code)) {
      show(null);
      publish({ view: { status: "signed-out" }, held: false });
    } else {
      show(null);
      publish({ view: { status: "unanswered", problem: problem ?? new ApiProblem({ status: 0, code: "no_answer" }) }, held: false });
    }
  }

  // No authenticated action leaves until a read started after this moment has landed (PLAN-016).
  function hold() {
    epoch += 1;
    publish({ held: true });
    read();
  }

  const hooks: SessionHooks = {
    snapshot: () => ({ epoch, generation, identity }),
    // The user the page showed when the request was called, the user it shows now and the user
    // the token is bound to are one, nothing came between, and the hold is down (PLAN-T13-018,
    // 024, 025). A token for another account than the page shows is news of the session: the
    // hold starts and a read decides (PLAN-T13-013).
    admit(snapshot, token) {
      // Under the hold, or with no account shown, nothing leaves and nothing starts: a signed-out
      // answer ends the chain and an unanswered read waits for the person (CODE-011).
      if (state.held || identity === null) return false;
      // A token fetched before the latest hold is refused and starts nothing, whoever it names
      // (M4 Task 16): the read of that hold decides.
      if (token !== undefined && token.sentIn !== epoch) return false;
      // A token naming another user than the page shows is news of the session whatever else
      // is stale about the request (CODE-003).
      if (token !== undefined && token.userId !== identity) {
        hold();
        return false;
      }
      if (snapshot.epoch !== epoch || snapshot.generation !== generation) return false;
      return snapshot.identity !== null && snapshot.identity === identity;
    },
    answered(method, route, problem, sentIn) {
      if (method === "GET" && route === SESSION_ROUTE) return;
      const login = method === "POST" && route === LOGIN;
      const changed = problem === null && method === "POST" && (route === "/auth/password" || route === "/auth/logout");
      if (!login && !(changed ? isLive() : isCurrent(sentIn))) return;
      if (problem === null) {
        if (method === "POST" && (route === LOGIN || route === "/auth/password")) hold();
        else if (method === "POST" && route === "/auth/logout") {
          epoch += 1;
          wanted = false;
          show(null);
          publish({ view: { status: "signed-out" }, held: false });
        } else if (method === "GET" && route === AGGREGATE) read();
      } else if (NAMES_SESSION.has(problem.code)) hold();
      else if (method === "GET" && route === AGGREGATE) read();
    },
    tokenRefused(problem, sentIn) {
      if (!NAMES_SESSION.has(problem.code) || !isCurrent(sentIn)) return;
      hold();
    },
  };

  // Log out is a mutation like any other under the hold (PLAN-T13-005). Refused with a code that
  // names the session, the hold decides; refused otherwise or unanswered, the generic message
  // shows in the menu, the page stays, and one read started after it decides (PLAN-T13-016).
  // What a log out answers is shown only under the account that began it: after the account the
  // page shows has changed, its state was ended with it and nothing of its answer is acted on
  // (PLAN-T16-018, 024).
  async function logout() {
    const began = generation;
    const calledIn = epoch;
    publish({ logoutState: { busy: true, failed: null } });
    try {
      await sendLogout();
      if (began === generation) publish({ logoutState: { busy: false, failed: null } });
    } catch (error) {
      if (began !== generation) return;
      const problem = asProblem(error);
      if (NAMES_SESSION.has(problem.code)) {
        publish({ logoutState: { busy: false, failed: null } });
        return;
      }
      publish({ logoutState: { busy: false, failed: problem } });
      // A log out that never left reads nothing once a hold has come between, the one its own
      // refused token fetch started included (CODE-002); one that was sent and failed still reads
      // once, since it may have ended the session (M4 Task 16).
      const neverLeft = problem.code === "csrf_unavailable";
      if (problem.code !== "session_held" && !(neverLeft && epoch !== calledIn)) hold();
    }
  }

  return {
    hooks,
    start: read,
    retry: read,
    logout,
    getState: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}

export type Owner = ReturnType<typeof createOwner>;

export function SessionProvider({ children }: { children: ReactNode }) {
  const [owner] = useState(createOwner);
  useEffect(() => {
    const detach = attachSession(owner.hooks);
    owner.start();
    return detach;
  }, [owner]);
  return <OwnerContext value={owner}>{children}</OwnerContext>;
}
