import { act, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import App from "./App";
import i18n from "./i18n";
import indexHtml from "../index.html?raw";

// A second language, in this test's own setup, with a title of its own: with the English fallback
// alone the translated title and the English constant could not be told apart.
i18n.addResourceBundle("de", "common", { app: { title: "Spielrahmen", tagline: "Tagline" } });

afterEach(async () => {
  await act(() => i18n.changeLanguage("en"));
});

test("renders the translated app title", () => {
  render(<App />);
  expect(screen.getByRole("heading", { name: "Gameframework" })).toBeInTheDocument();
});

test("the document's title is the translated app.title", async () => {
  render(<App />);
  expect(document.title).toBe("Gameframework");
  await act(() => i18n.changeLanguage("de"));
  expect(document.title).toBe("Spielrahmen");
});

test("the document's language is the active language", async () => {
  render(<App />);
  expect(document.documentElement.lang).toBe("en");
  await act(() => i18n.changeLanguage("de"));
  expect(document.documentElement.lang).toBe("de");
});

test("the shipped index.html names no title of its own", () => {
  expect(indexHtml).not.toMatch(/<title>[^<]*\S[^<]*<\/title>/);
});
