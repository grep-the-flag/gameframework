import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import "@/i18n";
import { LootItem, type Reward } from "./LootItem";

// Synthetic values: a one-line token, and an object whose private half ends in a newline.
const TOKEN = "gf_synthetic_token_7Qe2";
const PRIVATE = "-----BEGIN SYNTHETIC KEY-----\nc3ludGhldGlj\n  indented\n-----END SYNTHETIC KEY-----\n";
const PUBLIC = "ssh-ed25519 AAAAsynthetic stall@synthetic";

const reward = (name: string, type: Reward["type"], value: Reward["value"]): Reward => ({ challenge_id: "c1", name, type, value });
const token = reward("terminal_flag", "token", TOKEN);
const keys = reward("stall_door", "ssh_keypair", { private_key: PRIVATE, public_key: PUBLIC });

const writeText = vi.fn<(value: string) => Promise<void>>();
Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });

afterEach(() => {
  vi.useRealTimers();
  writeText.mockReset();
});

const show = (item: Reward) =>
  render(
    <ul>
      <LootItem item={item} />
    </ul>,
  );
const values = () => Array.from(document.querySelectorAll("pre"), (node) => node.textContent);
const members = () => screen.getAllByRole("term").map((node) => node.textContent);
const buttons = () => screen.getAllByRole("button", { name: "Copy" });

describe("an item is shown as served", () => {
  test("its name, its type and a text value on one line, with one copy action", () => {
    show(token);
    expect(screen.getByRole("heading", { name: "terminal_flag" })).toBeInTheDocument();
    expect(screen.getByTestId("loot-type")).toHaveTextContent("token");
    expect(values()).toEqual([TOKEN]);
    expect(screen.queryByRole("term")).toBeNull();
    expect(buttons()).toHaveLength(1);
  });

  test("an object value member by member, each under its own name, in the served order, its line breaks kept", () => {
    show(keys);
    expect(screen.getByTestId("loot-type")).toHaveTextContent("key pair");
    expect(members()).toEqual(["private_key", "public_key"]);
    expect(values()).toEqual([PRIVATE, PUBLIC]);
    expect(document.querySelector("pre")).toHaveClass("whitespace-pre-wrap");
    expect(buttons()).toHaveLength(2);
  });

  test.each<[Reward["type"], string, Record<string, string>]>([
    ["password", "password", { password: "synthetic-password" }],
    ["ssl_cert", "certificate", { certificate: "CERT\n", ca_certificate: "CA\n" }],
  ])("a %s", (type, label, value) => {
    show(reward("other_loot", type, value));
    expect(screen.getByTestId("loot-type")).toHaveTextContent(label);
    expect(members()).toEqual(Object.keys(value));
    expect(values()).toEqual(Object.values(value));
  });

  test("markup in a value is text", () => {
    show(reward("odd", "token", "<img src=x onerror=alert(1)> https://example.com"));
    expect(document.querySelector("img")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(values()).toEqual(["<img src=x onerror=alert(1)> https://example.com"]);
  });
});

describe("the copy action hands over exactly the served string", () => {
  test.each([
    ["the text value", token, 0, TOKEN],
    ["the private half", keys, 0, PRIVATE],
    ["the public half", keys, 1, PUBLIC],
  ])("%s", async (_name, item, index, value) => {
    writeText.mockResolvedValue(undefined);
    show(item);
    await act(async () => {
      fireEvent.click(buttons()[index]);
    });
    expect(writeText.mock.calls).toEqual([[value]]);
  });

  test("it confirms by its own label once the copy is done, only for a moment, and only where it was pressed", async () => {
    vi.useFakeTimers();
    let done: () => void = () => undefined;
    writeText.mockReturnValue(new Promise<void>((resolve) => (done = resolve)));
    show(keys);
    fireEvent.click(buttons()[0]);
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    await act(async () => done());
    expect(screen.getAllByRole("button", { name: "Copied" })).toHaveLength(1);
    expect(buttons()).toHaveLength(1);
    await act(() => vi.advanceTimersByTimeAsync(1_999));
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(buttons()).toHaveLength(2);
  });

  test.each([
    ["refused", () => writeText.mockRejectedValue(new Error("denied"))],
    [
      "not offered by the browser",
      () =>
        writeText.mockImplementation(() => {
          throw new TypeError("no clipboard");
        }),
    ],
  ])("a copy %s is not confirmed", async (_name, arrange) => {
    arrange();
    show(token);
    await act(async () => {
      fireEvent.click(buttons()[0]);
    });
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled();
  });
});
