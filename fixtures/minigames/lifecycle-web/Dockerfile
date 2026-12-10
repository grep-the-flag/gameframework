FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd
COPY app.py /app.py
CMD ["python", "/app.py"]
# Declares an anonymous volume, so that a removal that leaves volumes behind is seen.
VOLUME ["/data"]
