import { useTranslation } from "react-i18next";
import { AuthoredText } from "@/content/AuthoredText";
import { pick, type Languages } from "@/i18n/content";
import type { Entry } from "./ChallengeRow";
import { FlagForm, type FlagControl } from "./FlagForm";

// What a row shows of the team's challenge beyond its line: the text the entry carries, the flag
// field where the entry says a flag is taken (Q4), and for a failed provision the way to staff. An
// entry without text shows no text and no stand-in for it.
export function ActiveChallenge({ entry, languages, flag }: { entry: Entry; languages: Languages; flag?: FlagControl }) {
  const { t } = useTranslation("play");
  const text = "text" in entry ? pick(entry.text, languages) : undefined;
  const failed = entry.state === "provision_failed";
  const control = entry.state === "active" && entry.accepts_flag === true ? flag : undefined;
  if (text === undefined && !failed && control === undefined) return null;
  return (
    <div className="min-w-0 basis-full rounded-lg border border-border bg-muted p-[13px] text-[13.5px] text-story-ink">
      {text !== undefined && (
        <p className="break-words">
          <AuthoredText text={text.text} lang={text.lang} />
        </p>
      )}
      {failed && (
        <div role="alert" className="mt-2 rounded-lg border border-destructive bg-err-bg px-3 py-2.5 text-err">
          {t("row.failed")}
        </div>
      )}
      {control !== undefined && <FlagForm {...control} />}
    </div>
  );
}
