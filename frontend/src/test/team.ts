// What the captain surfaces' tests are built from (H9): a roster as the aggregate serves it, the
// captain's session and the two routes the surfaces call. Nothing here is shipped.
import { screen, within } from "@testing-library/react";
import type { PlayerDashboard } from "../api/endpoints";
import { answer, type Answer } from "./fetch";
import { API, CSRF, SESSION, csrf, dashboard, mount, served, tick } from "./play";
import { live } from "./shell";

export type Team = NonNullable<PlayerDashboard["team"]>;
export type Member = Team["roster"][number];

export const OTP = `POST ${API}/auth/otp`;
export const RENAME = (teamId = "t-1") => `PATCH ${API}/teams/${teamId}`;

export function member(userId: string, over: Partial<Member> = {}): Member {
  return { user_id: userId, username: `name-of-${userId}`, display_name: `Person ${userId}`, is_captain: false, activated: false, ...over };
}
export const CAPTAIN = member("u-a", { username: "res.mueller", display_name: "Res Müller", is_captain: true, activated: true });
export const ANNA = member("u-n", { username: "anna.meier", display_name: "Anna Meier", activated: true });
export const RETO = member("u-r", { username: "reto.keller", display_name: "Reto Keller" });
export const SANDRA = member("u-s", { username: "sandra.frei", display_name: "Sandra Frei" });
export const ERASED = member("u-g", { username: null, display_name: null });

export function teamOf(roster: Member[] = [CAPTAIN, ANNA, RETO], over: Partial<Team> = {}): Team {
  return { id: "t-1", name: "Hornusser", roster, ...over };
}
export const withTeam = (team: Team = teamOf()): Answer => served(dashboard({ team }));
export const captain = (over: Parameters<typeof live>[1] = {}): Answer => live("u-a", { is_captain: true, ...over });

export const issued = (otp: string, expiresAt: string): Answer => answer.json({ otp, expires_at: expiresAt });
export const renamed = (name: string, id = "t-1"): Answer =>
  answer.json({ id, event_run_id: "r-1", name, handle: "team-1", captain_user_id: "u-a" });
// A time `minutes` from the clock's now, as the server writes one.
export const inMinutes = (minutes: number) => new Date(Date.now() + minutes * 60_000).toISOString();

export const mountCaptain = (routes: Record<string, Answer[]>) => mount({ [SESSION]: [captain()], [CSRF]: [csrf()], ...routes });

// The block and a member's row in it, found also while a dialog hides the page from the tree.
export const panel = () => screen.getByRole("region", { name: "Team", hidden: true });
export const shownPanel = () => screen.findByRole("region", { name: "Team" });
export const rowOf = (text: string) => within(panel()).getByText(text).closest("li") as HTMLElement;

// Lets the promises the shell waits on run, on a clock that does not move by itself.
export async function flush() {
  for (let pass = 0; pass < 6; pass += 1) await tick(0);
}
