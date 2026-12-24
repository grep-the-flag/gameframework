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
type State = { view: SessionView; held: boolean; logoutState: LogoutState };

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
const AGGREGATE = "/dashboard/player";

function asProblem(error: unknown): ApiProblem {
  return error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
}

function createOwner() {
  let state: State = { view: { status: "loading" }, held: false, logoutState: { busy: false, failed: null } };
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
  // Whether a token fetch refused with a session code has started a hold since the log out began.
  let refusalHeld = false;

  function publish(next: Partial<State>) {
    state = { ...state, ...next };
    for (const listener of listeners) listener();
  }

  function show(userId: string | null) {
    if (userId !== identity) {
      identity = userId;
      generation += 1;
    }
  }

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
      // A token naming another user than the page shows is news of the session whatever else
      // is stale about the request (CODE-003).
      if (token !== undefined && token.userId !== identity) {
        hold();
        return false;
      }
      if (snapshot.epoch !== epoch || snapshot.generation !== generation) return false;
      return snapshot.identity !== null && snapshot.identity === identity;
    },
    answered(method, route, problem) {
      if (method === "GET" && route === SESSION_ROUTE) return;
      if (problem === null) {
        if (method === "POST" && (route === "/auth/login" || route === "/auth/password")) hold();
        else if (method === "POST" && route === "/auth/logout") {
          epoch += 1;
          wanted = false;
          show(null);
          publish({ view: { status: "signed-out" }, held: false });
        } else if (method === "GET" && route === AGGREGATE) read();
      } else if (NAMES_SESSION.has(problem.code)) hold();
      else if (method === "GET" && route === AGGREGATE) read();
    },
    tokenRefused(problem) {
      if (!NAMES_SESSION.has(problem.code)) return;
      refusalHeld = true;
      hold();
    },
  };

  // Log out is a mutation like any other under the hold (PLAN-T13-005). Refused with a code that
  // names the session, the hold decides; refused otherwise or unanswered, the generic message
  // shows in the menu, the page stays, and one read started after it decides (PLAN-T13-016).
  async function logout() {
    publish({ logoutState: { busy: true, failed: null } });
    refusalHeld = false;
    try {
      await sendLogout();
      publish({ logoutState: { busy: false, failed: null } });
    } catch (error) {
      const problem = asProblem(error);
      if (NAMES_SESSION.has(problem.code)) {
        publish({ logoutState: { busy: false, failed: null } });
        return;
      }
      publish({ logoutState: { busy: false, failed: problem } });
      // A token fetch refused with a code that names the session has started the hold and its
      // read already, and the log out never left: no second one (CODE-002).
      const alreadyHeld = problem.code === "csrf_unavailable" && refusalHeld;
      if (problem.code !== "session_held" && !alreadyHeld) hold();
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
