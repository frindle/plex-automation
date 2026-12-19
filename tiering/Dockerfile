# The `tiering` container (docker-compose.tiering.yml): tierfs, the FUSE mount
# offloaded files are read through, and the offload runner, in one image.
# offload/supervise.py starts tierfs first, restarts the runner on its own when
# it exits, and stops tierfs last. Build context: the repo root
# (docker build -f tiering/Dockerfile .).
# BASE: update.sh passes a local image built from the "base" stage below, so an
# update skips the slow apt-get step. Any other build (CI, docker build) builds the stage.
ARG BASE=base

FROM golang:1.24-alpine AS tierfs
WORKDIR /src
COPY tierfs/go.mod tierfs/go.sum ./
RUN go mod download
COPY tierfs/ ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/tierfs ./cmd/tierfs

FROM python:3.15-slim AS base
# fuse3 brings fusermount3, which tierfs mounts and unmounts with.
# amd64 also gets Intel's Quick Sync runtime (non-free), for TIERING_QSV (docker-compose.tiering-qsv.yml).
RUN if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources; \
      qsv="intel-media-va-driver-non-free libvpl2 libmfx-gen1.2"; fi \
 && apt-get update \
 && apt-get install -y --no-install-recommends fuse3 ca-certificates ffmpeg x264 x265 $qsv \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir blake3 numpy deluge-client==1.10.2

# vopenc: the AVI rebuild's MPEG-4 Part 2 encoder with forced frame types; built apart so the base image gains no compiler
FROM python:3.15-slim AS vopenc
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev pkg-config libavcodec-dev libavutil-dev \
 && rm -rf /var/lib/apt/lists/*
COPY tiering/offload/vopenc.c /src/vopenc.c
RUN mkdir -p /out && gcc -O2 -o /out/vopenc /src/vopenc.c $(pkg-config --cflags --libs libavcodec libavutil)

FROM ${BASE}
WORKDIR /app
COPY --from=tierfs /out/tierfs /usr/local/bin/tierfs
COPY --from=vopenc /out/vopenc /usr/local/bin/vopenc
COPY tiering/offload ./offload
# --switch-live maps a play position onto another release with watch_hold.map_offset; ffmpeg runs
# as watch-align, a name tierfs reads as a background reader (TIERFS_BACKGROUND_COMMS).
COPY watch_hold.py ./watch_hold.py
RUN ln -s "$(command -v ffmpeg)" /usr/local/bin/watch-align
CMD ["python", "-u", "-m", "offload.supervise"]
