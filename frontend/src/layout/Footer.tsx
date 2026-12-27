import { useTranslation } from "react-i18next";
import { Link } from "react-router";

// The footer of the layout source (`ui-mocks/player.html:290-293`), its privacy entry a link to
// /privacy (Q14, PLAN-034).
export function Footer() {
  const { t } = useTranslation();
  return (
    <footer className="mx-auto mb-[26px] flex w-full max-w-[1200px] flex-wrap gap-4 px-[22px] pb-3 text-xs text-muted-foreground">
      <Link to="/privacy" className="underline-offset-2 hover:underline">
        {t("shell.privacy")}
      </Link>
      <span className="ml-auto">{t("shell.poweredBy")}</span>
    </footer>
  );
}
