FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
# Starts, and is gone before any settle period ends: a container that exited at start.
CMD ["sh", "-c", "exit 3"]
# Declares an anonymous volume, so that a rollback that leaves volumes behind is seen.
VOLUME ["/data"]
