import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import "@/i18n";
import { entry } from "../../test/play";
import { ChallengeRow } from "./ChallengeRow";

const show = (props: Partial<Parameters<typeof ChallengeRow>[0]> & { entry: Parameters<typeof ChallengeRow>[0]["entry"] }) =>
  render(
    <ul>
      <ChallengeRow languages={["en"]} busy={false} onStart={() => undefined} {...props} />
    </ul>,
  );

describe("a challenge row", () => {
  test("Start is offered by the served `offered` and hands over the entry's id", () => {
    const onStart = vi.fn();
    show({ entry: entry(4, "startable", { offered: true }), onStart });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(onStart).toHaveBeenCalledExactlyOnceWith("c4");
  });

  test("no Start where the entry is not offered, whatever its state", () => {
    show({ entry: entry(4, "startable", { offered: false }) });
    expect(screen.queryByRole("button")).toBeNull();
  });

  test("a busy row's control is disabled and says it is starting", () => {
    show({ entry: entry(4, "startable", { offered: true }), busy: true });
    expect(screen.getByRole("button", { name: "Starting" })).toBeDisabled();
  });

  test("a locked entry shows what it requires and no text", () => {
    show({ entry: entry(5, "locked", { requires: [{ order: 3, title: { en: "Challenge 3" } }, { order: 4, title: { en: "Challenge 4" } }] }) });
    expect(screen.getByRole("listitem")).toHaveTextContent("Requires: Challenge 3, Challenge 4");
    expect(screen.queryByText(/Text of/)).toBeNull();
  });

  test("an entry that carries no requires shows no line for it", () => {
    show({ entry: entry(5, "locked") });
    expect(screen.queryByText(/Requires/)).toBeNull();
  });

  test("a solved entry's text sits behind a disclosure that is closed", () => {
    show({ entry: entry(5, "solved") });
    const details = screen.getByText("Show text").closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(within(details).getByText("Text of 5")).toBeInTheDocument();
  });

  test("titles and game titles follow the caller's language order", () => {
    show({ entry: entry(5, "locked", { title: { en: "Lock", de: "Schloss" }, game_title: { en: "Game", de: "Spiel" } }), languages: ["de", "en"] });
    expect(screen.getByText("Schloss")).toBeInTheDocument();
    expect(screen.getByRole("listitem")).toHaveTextContent("Game: Spiel");
  });
});
