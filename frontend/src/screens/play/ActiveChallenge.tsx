import { useTranslation } from "react-i18next";
import { AuthoredText } from "@/content/AuthoredText";
import { pickText, type Languages } from "@/i18n/content";
import type { Entry } from "./ChallengeRow";

// What a row shows of the team's challenge beyond its line: the text the entry carries, and for a
// failed provision the way to staff. An entry without text shows no text and no stand-in for it.
export function ActiveChallenge({ entry, languages }: { entry: Entry; languages: Languages }) {
  const { t } = useTranslation("play");
  const text = "text" in entry ? pickText(entry.text, languages) : undefined;
  const failed = entry.state === "provision_failed";
  if (text === undefined && !failed) return null;
  return (
    <div className="basis-full rounded-md bg-muted/40 p-3 text-sm">
      {text !== undefined && (
        <p>
          <AuthoredText text={text} />
        </p>
      )}
      {failed && (
        <div role="alert" className="mt-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2">
          {t("row.failed")}
        </div>
      )}
    </div>
  );
}
