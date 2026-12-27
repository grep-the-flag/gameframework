import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import App from "./App";
import i18n from "./i18n";
import indexHtml from "../index.html?raw";
import { answer, createFakeFetch } from "./test/fetch";
import { dashboard, entry } from "./test/play";

// The shell reads the session when it mounts (M4 Task 13): a live participant's, so the player page
// shows at / and reads the aggregate (M4 Task 16).
beforeEach(() => {
  const session = {
    user_id: "u-a",
    username: "ada",
    display_name: null,
    preferred_language: "en",
    role: "player",
    team_id: "t-1",
    is_captain: false,
    must_change_password: false,
  };
  const fake = createFakeFetch({
    "GET /api/v1/auth/session": [answer.json(session)],
    "GET /api/v1/dashboard/player": [answer.json(dashboard({ challenges: [entry(1, "locked")] }))],
  });
  vi.stubGlobal("fetch", fake.fetch);
});

// A second language, in this test's own setup, with a title of its own: with the English fallback
// alone the translated title and the English constant could not be told apart.
i18n.addResourceBundle("de", "common", { app: { title: "Spielrahmen", tagline: "Tagline" } });

afterEach(async () => {
  await act(() => i18n.changeLanguage("en"));
});

test("shows the player page to a live participant", async () => {
  render(<App />);
  expect(await screen.findByRole("region", { name: "The story" })).toBeInTheDocument();
  expect(await screen.findByRole("region", { name: "Challenges" })).toBeInTheDocument();
});

test("the document's title ends in the translated app.title", async () => {
  render(<App />);
  expect(await screen.findByRole("heading", { level: 1, name: "The Event" })).toBeInTheDocument();
  expect(document.title).toBe("The Event · Gameframework");
  await act(() => i18n.changeLanguage("de"));
  expect(document.title).toBe("The Event · Spielrahmen");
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
