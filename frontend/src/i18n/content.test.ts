import { describe, expect, test } from "vitest";
import { pick, pickLanguage } from "./content";

// The language itself, in the order pick reads: the story follows the language chosen for the
// active challenge's text (PLAN-012), so the key is needed beside the text.
describe("pickLanguage", () => {
  const map = { en: "Hello", fr: "Bonjour", de: "Hallo" };

  test("is the key pick takes its text from, in the same order", () => {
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
describe("pick", () => {
  const map = { en: "Hello", fr: "Bonjour", de: "Hallo" };

  test("the caller's preferred language comes first", () => {
    expect(pick(map, ["fr", "en"])).toEqual({ text: "Bonjour", lang: "fr" });
  });

  test("then the run's language_default", () => {
    expect(pick(map, ["it", "fr"])).toEqual({ text: "Bonjour", lang: "fr" });
    expect(pick(map, [null, "de"])).toEqual({ text: "Hallo", lang: "de" });
  });

  test("then the map's alphabetically first key", () => {
    expect(pick(map, ["it", "es"])).toEqual({ text: "Hallo", lang: "de" });
    expect(pick({ fr: "Bonjour", en: "Hello" }, [null, null])).toEqual({ text: "Hello", lang: "en" });
  });

  test("each map is read by itself", () => {
    const languages = ["fr", "en"];
    expect([pick({ en: "Title", fr: "Titre" }, languages), pick({ en: "Story", de: "Geschichte" }, languages)]).toEqual([
      { text: "Titre", lang: "fr" },
      { text: "Story", lang: "en" },
    ]);
  });

  test("an empty map is a missing rendering, never a default", () => {
    expect(pick({}, ["en", "de"])).toBeUndefined();
  });

  test("only the map's own entries count", () => {
    expect(pick({ en: "Hello" }, ["constructor", "toString"])).toEqual({ text: "Hello", lang: "en" });
  });
});
