#!/bin/bash
# =========================================================================
# A spare's first step (step J4; doc/20261203-design-join-and-missions.md, 4.4)
#
# Asks the gcs to join, before the spare's PX4 and etcd start: their panes
# wait for the file that this script writes, /run/sagely/accepted.json. The
# folder is a tmpfs, so a new container asks again (the gcs then keeps the
# drone's state, if it joined before).
#
# The helper (python3 -m client_drone.register) calls the gcs's drone door
# through the drone's Envoy, with mTLS: the drone's SPIRE agent needs its SVID
# first (./spire_tokens.sh). Until you accept the drone, it waits.
#
# Usage: onboard.sh <NODE_NAME> [OUT]
#
# Arguments:
#   $1 - The unique name of this node (e.g., drone_105)
#   $2 - The file that PX4 and etcd wait for (default /run/sagely/accepted.json)
#
# ./swarmctl generate writes the call, in the drone's tmuxinator.yml.
# =========================================================================

THIS_NAME=$1
OUT=${2:-/run/sagely/accepted.json}

if [ -z "$THIS_NAME" ]; then
  echo "Usage: $0 <NODE_NAME>"
  exit 1
fi

if [ -s "$OUT" ]; then
  echo "${THIS_NAME} is accepted already: $(cat "$OUT")"
  exit 0
fi

# The client package is the repo's, as for etcd's join (entrypoint_etcd.sh).
ask_gcs() {
  (
    # The image's venv, if it has one: not in this repo.
    # shellcheck source=/dev/null
    [ -d /opt/venv ] && . /opt/venv/bin/activate
    export PYTHONPATH="/opt/sagely/py${PYTHONPATH:+:$PYTHONPATH}"
    python3 -m client_drone.register "$THIS_NAME" --out "$OUT"
  )
}

echo "${THIS_NAME} asks the gcs to join. PX4 and etcd start once the gcs accepts it."
until ask_gcs; do
  echo "Not accepted yet. Asking again..."
  sleep 10
done
echo "${THIS_NAME} is accepted: PX4 and etcd start now."
