import { useLocation } from "react-router";

// What the shell's tests read: the router's path, and which route's screen is shown.
export function Probe() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

export function Placeholder({ path }: { path: string }) {
  return <div data-testid="screen" data-path={path} />;
}
