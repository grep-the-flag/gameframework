import { useTranslation } from "react-i18next";

// What `/` shows a session that is no participant's until Task 15 gives it a place of its own (PLAN-T13-004,
// PLAN-T16-001): the title and nothing else. It reads nothing and offers nothing.
export function Interim() {
  const { t } = useTranslation();
  return (
    <section className="flex flex-col items-center justify-center gap-2 py-24">
      <h1 className="text-3xl font-bold">{t("app.title")}</h1>
      <p className="text-muted-foreground">{t("app.tagline")}</p>
    </section>
  );
}
