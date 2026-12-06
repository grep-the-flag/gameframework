FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
# Created from a valid image and refused by the runtime at start: the entrypoint is not there.
ENTRYPOINT ["/does-not-exist"]
# Declares an anonymous volume, so that a rollback that leaves volumes behind is seen.
VOLUME ["/data"]
