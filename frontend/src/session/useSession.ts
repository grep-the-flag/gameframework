import { createContext, useContext, useSyncExternalStore } from "react";
import type { Owner } from "./SessionProvider";

// The session owner's state for a component, the person's two actions on it, to try the session
// read again and to log out, and the player page's word that a dashboard named another user.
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
    anotherUser: owner.anotherUser,
  };
}
