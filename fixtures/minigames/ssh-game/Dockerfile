FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b
# The client is in the image too: the integration suite runs it from a throwaway container.
RUN apk add --no-cache openssh-server openssh-keygen openssh-client-default shadow
COPY sshd_config /etc/ssh/sshd_config
COPY app.py /app.py
CMD ["python", "/app.py"]
