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
  // A screen task moves the codes it gives a sentence of their own, in the same PR (Task 16: the
  // three refusals of a start); every other code stays on the generic message.
  const OWN = { run_not_running: "runNotRunning", team_occupied: "teamOccupied", challenge_not_offered: "challengeNotOffered" };

  test("names every code of both unions, each on the generic message but those a screen has given a sentence of their own", () => {
    expect(Object.keys(errorKeys).sort()).toEqual([...SERVER_CODES, ...CLIENT_CODES].sort());
    const [own, rest] = [Object.entries(errorKeys).filter(([code]) => code in OWN), Object.entries(errorKeys).filter(([code]) => !(code in OWN))];
    expect(Object.fromEntries(own)).toEqual(OWN);
    expect(new Set(rest.map(([, key]) => key))).toEqual(new Set(["generic"]));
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
