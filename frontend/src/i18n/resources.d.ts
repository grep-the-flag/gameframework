import "i18next";
import type auth from "./locales/en/auth.json";
import type common from "./locales/en/common.json";
import type errors from "./locales/en/errors.json";
import type play from "./locales/en/play.json";
import type team from "./locales/en/team.json";

// The English catalogue is the type of the keys: a key it lacks is a compile error, in a call with
// a default value too (`strictKeyChecks`, which i18next leaves off: `t(key, defaultValue)` then
// accepts any key). A namespace joins `resources` when its file joins the catalogue.
declare module "i18next" {
  interface CustomTypeOptions {
    defaultNS: "common";
    resources: { common: typeof common; auth: typeof auth; play: typeof play; team: typeof team; errors: typeof errors };
    strictKeyChecks: true;
  }
}
