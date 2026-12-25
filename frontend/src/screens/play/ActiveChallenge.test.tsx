import { render, screen } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import "@/i18n";
import { entry } from "../../test/play";
import { ActiveChallenge } from "./ActiveChallenge";

describe("the text of the team's challenge", () => {
  test("the served text shows as text with its line breaks", () => {
    const { container } = render(<ActiveChallenge entry={entry(3, "active", { text: { en: "One\nTwo <i>x</i>" } })} languages={["en"]} />);
    expect(container.querySelector("br")).not.toBeNull();
    expect(container.querySelector("i")).toBeNull();
    expect(container).toHaveTextContent("Two <i>x</i>");
  });

  test("a failed provision says to tell staff, and offers no action", () => {
    render(<ActiveChallenge entry={entry(3, "provision_failed")} languages={["en"]} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Preparing this challenge failed. Tell a member of staff.");
    expect(screen.queryByRole("button")).toBeNull();
  });

  test("an active or preparing entry shows no failure", () => {
    render(<ActiveChallenge entry={entry(3, "provisioning")} languages={["en"]} />);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("an entry without text shows nothing at all", () => {
    const { container } = render(<ActiveChallenge entry={entry(3, "startable")} languages={["en"]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
