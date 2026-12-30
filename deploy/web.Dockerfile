# syntax=docker/dockerfile:1
# Builds both SPAs and bakes them + the Caddyfile into a Caddy image.
# Build context: repository root.

# Node 26 = Active LTS (since 2026-10-28, EOL 2029-04-30). Node >= 25 images ship without
# Corepack, so pnpm is installed with npm at the exact version pinned in package.json
# `packageManager` (single source of truth; Dependabot bumps it there). The bundled npm (11.20)
# runs no install scripts unless allowed; pnpm's own install.js links its native musl binary and
# fails loudly if it is missing (instead of the placeholder downloading one on first use).
FROM node:26-alpine@sha256:8996bb5821d62a8fd9bb27c1cb07462f3fdce6e47d640c6a881ead0b064ce216 AS build
WORKDIR /src/frontend
COPY frontend/package.json ./
RUN pm="$(node -p "require('./package.json').packageManager.split('+')[0]")" \
 && case "$pm" in pnpm@[0-9]*) ;; *) echo "unexpected packageManager: $pm" >&2; exit 1 ;; esac \
 && npm install --global --no-audit --no-fund --no-update-notifier --allow-scripts=pnpm "$pm" \
 && test "pnpm@$(pnpm --version)" = "$pm"
# Manifests first: the dependency layer is reused (CI layer cache) unless the lockfile changes.
COPY frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
COPY frontend/apps/web/package.json ./apps/web/
COPY frontend/apps/admin/package.json ./apps/admin/
COPY frontend/packages/shared/package.json ./packages/shared/
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

# Caddy rebuilt with patched deps (go-jose v4.1.6: CVE-2026-116587; klauspost/compress v1.20.5:
# CVE-2026-116591; x/net v0.65.0: CVE-2026-97044 unbounded Unicode-hostname conversion and
# CVE-2026-97047 unbounded HTTP/2 trailers) until upstream ships a release containing them.
# Remove this stage once caddy:2.11-alpine is clean.
FROM caddy:2.11-builder-alpine@sha256:9b3b78b3c3217d80a9c3b1ed0bef225f88a08b13b6ab49d2acb9c25236ce2d8b AS caddy
# The builder image now ships go1.27.5 itself, which carries the stdlib half of the same advisory
# (CVE-2026-97044/97047 plus CVE-2026-97048 and CVE-2026-97049 in mime/multipart header parsing and
# CVE-2026-97053 in the HTTPS proxy path), so the explicit GOTOOLCHAIN pin that used to fetch a
# newer toolchain is gone - the digest above pins it, and the assertion below enforces it.
ENV GOFLAGS=-p=1
RUN xcaddy build v2.11.8 --output /usr/bin/caddy --with github.com/go-jose/go-jose/v4@v4.1.6 \
    --replace golang.org/x/net=golang.org/x/net@v0.65.0 \
    --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.20.5
RUN /usr/bin/caddy build-info | grep -qE 'go-jose/go-jose/v4[[:space:]]+v4\.1\.6' \
 && /usr/bin/caddy build-info | grep -qE 'golang.org/x/net[[:space:]]+v0\.65\.0' \
 && /usr/bin/caddy build-info | grep -qE 'klauspost/compress[[:space:]]+v1\.20\.5' \
 && go version /usr/bin/caddy | grep -qE 'go1\.27\.5( |$)'

FROM caddy:2.11-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
# CI passes the UTC date: a cached `apk upgrade` layer is refreshed at least daily.
ARG OS_PATCH_EPOCH=none
RUN echo "os patches: $OS_PATCH_EPOCH" && apk upgrade --no-cache
COPY --from=caddy /usr/bin/caddy /usr/bin/caddy
COPY deploy/Caddyfile /etc/caddy/Caddyfile
COPY --from=build /src/frontend/apps/web/dist /srv/web
COPY --from=build /src/frontend/apps/admin/dist /srv/admin
# redemption site (review-v12 §8): placeholder until the SPA is built into this directory
COPY deploy/redeem/ /srv/redeem/
