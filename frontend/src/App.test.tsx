import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import App from "./App";
import i18n from "./i18n";
import indexHtml from "../index.html?raw";
import { answer, createFakeFetch } from "./test/fetch";

// The shell reads the session when it mounts (M4 Task 13): a live participant's, so the scaffold's
// page shows at /.
beforeEach(() => {
  const session = { user_id: "u-a", role: "player", team_id: null, is_captain: false, must_change_password: false };
  vi.stubGlobal("fetch", createFakeFetch({ "GET /api/v1/auth/session": [answer.json(session)] }).fetch);
});

// A second language, in this test's own setup, with a title of its own: with the English fallback
// alone the translated title and the English constant could not be told apart.
i18n.addResourceBundle("de", "common", { app: { title: "Spielrahmen", tagline: "Tagline" } });

afterEach(async () => {
  await act(() => i18n.changeLanguage("en"));
});

test("renders the translated app title", async () => {
  render(<App />);
  expect(await screen.findByRole("heading", { name: "Gameframework" })).toBeInTheDocument();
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
