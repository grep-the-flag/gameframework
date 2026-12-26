import { request } from "./client";
import type { paths } from "./schema";

// One function per route the screens call; Tasks 13 to 18 call these and `request` nowhere else.
// Each takes its request type and answers its response type from the generated `paths`, so a
// route the schema changes fails the type check here. The paths are those of api-surface.md,
// relative to `/api/v1`. `GET /dashboard/player` joins with Task 16, from the type Task 8's schema
// brings; `PUT /me/language` is M7's (Q13).

type Operation<P extends keyof paths, M extends "get" | "post" | "put" | "patch" | "delete"> = NonNullable<
  paths[P][M]
>;
type Answer<O> = O extends { responses: { 200: { content: { "application/json": infer B } } } } ? B : never;
type Payload<O> = O extends { requestBody: { content: { "application/json": infer B } } } ? B : never;

type Session = Operation<"/api/v1/auth/session", "get">;
type Login = Operation<"/api/v1/auth/login", "post">;
type Logout = Operation<"/api/v1/auth/logout", "post">;
type Password = Operation<"/api/v1/auth/password", "post">;
type Otp = Operation<"/api/v1/auth/otp", "post">;
type Privacy = Operation<"/api/v1/privacy-notice", "get">;
type Start = Operation<"/api/v1/challenges/{challenge_id}/start", "post">;
type Flag = Operation<"/api/v1/challenges/{challenge_id}/flag", "post">;
type Rewards = Operation<"/api/v1/me/team/rewards", "get">;
type Rename = Operation<"/api/v1/teams/{team_id}", "patch">;
type Dashboard = Operation<"/api/v1/dashboard/player", "get">;

// What the player page reads: the one aggregate (api-surface.md §2.15), as the generated schema has it.
export type PlayerDashboard = Answer<Dashboard>;

export function readSession() {
  return request<Answer<Session>>("GET", "/auth/session");
}

export function login(body: Payload<Login>) {
  return request<Answer<Login>>("POST", "/auth/login", { body });
}

export function logout() {
  return request<Answer<Logout>>("POST", "/auth/logout");
}

export function changePassword(body: Payload<Password>) {
  return request<Answer<Password>>("POST", "/auth/password", { body });
}

export function issueOtp(body: Payload<Otp>) {
  return request<Answer<Otp>>("POST", "/auth/otp", { body });
}

export function readPrivacyNotice() {
  return request<Answer<Privacy>>("GET", "/privacy-notice");
}

// One key per intent: the caller makes it, the client sends it as given.
export function startChallenge(challengeId: string, idempotencyKey: string) {
  return request<Answer<Start>>("POST", `/challenges/${encodeURIComponent(challengeId)}/start`, { idempotencyKey });
}

export function submitFlag(challengeId: string, body: Payload<Flag>) {
  return request<Answer<Flag>>("POST", `/challenges/${encodeURIComponent(challengeId)}/flag`, { body });
}

export function readPlayerDashboard() {
  return request<PlayerDashboard>("GET", "/dashboard/player");
}

export function readTeamRewards() {
  return request<Answer<Rewards>>("GET", "/me/team/rewards");
}

export function renameTeam(teamId: string, body: Payload<Rename>) {
  return request<Answer<Rename>>("PATCH", `/teams/${encodeURIComponent(teamId)}`, { body });
}
