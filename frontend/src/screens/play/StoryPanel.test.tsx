import { render, screen } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import "@/i18n";
import { StoryPanel } from "./StoryPanel";

const STORY = { en: "First line.\nSecond line.", de: "Erste Zeile. Verbindung: 203.0.113.9 Port 24022." };

describe("the story panel", () => {
  test("the story is whole, as text, with its line breaks, under a heading", () => {
    const { container } = render(<StoryPanel story={{ en: "First line.\nSecond <b>line</b>." }} active={undefined} languages={["en"]} />);
    expect(screen.getByRole("region", { name: "The story" })).toBeInTheDocument();
    expect(container.querySelector("br")).not.toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(container).toHaveTextContent("Second <b>line</b>.");
  });

  test("it follows the language of the active challenge's text where the story carries it", () => {
    render(<StoryPanel story={STORY} active={{ de: "Text" }} languages={["en"]} />);
    expect(screen.getByText(/Verbindung/)).toBeInTheDocument();
    expect(screen.queryByText(/First line/)).toBeNull();
  });

  test("it falls back to its own order where the story lacks that language", () => {
    render(<StoryPanel story={{ en: "Only English." }} active={{ de: "Text" }} languages={["en"]} />);
    expect(screen.getByText("Only English.")).toBeInTheDocument();
  });

  test("with no active text it follows the caller's language, then the run's", () => {
    render(<StoryPanel story={STORY} active={undefined} languages={["de", "en"]} />);
    expect(screen.getByText(/Verbindung/)).toBeInTheDocument();
  });

  test("it holds no link", () => {
    render(<StoryPanel story={{ en: "https://example.org" }} active={undefined} languages={["en"]} />);
    expect(screen.queryAllByRole("link")).toEqual([]);
  });
});
