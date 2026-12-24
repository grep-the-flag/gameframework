import { BrowserRouter } from "react-router";
import { Shell } from "@/layout/Shell";
import { routes } from "@/routing/routes";
import { SCREENS } from "@/routing/screens";
import { SessionProvider } from "@/session/SessionProvider";
import { ThemeProvider } from "@/theme/ThemeProvider";

export default function App() {
  return (
    <BrowserRouter>
      <ThemeProvider>
        <SessionProvider>
          <Shell table={routes} screens={SCREENS} />
        </SessionProvider>
      </ThemeProvider>
    </BrowserRouter>
  );
}
