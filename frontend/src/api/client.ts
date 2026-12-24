import { createCsrf } from "./csrf";
import { ApiProblem, problemFromResponse } from "./problem";

export type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
export type RequestOptions = { body?: unknown; idempotencyKey?: string };
type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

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

export function createClient(fetchImpl: FetchLike) {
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
    try {
      response = await send("GET", `${API}/auth/csrf`, undefined, undefined, null);
    } catch {
      throw unavailable(0);
    }
    if (!response.ok) throw unavailable(response.status);
    const parsed = await readJson(response);
    // A token is a header value the client sends as it came: a non-empty run of visible ASCII. One
    // that is not could not be sent unaltered, and would stay held while every send failed.
    if (!isRecord(parsed) || typeof parsed.csrf_token !== "string" || !/^[\x21-\x7e]+$/.test(parsed.csrf_token)) {
      throw unavailable(response.status);
    }
    return parsed.csrf_token;
  });

  async function request<T>(method: Method, path: string, options: RequestOptions = {}): Promise<T> {
    const { target, route } = destination(path);
    // The body serialized and the key read once, before anything is awaited, so a retry sends what
    // the first send sent whatever the caller does with its options meanwhile.
    const body = options.body === undefined ? undefined : JSON.stringify(options.body);
    const { idempotencyKey } = options;
    const isLogin = method === "POST" && route === LOGIN;
    const changesSession = method === "POST" && SESSION_CHANGING.has(route);
    let retried = false;
    for (;;) {
      const acquisition = method === "GET" ? null : await csrf.acquire();
      const response = await send(method, target, body, idempotencyKey, acquisition?.value ?? null);
      if (response.ok) {
        if (changesSession) csrf.reset();
        const parsed = await readJson(response);
        if (parsed === undefined) throw new ApiProblem({ status: response.status, code: "not_a_problem" });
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
      throw problem;
    }
  }

  return { request };
}

export const { request } = createClient((input, init) => globalThis.fetch(input, init));
