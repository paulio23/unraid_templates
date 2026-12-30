# Ubuntu, because it packages FFmpeg together with Intel's full graphics driver.
# The "non-free" driver is needed: the free one cannot encode H.264 on 11th generation CPUs
# unless extra firmware is loaded on the host.
FROM ubuntu:24.04 AS runtime
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg intel-media-va-driver-non-free python3-flask python3-waitress tzdata \
 && rm -rf /var/lib/apt/lists/*
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY entrypoint.sh /entrypoint.sh
COPY app/ /app/

FROM runtime AS test
RUN apt-get update && apt-get install -y --no-install-recommends python3-pytest
COPY tests/ /tests/
RUN pytest -q -p no:cacheprovider /tests

FROM runtime
LABEL org.opencontainers.image.source="https://github.com/paulio23/unraid_templates" \
      org.opencontainers.image.description="Watch HDHomeRun channels in the browser"
# /dev/shm is always memory in a container, so video never reaches the Docker image or a disk.
ENV PUID=99 PGID=100 PORT=8080 WORK_DIR=/dev/shm/streams CONFIG_DIR=/config
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/healthz', timeout=4)"]
ENTRYPOINT ["/entrypoint.sh"]
