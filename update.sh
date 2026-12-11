#!/usr/bin/env bash
# One-shot update for the plex-automation container on Unraid.
#
# Usage:  ./update.sh
#         ./update.sh --no-cache    # rebuild from scratch (slower; use when
#                                     a dependency changed and you suspect
#                                     a stale layer)
#         ./update.sh --force       # build even if nothing in the image changed
#
# The image is rebuilt only when a file that goes into it changed since the
# last successful build. `docker-compose up -d` always runs, so .env edits are
# still picked up. The slow apt-get step comes from a local base image that is
# rebuilt in the background once a week (see "base images" below).

set -e
cd "$(dirname "$0")"

EXTRA_BUILD_ARGS=""
FORCE_BUILD=""
case "${1:-}" in
  --no-cache) EXTRA_BUILD_ARGS="--no-cache"; FORCE_BUILD="--no-cache" ;;
  --force) FORCE_BUILD="--force" ;;
esac

# --- build only what changed -------------------------------------------------
# $BUILD_MARKER holds the commit the image was last built from. It is
# gitignored, so `git reset --hard` leaves it alone. It is written only after a
# build succeeded; a skipped run leaves it, so the next diff still starts at the
# last real build.
BUILD_MARKER=.last-built-sha

# build_inputs: the build-context paths the Dockerfile COPYs or ADDs, one per
# line. Read from the Dockerfile itself, so a new COPY line needs no edit here.
# COPY --from=<stage> copies from another stage, not the context, so it is skipped.
build_inputs() {
  awk 'toupper($1) == "COPY" || toupper($1) == "ADD" {
         from = 0; prev = ""; out = ""
         for (i = 2; i <= NF; i++) {
           if ($i ~ /^--from=/) { from = 1; continue }
           if ($i ~ /^--/) continue
           if (prev != "") out = out prev "\n"
           prev = $i                      # the last word is the destination
         }
         if (!from) printf "%s", out
       }' Dockerfile 2>/dev/null
}

# dockerfile_unparseable: succeeds when a COPY/ADD line is in a form build_inputs
# cannot read: continued with a trailing backslash, or the JSON form COPY [...].
# Such a Dockerfile always means "build".
dockerfile_unparseable() {
  awk '(toupper($1) == "COPY" || toupper($1) == "ADD") {
         if ($0 ~ /\\[ \t]*$/) bad = 1
         for (i = 2; i <= NF; i++) if ($i !~ /^--/) { if ($i ~ /^\[/) bad = 1; break }
       }
       END { exit bad ? 0 : 1 }' Dockerfile 2>/dev/null
}

# is_build_input <path>: succeeds when a change to <path> can change the image:
# the Dockerfile, the compose file, .dockerignore, or anything a COPY/ADD line
# takes from the context (a file, a directory, `.`, or a glob such as *.py).
is_build_input() {
  local f="$1" src
  case "$f" in Dockerfile|docker-compose.yml|.dockerignore) return 0 ;; esac
  # The offload tier's images (docker-compose.tiering.yml: tiering/Dockerfile, altmount/Dockerfile) are built from these.
  case "$f" in docker-compose.tiering.yml|tierfs/*|tiering/Dockerfile|tiering/offload/*|altmount/*) return 0 ;; esac
  while IFS= read -r src; do
    src="${src#./}"; src="${src%/}"
    [ -n "$src" ] && [ "$src" != . ] || return 0      # COPY . copies the whole context
    [ "$f" = "$src" ] && return 0
    case "$f" in "$src"/*) return 0 ;; esac            # inside a copied directory
    # shellcheck disable=SC2254
    case "$f" in $src) return 0 ;; esac                # a glob source (may over-match: that only builds more)
  done <<< "$(build_inputs)"
  return 1
}

# decide_build: sets DO_BUILD (1 or 0) and BUILD_WHY. When in doubt: build.
decide_build() {
  DO_BUILD=1
  local new old changed f n=0
  new="$(git rev-parse HEAD)"
  old=""
  if [ -r "$BUILD_MARKER" ]; then old="$(tr -d '[:space:]' < "$BUILD_MARKER" 2>/dev/null || true)"; fi
  if [ -n "$FORCE_BUILD" ]; then BUILD_WHY="$FORCE_BUILD given"; return; fi
  if [ -z "$old" ]; then BUILD_WHY="no build marker yet (first run)"; return; fi
  if ! git cat-file -e "${old}^{commit}" 2>/dev/null; then BUILD_WHY="build marker is not a known commit"; return; fi
  if [ "$old" = "$new" ]; then DO_BUILD=0; BUILD_WHY="no new commits since the last build (${new:0:7})"; return; fi
  if dockerfile_unparseable; then BUILD_WHY="Dockerfile has a COPY/ADD line this script cannot parse (line continuation or JSON form)"; return; fi
  if [ -z "$(build_inputs)" ]; then BUILD_WHY="no COPY or ADD lines found in the Dockerfile"; return; fi
  if ! changed="$(git diff --relative --no-renames --name-only "$old" "$new" -- 2>/dev/null)"; then
    BUILD_WHY="cannot diff ${old:0:7}..${new:0:7}"; return
  fi
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if is_build_input "$f"; then BUILD_WHY="image input changed: $f"; return; fi
    n=$((n + 1))
  done <<< "$changed"
  DO_BUILD=0
  BUILD_WHY="${n} file(s) changed since ${old:0:7}, none of them go into the image"
}

# --- base images ----------------------------------------------------------------
# The apt-get step (ffmpeg and friends, about 2 min an image) is the "base" stage
# of Dockerfile and tiering/Dockerfile. Docker's nightly build-cache prune drops
# it, so a plain build reran it on most updates. Instead that stage is kept as a
# local image, which the prunes leave alone, and the build starts from it (BASE).
# A base older than a week, or built from other stage lines, is rebuilt in the
# background after the restart with fresh packages; the next update uses it.
BASE_MAX_AGE_S=$((7 * 86400))
BASE_LOG=.base-refresh.log
BASE_SPECS="arr-webhook:Dockerfile:WEBHOOK_BASE tiering:tiering/Dockerfile:TIERING_BASE"   # service:dockerfile:compose variable
STALE_BASES=""
USED_BASES=""

# stage_hash <dockerfile>: hash of the base stage's lines. A base labelled with another hash is not used.
stage_hash() {
  awk 'toupper($1) == "FROM" { p = (toupper($3) == "AS" && $4 == "base") } p' "$1" | sha256sum | cut -c1-16
}

# pick_bases: for each service this stack builds, export its compose variable when
# a base built from the current stage exists; list the ones to rebuild in STALE_BASES.
pick_bases() {
  local services spec svc df var img got stage built
  services="$(docker-compose config --services 2>/dev/null)" || return 0
  for spec in $BASE_SPECS; do
    IFS=: read -r svc df var <<< "$spec"
    grep -qx "$svc" <<< "$services" || continue
    img="plex-automation-base:$svc"
    got="$(docker image inspect -f '{{index .Config.Labels "plex.base.stage"}} {{index .Config.Labels "plex.base.built"}}' "$img" 2>/dev/null)" || got=""
    read -r stage built <<< "$got"
    case "$built" in ''|*[!0-9]*) built=0 ;; esac
    if [ "$stage" = "$(stage_hash "$df")" ] && [ "$EXTRA_BUILD_ARGS" != --no-cache ]; then
      export "$var=$img"
      USED_BASES="$USED_BASES $var"
      [ $(( $(date +%s) - built )) -gt "$BASE_MAX_AGE_S" ] || continue
    fi
    STALE_BASES="$STALE_BASES $svc:$df"
  done
}

# refresh_bases: rebuild the stale bases from their stage, with a fresh python image and packages.
refresh_bases() {
  local spec svc df
  for spec in $STALE_BASES; do
    IFS=: read -r svc df <<< "$spec"
    echo "=== $(date '+%F %T') base for $svc ==="
    docker build --pull --target base --label "plex.base.stage=$(stage_hash "$df")" \
      --label "plex.base.built=$(date +%s)" -t "plex-automation-base:$svc" -f "$df" . \
      || echo "base for $svc failed; the next update tries again"
  done
  echo "=== $(date '+%F %T') base refresh done ==="
}

# Hard-reset to origin's main instead of `git pull`: this deploy clone has
# no local commits, and a plain pull fails with "divergent branches" whenever
# upstream history is force-pushed (e.g. a history cleanup). fetch+reset is
# deterministic and always lands exactly on origin/main.
echo "=== fetching + hard reset to origin/main ==="
SELF_BEFORE="$(cksum < update.sh)"
git fetch origin
git reset --hard origin/main
# Bash reads this file as it runs, so a new version the reset brought in would
# only take effect on the next update. Start it now, once.
if [ -z "${UPDATE_SH_RESTARTED:-}" ] && [ "$(cksum < update.sh)" != "$SELF_BEFORE" ]; then
  echo "=== update.sh changed; running the new version ==="
  UPDATE_SH_RESTARTED=1 exec bash ./update.sh "$@"
fi

echo "=== last commit ==="
git --no-pager log -1 --pretty='%h %s'

decide_build
pick_bases
if [ "$DO_BUILD" = 1 ]; then
  echo "=== building${EXTRA_BUILD_ARGS:+ (no cache)}${USED_BASES:+ from the base images}: $BUILD_WHY ==="
  # shellcheck disable=SC2086
  if ! docker-compose build $EXTRA_BUILD_ARGS; then
    # A builder that cannot see local images fails on the base; build the stage instead.
    [ -n "$USED_BASES" ] || exit 1
    echo "=== build from the base images failed; building without them ==="
    # shellcheck disable=SC2086
    unset $USED_BASES
    # shellcheck disable=SC2086
    docker-compose build $EXTRA_BUILD_ARGS
  fi
  # Reached only when the build succeeded (set -e).
  git rev-parse HEAD > "$BUILD_MARKER"
else
  echo "=== build skipped: $BUILD_WHY ==="
fi

echo "=== restart ==="
docker-compose up -d

if [ -n "$STALE_BASES" ]; then
  echo "=== refreshing base images in the background:${STALE_BASES} (log: $BASE_LOG) ==="
  # Detached, so closing the terminal does not stop it. A failure only means the next update tries again.
  ( trap '' HUP; refresh_bases ) > "$BASE_LOG" 2>&1 < /dev/null &
fi

echo "=== done ==="
docker-compose ps
