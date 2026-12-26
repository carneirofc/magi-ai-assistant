# Purpose

The MAGI web frontend. An npm workspace with two products:
- **`magi-admin-web`** (this dir, `web/src/`) — the reference Next.js App Router app
  and **BFF** (backend-for-frontend) that operators run.
- **`@carneirofc/magi-web`** (`packages/magi-web/`) — the presentational React +
  SSE-runtime library the app composes. Consumed from source via
  `transpilePackages`.

# Local Contracts

- **BFF security model — the browser only ever talks to this Next.js server.** It
  holds upstream bearer tokens **server-side** and gates the operator with a
  password → httpOnly session cookie (`middleware.ts`, `lib/session.ts`). The gate
  is keyed on `ADMIN_PASSWORD`: unset/empty means the tool is **open** (no login,
  no session) — there is deliberately no default password fallback. Two
  upstreams: the Python `admin-api` (`ADMIN_API_URL` + `ADMIN_AUTH_TOKEN`, memory &
  knowledge) and the `chat-api` (`CHAT_API_URL` + `API_AUTH_TOKEN`, the running
  team, SSE). Neither token may ever reach the browser; never expose the Python APIs
  publicly. See [ADR 0002](../docs/adr/0002-admin-interface-for-memory-and-knowledge.md).
- **Requests are screened before the session.** `lib/request-guard.ts` refuses
  writes caused by another origin, and an open tool refuses public host names
  (`WEB_TRUSTED_HOSTS`). Stored bytes are served through `servedMediaHeaders`
  (`lib/served-media.ts`), never with their raw type. Response headers (CSP, …)
  are app policy in `next.config.mjs`: scripts stay `'unsafe-inline'` because a
  nonce would make every page dynamic, and images stay open to any host because
  replies embed remote pictures.
- **All secrets are server-side only** — the config vars in `README.md` are never
  shipped to the browser.
- **`api-types.ts` and `api-schemas.ts` are generated** (in
  `packages/magi-web/src/lib/`) — `npm run gen:api` regenerates both from the live
  admin-api OpenAPI. Never hand-edit them; regenerate when a channel endpoint
  changes.
- **Every fetch/parse result goes through a zod schema** — generated schemas for
  admin-api shapes, hand-written ones for everything else. No `as T` on JSON.
- **Biome is the only linter/formatter** (`biome.json` covers the app and
  `packages/*`). `npm run lint` checks, `npm run check:fix` applies fixes and
  formatting.
- **App owns routes and shell; library owns pieces.** The golden path (e.g. the
  `/chat` route) is an app-local page that reuses stable library slice exports — not
  a bare re-export. Prefer slice building blocks (`types + hooks + components`) over
  convenience `pages/*`.
- **Design system** is `@carneirofc/ui` (Tailwind v4 + Radix), pinned via peer/dep
  range. Theme is `data-theme` on `<html>`. In local co-dev the workspace links
  `@carneirofc/ui` from a sibling checkout; CI/publish repoint it to the GitHub
  Packages registry — do not commit that rewrite or a lockfile assuming the local
  path.

# Verification

From `web/`: `npm run lint`, `npm run typecheck` (app), and
`npm run typecheck -w @carneirofc/magi-web` (library). `npm test`
runs the few `node --test` files in `packages/magi-web/test/` (dependency-free
modules only).

# Child Index

- `packages/magi-web/` — the `@carneirofc/magi-web` library (slice architecture,
  components, server clients, generated types).
