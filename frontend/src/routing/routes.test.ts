import { describe, expect, test } from "vitest";
import { destination, landing, routes, type SessionLike } from "./routes";
import { SIX } from "../test/shell";

// The four session states the landing knows (Task 13, "Produces"): none, a restricted session of
// either kind, staff, a participant.
const NONE = null;
const RESTRICTED: SessionLike = { role: "player", must_change_password: true };
const RESTRICTED_STAFF: SessionLike = { role: "admin", must_change_password: true };
const STAFF: SessionLike = { role: "gameadmin", must_change_password: false };
const ADMIN: SessionLike = { role: "admin", must_change_password: false };
const PARTICIPANT: SessionLike = { role: "player", must_change_password: false };

describe("landing(), against the full table of six routes", () => {
  test.each([
    ["no session", NONE, "/login"],
    ["a restricted participant", RESTRICTED, "/password"],
    ["a restricted member of staff", RESTRICTED_STAFF, "/password"],
    ["a gameadmin", STAFF, "/staff"],
    ["an admin", ADMIN, "/staff"],
    ["a participant", PARTICIPANT, "/"],
  ])("%s lands on its one place", (_name, session, place) => {
    expect(landing(session, SIX)).toBe(place);
  });

  // The session owner shows a role that is none of the four as the state that the server did not
  // answer, so the routes treat it as no session; they hold no rule of their own for who is a
  // participant.
  test.each(["spectator", "Player", "", "operator"])("a session with the role %j is no participant's", (role) => {
    const unknown: SessionLike = { role, must_change_password: false };
    expect(landing(unknown, SIX)).toBe("/login");
    expect(destination(unknown, "/", SIX)).toBe("/login");
    expect(destination(unknown, "/privacy", SIX)).toBe("/privacy");
    expect(destination({ role, must_change_password: true }, "/", SIX)).toBe("/login");
  });

  test.each(["captain", "player"])("the role %s is a participant's, as the session owner has it", (role) => {
    expect(landing({ role, must_change_password: false }, SIX)).toBe("/");
  });

  test("before Task 15, a landing whose route the shipped table does not hold stays on /", () => {
    expect(routes.map((route) => route.path).sort()).toEqual(["/", "/privacy"]);
    for (const session of [NONE, RESTRICTED, RESTRICTED_STAFF, STAFF, ADMIN, PARTICIPANT]) {
      expect(landing(session, routes)).toBe("/");
    }
  });
});

// One row per session state and route: the place each lands (Step 3). A state machine is tested
// on its refusals: a restricted session reaches no route but /password, and no other session
// reaches /password (Q33, point 3); a participant does not reach /staff, nor staff /; /login admits
// no session alone (PLAN-T13-017); /privacy admits no session and a full one (PLAN-T13-003).
describe("destination(), one row per session state and route", () => {
  const PATHS = ["/login", "/password", "/staff", "/", "/loot", "/privacy", "/nowhere"];
  const EXPECTED: Array<[string, SessionLike | null, string[]]> = [
    ["no session", NONE, ["/login", "/login", "/login", "/login", "/login", "/privacy", "/login"]],
    ["restricted", RESTRICTED, ["/password", "/password", "/password", "/password", "/password", "/password", "/password"]],
    ["restricted staff", RESTRICTED_STAFF, ["/password", "/password", "/password", "/password", "/password", "/password", "/password"]],
    ["staff", STAFF, ["/staff", "/staff", "/staff", "/staff", "/staff", "/privacy", "/staff"]],
    ["participant", PARTICIPANT, ["/", "/", "/", "/", "/loot", "/privacy", "/"]],
  ];

  test.each(EXPECTED)("%s", (_name, session, places) => {
    expect(PATHS.map((path) => destination(session, path, SIX))).toEqual(places);
  });

  test("the shipped table: each landing it does not hold stays on /, and /privacy is public", () => {
    expect(["/", "/privacy", "/login"].map((path) => destination(NONE, path, routes))).toEqual(["/", "/privacy", "/"]);
    expect(["/", "/privacy"].map((path) => destination(RESTRICTED, path, routes))).toEqual(["/", "/"]);
    expect(["/", "/privacy"].map((path) => destination(STAFF, path, routes))).toEqual(["/", "/privacy"]);
    expect(["/", "/privacy"].map((path) => destination(PARTICIPANT, path, routes))).toEqual(["/", "/privacy"]);
  });
});
