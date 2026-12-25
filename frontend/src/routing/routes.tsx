import { isKnownRole, isStaff } from "@/session/roles";
import shipped from "./routes.json";

// Who a route admits (Task 13, "Produces"; PLAN-T13-003, 017): `public` admits no session and a
// full one, `signed-out` no session alone, `restricted` a restricted session alone, `participant`
// and `staff` a full session of that kind.
export type Audience = "public" | "signed-out" | "restricted" | "participant" | "staff";
export type Route = { path: string; audience: Audience; authored_text: boolean };
export type SessionLike = { role: string; must_change_password: boolean };

// The routes whose screens are built: each task adds its own (`/login`, `/password` and `/staff`
// with Task 15, `/loot` with Task 17). A landing is always one of them: no landing falls back.
export const routes = shipped as readonly Route[];

type Standing = "none" | "restricted" | "staff" | "participant";

// Who a role makes is the session owner's rule (`session/roles.ts`); a role it does not know is
// treated as no session, as the owner shows it as the state that the server did not answer.
function standing(session: SessionLike | null): Standing {
  if (session === null || !isKnownRole(session.role)) return "none";
  if (session.must_change_password) return "restricted";
  return isStaff(session.role) ? "staff" : "participant";
}

const PLACE: Record<Standing, string> = { none: "/login", restricted: "/password", staff: "/staff", participant: "/" };

const ADMITS: Record<Audience, (standing: Standing) => boolean> = {
  public: (s) => s !== "restricted",
  "signed-out": (s) => s === "none",
  restricted: (s) => s === "restricted",
  participant: (s) => s === "participant",
  staff: (s) => s === "staff",
};

// The one place each session state goes; no return address is taken from the URL. The table holds
// every place (PLAN-T13-004's interim, a landing not yet built staying on /, ended with Task 15),
// so a table that lacks one is a programming error and no landing is made up for it.
export function landing(session: SessionLike | null, table: readonly Route[]): string {
  const place = PLACE[standing(session)];
  if (!table.some((route) => route.path === place)) throw new TypeError(`no route for the landing ${place}`);
  return place;
}

// Where a session on `path` ends up: the path itself when its route admits the session, else the
// session's landing; an unknown path is the caller's own landing.
export function destination(session: SessionLike | null, path: string, table: readonly Route[]): string {
  const route = table.find((candidate) => candidate.path === path);
  return route !== undefined && ADMITS[route.audience](standing(session)) ? path : landing(session, table);
}
