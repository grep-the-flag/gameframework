# Frontend

The browser app of Gameframework: React 19, Vite and TypeScript, Tailwind v4 with the Emmental
tokens in `src/index.css`, the shadcn component baseline generated into `src/components/ui/`,
i18next for every user-facing string, and Vitest with jsdom and Testing Library.

## Running the commands

The frontend runs on Node 26, in the image `frontend/Dockerfile` pins by digest. Node and npm are
not installed on a developer's machine: every npm command, the generators included, runs in that
image with the checkout mounted. From the repository root:

```sh
NODE_IMAGE=$(awk '/^FROM node:/ {print $2; exit}' frontend/Dockerfile)
run() { docker run --rm -v "$PWD/frontend":/app -w /app "$NODE_IMAGE" "$@"; }

run npm ci               # install exactly what package-lock.json locks
run npm run lint         # the key lint and the ban on HTML sinks
run npm run typecheck    # the typed keys among it
run npm run test         # Vitest, with the 90 % coverage thresholds
run npm run build        # type check, then the production bundle
```

CI installs the same Node major through its setup action; `backend/tests/stack/test_frontend_toolchain.py`
holds the Dockerfile, the three CI jobs, the READMEs, `engines` and `@types/node` to one major.
`npm install` and `npm update` also run in the image, and `package-lock.json` is committed.

## What the three gates refuse

- **Lint.** A literal in JSX text, including a string literal inside a JSX expression, and a
  literal in a user-facing attribute (`alt`, `title`, `placeholder`, `label`, `aria-label`,
  `aria-description`, `aria-roledescription`, `aria-valuetext`, `aria-placeholder`). And, anywhere
  under `src/` and in `src/components/ui/` too: `dangerouslySetInnerHTML`, `innerHTML`,
  `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval` and `new Function`.
  `src/lint.test.ts` holds a refused sample and a clean counterpart for each.
- **Type check.** A translation key the English catalogue (`src/i18n/locales/en/`) does not hold,
  also in a call with a default value (`src/i18n/keys.typecheck.ts`).
- **Tests.** Coverage under 90 % on lines, branches, functions or statements.

## Layout

- `src/i18n/` — the i18next setup and the English catalogue, one JSON file per namespace.
- `src/components/ui/` — generated components only; a component this project writes lives
  elsewhere.
- `src/test/` — the Vitest setup.
- `vite.config.ts` — the build, the test and the coverage configuration.
