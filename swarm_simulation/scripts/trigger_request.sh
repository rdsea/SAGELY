#!/bin/bash
# Starts a drone's apps: the policy receiver and the client (from entrypoint_etcd.sh).
# Returns when one of them stops, so that entrypoint_etcd.sh starts both again.
#set -euo pipefail

[ -d /opt/venv ] && . /opt/venv/bin/activate
. /opt/ros/jazzy/setup.bash
. /root/drone/src/object_classification/install/setup.bash

DRONE_ID="${1:?Usage: $0 <drone_id> [yaml_file]}"
YAML_FILE="${2:-}"

# ./swarmctl generate mounts the repo's client_drone package here, so code
# changes need no image build. Without it, run the package in the image.
SOURCE=/opt/sagely/py
if [ -d "$SOURCE/client_drone" ]; then
  export PYTHONPATH="$SOURCE${PYTHONPATH:+:$PYTHONPATH}"
  RECEIVER=(python3 -m client_drone.receive_ftp)
  CLIENT=(python3 -m client_drone.client)
else
  RECEIVER=(ros2 run client_drone receive_ftp_write_opa)
  CLIENT=(ros2 run client_drone client)
fi

# Start the FTP→OPA receiver
"${RECEIVER[@]}" &
FTP_PID=$!

# Start the client
ARGS=(--ros-args -p drone_id:="$DRONE_ID")
if [[ -n "$YAML_FILE" ]]; then
  ARGS+=(-p yaml_file:="$YAML_FILE")
fi
"${CLIENT[@]}" "${ARGS[@]}" &
CLIENT_PID=$!

trap 'kill -TERM "$CLIENT_PID" "$FTP_PID" 2>/dev/null || true' INT TERM EXIT
wait -n "$CLIENT_PID" "$FTP_PID" || true
