import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import "@/i18n";
import { ApiProblem } from "@/api/problem";
import { entry } from "../../test/play";
import { ChallengeList } from "./ChallengeList";

const props = (over: Partial<Parameters<typeof ChallengeList>[0]> = {}): Parameters<typeof ChallengeList>[0] => ({
  entries: [entry(1, "active"), entry(2, "startable", { offered: true })],
  languages: ["en"],
  starting: new Set(),
  refusal: null,
  refreshing: false,
  onStart: () => undefined,
  onRefresh: () => undefined,
  ...over,
});

describe("the challenge list", () => {
  test("a row per served entry, in the served order, under a heading", () => {
    render(<ChallengeList {...props()} />);
    expect(screen.getByRole("region", { name: "Challenges" })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem").map((row) => row.querySelector("div")?.textContent?.slice(0, 11))).toEqual(["Challenge 1", "Challenge 2"]);
  });

  test("the refresh action is the person's read, and says it is refreshing while one is out", () => {
    const onRefresh = vi.fn();
    const { rerender } = render(<ChallengeList {...props({ onRefresh })} />);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(onRefresh).toHaveBeenCalledOnce();
    rerender(<ChallengeList {...props({ onRefresh, refreshing: true })} />);
    expect(screen.getByRole("button", { name: "Refreshing" })).toBeDisabled();
  });

  test("a row that is starting is busy and the others are not", () => {
    render(<ChallengeList {...props({ entries: [entry(2, "startable", { offered: true }), entry(3, "startable", { offered: true })], starting: new Set(["c2"]) })} />);
    expect(screen.getAllByRole("button", { name: "Starting" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Start" })).toHaveLength(1);
  });

  test("a refusal of Start stands as one line above the rows", () => {
    const problem = new ApiProblem({ status: 409, code: "challenge_not_offered", requestId: "req-1" });
    render(<ChallengeList {...props({ refusal: { problem, challengeId: "c2" } })} />);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("This challenge cannot be started now. The list was reloaded.");
    expect(alert.compareDocumentPosition(screen.getAllByRole("listitem")[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
