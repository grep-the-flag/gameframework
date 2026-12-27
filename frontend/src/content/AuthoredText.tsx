import { Fragment } from "react";

// Authored text as the person sees it (Q14, ADR-0017): a string rendered as text, its line breaks
// kept, and nothing else; no markup, no formatting and no link arises from it.
// `lang` is given where the text comes from a language map: the key it was picked by.
export function AuthoredText({ text, lang }: { text: string; lang?: string }) {
  const lines = text.split(/\r\n|\n|\r/);
  return (
    <span lang={lang}>
      {lines.map((line, index) => (
        <Fragment key={index}>
          {index > 0 && <br />}
          {line}
        </Fragment>
      ))}
    </span>
  );
}
