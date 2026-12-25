import { useTranslation } from "react-i18next";
import { AuthoredText } from "@/content/AuthoredText";
import { pickLanguage, pickText, type Languages } from "@/i18n/content";

export type StoryProps = {
  story: Readonly<Record<string, string>>;
  // The text of the team's active challenge, where the page shows one (PLAN-012).
  active: Readonly<Record<string, string>> | undefined;
  languages: Languages;
};

// The story, always whole, as text (Q14). While the page shows the text of the team's active
// challenge the story is in the language chosen for that text wherever it carries that language
// (Q13, PLAN-012): check 15 puts a connection instruction into the text or into the story of the
// same language, so this is the pairing that cannot hide it.
export function StoryPanel({ story, active, languages }: StoryProps) {
  const { t } = useTranslation("play");
  const language = active === undefined ? undefined : pickLanguage(active, languages);
  const text = language !== undefined && Object.hasOwn(story, language) ? story[language] : pickText(story, languages);
  return (
    <section aria-labelledby="story-heading" className="rounded-lg border border-border bg-card p-5">
      <h2 id="story-heading" className="mb-3 text-lg font-bold">
        {t("story.heading")}
      </h2>
      {text !== undefined && (
        <div className="leading-relaxed">
          <AuthoredText text={text} />
        </div>
      )}
    </section>
  );
}
