import { describe, expect, test } from "vitest";
import { pickText } from "./content";

// Q13: the caller's `preferred_language`, then the run's `language_default`, then the map's
// alphabetically first key; each map read by itself. Each step is shown by a second value that a
// wrong order would pick instead.
describe("pickText", () => {
  const map = { en: "Hello", fr: "Bonjour", de: "Hallo" };

  test("the caller's preferred language comes first", () => {
    expect(pickText(map, ["fr", "en"])).toBe("Bonjour");
  });

  test("then the run's language_default", () => {
    expect(pickText(map, ["it", "fr"])).toBe("Bonjour");
    expect(pickText(map, [null, "de"])).toBe("Hallo");
  });

  test("then the map's alphabetically first key", () => {
    expect(pickText(map, ["it", "es"])).toBe("Hallo");
    expect(pickText({ fr: "Bonjour", en: "Hello" }, [null, null])).toBe("Hello");
  });

  test("each map is read by itself", () => {
    const languages = ["fr", "en"];
    expect([pickText({ en: "Title", fr: "Titre" }, languages), pickText({ en: "Story", de: "Geschichte" }, languages)]).toEqual([
      "Titre",
      "Story",
    ]);
  });

  test("an empty map is a missing rendering, never a default", () => {
    expect(pickText({}, ["en", "de"])).toBeUndefined();
  });

  test("only the map's own entries count", () => {
    expect(pickText({ en: "Hello" }, ["constructor", "toString"])).toBe("Hello");
  });
});
