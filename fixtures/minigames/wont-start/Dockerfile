FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
# Created from a valid image and refused by the runtime at start: the entrypoint is not there.
ENTRYPOINT ["/does-not-exist"]
# Declares an anonymous volume, so that a rollback that leaves volumes behind is seen.
VOLUME ["/data"]
