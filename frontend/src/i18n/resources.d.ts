import "i18next";
import type common from "./locales/en/common.json";

// The English catalogue is the type of the keys: a key it lacks is a compile error, in a call with
// a default value too (`strictKeyChecks`, which i18next leaves off: `t(key, defaultValue)` then
// accepts any key). A namespace joins `resources` when its file joins the catalogue.
declare module "i18next" {
  interface CustomTypeOptions {
    defaultNS: "common";
    resources: { common: typeof common };
    strictKeyChecks: true;
  }
}
