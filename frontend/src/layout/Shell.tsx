import { useLayoutEffect } from "react";
import { useTranslation } from "react-i18next";
import { Guard, type Screens } from "@/routing/guards";
import type { Route } from "@/routing/routes";
import { Footer } from "./Footer";
import { TopBar } from "./TopBar";

// The layout source's page (`ui-mocks/player.html`): the top bar, the route's screen, the footer.
export function Shell({ table, screens }: { table: readonly Route[]; screens: Screens }) {
  const { t } = useTranslation();
  const app = t("app.title");
  // The title before a screen names its own: a layout effect, so that it runs before the screens'.
  useLayoutEffect(() => {
    document.title = app;
  }, [app]);
  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <TopBar />
      <main className="mx-auto w-full max-w-[1200px] flex-1 p-[22px]">
        <Guard table={table} screens={screens} />
      </main>
      <Footer />
    </div>
  );
}
