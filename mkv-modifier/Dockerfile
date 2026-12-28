# Ubuntu, because it packages MKVToolNix without the desktop program.
FROM ubuntu:24.04 AS runtime
RUN apt-get update \
 && apt-get install -y --no-install-recommends mkvtoolnix mediainfo python3-flask python3-waitress tzdata \
 && rm -rf /var/lib/apt/lists/*
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY entrypoint.sh /entrypoint.sh
COPY app/ /app/

FROM runtime AS test
RUN apt-get update && apt-get install -y --no-install-recommends python3-pytest ffmpeg
COPY tests/ /tests/
RUN pytest -q -p no:cacheprovider /tests

FROM runtime
LABEL org.opencontainers.image.source="https://github.com/paulio23/unraid_templates" \
      org.opencontainers.image.description="Edit audio and subtitle track headers of MKV files in the browser"
ENV PUID=99 PGID=100 PORT=8080
EXPOSE 8080
VOLUME /media
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/healthz', timeout=4)"]
ENTRYPOINT ["/entrypoint.sh"]
