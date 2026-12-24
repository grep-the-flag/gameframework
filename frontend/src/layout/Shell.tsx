import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import { Guard, type Screens } from "@/routing/guards";
import type { Route } from "@/routing/routes";
import { Footer } from "./Footer";
import { TopBar } from "./TopBar";

// The layout source's page (`ui-mocks/player.html`): the top bar, the route's screen, the footer.
export function Shell({ table, screens }: { table: readonly Route[]; screens: Screens }) {
  const { t } = useTranslation();
  useEffect(() => {
    document.title = t("app.title");
  }, [t]);
  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <TopBar />
      <main className="mx-auto w-full max-w-[1280px] flex-1 px-6 py-5">
        <Guard table={table} screens={screens} />
      </main>
      <Footer />
    </div>
  );
}
