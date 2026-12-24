import { render } from "@testing-library/react";
import { expect, test } from "vitest";
import { AuthoredText } from "./AuthoredText";

// Q14, ADR-0017: authored text renders as text, its line breaks kept, and nothing else.
test("a string with markup renders as that string, and nothing of it as markup", () => {
  const text = '<b>bold</b> <img src="x" onerror="window.hit=1"> <script>window.hit=2</script>';
  const { container } = render(<AuthoredText text={text} />);
  expect(container.textContent).toBe(text);
  expect(container.querySelector("b, img, script")).toBeNull();
});

test("its line breaks are kept, each of them", () => {
  const { container } = render(<AuthoredText text={"one\ntwo\r\nthree"} />);
  expect(container.querySelectorAll("br")).toHaveLength(2);
  expect(container.textContent).toBe("onetwothree");
});

test("an address in it becomes no link", () => {
  const text = "Questions: it-events@example.org, https://example.org/privacy";
  const { container } = render(<AuthoredText text={text} />);
  expect(container.querySelector("a")).toBeNull();
  expect(container.textContent).toBe(text);
});
