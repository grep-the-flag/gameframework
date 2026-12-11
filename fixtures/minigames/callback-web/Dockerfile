FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd
# No trust store: a game reaches the callback ingress over plain HTTP and could not validate a
# certificate if it were offered one (SDK contract §4.3, "The callback is plain HTTP"). The
# directories OpenSSL and Python look in are removed, and the build fails if the default context
# still finds a CA.
RUN rm -rf /etc/ssl /usr/share/ca-certificates /etc/ca-certificates* \
 && python -c "import ssl, sys; \
sys.exit(ssl.create_default_context().cert_store_stats()['x509_ca'])"
COPY app.py /app.py
CMD ["python", "/app.py"]
