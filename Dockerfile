# AceTuner: Python + aceclient + ffmpeg sobre Alpine (la misma base que la imagen oficial de aceclient).
FROM python:3.13-alpine AS build
WORKDIR /src
# dependencias fijadas con hash (uv export); se regeneran con:
#   uv export --frozen --no-dev --no-emit-project -o requirements.lock
COPY requirements.lock ./
RUN python -m venv /app \
 && /app/bin/pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml README.md ./
COPY src ./src
RUN /app/bin/pip install --no-cache-dir --no-deps .

FROM python:3.13-alpine
RUN apk add --no-cache ffmpeg tini su-exec tzdata
COPY --from=build /app /app
COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/healthcheck.py /healthcheck.py
RUN chmod +x /entrypoint.sh
ENV PATH=/app/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    ACETUNER_CONFIG=/config/config.toml \
    ACETUNER_DATA=/data \
    PUID=10001 \
    PGID=10001
EXPOSE 5004
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD python /healthcheck.py
ENTRYPOINT ["/sbin/tini", "--", "/entrypoint.sh"]
CMD ["acetuner"]
