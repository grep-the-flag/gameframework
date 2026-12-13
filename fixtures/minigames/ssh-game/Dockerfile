FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd
# The client is in the image too: the integration suite runs it from a throwaway container.
RUN apk add --no-cache openssh-server openssh-keygen openssh-client-default shadow
COPY sshd_config /etc/ssh/sshd_config
COPY app.py /app.py
CMD ["python", "/app.py"]
