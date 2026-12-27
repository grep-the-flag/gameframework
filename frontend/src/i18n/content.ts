// Which text of a served language map is shown (Q13): the caller's `preferred_language`, then the
// run's `language_default`, then the map's alphabetically first key. Each map is read by itself, so
// two fields of one page may show two languages. Only the map's own entries count, and an empty map
// is a missing rendering, never a default (Global Constraints, "The client renders what the server
// serves").
export type Languages = ReadonlyArray<string | null | undefined>;

// The language that order picks from a map, the key itself: the story follows the language chosen
// for the active challenge's text (PLAN-012), so a caller needs the key as well as the text.
export function pickLanguage(map: Readonly<Record<string, string>>, languages: Languages): string | undefined {
  for (const language of languages) {
    if (language != null && Object.hasOwn(map, language)) return language;
  }
  return Object.keys(map).sort()[0];
}

// The picked text with the key it was picked by: the language the text says it is in (`lang`).
export type Picked = { text: string; lang: string };

export function pick(map: Readonly<Record<string, string>>, languages: Languages): Picked | undefined {
  const language = pickLanguage(map, languages);
  return language === undefined ? undefined : { text: map[language], lang: language };
}
