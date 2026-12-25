import { Fragment } from "react";

// Authored text as the person sees it (Q14, ADR-0017): a string rendered as text, its line breaks
// kept, and nothing else; no markup, no formatting and no link arises from it.
export function AuthoredText({ text }: { text: string }) {
  const lines = text.split(/\r\n|\n|\r/);
  return (
    <span>
      {lines.map((line, index) => (
        <Fragment key={index}>
          {index > 0 && <br />}
          {line}
        </Fragment>
      ))}
    </span>
  );
}
