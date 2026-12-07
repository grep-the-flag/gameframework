FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
# Starts, and is gone before any settle period ends: a container that exited at start.
CMD ["sh", "-c", "exit 3"]
# Declares an anonymous volume, so that a rollback that leaves volumes behind is seen.
VOLUME ["/data"]
