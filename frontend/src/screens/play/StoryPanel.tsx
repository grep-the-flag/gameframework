import { BookOpen } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Panel } from "@/components/Panel";
import { AuthoredText } from "@/content/AuthoredText";
import { pick, pickLanguage, type Languages } from "@/i18n/content";

export type StoryProps = {
  story: Readonly<Record<string, string>>;
  // The text of the team's active challenge, where the page shows one (PLAN-012).
  active: Readonly<Record<string, string>> | undefined;
  languages: Languages;
};

// The skyline under the story (`ui-mocks/player.html`): decoration only.
function Frieze() {
  return (
    <svg viewBox="0 0 1200 56" preserveAspectRatio="none" aria-hidden="true" className="h-[52px] w-full fill-current text-frieze">
      <path d="M0,56 L0,40 Q150,18 300,34 L310,34 L318,12 L326,26 L334,8 L342,24 L350,6 L358,22 L364,34 L430,34 L430,22 L466,10 L502,22 L502,34 L512,34 L512,26 L520,26 L520,34 Q650,20 800,36 L808,36 L816,16 L824,30 L832,12 L840,28 L846,36 L900,36 L906,30 Q916,24 926,30 L934,30 L936,24 L942,24 L944,30 Q952,34 958,36 Q1080,24 1200,42 L1200,56 Z" />
    </svg>
  );
}

// The story, always whole, as text (Q14). While the page shows the text of the team's active
// challenge the story is in the language chosen for that text wherever it carries that language
// (Q13, PLAN-012): check 15 puts a connection instruction into the text or into the story of the
// same language, so this is the pairing that cannot hide it.
export function StoryPanel({ story, active, languages }: StoryProps) {
  const { t } = useTranslation("play");
  const paired = active === undefined ? undefined : pickLanguage(active, languages);
  const shown = paired !== undefined && Object.hasOwn(story, paired) ? { text: story[paired], lang: paired } : pick(story, languages);
  return (
    <Panel id="story-heading" title={t("story.heading")} icon={<BookOpen aria-hidden="true" />}>
      {shown !== undefined && (
        <div className="max-w-[76ch] px-6 pt-5 pb-1.5 font-serif text-[16.5px] leading-[1.68] break-words text-story-ink">
          <AuthoredText text={shown.text} lang={shown.lang} />
        </div>
      )}
      <Frieze />
    </Panel>
  );
}
