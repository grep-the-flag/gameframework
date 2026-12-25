// The fake `fetch` of the client's tests, and the guard that fails a test in which the real one is
// called (M4 Task 12). Nothing here is shipped: `src/test/**` is outside the coverage and the build.

// One request as the fake saw it. Header names are lower case, so a test reads
// `headers["x-csrf-token"]` whatever case the client wrote.
export type Recorded = {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: string | undefined;
  credentials: RequestCredentials | undefined;
  redirect: RequestRedirect | undefined;
  mode: RequestMode | undefined;
};

// What a route answers: built when asked, since a `Response` body is read once. A throw is an
// unanswered request, as a `fetch` that rejects is.
export type Answer = () => Response | Promise<Response>;

export type Fake = {
  fetch: (input: string, init?: RequestInit) => Promise<Response>;
  requests: Recorded[];
  // The routes asked that no script names; each is answered `599`, and a test that expects none
  // asserts the list is empty.
  unscripted: string[];
};

export function routeOf(request: Recorded): string {
  return `${request.method} ${request.url}`;
}

// The answers a route gives in order; the last repeats. A route is `"METHOD /api/v1/path"`.
export function createFakeFetch(routes: Record<string, Answer[]>): Fake {
  const requests: Recorded[] = [];
  const unscripted: string[] = [];
  const asked: Record<string, number> = {};
  async function fake(input: string, init: RequestInit = {}): Promise<Response> {
    const recorded: Recorded = {
      url: input,
      method: init.method ?? "GET",
      headers: Object.fromEntries(new Headers(init.headers).entries()),
      body: typeof init.body === "string" ? init.body : undefined,
      credentials: init.credentials,
      redirect: init.redirect,
      mode: init.mode,
    };
    requests.push(recorded);
    const route = routeOf(recorded);
    const script = routes[route];
    if (script === undefined) {
      unscripted.push(route);
      return new Response("unscripted", { status: 599 });
    }
    const count = asked[route] ?? 0;
    asked[route] = count + 1;
    return script[Math.min(count, script.length - 1)]();
  }
  return { fetch: fake, requests, unscripted };
}

export function sent(fake: Fake, route: string): Recorded[] {
  return fake.requests.filter((request) => routeOf(request) === route);
}

export const answer = {
  json(body: unknown, status = 200, headers: Record<string, string> = {}): Answer {
    return () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json", ...headers },
      });
  },
  // `GET /auth/csrf` as api-surface.md §2.2 has it: the token and the user it is bound to, null for
  // a pre-session token (M4 Task 13, PLAN-T13-013).
  csrf(token: string, userId: string | null): Answer {
    return answer.json({ csrf_token: token, user_id: userId });
  },
  // A Problem as the API serves one (api-surface.md §1): the five RFC members the generated type
  // requires, `code` and `request_id`, and whatever extension the test adds.
  problem(
    status: number,
    code: string,
    extra: Record<string, unknown> = {},
    headers: Record<string, string> = {},
  ): Answer {
    const body = { type: "about:blank", title: code, status, code, request_id: `req-${code}`, ...extra };
    return () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/problem+json", ...headers },
      });
  },
  text(status: number, body: string, contentType = "text/html"): Answer {
    return () => new Response(body, { status, headers: { "content-type": contentType } });
  },
  reject(): Answer {
    return () => {
      throw new TypeError("network down");
    };
  },
  // An answer a test releases itself, to hold a request in flight.
  deferred(): { answer: Answer; resolve: (response: Response | Promise<Response>) => void } {
    let resolve!: (response: Response | Promise<Response>) => void;
    const pending = new Promise<Response>((done) => {
      resolve = done;
    });
    return { answer: () => pending, resolve };
  },
};

// The real `fetch`'s stand-in in every test (`setup.ts`). It records the attempt itself, apart
// from the rejection it returns: a client turns a rejection into an answer of its own, so a test
// that expects one could pass on a call that should never have been made. `setup.ts` fails the
// test afterwards if the record is not empty.
export function createFetchGuard() {
  const calls: string[] = [];
  function guard(input: unknown): Promise<Response> {
    calls.push(String(input));
    return Promise.reject(new TypeError("a unit test reached the network"));
  }
  return { fetch: guard, calls };
}
