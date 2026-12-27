import { render } from "@testing-library/react";
import { beforeAll, describe, expect, test } from "vitest";
import { Trans, useTranslation } from "react-i18next";
import i18n from "../i18n";
import { isMarked, mark, registry, unmarked, ways } from "./states";

beforeAll(() => mark(i18n));

// The control of the marked rendering, before any state is put under it (Q21).
describe("the marked rendering's control", () => {
  test("a component that shows a string it built outside JSX fails it, in its text and in its attribute", () => {
    function Built() {
      const built = ["Hel", "lo"].join("");
      return <p title={built.toUpperCase()}>{built}</p>;
    }
    render(<Built />);
    expect(unmarked(document.body, [])).toEqual(["text: Hello", "title: HELLO"]);
  });

  test("a string the catalogue serves passes, and it carries the mark", () => {
    function Keyed() {
      const { t } = useTranslation();
      return <p title={t("shell.privacy")}>{t("shell.privacy")}</p>;
    }
    render(<Keyed />);
    expect(unmarked(document.body, [])).toEqual([]);
    expect(isMarked(document.body.textContent ?? "")).toBe(true);
  });

  test("a translated sentence that holds a component passes, and a string beside it does not", () => {
    function Sentence() {
      const { t } = useTranslation("team");
      const sentence = <Trans t={t} i18nKey="otp.title" components={{ name: <b>Reto</b> }} />;
      return (
        <>
          <h2>{sentence}</h2>
          <p>Hi {sentence} there</p>
        </>
      );
    }
    render(<Sentence />);
    expect(unmarked(document.body, ["Reto"])).toEqual(["text: Hi", "text: there"]);
  });

  test("served content passes as the state declares it, line by line, and nothing else does", () => {
    render(<p>Hello</p>);
    expect(unmarked(document.body, ["Hello"])).toEqual([]);
    expect(unmarked(document.body, ["Hello there"])).toEqual(["text: Hello"]);
    expect(unmarked(document.body, [])).toEqual(["text: Hello"]);
  });
});

describe("every state has a way in (H9)", () => {
  test("the registry and the ways name the same states", () => {
    expect(Object.keys(ways).sort()).toEqual(registry.map((state) => state.id).sort());
  });
});

describe("every registered state, rendered once under the marked catalogue", () => {
  test.each(registry)("$id shows nothing that is neither marked nor served", async (state) => {
    const { served } = await ways[state.id](state);
    expect(unmarked(document.body, served)).toEqual([]);
    expect(document.title).toMatch(/⟦.+⟧/);
    expect(isMarked(document.body.textContent ?? "")).toBe(true);
  });
});
