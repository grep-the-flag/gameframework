import { useEffect, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { attachSession, type SessionHooks } from "@/api/client";
import { changePassword as sendChange, login as sendLogin, logout as sendLogout, readSession } from "@/api/endpoints";
import { ApiProblem } from "@/api/problem";
import { isKnownRole } from "./roles";
import { OwnerContext } from "./useSession";

// The session owner (Q33, PLAN-021, PLAN-T13-001 to 025): it reads `GET /auth/session`, decides
// what the page shows, and tells the default client which mutation may leave.

export type Session = Awaited<ReturnType<typeof readSession>>;
export type SessionView =
  | { status: "loading" }
  // `ended` is true when the session read that decided it was refused `session_invalid` alone: the
  // login form then says that the session has ended (RULING-004).
  | { status: "signed-out"; ended: boolean }
  | { status: "unanswered"; problem: ApiProblem }
  | { status: "live"; session: Session };
type LogoutState = { busy: boolean; failed: ApiProblem | null };
// `epoch` counts the events after which no earlier read may decide; a page that reads on its own
// records it when a read starts and discards an answer that arrives under another (PLAN-T16-025).
// `heldFor` is the user the password typed at a login is bound to, null when none is: the password
// itself never leaves the owner (Q20, PLAN-T15-002). `doubted` is up from a dashboard answer that
// names another user until a session read decides; the player page shows nothing meanwhile.
type State = { view: SessionView; held: boolean; doubted: boolean; logoutState: LogoutState; epoch: number; heldFor: string | null };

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
// The reads whose answer names its reader: after one the session is read, since the cookie is shared
// between tabs and the account may have changed (PLAN-T16-019; M4 Task 17).
const NAMING_READS: ReadonlySet<string> = new Set(["/dashboard/player", "/me/team/rewards"]);

function asProblem(error: unknown): ApiProblem {
  return error instanceof ApiProblem ? error : new ApiProblem({ status: 0, code: "no_answer" });
}

function createOwner() {
  let state: State = { view: { status: "loading" }, held: false, doubted: false, logoutState: { busy: false, failed: null }, epoch: 0, heldFor: null };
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
  // The password typed at a login answered with success, until the first session read after it
  // settles it: a live restricted read binds it to that read's user, any other outcome drops it
  // (Q20, PLAN-071; PLAN-T15-002, 012). Module state of the running page, written nowhere, and
  // none after a reload.
  let typed: { password: string; userId: string | null; awaiting: boolean } | null = null;
  // Whether a login is waiting for its answer.
  let signingIn = false;

  function keep(next: typeof typed) {
    typed = next;
    const heldFor = next?.userId ?? null;
    if (heldFor !== state.heldFor) publish({ heldFor });
  }

  // What a read that decides says about the typed password. A bound one is dropped when a later
  // read shows another user, a session that is no longer restricted, or no session at all; a read
  // left without an answer changes nothing about it.
  function settleTyped(session: Session | null, problem: ApiProblem | null) {
    if (typed === null) return;
    if (typed.awaiting) {
      const bind = session !== null && isKnownRole(session.role) && session.must_change_password;
      keep(bind ? { password: typed.password, userId: session.user_id, awaiting: false } : null);
    } else if (typed.userId !== null) {
      const changed = session !== null && (session.user_id !== typed.userId || !session.must_change_password);
      const gone = session === null && problem !== null && NO_SESSION.has(problem.code);
      if (changed || gone) keep(null);
    }
  }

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
    settleTyped(session, problem);
    // This read decides: whatever it says is published below, with the doubt gone.
    state = { ...state, doubted: false };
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
      publish({ view: { status: "signed-out", ended: problem.code === "session_invalid" }, held: false });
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

  // A page the browser kept whole and brought back holds what it held when it was left, which may
  // be of a session that has ended since (M4 security gate, F-2). Every screen goes, and nothing
  // shows until a read made now has decided.
  function restored() {
    publish({ view: { status: "loading" } });
    hold();
  }

  // A dashboard that names another user than the page shows is news of the session, as a token
  // that does (`admit`): the hold starts, unless one is up whose read is still to decide. A read
  // already out when the answer came decides nothing, as after any hold (CODE-T18-001).
  function anotherUser() {
    if (!isLive()) return;
    publish({ doubted: true });
    if (!state.held) hold();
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
      // A login answered with success makes its read the one that settles the typed password; a
      // refused login drops it at once. A password change answered with success ends it, whatever
      // the answer's epoch and whatever the page shows by then.
      if (login) {
        if (problem !== null) keep(null);
        else if (typed !== null) typed = { ...typed, awaiting: true };
      } else if (method === "POST" && route === "/auth/password" && problem === null) keep(null);
      const changed = problem === null && method === "POST" && (route === "/auth/password" || route === "/auth/logout");
      if (!login && !(changed ? isLive() : isCurrent(sentIn))) return;
      if (problem === null) {
        if (method === "POST" && (route === LOGIN || route === "/auth/password")) hold();
        else if (method === "POST" && route === "/auth/logout") {
          epoch += 1;
          wanted = false;
          show(null);
          keep(null);
          publish({ view: { status: "signed-out", ended: false }, held: false });
        } else if (method === "GET" && NAMING_READS.has(route)) read();
      } else if (NAMES_SESSION.has(problem.code)) hold();
      else if (method === "GET" && NAMING_READS.has(route)) read();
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

  // Sign in. The password typed is held from a login answered with success and from that alone: a
  // refused login drops it at once, so a form reached any other way asks for the current one.
  // One login at a time: a second one while the first is pending is refused and not sent, so the
  // typed password is never bound to another login's user (CODE-001).
  async function login(username: string, password: string) {
    if (signingIn) throw new ApiProblem({ status: 0, code: "session_held" });
    signingIn = true;
    keep({ password, userId: null, awaiting: false });
    try {
      return await sendLogin({ username, password });
    } catch (error) {
      keep(null);
      throw error;
    } finally {
      signingIn = false;
    }
  }

  // The forced change inside the restricted session. The held password goes as `old_password`
  // only while it is bound to the user the page shows; otherwise the one typed into the form.
  function forcedChange(input: { current: string; next: string; otp?: string }) {
    const held = typed;
    const bound = held !== null && !held.awaiting && held.userId !== null && held.userId === identity;
    const old_password = bound ? held.password : input.current;
    return sendChange({ old_password, new_password: input.next, ...(input.otp === undefined ? {} : { otp: input.otp }) });
  }

  // The voluntary change from the menu: always the typed current password, never a held one.
  function voluntaryChange(input: { current: string; next: string }) {
    return sendChange({ old_password: input.current, new_password: input.next });
  }

  return {
    hooks,
    anotherUser,
    restored,
    start: read,
    retry: read,
    login,
    forcedChange,
    voluntaryChange,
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
    // `flushSync`: the page that was brought back is painted right after this event, so what it
    // must not show has to be gone when the listener returns.
    const shown = (event: PageTransitionEvent) => {
      if (event.persisted) flushSync(owner.restored);
    };
    window.addEventListener("pageshow", shown);
    owner.start();
    return () => {
      window.removeEventListener("pageshow", shown);
      detach();
    };
  }, [owner]);
  return <OwnerContext value={owner}>{children}</OwnerContext>;
}
