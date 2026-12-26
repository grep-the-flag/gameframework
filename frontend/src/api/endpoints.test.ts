import { beforeAll, describe, expect, expectTypeOf, test, vi } from "vitest";
import { attachSession } from "./client";
import * as endpointsModule from "./endpoints";
import {
  changePassword,
  issueOtp,
  login,
  logout,
  readPlayerDashboard,
  readPrivacyNotice,
  readSession,
  readTeamRewards,
  renameTeam,
  startChallenge,
  submitFlag,
} from "./endpoints";
import type { components } from "./schema";
import { answer, createFakeFetch, sent } from "../test/fetch";

type Schemas = components["schemas"];

const API = "/api/v1";

// Each function through the default client, with the fake in the place of the global `fetch`. The
// client's token is held across these tests, so each asserts the header and not the fetch.
// The default client sends no mutation before a session owner is attached (M4 Task 13): these
// tests attach one that admits every send, since what they bind is each function's request.
beforeAll(() => {
  attachSession({
    snapshot: () => ({ epoch: 0, generation: 0, identity: "u-ep" }),
    admit: () => true,
    answered: () => undefined,
    tokenRefused: () => undefined,
  });
});

function install(route: string) {
  const fake = createFakeFetch({ [`GET ${API}/auth/csrf`]: [answer.csrf("tok-ep", "u-ep")], [route]: [answer.json({})] });
  vi.stubGlobal("fetch", fake.fetch);
  return fake;
}

describe("the routes the screens call", () => {
  const credentials = { username: "ada", password: "correct horse" };
  const change = { old_password: "old", new_password: "new" };

  test.each([
    ["readSession", () => readSession(), `GET ${API}/auth/session`, undefined, false],
    ["login", () => login(credentials), `POST ${API}/auth/login`, JSON.stringify(credentials), true],
    ["logout", () => logout(), `POST ${API}/auth/logout`, undefined, true],
    ["changePassword", () => changePassword(change), `POST ${API}/auth/password`, JSON.stringify(change), true],
    ["issueOtp", () => issueOtp({ user_id: "u-1" }), `POST ${API}/auth/otp`, JSON.stringify({ user_id: "u-1" }), true],
    ["readPrivacyNotice", () => readPrivacyNotice(), `GET ${API}/privacy-notice`, undefined, false],
    ["readPlayerDashboard", () => readPlayerDashboard(), `GET ${API}/dashboard/player`, undefined, false],
    ["submitFlag", () => submitFlag("c-1", { flag: "GF{x}" }), `POST ${API}/challenges/c-1/flag`, JSON.stringify({ flag: "GF{x}" }), true],
    ["readTeamRewards", () => readTeamRewards(), `GET ${API}/me/team/rewards`, undefined, false],
    ["renameTeam", () => renameTeam("t-1", { name: "Owls" }), `PATCH ${API}/teams/t-1`, JSON.stringify({ name: "Owls" }), true],
  ] as const)("%s sends one request to its route", async (_name, call, route, body, mutating) => {
    const fake = install(route);
    await call();
    const requests = sent(fake, route);
    expect(requests).toHaveLength(1);
    expect(requests[0].body).toBe(body);
    expect(requests[0].headers["x-csrf-token"]).toBe(mutating ? "tok-ep" : undefined);
    expect(requests[0].headers["idempotency-key"]).toBeUndefined();
    expect(fake.unscripted).toEqual([]);
  });

  test("startChallenge sends the key it was handed and no body", async () => {
    const route = `POST ${API}/challenges/c-1/start`;
    const fake = install(route);
    await startChallenge("c-1", "intent-77");
    const [request] = sent(fake, route);
    expect(request.headers["idempotency-key"]).toBe("intent-77");
    expect(request.headers["x-csrf-token"]).toBe("tok-ep");
    expect(request.body).toBeUndefined();
  });

  // An id is one path segment of plain characters. Anything else is encoded here and then refused
  // by the client, which allows no `%` in the path part: no API path needs one.
  test("an id that is not one plain segment is refused, and nothing is sent", async () => {
    const fake = install(`POST ${API}/challenges/c-1/start`);
    for (const id of ["a/b", "..", ".", "%2e%2e", "a?b", "a#b", "a b", "a%b"]) {
      await expect(startChallenge(id, "k")).rejects.toBeInstanceOf(TypeError);
    }
    expect(fake.requests).toEqual([]);
  });
});

describe("the module", () => {
  test("exports exactly the documented functions", () => {
    expect(Object.keys(endpointsModule).sort()).toEqual([
      "changePassword",
      "issueOtp",
      "login",
      "logout",
      "readPlayerDashboard",
      "readPrivacyNotice",
      "readSession",
      "readTeamRewards",
      "renameTeam",
      "startChallenge",
      "submitFlag",
    ]);
  });

  // Types only: `npm run typecheck` is the test. A route whose schema changes fails here.
  test("each function takes and answers what the generated schema has for its route", () => {
    expectTypeOf(readSession).parameters.toEqualTypeOf<[]>();
    expectTypeOf(readSession).returns.resolves.toEqualTypeOf<Schemas["SessionResponse"]>();
    expectTypeOf(login).parameters.toEqualTypeOf<[body: Schemas["LoginRequest"]]>();
    expectTypeOf(login).returns.resolves.toEqualTypeOf<Schemas["LoginResponse"]>();
    expectTypeOf(logout).returns.resolves.toEqualTypeOf<Schemas["LogoutResponse"]>();
    expectTypeOf(changePassword).parameters.toEqualTypeOf<[body: Schemas["PasswordChangeRequest"]]>();
    expectTypeOf(changePassword).returns.resolves.toEqualTypeOf<Schemas["PasswordChangeResponse"]>();
    expectTypeOf(issueOtp).parameters.toEqualTypeOf<[body: Schemas["IssueOtpRequest"]]>();
    expectTypeOf(issueOtp).returns.resolves.toEqualTypeOf<Schemas["IssueOtpResponse"]>();
    expectTypeOf(readPrivacyNotice).returns.resolves.toEqualTypeOf<Schemas["PrivacyNoticeResponse"]>();
    expectTypeOf(readPlayerDashboard).parameters.toEqualTypeOf<[]>();
    expectTypeOf(readPlayerDashboard).returns.resolves.toEqualTypeOf<Schemas["PlayerDashboardResponse"]>();
    expectTypeOf(startChallenge).parameters.toEqualTypeOf<[challengeId: string, idempotencyKey: string]>();
    expectTypeOf(startChallenge).returns.resolves.toEqualTypeOf<Schemas["StartChallengeResponse"]>();
    expectTypeOf(submitFlag).parameters.toEqualTypeOf<[challengeId: string, body: Schemas["FlagRequest"]]>();
    expectTypeOf(submitFlag).returns.resolves.toEqualTypeOf<Schemas["SolvedOut"]>();
    expectTypeOf(readTeamRewards).returns.resolves.toEqualTypeOf<Schemas["TeamRewardsResponse"]>();
    expectTypeOf(renameTeam).parameters.toEqualTypeOf<[teamId: string, body: Schemas["RenameTeamRequest"]]>();
    expectTypeOf(renameTeam).returns.resolves.toEqualTypeOf<Schemas["TeamOut"]>();
  });
});
