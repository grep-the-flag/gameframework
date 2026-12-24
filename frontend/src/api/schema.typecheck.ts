import type { components } from "./schema";

type Assert<T extends true> = T;

type Problem = components["schemas"]["Problem"];
type Code = Problem["code"];

// Types only, so nothing of this file runs or counts toward coverage: `npm run typecheck` is the
// test, as for `src/i18n/keys.typecheck.ts`. The generated file equalling its source proves the
// generator ran, not that it made what Task 12's exhaustive map needs: a union of the codes. A
// code widened to `string` regenerates identically and is only seen here (M4 Task 6, PLAN-005).
//
// `KnownCode` is the control of the other two: it holds for a real code either way, so a `Code`
// that matched nothing would fail it.
export type KnownCode = Assert<"roster_frozen" extends Code ? true : false>;
export type UnknownCode = Assert<"not_a_listed_code" extends Code ? false : true>;
export type NotWidened = Assert<string extends Code ? false : true>;

// The members every answer carries are required and the two it may leave out are optional, so a
// client reads `request_id` without a check and `fields` with one.
type Nothing = Record<never, never>;
export type RequestIdRequired = Assert<Nothing extends Pick<Problem, "request_id"> ? false : true>;
export type DetailOptional = Assert<Nothing extends Pick<Problem, "detail"> ? true : false>;
export type FieldsOptional = Assert<Nothing extends Pick<Problem, "fields"> ? true : false>;
