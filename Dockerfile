# BASE: update.sh passes a local image built from the "base" stage below, so an
# update skips the slow apt-get step. Any other build (CI, docker build) builds the stage.
ARG BASE=base

FROM python:3.15-slim AS base
# unar: unpacks library RAR sets (rar_extract.py); Plex can't play .rar
# ffmpeg: the watch hold's audio matching (watch_hold.py), run as "watch-align" so tierfs serves it as a background reader
RUN apt-get update && apt-get install -y --no-install-recommends unar ffmpeg && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/bin/ffmpeg /usr/local/bin/watch-align

FROM ${BASE}
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY arr-webhook.py .
COPY monthly_upgrade.py .
COPY media_share.py .
COPY app_auth.py .
COPY llm_decide.py .
COPY llm_advisor.py .
COPY library_audit.py .
COPY downloads_audit.py .
COPY abandoned_audit.py .
COPY arr_health.py .
COPY deluge_trim.py .
COPY seed_activity.py .
COPY plex_digest.py .
COPY needs_you.py .
COPY episode_retention.py .
COPY rar_extract.py .
COPY torrent_breakdown.py .
COPY move_list.py .
COPY tiering_gate.py .
COPY speed_cap.py .
COPY stuck_plan.py .
COPY glacier_hold.py .
COPY watch_hold.py .
COPY sab_hold.py .
# the escalation reporter (stdlib only), imported by arr_health.py; off unless ESCALATION_* is set
COPY tiering/offload/escalate.py .
CMD ["python", "-u", "arr-webhook.py"]
