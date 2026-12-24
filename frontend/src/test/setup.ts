import "@testing-library/jest-dom/vitest";
import { afterEach, expect, vi } from "vitest";
import { createFetchGuard } from "./fetch";

// A unit test never reaches the network (M4 Task 12): the real `fetch` is replaced by a guard that
// records the attempt, and the test fails afterwards if there was one, even when the code under
// test caught the rejection. A test that needs a `fetch` passes the fake of `./fetch` to the
// client it builds, or stubs it over the guard for the length of the test.
const guard = createFetchGuard();

// Installed when the setup file runs, before any test file is evaluated: a module that keeps the
// `fetch` it finds when it is loaded finds the guard, not the real one.
vi.stubGlobal("fetch", guard.fetch);

// jsdom has no `matchMedia`: the system setting is the light one unless a test says otherwise.
function systemSetting() {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(prefers-color-scheme: light)",
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}
systemSetting();

afterEach(() => {
  // The mode of the page and what it remembered do not outlive the test.
  document.documentElement.className = "";
  localStorage.clear();
  // The guard is back whatever the test put in its place. What it recorded, a call made while the
  // test file was being loaded included, is checked now and cleared for the next test.
  vi.unstubAllGlobals();
  vi.stubGlobal("fetch", guard.fetch);
  systemSetting();
  const calls = guard.calls.splice(0);
  expect(calls, "a test called the real fetch").toEqual([]);
});
