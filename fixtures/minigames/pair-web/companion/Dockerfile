FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89
COPY app.py /app.py
CMD ["python", "/app.py"]
# Declares an anonymous volume, so that a removal that leaves volumes behind is seen.
VOLUME ["/data"]
