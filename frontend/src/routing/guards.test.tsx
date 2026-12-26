import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, sent } from "../test/fetch";
import { AGGREGATE, CSRF, PASSWORD, SESSION, count, loadApp, ok, restricted, settle } from "../test/shell";

// Every screen is keyed by the session's user at the guard (PLAN-T15-018; Q33 point 1, PLAN-021):
// a change of account drops typed fields, a refusal and answers in flight, and the same account
// keeps them.

const A = restricted("u-a", { role: "player", is_captain: true });
const B = restricted("u-b", { role: "player", is_captain: true });

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () => fireEvent.click(screen.getByRole("button", { name: "Save password" }));

// The forced change of user A, typed into and submitted with its token fetch held; then the session
// owner reads again and shows `next` on the same route.
async function switchWhileTokenIsHeld(next: typeof A) {
  const held = answer.deferred();
  const { fake, client } = await loadApp(
    {
      [SESSION]: [A, A, next],
      [CSRF]: [held.answer, answer.csrf("tok-b", "u-b")],
      [AGGREGATE]: [ok],
      [PASSWORD]: [ok],
    },
    { path: "/password" },
  );
  await screen.findByRole("heading", { name: "Set a new password" });
  await waitFor(() => expect(count(fake, SESSION)).toBe(2));
  type("Current password", "a-current");
  type("New password", "a-new");
  save();
  await waitFor(() => expect(count(fake, CSRF)).toBe(1));
  await client.request("GET", "/dashboard/player");
  await waitFor(() => expect(count(fake, SESSION)).toBe(3));
  return { fake, held };
}

describe("a change of account on the same route", () => {
  test("drops what user A typed, and the form of user B holds none of it", async () => {
    await switchWhileTokenIsHeld(B);
    await waitFor(() => expect(screen.getByLabelText("Current password")).toHaveValue(""));
    expect(screen.getByLabelText("New password")).toHaveValue("");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("an answer in flight for A is never shown, and a submission of B's sends only what was typed after the switch", async () => {
    const { fake, held } = await switchWhileTokenIsHeld(B);
    await waitFor(() => expect(screen.getByLabelText("Current password")).toHaveValue(""));
    held.resolve(answer.csrf("tok-a", "u-a")());
    await settle();
    // A's request never left: the token named A, and the page shows B.
    expect(count(fake, PASSWORD)).toBe(0);
    await waitFor(() => expect(count(fake, SESSION)).toBeGreaterThanOrEqual(4));
    await settle();
    type("Current password", "b-current");
    type("New password", "b-new");
    save();
    await waitFor(() => expect(count(fake, PASSWORD)).toBe(1));
    const text = sent(fake, PASSWORD).map((request) => request.body).join();
    expect(JSON.parse(sent(fake, PASSWORD)[0].body ?? "null")).toEqual({ old_password: "b-current", new_password: "b-new" });
    expect(text).not.toContain("a-current");
    expect(text).not.toContain("a-new");
  });

  test("the control: the same account on the next read keeps what was typed", async () => {
    await switchWhileTokenIsHeld(A);
    await settle();
    expect(screen.getByLabelText("Current password")).toHaveValue("a-current");
    expect(screen.getByLabelText("New password")).toHaveValue("a-new");
  });
});
