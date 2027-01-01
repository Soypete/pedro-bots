FROM python:3.12-slim AS proxy
ARG TARGETARCH
WORKDIR /build
RUN test "${TARGETARCH}" = amd64
ADD --checksum=sha256:71b6b64617371851c5f4e2abaf3f84918d79c61ec18418aa22353c78684b4801 \
    https://kei-cli-releases.s3.us-east-1.amazonaws.com/kei-proxy/0.24.0/kei-proxy_0.24.0_Linux_x86_64.tar.gz proxy.tar.gz
RUN tar -xzf proxy.tar.gz && chmod 755 kei-proxy

FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml ./

RUN pip install --no-cache-dir -e .

COPY src/ /app/src/

ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1

COPY --from=proxy /build/kei-proxy /usr/local/bin/
COPY deploy/entrypoint.py /app/
ENTRYPOINT ["python", "/app/entrypoint.py", "python", "-m", "main"]
