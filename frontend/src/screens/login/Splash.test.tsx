import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import "../../i18n";
import { answer } from "../../test/fetch";
import { CSRF, LOGIN, SESSION, count, loadApp, signedOut } from "../../test/shell";
import { Splash } from "./Splash";

// The splash (Task 15 Step 3; Q17, PLAN-062; api-surface.md §2.2, `run_not_started`): the
// mission-briefing screen a participant gets before the run has started, counting down to
// `scheduled_start` and showing no countdown when it is null.

const NOW = new Date("2026-11-12T08:00:00Z");

describe("the countdown, on a fake clock", () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  test("is read from the answer: two different start times show two different countdowns", () => {
    const first = render(<Splash scheduledStart="2026-11-14T09:00:00Z" onBack={() => undefined} />);
    expect(screen.getByRole("timer")).toHaveAccessibleName("2 days 1 hour 0 minutes 0 seconds left");
    first.unmount();
    render(<Splash scheduledStart="2026-11-12T08:01:30Z" onBack={() => undefined} />);
    expect(screen.getByRole("timer")).toHaveAccessibleName("0 days 0 hours 1 minute 30 seconds left");
  });

  test("counts down with the clock", () => {
    render(<Splash scheduledStart="2026-11-12T08:01:30Z" onBack={() => undefined} />);
    act(() => {
      vi.advanceTimersByTime(31_000);
    });
    expect(screen.getByRole("timer")).toHaveAccessibleName("0 days 0 hours 0 minutes 59 seconds left");
  });

  test("shows when the event starts", () => {
    render(<Splash scheduledStart="2026-11-14T09:00:00Z" onBack={() => undefined} />);
    expect(screen.getByText(/^Starts: /)).toBeInTheDocument();
  });

  test("with null there is no countdown element at all", () => {
    render(<Splash scheduledStart={null} onBack={() => undefined} />);
    expect(screen.queryByRole("timer")).toBeNull();
    expect(screen.getByRole("heading", { name: "The event has not begun" })).toBeInTheDocument();
  });

  test("at zero the countdown ends, and no request is sent", () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    render(<Splash scheduledStart="2026-11-12T08:00:05Z" onBack={() => undefined} />);
    act(() => {
      vi.advanceTimersByTime(5_000);
    });
    expect(screen.queryByRole("timer")).toBeNull();
    expect(screen.getByRole("heading", { name: "The event should have begun" })).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(600_000);
    });
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  test("a start time already past shows the ended state at once", () => {
    render(<Splash scheduledStart="2026-11-12T07:00:00Z" onBack={() => undefined} />);
    expect(screen.getByRole("heading", { name: "The event should have begun" })).toBeInTheDocument();
  });

  test.each([
    ["a start time", "2026-11-14T09:00:00Z"],
    ["no start time", null],
    ["a countdown that has ended", "2026-11-12T07:00:00Z"],
  ])("offers the way back with %s", (_name, start) => {
    const back = vi.fn();
    render(<Splash scheduledStart={start} onBack={back} />);
    fireEvent.click(screen.getByRole("button", { name: "Back to sign-in" }));
    expect(back).toHaveBeenCalledTimes(1);
  });
});

// One test over both shapes (Q17, PLAN-062): from the moment the splash is shown the way back is
// offered and the password is no longer held; taking it sends no request and shows the form with
// the username kept.
describe("the way back from the login's splash", () => {
  const IN_AN_HOUR = new Date(Date.now() + 3_600_000).toISOString();

  test.each([
    ["a start time before the countdown's end", IN_AN_HOUR],
    ["no start time", null],
  ])("with %s: the form again, the username kept, the password empty, nothing sent", async (_name, start) => {
    const { fake } = await loadApp(
      {
        [SESSION]: [signedOut],
        [CSRF]: [answer.csrf("pre", null)],
        [LOGIN]: [answer.problem(409, "run_not_started", { scheduled_start: start })],
      },
      { path: "/login" },
    );
    await screen.findByRole("heading", { name: "Sign in" });
    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "res.mueller" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "typed-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    const back = await screen.findByRole("button", { name: "Back to sign-in" });
    expect(screen.queryByLabelText("Password")).toBeNull();
    const before = fake.requests.length;
    fireEvent.click(back);
    await waitFor(() => expect(screen.getByLabelText("Username")).toHaveValue("res.mueller"));
    expect(screen.getByLabelText("Password")).toHaveValue("");
    expect(fake.requests.length).toBe(before);
    expect(count(fake, LOGIN)).toBe(1);
  });

  test("the splash shows no countdown for null and one for a start time, through the real login", async () => {
    await loadApp(
      {
        [SESSION]: [signedOut],
        [CSRF]: [answer.csrf("pre", null)],
        [LOGIN]: [answer.problem(409, "run_not_started", { scheduled_start: IN_AN_HOUR })],
      },
      { path: "/login" },
    );
    await screen.findByRole("heading", { name: "Sign in" });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("timer")).toBeInTheDocument();
  });
});
