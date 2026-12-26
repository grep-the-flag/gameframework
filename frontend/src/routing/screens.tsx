import { LoginScreen } from "@/screens/login/LoginScreen";
import { LootScreen } from "@/screens/loot/LootScreen";
import { PasswordScreen } from "@/screens/password/PasswordScreen";
import { PlayerPage } from "@/screens/play/PlayerPage";
import { PrivacyScreen } from "@/screens/privacy/PrivacyScreen";
import { StaffPlaceholder } from "@/screens/staff/StaffPlaceholder";
import type { Screens } from "./guards";

// The screens that are built: each task adds its own beside the route it adds to `routes.json`.
// The guard admits a live, unrestricted participant alone to `/` (PLAN-T16-001, 010).
export const SCREENS: Screens = {
  "/login": () => <LoginScreen />,
  "/password": () => <PasswordScreen />,
  "/staff": () => <StaffPlaceholder />,
  "/": () => <PlayerPage />,
  "/loot": () => <LootScreen />,
  "/privacy": () => <PrivacyScreen />,
};
