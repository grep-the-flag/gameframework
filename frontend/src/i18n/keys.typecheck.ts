import type { CustomTypeOptions, ParseKeys } from "i18next";
import type { ErrorKey } from "./errors";

type Assert<T extends true> = T;

// Types only, so nothing of this file runs or counts toward coverage: `npm run typecheck` is the
// test. `ParseKeys` is the type of a key `t` accepts: the catalogue's keys once the resources are
// typed, and plain `string` before, which is when `MissingKey` fails. `KnownKey` is its control: it
// holds either way, so a `ParseKeys` that matched nothing would fail it.
export type KnownKey = Assert<"app.title" extends ParseKeys ? true : false>;
export type MissingKey = Assert<"app.missing" extends ParseKeys ? false : true>;

// `t(key, defaultValue)` checks its key only under `strictKeyChecks`; without it a missing key
// with a fallback text compiles, and the option is not a key of the interface at all.
export type StrictKeys = Assert<CustomTypeOptions["strictKeyChecks"]>;

// Task 13's namespaces are typed as `common` is (PLAN-T13-006): a key of one is accepted and a key
// it lacks refused, and the map of codes takes only a key the `errors` namespace holds.
export type KnownNamespacedKey = Assert<"menu.logout" extends ParseKeys<"auth"> ? true : false>;
export type MissingNamespacedKey = Assert<"menu.missing" extends ParseKeys<"auth"> ? false : true>;
export type KnownErrorKey = Assert<"generic" extends ErrorKey ? true : false>;
export type MissingErrorKey = Assert<"missing" extends ErrorKey ? false : true>;
