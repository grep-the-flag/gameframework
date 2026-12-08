# The owned Traefik plugin's two images (ADR-0008; M3-Task-Plan.md Task 7), each base pinned by
# digest here, where Dependabot's docker ecosystem tracks it.

# The Go toolchain: the release the pinned Traefik below is built with. CI's traefik-plugin-test
# builds this stage and runs gofmt, go vet and go test in it, exactly as they run locally.
# Bumped by hand, never by Dependabot (.github/dependabot.yml ignores golang here): together with
# Traefik, to the Go release that Traefik is built with (`traefik version` prints it).
FROM golang:1.27.4-alpine@sha256:70bd7ddea8b6cbe5d6943cde279d6b67feb10cc924fb9100d1d8757c1575b280 AS toolchain

# The stack's edge proxy (compose.yaml): Traefik with the plugin where its local-plugin loader looks
# for the module --experimental.localplugins names, under the working directory, /. Only what
# Traefik interprets is copied.
FROM traefik:v3.8.0@sha256:00c9734983e74ae35a1fc18eaee9e9da13f3dde95c4e45b3b8c3b60e0dbd2d17 AS proxy
# The digest pin freezes the Alpine snapshot, so security fixes published
# after the pin (openssl, busybox, ...) only arrive via an upgrade here.
RUN apk upgrade --no-cache
COPY go.mod plugin.go .traefik.yml /plugins-local/src/github.com/grep-the-flag/gameframework/deploy/traefik-plugin/
