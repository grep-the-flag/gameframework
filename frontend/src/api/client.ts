import { createCsrf } from "./csrf";
import { ApiProblem, problemFromResponse } from "./problem";

export type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
export type RequestOptions = { body?: unknown; idempotencyKey?: string };
type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

// What the session owner (M4 Task 13) tells the client. `snapshot` is read when a guarded request
// is called, before its first wait: the epoch of the latest code that named the session, the
// generation of the account the page shows, and that account's user id (PLAN-T13-002, 018, 024).
// `admit` runs before the token is fetched, and again right before the send with the user the
// token is bound to; a refusal is never resumed. `answered` hears every answer and `tokenRefused`
// every refused token fetch, so a code that names the session reaches the owner wherever it was
// served (PLAN-T13-014). The session read and the login are not guarded: neither acts for anyone.
// `snapshot` is read again as each request leaves, and both of them hear its `epoch` as `sentIn`:
// the owner ignores an answer to a request of an older one (M4 Task 16).
export type Snapshot = { readonly epoch: number; readonly generation: number; readonly identity: string | null };
export type SessionHooks = {
  snapshot(): Snapshot;
  admit(snapshot: Snapshot, token?: { readonly userId: string | null; readonly sentIn: number }): boolean;
  answered(method: Method, route: string, problem: ApiProblem | null, sentIn: number): void;
  tokenRefused(problem: ApiProblem, sentIn: number): void;
};

// A client built with no owner admits every send, as Task 12's own tests have it; the default
// client below sends no mutation but the login until its owner is attached.
const OPEN: SessionHooks = {
  snapshot: () => ({ epoch: 0, generation: 0, identity: null }),
  admit: () => true,
  answered: () => undefined,
  tokenRefused: () => undefined,
};
const CLOSED: SessionHooks = { ...OPEN, admit: () => false };

const API = "/api/v1";
const LOGIN = "/auth/login";
// The answers that end the session the held token belonged to (Q33, point 5): the mutation is
// done, the token is dropped, and the next mutating request fetches its own.
const SESSION_CHANGING = new Set([LOGIN, "/auth/password", "/auth/logout"]);

// Only the parser's own reading of a path is trusted, never the string: a fixed base no request is
// ever sent to, used to see where `/api/v1` + path would land.
const PARSING_BASE = "http://api.invalid";

// Where a path relative to `/api/v1` goes, or a `TypeError` before anything is sent: the client
// calls relative `/api/v1` paths alone (Global Constraints, "Same origin only"). A programming
// error, not an answer, so no `ApiProblem`.
//
// Two rules decide. The path part, before any `?`, holds no `%`, no `;` and no `//`: no API path
// needs one, and each lets the server, or the proxy before it, read another route than the one
// the client recognises (`/auth/%70assword`, `/auth//password` and `/auth/.;x/password` all
// reach the password change), so the routes below are compared as written. And the path begins
// with a `/`, and the URL parser leaves `/api/v1` + path exactly as written: whatever it
// rewrites is refused, which is every way a path can leave the prefix or mean something other
// than it says: a dot segment (`..`, a tab or newline between its dots), a backslash, a
// fragment, a space or a control character. The query may hold all of `%`, `;` and `//`.
function destination(path: string): { target: string; route: string } {
  if (path.startsWith("/") && !/[%;]|\/\//.test(path.split("?", 1)[0])) {
    const url = new URL(`${API}${path}`, PARSING_BASE);
    const target = `${url.pathname}${url.search}`;
    if (target === `${API}${path}`) return { target, route: url.pathname.slice(API.length) };
  }
  throw new TypeError(`not a path of the API: ${JSON.stringify(path)}`);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

// The body of an answer as JSON, or undefined when it is none. No API answer is JSON `undefined`.
async function readJson(response: Response): Promise<unknown> {
  try {
    return JSON.parse(await response.text());
  } catch {
    return undefined;
  }
}

export function createClient(fetchImpl: FetchLike, initial: SessionHooks = OPEN) {
  let hooks = initial;

  async function send(
    method: Method,
    target: string,
    body: string | undefined,
    idempotencyKey: string | undefined,
    token: string | null,
  ): Promise<Response> {
    const headers: Record<string, string> = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (token !== null) headers["X-CSRF-Token"] = token;
    if (idempotencyKey !== undefined) headers["Idempotency-Key"] = idempotencyKey;
    try {
      // The request goes to the page's own origin alone, whatever the document's base: `mode`
      // refuses any other, and credentials follow it. A redirect is an error, not followed: a
      // followed one would carry the token's header to wherever it points.
      return await fetchImpl(target, {
        method,
        headers,
        body,
        mode: "same-origin",
        credentials: "same-origin",
        redirect: "error",
      });
    } catch {
      throw new ApiProblem({ status: 0, code: "no_answer" });
    }
  }

  // The token the server's `GET /auth/csrf` answers: session-bound when a session lives, otherwise
  // bound to the pre-session cookie it sets. A fetch that is refused, unanswered or unreadable
  // fails the request that needed it, before anything of that request is sent.
  const csrf = createCsrf(async () => {
    const unavailable = (status: number) => new ApiProblem({ status, code: "csrf_unavailable" });
    let response: Response;
    const sentIn = hooks.snapshot().epoch;
    try {
      response = await send("GET", `${API}/auth/csrf`, undefined, undefined, null);
    } catch {
      throw unavailable(0);
    }
    if (!response.ok) {
      // The caller keeps `csrf_unavailable`; a code that names the session reaches the owner too.
      hooks.tokenRefused(await problemFromResponse(response), sentIn);
      throw unavailable(response.status);
    }
    const parsed = await readJson(response);
    // A token is a header value the client sends as it came: a non-empty run of visible ASCII. One
    // that is not could not be sent unaltered, and would stay held while every send failed. Its
    // user is a user id or null (api-surface.md §2.2); anything else is no answer to trust.
    if (
      !isRecord(parsed) ||
      typeof parsed.csrf_token !== "string" ||
      !/^[\x21-\x7e]+$/.test(parsed.csrf_token) ||
      !(typeof parsed.user_id === "string" || parsed.user_id === null)
    ) {
      throw unavailable(response.status);
    }
    return { value: parsed.csrf_token, userId: parsed.user_id, sentIn };
  });

  async function request<T>(method: Method, path: string, options: RequestOptions = {}): Promise<T> {
    const { target, route } = destination(path);
    const isLogin = method === "POST" && route === LOGIN;
    // The account the page shows when the request is called, read before anything is awaited: a
    // change of account while its token is fetched then refuses the send (PLAN-T13-018).
    const snapshot = method === "GET" || isLogin ? null : hooks.snapshot();
    // The body serialized and the key read once, before anything is awaited, so a retry sends what
    // the first send sent whatever the caller does with its options meanwhile.
    const body = options.body === undefined ? undefined : JSON.stringify(options.body);
    const { idempotencyKey } = options;
    const changesSession = method === "POST" && SESSION_CHANGING.has(route);
    const held = () => new ApiProblem({ status: 0, code: "session_held" });
    let retried = false;
    for (;;) {
      if (snapshot !== null && !hooks.admit(snapshot)) throw held();
      const acquisition = method === "GET" ? null : await csrf.acquire();
      // A token fetched before the hold this request was called after is not its to use: it goes,
      // unsent, and the request is checked again before another is fetched.
      if (snapshot !== null && acquisition !== null && acquisition.sentIn < snapshot.epoch) {
        csrf.release(acquisition);
        continue;
      }
      if (snapshot !== null && acquisition !== null && !hooks.admit(snapshot, acquisition)) {
        // Refused for good: the token it would have carried goes, unless a newer one is held.
        csrf.release(acquisition);
        throw held();
      }
      let response: Response;
      const sentIn = hooks.snapshot().epoch;
      try {
        response = await send(method, target, body, idempotencyKey, acquisition?.value ?? null);
      } catch (error) {
        hooks.answered(method, route, error as ApiProblem, sentIn);
        throw error;
      }
      if (response.ok) {
        if (changesSession) csrf.reset();
        const parsed = await readJson(response);
        if (parsed === undefined) {
          const problem = new ApiProblem({ status: response.status, code: "not_a_problem" });
          hooks.answered(method, route, problem, sentIn);
          throw problem;
        }
        hooks.answered(method, route, null, sentIn);
        return parsed as T;
      }
      const problem = await problemFromResponse(response);
      if (acquisition !== null && problem.code === "csrf_token_invalid" && problem.status === 403) {
        // The token no longer fits the session, changed or expired: it goes, and only the login,
        // whose body names the account, is sent again, once (Task 12 ruling, Q8 point 5).
        csrf.release(acquisition);
        if (isLogin && !retried) {
          retried = true;
          continue;
        }
      }
      hooks.answered(method, route, problem, sentIn);
      throw problem;
    }
  }

  // The session owner's hooks, until the function it returns detaches them again.
  function attach(next: SessionHooks): () => void {
    hooks = next;
    return () => {
      if (hooks === next) hooks = initial;
    };
  }

  return { request, attach };
}

export const { request, attach: attachSession } = createClient((input, init) => globalThis.fetch(input, init), CLOSED);
