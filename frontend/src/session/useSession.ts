import { createContext, useContext, useSyncExternalStore } from "react";
import type { Owner } from "./SessionProvider";

// The session owner's state for a component, and the person's two actions on it: try the session
// read again, and log out.
export const OwnerContext = createContext<Owner | null>(null);

export function useSession() {
  const owner = useContext(OwnerContext);
  if (owner === null) throw new TypeError("useSession() outside SessionProvider");
  const state = useSyncExternalStore(owner.subscribe, owner.getState);
  return {
    ...state,
    retry: owner.retry,
    logout: owner.logout,
    login: owner.login,
    forcedChange: owner.forcedChange,
    voluntaryChange: owner.voluntaryChange,
  };
}
