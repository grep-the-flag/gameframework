import { PrivacyScreen } from "@/screens/privacy/PrivacyScreen";
import { Scaffold } from "@/screens/scaffold/Scaffold";
import type { Screens } from "./guards";

// The screens that are built: each task adds its own beside the route it adds to `routes.json`.
export const SCREENS: Screens = { "/": () => <Scaffold />, "/privacy": () => <PrivacyScreen /> };
