// The shell's way into a test (H9): a fresh module graph per test, so the default client of
// `api/client.ts`, its held token and the session owner start empty, and the fake `fetch` in the
// place of the global one. Nothing here is shipped.
import type { ReactNode } from "react";
import { render, screen } from "@testing-library/react";
import type { i18n as I18n } from "i18next";
import { MemoryRouter } from "react-router";
import { vi } from "vitest";
import { answer, createFakeFetch, sent, type Answer, type Fake } from "./fetch";
import { Placeholder, Probe } from "./probes";
import { routes as SHIPPED, type Route } from "../routing/routes";

export const API = "/api/v1";
export const SESSION = `GET ${API}/auth/session`;
export const CSRF = `GET ${API}/auth/csrf`;
export const LOGIN = `POST ${API}/auth/login`;
export const LOGOUT = `POST ${API}/auth/logout`;
export const PASSWORD = `POST ${API}/auth/password`;
export const AGGREGATE = `GET ${API}/dashboard/player`;
export const PRIVACY = `GET ${API}/privacy-notice`;
export const REWARDS = `GET ${API}/me/team/rewards`;

// The full table of six routes, each with the audience of the task that builds its screen.
export const SIX: readonly Route[] = [
  { path: "/login", audience: "signed-out", authored_text: false },
  { path: "/password", audience: "restricted", authored_text: false },
  { path: "/staff", audience: "staff", authored_text: false },
  { path: "/", audience: "participant", authored_text: true },
  { path: "/loot", audience: "participant", authored_text: false },
  { path: "/privacy", audience: "public", authored_text: true },
];

type SessionBody = {
  user_id: string;
  role: string;
  team_id: string | null;
  is_captain: boolean;
  must_change_password: boolean;
  username: string;
  display_name: string | null;
  preferred_language: string;
};

// The session as `GET /auth/session` serves it, the caller's own names among it (Task 9, Q5).
export function live(userId = "u-a", over: Partial<SessionBody> = {}): Answer {
  return answer.json({
    user_id: userId,
    role: "player",
    team_id: "t-1",
    is_captain: false,
    must_change_password: false,
    username: `name-of-${userId}`,
    display_name: null,
    preferred_language: "en",
    ...over,
  });
}
export const restricted = (userId = "u-a", over: Partial<SessionBody> = {}) => live(userId, { must_change_password: true, ...over });
export const staff = (userId = "s-1") => live(userId, { role: "admin", team_id: null });
export const signedOut = answer.problem(401, "session_required");
export const ok = answer.json({});

type Modules = {
  session: typeof import("../session/SessionProvider") & typeof import("../session/useSession");
  endpoints: typeof import("../api/endpoints");
  client: typeof import("../api/client");
  shipped: typeof import("../routing/screens");
};

export async function loadShell(
  routes: Record<string, Answer[]>,
  options: {
    path?: string;
    table?: readonly Route[];
    screens?: (modules: Modules) => Record<string, () => ReactNode>;
    // Runs on the fresh i18n instance before anything renders: the marked catalogue's way in.
    beforeRender?: (i18n: I18n) => void;
    // Rendered inside the session owner beside the shell: a test's own consumer of `useSession`,
    // such as one that keeps the owner's `retry`, which the loading view does not offer.
    beside?: (modules: Modules) => ReactNode;
  } = {},
): Promise<Modules & { fake: Fake }> {
  const { path = "/", table = SIX } = options;
  vi.resetModules();
  const fake = createFakeFetch(routes);
  vi.stubGlobal("fetch", fake.fetch);
  const { default: i18n } = await import("../i18n");
  options.beforeRender?.(i18n);
  const [provider, hook, endpoints, client, shipped, { Shell }, { ThemeProvider }] = await Promise.all([
    import("../session/SessionProvider"),
    import("../session/useSession"),
    import("../api/endpoints"),
    import("../api/client"),
    import("../routing/screens"),
    import("../layout/Shell"),
    import("../theme/ThemeProvider"),
  ]);
  const session = { ...provider, ...hook };
  const modules = { session, endpoints, client, shipped };
  const screens =
    options.screens?.(modules) ?? Object.fromEntries(table.map((route) => [route.path, () => <Placeholder path={route.path} />]));
  render(
    <MemoryRouter initialEntries={[path]}>
      <ThemeProvider>
        <session.SessionProvider>
          <Shell table={table} screens={screens} />
          <Probe />
          {options.beside?.(modules)}
        </session.SessionProvider>
      </ThemeProvider>
    </MemoryRouter>,
  );
  return { ...modules, fake };
}

// A consumer of the owner beside the shell that keeps its `retry`: the way a test starts the session
// read a person asks for, which the loading and the signed-out views do not offer, so that a read in
// flight is not made by an aggregate answer (PLAN-T16-011, 023).
export let ask: () => void = () => undefined;
export const asking = {
  beside: ({ session }: { session: { useSession: () => { retry: () => void } } }) => {
    function Ask() {
      ask = session.useSession().retry;
      return null;
    }
    return <Ask />;
  },
};

// The app as shipped, which the auth screens' tests drive through the owner as a person does: the
// shipped table of routes and the shipped screens, but for `/`, where a screen that reads nothing
// stands in for the player page. That page reads the aggregate by itself and each of its answers
// brings a session read (Task 16); these tests count the reads of the auth flow alone.
export function loadApp(
  routes: Record<string, Answer[]>,
  options: Pick<NonNullable<Parameters<typeof loadShell>[1]>, "path" | "beforeRender" | "beside"> = {},
) {
  return loadShell(routes, {
    ...options,
    table: SHIPPED,
    screens: ({ shipped }) => ({ ...shipped.SCREENS, "/": () => <Placeholder path="/" /> }),
  });
}

export const location = () => screen.getByTestId("location").textContent;
export const shownScreen = () => screen.queryByTestId("screen")?.getAttribute("data-path") ?? null;
export const count = (fake: Fake, route: string) => sent(fake, route).length;

// Lets every promise already queued run, and the timers of this turn.
export const settle = () => new Promise<void>((done) => setTimeout(done, 0));

// Ten minutes on a fake clock: nothing the shell does by itself waits that long, so a request that
// has not left by then does not leave by itself.
export async function quietFor() {
  vi.useFakeTimers();
  await vi.advanceTimersByTimeAsync(600_000);
  vi.useRealTimers();
}

// What a promise rejected with; a resolution fails the test.
export async function rejection(promise: Promise<unknown>): Promise<{ code: string; requestId: string | null }> {
  try {
    await promise;
  } catch (error) {
    return error as { code: string; requestId: string | null };
  }
  throw new Error("the request resolved");
}
