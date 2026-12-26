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

  // PLAN-T13-004: the interim by which a landing not yet built stayed on / ended with Task 15. The
  // shipped table holds every landing, and no landing falls back.
  test("the shipped table holds the routes that are built, and each landing is its own place", () => {
    expect(routes.map((route) => route.path).sort()).toEqual(["/", "/login", "/loot", "/password", "/privacy", "/staff"]);
    expect(landing(NONE, routes)).toBe("/login");
    expect(landing(RESTRICTED, routes)).toBe("/password");
    expect(landing(RESTRICTED_STAFF, routes)).toBe("/password");
    expect(landing(STAFF, routes)).toBe("/staff");
    expect(landing(ADMIN, routes)).toBe("/staff");
    expect(landing(PARTICIPANT, routes)).toBe("/");
  });

  test("no landing falls back any more: a table that lacks the place is an error, not a made-up destination", () => {
    const without = routes.filter((route) => route.path !== "/login");
    expect(() => landing(NONE, without)).toThrow(/no route for the landing \/login/);
    expect(() => destination(NONE, "/", without)).toThrow();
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

  test("the shipped table: every session lands on a route the table holds, and /privacy is public", () => {
    const PATHS = ["/login", "/password", "/staff", "/", "/loot", "/privacy"];
    expect(PATHS.map((path) => destination(NONE, path, routes))).toEqual(["/login", "/login", "/login", "/login", "/login", "/privacy"]);
    expect(PATHS.map((path) => destination(RESTRICTED, path, routes))).toEqual(["/password", "/password", "/password", "/password", "/password", "/password"]);
    expect(PATHS.map((path) => destination(STAFF, path, routes))).toEqual(["/staff", "/staff", "/staff", "/staff", "/staff", "/privacy"]);
    expect(PATHS.map((path) => destination(PARTICIPANT, path, routes))).toEqual(["/", "/", "/", "/", "/loot", "/privacy"]);
  });
});
