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
# fdkaac (contrib; its libfdk-aac2t64 is non-free; any arch) is the standalone Fraunhofer AAC CLI: the HE-AAC rebuild encodes with it. It stays a
# separate program, never linked into ffmpeg, so ffmpeg's licence stays clean.
RUN sed -i 's/^Components: main$/Components: main contrib non-free/' /etc/apt/sources.list.d/debian.sources; \
    if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      qsv="intel-media-va-driver-non-free libvpl2 libmfx-gen1.2"; fi \
 && apt-get update \
 && apt-get install -y --no-install-recommends fuse3 ca-certificates ffmpeg x264 x265 fdkaac $qsv \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir blake3 numpy deluge-client==1.10.2

# vopenc: the AVI rebuild's MPEG-4 Part 2 encoder with forced frame types; built apart so the base image gains no compiler
FROM python:3.15-slim AS vopenc
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev pkg-config libavcodec-dev libavutil-dev \
 && rm -rf /var/lib/apt/lists/*
COPY tiering/offload/vopenc.c /src/vopenc.c
RUN mkdir -p /out && gcc -O2 -o /out/vopenc /src/vopenc.c $(pkg-config --cflags --libs libavcodec libavutil)

# qsvenc: the MP4 rebuild's Quick Sync encoder with forced frame types and order (oneVPL); built apart like vopenc.
# amd64 only, like the Quick Sync runtime in base: elsewhere /out stays empty and mp4stitch keeps its regular-GOP rule.
# It runs on base's libvpl2 and the libva2 and libva-drm2 ffmpeg brings: the final image gains no package. g++, not
# gcc: vpl.pc links libstdc++ (the dispatcher is C++), whose -dev comes with g++.
FROM python:3.15-slim AS qsvenc
RUN if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      apt-get update \
   && apt-get install -y --no-install-recommends g++ libc6-dev pkg-config libvpl-dev libva-dev \
   && rm -rf /var/lib/apt/lists/*; fi
COPY tiering/offload/qsvenc.c /src/qsvenc.c
RUN mkdir -p /out && if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      gcc -O2 -o /out/qsvenc /src/qsvenc.c $(pkg-config --cflags --libs vpl libva libva-drm) -lm; fi

FROM ${BASE}
WORKDIR /app
COPY --from=tierfs /out/tierfs /usr/local/bin/tierfs
COPY --from=vopenc /out/vopenc /usr/local/bin/vopenc
COPY --from=qsvenc /out/ /usr/local/bin/
COPY tiering/offload ./offload
# --switch-live maps a play position onto another release with watch_hold.map_offset; ffmpeg runs
# as watch-align, a name tierfs reads as a background reader (TIERFS_BACKGROUND_COMMS).
COPY watch_hold.py ./watch_hold.py
# swapproof-read: the swap proof decodes places in the middle of a new copy; tierfs never refuses that name.
RUN ln -s "$(command -v ffmpeg)" /usr/local/bin/watch-align && ln -s "$(command -v ffmpeg)" /usr/local/bin/swapproof-read
CMD ["python", "-u", "-m", "offload.supervise"]
