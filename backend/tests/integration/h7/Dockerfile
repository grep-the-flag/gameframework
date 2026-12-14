# The players' machine of the scripted play-through (H7): a browser's part and an SSH client, on the
# players' network. The suite starts it and runs one `machine.py` in it for each person.
FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd
RUN apk add --no-cache openssh-client-default
COPY machine.py /machine.py
