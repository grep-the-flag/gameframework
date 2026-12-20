import { ESLint } from "eslint";
import { describe, expect, test } from "vitest";

// The project's own configuration, found from the working directory (`npm test` runs in
// frontend/). Each sample is linted as the file it names, so a path the configuration ignores
// shows up as a diagnostic of its own and cannot pass for a clean file.
const eslint = new ESLint();

async function lint(filePath: string, code: string) {
  const results = await eslint.lintText(code, { filePath, warnIgnored: true });
  return results.flatMap((result) => result.messages);
}

// What a refused sample must produce: exactly one diagnostic, an error, from one of `rules`, that
// quotes `mention`. Another rule firing, a parse error or an "ignored" notice is a failure of the
// sample, not a pass.
type Refused = { name: string; path: string; code: string; rules: string[]; mention: string };
type Clean = { name: string; path: string; code: string };

// A literal in JSX text, or in a user-facing attribute, is refused by the key lint's plugin. The
// plugin skips five of the attributes on a lowercase tag (its built-in DOM attribute allowlist),
// where a selector of the configuration refuses them instead; the selector names the attribute
// where the plugin quotes the literal.
const KEY_RULES = ["i18next/no-literal-string"];
const SELECTOR_RULES = ["no-restricted-syntax"];
const SKIPPED_ON_NATIVE_TAGS = [
  "label",
  "aria-description",
  "aria-roledescription",
  "aria-valuetext",
  "aria-placeholder",
];

// Ruling Q21: the user-facing attributes are a closed list. An attribute added to it is a change
// to the ruling, and a sample is added with it.
const ATTRIBUTES = [
  "alt",
  "title",
  "placeholder",
  "label",
  "aria-label",
  "aria-description",
  "aria-roledescription",
  "aria-valuetext",
  "aria-placeholder",
];

// A sample is a whole file and must be clean apart from the one thing it shows, so `t` is a
// parameter only where the sample calls it.
const withT = (jsx: string) =>
  /\bt\(/.test(jsx)
    ? `export function Sample({ t }: { t: (key: string) => string }) {\n  return ${jsx};\n}\n`
    : `export function Sample() {\n  return ${jsx};\n}\n`;

const textRefused: Refused[] = [
  {
    name: "a literal in JSX text",
    path: "src/Sample.tsx",
    code: withT("<p>Hello</p>"),
    rules: KEY_RULES,
    mention: "Hello",
  },
  {
    name: "a string literal in a JSX expression counts as JSX text",
    path: "src/Sample.tsx",
    code: withT('<p>{"Hello"}</p>'),
    rules: KEY_RULES,
    mention: "Hello",
  },
  {
    name: 'a string literal in a branch of a JSX expression, "Hello"',
    path: "src/Sample.tsx",
    code: withT('<p>{t("a") ? "Hello" : t("b")}</p>'),
    rules: KEY_RULES,
    mention: "Hello",
  },
];

const attributeRefused: Refused[] = ATTRIBUTES.flatMap((attribute) => [
  SKIPPED_ON_NATIVE_TAGS.includes(attribute)
    ? {
        name: `${attribute} with a literal on a native tag`,
        path: "src/Sample.tsx",
        code: withT(`<div ${attribute}="Close" />`),
        rules: SELECTOR_RULES,
        mention: attribute,
      }
    : {
        name: `${attribute} with a literal on a native tag`,
        path: "src/Sample.tsx",
        code: withT(`<div ${attribute}="Close" />`),
        rules: KEY_RULES,
        mention: "Close",
      },
  ...(SKIPPED_ON_NATIVE_TAGS.includes(attribute)
    ? [
        {
          name: `${attribute} with a literal in an expression on a native tag`,
          path: "src/Sample.tsx",
          code: withT(`<div ${attribute}={"Close"} />`),
          rules: SELECTOR_RULES,
          mention: attribute,
        },
      ]
    : []),
  {
    name: `${attribute} with a literal in an expression on a component`,
    path: "src/Sample.tsx",
    code: withT(`<Widget ${attribute}={"Close"} />`),
    rules: KEY_RULES,
    mention: "Close",
  },
]);

const attributeClean: Clean[] = ATTRIBUTES.map((attribute) => ({
  name: `${attribute} from a key, on a native tag and on a component`,
  path: "src/Sample.tsx",
  code: withT(
    `<><div ${attribute}={t("close")} /><Widget ${attribute}={t("close")} /></>`,
  ),
}));

const textClean: Clean[] = [
  {
    name: "text, className and data-* from keys and constants",
    path: "src/Sample.tsx",
    code: withT('<p className="flex gap-2" data-testid="greeting">{t("greeting")}</p>'),
  },
];

// The seven sinks, and the mechanism each is refused by. Each is bound twice: in an ordinary
// file, and in a file under src/components/ui/, which the configuration ignored entirely.
const SINKS = [
  {
    sink: "innerHTML",
    body: "el.innerHTML = value;",
    rules: ["no-restricted-properties"],
    mention: "innerHTML",
  },
  {
    sink: "outerHTML",
    body: "el.outerHTML = value;",
    rules: ["no-restricted-properties"],
    mention: "outerHTML",
  },
  {
    sink: "insertAdjacentHTML",
    body: 'el.insertAdjacentHTML("beforeend", value);',
    rules: ["no-restricted-properties"],
    mention: "insertAdjacentHTML",
  },
  {
    sink: "document.write",
    body: "document.write(value);",
    rules: ["no-restricted-properties"],
    mention: "document.write",
  },
  { sink: "eval", body: "eval(value);", rules: ["no-eval"], mention: "eval" },
  {
    sink: "new Function",
    body: "new Function(value);",
    rules: ["no-new-func"],
    mention: "Function",
  },
];

const inFunction = (body: string) =>
  `export const run = (el: HTMLElement, value: string) => {\n  ${body}\n};\n`;
const jsxSink = (props: string) =>
  `export function Sample({ value }: { value: string }) {\n  return <div ${props} />;\n}\n`;

const SINK_PATHS = [
  { where: "an ordinary file", ts: "src/lib/sink.ts", tsx: "src/Sink.tsx" },
  {
    where: "a generated component",
    ts: "src/components/ui/sink.tsx",
    tsx: "src/components/ui/sink.tsx",
  },
];

const sinkRefused: Refused[] = SINK_PATHS.flatMap(({ where, ts, tsx }) => [
  ...SINKS.map(({ sink, body, rules, mention }) => ({
    name: `${sink} in ${where}`,
    path: ts,
    code: inFunction(body),
    rules,
    mention,
  })),
  {
    name: `dangerouslySetInnerHTML as a JSX attribute in ${where}`,
    path: tsx,
    code: jsxSink("dangerouslySetInnerHTML={{ __html: value }}"),
    rules: ["no-restricted-syntax"],
    mention: "dangerouslySetInnerHTML",
  },
  {
    name: `dangerouslySetInnerHTML as a prop of an object in ${where}`,
    path: tsx,
    code: `export const props = (value: string) => ({ dangerouslySetInnerHTML: { __html: value } });\n`,
    rules: ["no-restricted-syntax"],
    mention: "dangerouslySetInnerHTML",
  },
]);

const sinkClean: Clean[] = SINK_PATHS.map(({ where, ts }) => ({
  name: `textContent, the title and JSON.parse in ${where}`,
  path: ts,
  code: inFunction("el.textContent = value;\n  document.title = value;\n  JSON.parse(value);"),
}));

// The ban is by directory, not by language: a JavaScript file under src/ is under it too.
const javascriptRefused: Refused[] = [
  {
    name: "eval in a JavaScript file",
    path: "src/lib/sink.js",
    code: "export const run = (value) => {\n  eval(value);\n};\n",
    rules: ["no-eval"],
    mention: "eval",
  },
];
const javascriptClean: Clean[] = [
  {
    name: "textContent in a JavaScript file",
    path: "src/lib/sink.js",
    code: "export const run = (el, value) => {\n  el.textContent = value;\n};\n",
  },
];

// The ban reaches the generated components and nothing else of the lint does: the key lint and
// the project's other rules stay off them.
const generatedClean: Clean[] = [
  {
    name: "a literal in JSX text in a generated component is not a key-lint matter",
    path: "src/components/ui/sample.tsx",
    code: 'export function Sample() {\n  return <span className="sr-only">Close</span>;\n}\n',
  },
];

describe("a literal user-facing string is refused", () => {
  test.each([...textRefused, ...attributeRefused])("$name", async (sample) => {
    const messages = await lint(sample.path, sample.code);
    expect(messages.map((m) => `${m.ruleId}: ${m.message}`)).toHaveLength(1);
    expect(sample.rules).toContain(messages[0].ruleId);
    expect(messages[0].severity).toBe(2);
    expect(messages[0].message).toContain(sample.mention);
  });
});

describe("the sinks of markup and code are refused everywhere under src/", () => {
  test.each([...sinkRefused, ...javascriptRefused])("$name", async (sample) => {
    const messages = await lint(sample.path, sample.code);
    expect(messages.map((m) => `${m.ruleId}: ${m.message}`)).toHaveLength(1);
    expect(sample.rules).toContain(messages[0].ruleId);
    expect(messages[0].severity).toBe(2);
    expect(messages[0].message).toContain(sample.mention);
  });
});

describe("the clean counterparts are accepted, and are linted", () => {
  test.each([...textClean, ...attributeClean, ...sinkClean, ...javascriptClean, ...generatedClean])(
    "$name",
    async (sample) => {
      const messages = await lint(sample.path, sample.code);
      expect(messages.map((m) => `${m.ruleId}: ${m.message}`)).toEqual([]);
    },
  );
});
