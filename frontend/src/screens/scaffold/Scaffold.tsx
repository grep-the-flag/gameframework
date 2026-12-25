import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";

// The scaffold's page, at / inside the shell until Task 16 builds the player page.
export function Scaffold() {
  const { t } = useTranslation();
  return (
    <section className="flex flex-col items-center justify-center gap-4 py-24">
      <h1 className="text-3xl font-bold">{t("app.title")}</h1>
      <p className="text-muted-foreground">{t("app.tagline")}</p>
      <Button>{t("app.title")}</Button>
    </section>
  );
}
