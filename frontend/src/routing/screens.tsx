import { Participant } from "@/screens/play/Participant";
import { PrivacyScreen } from "@/screens/privacy/PrivacyScreen";
import type { Screens } from "./guards";

// The screens that are built: each task adds its own beside the route it adds to `routes.json`.
export const SCREENS: Screens = { "/": () => <Participant />, "/privacy": () => <PrivacyScreen /> };
