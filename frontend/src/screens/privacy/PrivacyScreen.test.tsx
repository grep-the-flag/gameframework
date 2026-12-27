import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { answer, type Answer } from "../../test/fetch";
import { PRIVACY, SESSION, count, loadShell, signedOut } from "../../test/shell";

// Served content with markup, an address and a blank line in it (Q14): all of it is text.
const NOTICE = "Erste Zeile\nZweite Zeile: it-events@example.org https://example.org/datenschutz\n\n<b>fett</b>";
const open = (...privacy: Answer[]) =>
  loadShell({ [SESSION]: [signedOut], [PRIVACY]: privacy }, { path: "/privacy", screens: ({ shipped }) => shipped.SCREENS });
const main = () => screen.getByRole("main");
const heading = () => within(main()).getByRole("heading", { level: 1, name: "Privacy notice" });

describe("the privacy page (Q14)", () => {
  test("it shows the served notice as text with its line breaks kept, and one request reads it", async () => {
    const { fake } = await open(answer.json({ privacy_notice_md: NOTICE }));
    await screen.findByText(/Erste Zeile/);
    expect(heading()).toBeInTheDocument();
    expect(main().querySelectorAll("br")).toHaveLength(3);
    expect(main()).toHaveTextContent("<b>fett</b>");
    expect(main().querySelector("b")).toBeNull();
    expect(count(fake, PRIVACY)).toBe(1);
  });

  test("an address in the notice becomes no link", async () => {
    await open(answer.json({ privacy_notice_md: NOTICE }));
    await screen.findByText(/it-events@example.org/);
    // The page's one link is its way back: the notice's addresses make none.
    expect(within(main()).queryAllByRole("link").map((link) => link.textContent)).toEqual(["Back to the page"]);
  });

  test("while the read is in flight it shows a loading status and none of the notice", async () => {
    const held = answer.deferred();
    await open(held.answer);
    await within(main()).findByRole("heading", { level: 1, name: "Privacy notice" });
    expect(within(main()).getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(screen.queryByText(/Erste Zeile/)).toBeNull();
    held.resolve(answer.json({ privacy_notice_md: NOTICE })());
    await screen.findByText(/Erste Zeile/);
    expect(within(main()).queryByRole("status")).toBeNull();
  });

  test("404 object_not_found shows that the event has no notice, and no failure", async () => {
    await open(answer.problem(404, "object_not_found"));
    await screen.findByText("This event has no privacy notice.");
    expect(heading()).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  test.each([
    ["another 404 code", answer.problem(404, "route_not_found"), "Request ID req-route_not_found"],
    ["a server error", answer.problem(503, "internal_error"), "Request ID req-internal_error"],
    ["no answer", answer.reject(), null],
  ])("%s shows the generic failure with a way to try again, never the no-notice page", async (_name, failure, requestId) => {
    await open(failure);
    expect(await screen.findByRole("alert")).toHaveTextContent("That did not work. Please try again.");
    if (requestId === null) expect(screen.queryByText(/Request ID/)).toBeNull();
    else expect(screen.getByText(requestId)).toBeInTheDocument();
    expect(heading()).toBeInTheDocument();
    expect(screen.queryByText("This event has no privacy notice.")).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  test("trying again reads once more and replaces the failure with the notice", async () => {
    const { fake } = await open(answer.problem(503, "internal_error"), answer.json({ privacy_notice_md: NOTICE }));
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByText(/Erste Zeile/);
    expect(screen.queryByRole("alert")).toBeNull();
    await waitFor(() => expect(count(fake, PRIVACY)).toBe(2));
  });
});
