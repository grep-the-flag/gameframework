# The players' machine of the scripted play-through (H7): a browser's part and an SSH client, on the
# players' network. The suite starts it and runs one `machine.py` in it for each person.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b
RUN apk add --no-cache openssh-client-default
COPY machine.py /machine.py
