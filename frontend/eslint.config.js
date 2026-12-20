import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import tseslint from "typescript-eslint";
import { globalIgnores } from "eslint/config";
import i18next from "eslint-plugin-i18next";

// The user-facing attributes of ruling Q21, a closed list: a name added here is a change to the
// ruling, and a sample for it is added to src/lint.test.ts with it.
const USER_FACING_ATTRIBUTES = [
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

// The plugin's built-in DOM attribute allowlist skips every attribute on a lowercase tag except
// placeholder, alt, aria-label, value and title, so these five names go unchecked on <div>,
// <input> and the like however `jsx-attributes.include` is set. The selectors refuse a literal in
// them there, direct or in braces; the plugin refuses it on a component.
const SKIPPED_ON_NATIVE_TAGS = [
  "label",
  "aria-description",
  "aria-roledescription",
  "aria-valuetext",
  "aria-placeholder",
];
const NATIVE_TAG_ATTRIBUTE_SYNTAX = SKIPPED_ON_NATIVE_TAGS.map((name) => {
  const attribute = `JSXOpeningElement[name.type='JSXIdentifier'][name.name=/^[a-z]/] > JSXAttribute[name.name='${name}']`;
  return {
    selector: `${attribute} > Literal[value=/\\S/], ${attribute} > JSXExpressionContainer > Literal[value=/\\S/]`,
    message: `${name} takes a translation key; a literal here is user-facing text.`,
  };
});

// The sinks that turn a string into markup or code, refused everywhere under src/, the generated
// components included. innerHTML, outerHTML, insertAdjacentHTML and document.write are refused as
// properties, eval and new Function by their own rules, and dangerouslySetInnerHTML as a JSX
// attribute and as a prop of an object.
const SINK_MESSAGE = "turns a string into markup and is refused everywhere under src/.";
const SINK_PROPERTIES = [
  { property: "innerHTML", message: `innerHTML ${SINK_MESSAGE}` },
  { property: "outerHTML", message: `outerHTML ${SINK_MESSAGE}` },
  { property: "insertAdjacentHTML", message: `insertAdjacentHTML ${SINK_MESSAGE}` },
  { object: "document", property: "write", message: `document.write ${SINK_MESSAGE}` },
];
const SINK_SYNTAX = [
  {
    selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
    message: `dangerouslySetInnerHTML ${SINK_MESSAGE}`,
  },
  {
    selector: "Property[key.name='dangerouslySetInnerHTML']",
    message: `dangerouslySetInnerHTML ${SINK_MESSAGE}`,
  },
];

export default tseslint.config(
  globalIgnores(["dist", "coverage"]),
  {
    files: ["**/*.{ts,tsx}"],
    ignores: ["src/components/ui/**"],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat["recommended-latest"],
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
  },
  {
    // The sink ban reaches every file under src/, whatever its language. The generated components
    // get this block and nothing else of the lint, so it names the parser they would otherwise lack.
    files: ["src/**/*.{js,jsx,mjs,cjs,ts,tsx}"],
    languageOptions: { parser: tseslint.parser },
    rules: {
      "no-eval": "error",
      "no-new-func": "error",
      "no-restricted-properties": ["error", ...SINK_PROPERTIES],
      "no-restricted-syntax": ["error", ...SINK_SYNTAX],
    },
  },
  {
    // A rule's options in a later block replace an earlier block's, so `no-restricted-syntax`
    // here carries the sink selectors again beside the attribute selectors.
    files: ["src/**/*.{ts,tsx}"],
    ignores: ["src/components/ui/**", "**/*.test.tsx"],
    plugins: { i18next },
    rules: {
      "i18next/no-literal-string": [
        "error",
        { mode: "jsx-only", "jsx-attributes": { include: USER_FACING_ATTRIBUTES } },
      ],
      "no-restricted-syntax": ["error", ...SINK_SYNTAX, ...NATIVE_TAG_ATTRIBUTE_SYNTAX],
    },
  },
);
