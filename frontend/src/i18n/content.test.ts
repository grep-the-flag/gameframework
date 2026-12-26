import { describe, expect, test } from "vitest";
import { pickLanguage, pickText } from "./content";

// The language itself, in the order pickText reads: the story follows the language chosen for the
// active challenge's text (PLAN-012), so the key is needed beside the text.
describe("pickLanguage", () => {
  const map = { en: "Hello", fr: "Bonjour", de: "Hallo" };

  test("is the key pickText takes its text from, in the same order", () => {
    expect(pickLanguage(map, ["fr", "en"])).toBe("fr");
    expect(pickLanguage(map, [null, "de"])).toBe("de");
    expect(pickLanguage(map, ["it", "es"])).toBe("de");
  });

  test("an empty map has none", () => {
    expect(pickLanguage({}, ["en"])).toBeUndefined();
  });
});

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
