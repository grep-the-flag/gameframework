import { useEffect } from "react";
import { useTranslation } from "react-i18next";

// The document's title: the page's heading before the application's name (WCAG 2.4.2). A page
// without a heading yet leaves the title as it stands.
export function usePageTitle(heading: string | undefined) {
  const { t } = useTranslation();
  const app = t("app.title");
  useEffect(() => {
    if (heading === undefined) return;
    document.title = `${heading} · ${app}`;
    return () => {
      document.title = app;
    };
  }, [heading, app]);
}
