#!/bin/bash
# `sudo` stand-in for the self-hosted runner VM, which has no sudo. The job user is in the docker group (root
# equivalent on the throwaway VM), so run the command as root in the VM's own namespaces via a privileged container.
# Only installed when the runner has no real sudo (hosted runners are unchanged).
exec docker run --rm --privileged --pid=host ubuntu:24.04 \
  nsenter -t 1 -m -u -i -n --wd="$PWD" -- "$@"
