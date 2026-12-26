import { render, screen } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import "./index";
import openapi from "../api/openapi.json";
import { ApiProblem, problemFromResponse, type ClientCode } from "../api/problem";
import { ProblemNotice } from "../layout/ProblemNotice";
import { answer } from "../test/fetch";
import { errorKeys } from "./errors";

const GENERIC = "That did not work. Please try again.";
const CLIENT_CODES: ClientCode[] = ["no_answer", "not_a_problem", "csrf_unavailable", "session_held"];
const SERVER_CODES = (openapi as { components: { schemas: { ProblemCode: { enum: string[] } } } }).components.schemas.ProblemCode.enum;

// A Problem as the API serves one, through the real decoder, with prose in `detail` and in a field's
// `message` that must never show.
async function served(code: string) {
  const body = { detail: "DETAIL-PROSE", fields: [{ field: "body.name", message: "FIELD-PROSE" }] };
  return problemFromResponse(await answer.problem(409, code, body)());
}

describe("the map of codes (Q8)", () => {
  // The codes a screen has given a key of its own, each moved in the PR that built the screen (Q8,
  // "Ruled after the rewrite", point 1): the login's and the change's (Task 15), the three refusals
  // of a start (Task 16) and the captain's two (Task 18).
  const OWN = {
    account_deactivated: "accountDeactivated",
    activation_required: "activationRequired",
    invalid_credentials: "invalidCredentials",
    otp_invalid: "otpInvalid",
    source_blocked: "sourceBlocked",
    run_not_running: "runNotRunning",
    team_occupied: "teamOccupied",
    challenge_not_offered: "challengeNotOffered",
    flag_incorrect: "flagIncorrect",
    rate_limited: "rateLimited",
    run_paused: "runPaused",
    challenge_not_active: "challengeNotActive",
    solve_mode_mismatch: "solveModeMismatch",
    otp_not_applicable: "otpNotApplicable",
    run_destroyed: "runDestroyed",
  };

  test("names every code of both unions", () => {
    expect(Object.keys(errorKeys).sort()).toEqual([...SERVER_CODES, ...CLIENT_CODES].sort());
  });

  test("every code is on the generic message but the ones a screen has given a key of its own", () => {
    const own = Object.entries(errorKeys).filter(([, key]) => key !== "generic");
    expect(Object.fromEntries(own)).toEqual(OWN);
  });

  test("a code on the generic message renders it with the request id, never the detail or a field's message", async () => {
    render(<ProblemNotice problem={await served("roster_frozen")} />);
    expect(screen.getByRole("alert")).toHaveTextContent(GENERIC);
    expect(screen.getByText("Request ID req-roster_frozen")).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/DETAIL-PROSE|FIELD-PROSE/);
  });

  test.each(CLIENT_CODES)("the client's own %s renders the generic message without a request id", (code) => {
    render(<ProblemNotice problem={new ApiProblem({ status: 0, code })} />);
    expect(screen.getByRole("alert")).toHaveTextContent(GENERIC);
    expect(screen.queryByText(/Request ID/)).toBeNull();
  });

  test.each(["not_a_listed_code", "constructor", "__proto__", "toString"])(
    "a served code outside both unions, %s, renders the generic message with its request id (PLAN-T13-007)",
    async (code) => {
      render(<ProblemNotice problem={await served(code)} />);
      expect(screen.getByRole("alert")).toHaveTextContent(GENERIC);
      expect(screen.getByText(`Request ID req-${code}`)).toBeInTheDocument();
    },
  );
});
