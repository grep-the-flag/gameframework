import type { ApiProblem } from "@/api/problem";

// How a refusal of a password change reaches the person (Q8; inventory rulings F8, F16 and
// RULING-001): a refusal that belongs to a field marks that field and stands beside it, and any
// other shows once above the form, from the map of codes. The server's `detail` and a field's
// `message` are never shown.
export type FieldName = "otp" | "current" | "next";
// The text a marked field shows: the map's own for a wrong code, the form's own for the rest.
export type Mark = "otpInvalid" | "currentWrong" | "invalid";
export type Refusal = { marks: Partial<Record<FieldName, Mark>>; banner: ApiProblem | null };

const BODY_FIELDS: Readonly<Record<string, FieldName>> = {
  "body.otp": "otp",
  "body.old_password": "current",
  "body.new_password": "next",
};

// `offered` names the fields the form shows: a refusal for a field the form does not offer has
// nowhere to stand, and shows above the form instead.
export function refusalOf(problem: ApiProblem, offered: readonly FieldName[]): Refusal {
  if (problem.code === "otp_invalid" && offered.includes("otp")) return { marks: { otp: "otpInvalid" }, banner: null };
  if (problem.code === "invalid_credentials" && offered.includes("current")) return { marks: { current: "currentWrong" }, banner: null };
  if (problem.code === "request_invalid") {
    const marks: Partial<Record<FieldName, Mark>> = {};
    for (const { field } of problem.fields) {
      const name = Object.hasOwn(BODY_FIELDS, field) ? BODY_FIELDS[field] : undefined;
      if (name !== undefined && offered.includes(name)) marks[name] = "invalid";
    }
    if (Object.keys(marks).length > 0) return { marks, banner: null };
  }
  return { marks: {}, banner: problem };
}
