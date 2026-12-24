// Which text of a served language map is shown (Q13): the caller's `preferred_language`, then the
// run's `language_default`, then the map's alphabetically first key. Each map is read by itself, so
// two fields of one page may show two languages. Only the map's own entries count, and an empty map
// is a missing rendering, never a default (Global Constraints, "The client renders what the server
// serves").
export function pickText(
  map: Readonly<Record<string, string>>,
  languages: ReadonlyArray<string | null | undefined>,
): string | undefined {
  for (const language of languages) {
    if (language != null && Object.hasOwn(map, language)) return map[language];
  }
  const first = Object.keys(map).sort()[0];
  return first === undefined ? undefined : map[first];
}
