# The owned Traefik plugin's two images (ADR-0008; M3-Task-Plan.md Task 7), each base pinned by
# digest here, where Dependabot's docker ecosystem tracks it.

# The Go toolchain: the release the pinned Traefik below is built with. CI's traefik-plugin-test
# builds this stage and runs gofmt, go vet and go test in it, exactly as they run locally.
# Bumped by hand, never by Dependabot (.github/dependabot.yml ignores golang here): together with
# Traefik, to the Go release that Traefik is built with (`traefik version` prints it).
FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS toolchain

# The stack's edge proxy (compose.yaml): Traefik with the plugin where its local-plugin loader looks
# for the module --experimental.localplugins names, under the working directory, /. Only what
# Traefik interprets is copied.
FROM traefik:v3.8.3@sha256:06107e29a84b949f5c194b49407c5d09370ebc7e43d4fb1ae2b4652231cf7fb7 AS proxy
# The digest pin freezes the Alpine snapshot, so security fixes published
# after the pin (openssl, busybox, ...) only arrive via an upgrade here.
RUN apk upgrade --no-cache
COPY go.mod plugin.go .traefik.yml /plugins-local/src/github.com/grep-the-flag/gameframework/deploy/traefik-plugin/
