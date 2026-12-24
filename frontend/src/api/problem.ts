import type { components } from "./schema";

// The codes the server's vocabulary holds, from the generated schema: a code added there fails the
// type check of Task 13's map until the map names it (Q8, point 5).
export type ProblemCode = components["schemas"]["Problem"]["code"];
export type ProblemField = components["schemas"]["ProblemField"];

// The codes the client makes for itself, for what is no answer of the API's: the request got no
// answer at all (`fetch` rejected), the answer is no Problem (the proxy's own `404` or `502`, or a
// success whose body cannot be read), or the token a mutation needs could not be had, so the
// mutation was not sent; or the session owner held the mutation back, since the page no longer
// shows the account it was called for or a code that names the session came after it (M4 Task
// 13, PLAN-T13-002, 018). None carries a request id, and none is a member of `ProblemCode`.
export type ClientCode = "no_answer" | "not_a_problem" | "csrf_unavailable" | "session_held";

type Init = {
  status: number;
  code: ProblemCode | ClientCode;
  requestId?: string | null;
  detail?: string;
  fields?: readonly ProblemField[];
  extensions?: Readonly<Record<string, unknown>>;
  retryAfter?: number | null;
};

export class ApiProblem extends Error {
  readonly status: number;
  readonly code: ProblemCode | ClientCode;
  readonly requestId: string | null;
  // English prose for a log, carried as the server sent it and never chosen for display: the
  // message of the error is the code, so no `String(error)` shows it either (Q8, point 5).
  readonly detail: string | undefined;
  readonly fields: readonly ProblemField[];
  // Every member of the body that is none of the eight the document reserves, as served
  // (`run_status`, `scheduled_start`, ...).
  readonly extensions: Readonly<Record<string, unknown>>;
  // Seconds from `Retry-After` on a `429`, null elsewhere.
  readonly retryAfter: number | null;

  constructor(init: Init) {
    super(init.code);
    this.name = "ApiProblem";
    this.status = init.status;
    this.code = init.code;
    this.requestId = init.requestId ?? null;
    this.detail = init.detail;
    this.fields = init.fields ?? [];
    this.extensions = init.extensions ?? {};
    this.retryAfter = init.retryAfter ?? null;
  }
}

// RFC 9457's five members and the three this API fixes beside them (api-surface.md §1): no
// extension carries one of these names.
const RESERVED = new Set(["type", "title", "status", "detail", "instance", "code", "request_id", "fields"]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isField(value: unknown): value is ProblemField {
  return isRecord(value) && typeof value.field === "string" && typeof value.message === "string";
}

// An answer is a Problem when it is served as one and holds what the generated `Problem` requires,
// of the right types; its `status` is the answer's own. Anything else the client treats as no
// Problem, since a body it cannot trust could not be told from the proxy's own (Q8, point 5). The
// `code` is taken to belong to the vocabulary: the union exists only as a type.
export async function problemFromResponse(response: Response): Promise<ApiProblem> {
  const notAProblem = () => new ApiProblem({ status: response.status, code: "not_a_problem" });
  const mediaType = (response.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
  if (mediaType !== "application/problem+json") return notAProblem();
  let body: unknown;
  try {
    body = JSON.parse(await response.text());
  } catch {
    return notAProblem();
  }
  if (
    !isRecord(body) ||
    typeof body.type !== "string" ||
    typeof body.title !== "string" ||
    typeof body.code !== "string" ||
    typeof body.request_id !== "string" ||
    body.status !== response.status ||
    ("detail" in body && typeof body.detail !== "string") ||
    ("fields" in body && !(Array.isArray(body.fields) && body.fields.every(isField)))
  ) {
    return notAProblem();
  }
  const retryAfter = response.status === 429 ? response.headers.get("retry-after") : null;
  return new ApiProblem({
    status: response.status,
    code: body.code as ProblemCode,
    requestId: body.request_id,
    detail: body.detail as string | undefined,
    fields: Array.isArray(body.fields) ? body.fields.map(({ field, message }: ProblemField) => ({ field, message })) : [],
    extensions: Object.fromEntries(Object.entries(body).filter(([name]) => !RESERVED.has(name))),
    // Whole seconds, which is what the API sends (`api/errors.py`); an HTTP date is none.
    retryAfter: retryAfter !== null && /^\d+$/.test(retryAfter) ? Number(retryAfter) : null,
  });
}
