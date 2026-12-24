import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import auth from "./locales/en/auth.json";
import common from "./locales/en/common.json";
import errors from "./locales/en/errors.json";
import play from "./locales/en/play.json";
import team from "./locales/en/team.json";

// The document's language is the active one, from the first language set and on every change.
i18n.on("languageChanged", (language) => {
  document.documentElement.lang = language;
});

i18n.use(initReactI18next).init({
  // One namespace per feature (ADR-0017): the shell's in `common`, the session's in `auth`, the
  // map of codes in `errors`; `play` and `team` fill with their screens.
  resources: { en: { common, auth, play, team, errors } },
  ns: ["common", "auth", "play", "team", "errors"],
  lng: "en",
  fallbackLng: "en",
  defaultNS: "common",
  interpolation: { escapeValue: false },
});

export default i18n;
