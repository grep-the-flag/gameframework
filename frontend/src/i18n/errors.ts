import { useTranslation } from "react-i18next";
import type { ApiProblem, ClientCode, ProblemCode } from "@/api/problem";
import type catalogue from "./locales/en/errors.json";

// The one exhaustive map of Q8: each code of the server's vocabulary and of the client's own codes
// to a key of the `errors` namespace. Every code is on the generic message at first; a screen task
// that gives a code a key of its own moves that code's entry in the same PR. A code added to either
// union fails the type check here until the map names it.
export type ErrorKey = Exclude<keyof typeof catalogue, "requestId">;

export const errorKeys: Readonly<Record<ProblemCode | ClientCode, ErrorKey>> = {
  account_deactivated: "accountDeactivated",
  activation_required: "activationRequired",
  archive_entry_unsafe: "generic",
  archive_too_large: "generic",
  callback_token_invalid: "generic",
  captain_not_a_member: "generic",
  challenge_not_active: "challengeNotActive",
  challenge_not_offered: "challengeNotOffered",
  content_type_unexpected: "generic",
  csrf_token_invalid: "generic",
  csv_file_required: "generic",
  definition_archived: "generic",
  definition_invalid: "generic",
  definition_not_published: "generic",
  download_too_large: "generic",
  duplicate_participation: "generic",
  event_yaml_invalid: "generic",
  event_yaml_not_found: "generic",
  event_yaml_required: "generic",
  field_not_writable: "generic",
  flag_incorrect: "flagIncorrect",
  forward_auth_denied: "generic",
  idempotency_key_invalid: "generic",
  internal_error: "generic",
  invalid_credentials: "invalidCredentials",
  invalid_status_transition: "generic",
  job_key_live: "generic",
  job_not_dead: "generic",
  method_not_allowed: "generic",
  object_not_found: "generic",
  otp_not_applicable: "otpNotApplicable",
  otp_invalid: "otpInvalid",
  participation_held: "generic",
  participation_not_found: "generic",
  placeholder_unresolved: "generic",
  preflight_not_current: "generic",
  previous_run_not_removed: "generic",
  provision_not_failed: "generic",
  rate_limited: "rateLimited",
  redirect_host_changed: "generic",
  redirect_limit_exceeded: "generic",
  request_invalid: "generic",
  revision_mismatch: "generic",
  role_denied: "generic",
  roster_frozen: "generic",
  route_not_found: "generic",
  run_active: "generic",
  run_destroyed: "runDestroyed",
  run_not_running: "runNotRunning",
  run_not_started: "generic",
  run_paused: "runPaused",
  run_references_definition: "generic",
  self_role_change_denied: "generic",
  session_cookie_ambiguous: "generic",
  session_invalid: "generic",
  session_required: "generic",
  session_restricted: "generic",
  solve_mode_mismatch: "solveModeMismatch",
  source_blocked: "sourceBlocked",
  source_not_https: "generic",
  source_unreachable: "generic",
  staff_account: "generic",
  structural_change_rejected: "generic",
  team_occupied: "teamOccupied",
  no_answer: "generic",
  not_a_problem: "generic",
  csrf_unavailable: "generic",
  session_held: "generic",
};

// The key a problem's code maps to, read from the map's own entries alone: a code outside both
// unions (the union exists only as a type) is on the generic message too (PLAN-T13-007). The
// request id is the answer's own; a code the client made for itself carries none.
export function messageOf(problem: ApiProblem): { key: ErrorKey; requestId: string | null } {
  const key = Object.hasOwn(errorKeys, problem.code) ? errorKeys[problem.code] : "generic";
  return { key, requestId: problem.requestId };
}

// What is left of a block, as the person reads it (`Retry-After`, whole seconds): minutes and
// seconds, or seconds alone; "a moment" where the answer carried none.
export function useWait(seconds: number | null): string {
  const { t } = useTranslation("common");
  if (seconds === null) return t("wait.unknown");
  const minutes = Math.floor(seconds / 60);
  return minutes > 0 ? t("wait.minutesSeconds", { minutes, seconds: seconds % 60 }) : t("wait.seconds", { seconds });
}

export function useProblemText(problem: ApiProblem): { message: string; requestId: string | null } {
  const { t } = useTranslation("errors");
  const wait = useWait(problem.retryAfter);
  const { key, requestId } = messageOf(problem);
  return { message: t(key, { wait }), requestId: requestId === null ? null : t("requestId", { requestId }) };
}
