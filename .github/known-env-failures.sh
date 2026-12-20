#!/bin/bash
# The suite must pass except for av1stitch cases (hdr10, the own-header one) whose own real-encoder run also fails on ubuntu-latest's ffmpeg with
# no shim at all (the "control" job): they judge the encoder's output (frame gaps, rav1e's sequence header), not the cache.
bad=$(grep -E '^FAILED ' "$1" | grep -vE 'test_av1stitch.py::(test_a_dead_stretch_of_an_av1_file_is_rebuilt_from_another_release\\[hdr10\\]|test_an_av1_original_no_encoder_here_matches_gets_a_stretch_under_a_header_of_our_own)' || true)
grep -E '^(FAILED|ERROR) ' "$1" | cut -c1-200
[ -z "$bad" ] && ! grep -qE '^ERROR ' "$1" || { echo "unexpected failures:"; echo "$bad"; exit 1; }
