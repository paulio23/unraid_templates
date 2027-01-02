# HandBrake Web server and worker in one image, made from the upstream images.
ARG SERVER_IMAGE=ghcr.io/thenickoftime/handbrake-web-server:latest
ARG WORKER_IMAGE=ghcr.io/thenickoftime/handbrake-web-worker:latest

FROM ${SERVER_IMAGE} AS server

# The worker image is the base because it holds HandBrakeCLI and the GPU libraries.
FROM ${WORKER_IMAGE}
COPY --from=server /handbrake-web/server /handbrake-web/server
COPY --from=server /handbrake-web/client /handbrake-web/client
COPY launcher.js /launcher.js
COPY --from=server /video /video

ENV PUID=99 PGID=100 WORKER_ID=unraid
EXPOSE 9999
# Starts as root to fix ownership of /data, then drops to PUID:PGID.
USER 0
ENTRYPOINT ["/nodejs/bin/node", "/launcher.js"]
CMD []
