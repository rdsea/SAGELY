#!/bin/bash
# =========================================================================
# Etcd member and apps of one drone
#
# Starts this drone's member of the swarm's etcd cluster. When the cluster is
# healthy, it starts the drone's apps (trigger_request.sh: the client and the
# policy receiver) on every drone, and starts them again if they stop. The
# client elects its group's leader itself, in etcd (/election/<group>/leader).
#
# Usage: entrypoint_etcd.sh <NODE_NAME> <INITIAL_CLUSTER> [THIS_IP]
#        entrypoint_etcd.sh <NODE_NAME> --join <THIS_IP>
# Example: entrypoint_etcd.sh drone_101 \
#   drone_101=http://10.43.1.101:2380,drone_102=http://10.43.1.102:2380 10.43.1.101
#
# Arguments:
#   $1 - The unique name of this node (e.g., drone_101)
#   $2 - All cluster members, comma-separated: NAME=http://ADDRESS:2380;
#        or --join, for a spare that joins the running cluster (step J2)
#   $3 - This node's address in $2, where the other members reach it
#        (default 0.0.0.0, for a one-member cluster)
#
# --join (doc/20261203-design-join-and-missions.md, 4.8): with no etcd data,
# the spare asks the gcs (python3 -m client_drone.join), and the gcs has a
# member add it as a learner. Its etcd starts with the cluster of the answer,
# and a member promotes it once it has caught up. Then the health check
# passes: the script writes the drone's group (/nodes/<name>/group, which the
# client reads), and starts the apps. With data, etcd starts as the member it
# was. If etcd stops (the cluster removed it), the spare drops its data and
# joins again.
#
# ./swarmctl generate writes the arguments (B2 in doc/20261130-plan-ground-services.md).
# =========================================================================

# The name of this specific node, passed as the first argument
THIS_NAME=$1
# The full cluster string, passed as the second argument; or --join
INITIAL_CLUSTER=$2
# This node's address in the cluster string
THIS_IP=${3:-0.0.0.0}
JOIN=
if [ "$INITIAL_CLUSTER" = "--join" ]; then
  JOIN=1
fi
echo "$THIS_NAME"
echo "$INITIAL_CLUSTER"

LOG_FILE="/root/drone/logs/${THIS_NAME}.log"
mkdir -p "$(dirname "$LOG_FILE")"
: >"$LOG_FILE" # Truncate the log file (empties it)
# Redirect stdout and stderr
#exec > >(tee -a "$LOG_FILE") 2>&1
exec > >(while IFS= read -r line; do echo "$(date '+%Y-%m-%d %H:%M:%S') $line"; done >>"$LOG_FILE") 2>&1

#Validate that both required arguments are provided
if [ -z "$THIS_NAME" ] || [ -z "$INITIAL_CLUSTER" ] || { [ -n "$JOIN" ] && [ -z "$3" ]; }; then
  echo "Error: Missing required arguments."
  echo "Usage: $0 <NODE_NAME> <INITIAL_CLUSTER_STRING> [THIS_IP]"
  echo "       $0 <NODE_NAME> --join <THIS_IP>"
  exit 1
fi

# Etcd instance variables
TOKEN="etcd-cluster-token"
CLUSTER_STATE="new"
PEER_PORT=2380
CLIENT_PORT=2379
# Only this drone's client and etcdctl use the client port, so it listens on
# localhost only. The other members use the peer port, at THIS_IP.
ETCD_ENDPOINT="http://127.0.0.1:${CLIENT_PORT}"
DATA_DIR="/data/${THIS_NAME}"
# --join: the gcs's answer, kept for a start with data.
JOIN_FILE="/data/${THIS_NAME}.join"
GROUP=
PLANNED=
PUT_GROUP=

# J2: ask the gcs until it answers. The helper prints one line:
# STATE CLUSTER GROUP PLANNED. The client package is the repo's, as for the
# apps (trigger_request.sh).
ask_gcs() {
  (
    [ -d /opt/venv ] && . /opt/venv/bin/activate
    export PYTHONPATH="/opt/sagely/py${PYTHONPATH:+:$PYTHONPATH}"
    python3 -m client_drone.join "$THIS_NAME"
  )
}

join_cluster() {
  local answer
  if [ -d "${DATA_DIR}/member" ] && [ -s "$JOIN_FILE" ]; then
    echo "etcd has its data: it starts as the member it was"
    answer=$(cat "$JOIN_FILE")
  else
    rm -rf "$DATA_DIR" "$JOIN_FILE"
    echo "No etcd data: asking the gcs to join the cluster"
    until answer=$(ask_gcs); do
      echo "No answer from the gcs. Asking again..."
      sleep 10
    done
    mkdir -p /data
    echo "$answer" >"$JOIN_FILE"
    PUT_GROUP=1
  fi
  read -r CLUSTER_STATE INITIAL_CLUSTER GROUP PLANNED <<<"$answer"
}

# The client starts in the group that the gcs gave: it reads this key
# (member.py, _load_group), as after a move.
put_group() {
  local value="{\"group\":\"${GROUP}\",\"from\":\"${PLANNED}\"}"
  if ../scripts/etcdctl --endpoints="${ETCD_ENDPOINT}" put "/nodes/${THIS_NAME}/group" "$value"; then
    echo "Group ${GROUP} (slot group ${PLANNED}) is in etcd"
    PUT_GROUP=
  fi
}

start_etcd() {
  echo "Starting Etcd instance: ${THIS_NAME}"
  echo "Peer URL: http://${THIS_IP}:${PEER_PORT}"
  echo "Client URL: ${ETCD_ENDPOINT}"
  echo "Initial Cluster: ${INITIAL_CLUSTER}"
  echo "Initial Cluster State: ${CLUSTER_STATE}"
  # Start the Etcd instance in the background
  ../scripts/etcd --data-dir="${DATA_DIR}" --name "${THIS_NAME}" \
    --initial-advertise-peer-urls "http://${THIS_IP}:${PEER_PORT}" \
    --listen-peer-urls "http://${THIS_IP}:${PEER_PORT}" \
    --advertise-client-urls "${ETCD_ENDPOINT}" \
    --listen-client-urls "${ETCD_ENDPOINT}" \
    --initial-cluster "${INITIAL_CLUSTER}" \
    --initial-cluster-state "${CLUSTER_STATE}" \
    --initial-cluster-token "${TOKEN}" &
  ETCD_PID=$!
}

# The drone's apps: the client and the policy receiver. The script is a bind
# mount without the execute bit, so bash runs it.
trigger_request() {
  echo "Executing trigger_request for: ${THIS_NAME}"
  bash ../scripts/trigger_request.sh "${THIS_NAME}"
}

if [ -n "$JOIN" ]; then
  join_cluster
fi
start_etcd

# Wait for a brief period to allow the instance to start
sleep 5

# Start the apps once the cluster is healthy (a majority of its members is up;
# a learner is not healthy until a member promotes it), and again if they stop.
while true; do
  if [ -n "$JOIN" ] && ! kill -0 "$ETCD_PID" 2>/dev/null; then
    echo "etcd stopped: the cluster may have removed this member. It drops its data and joins again."
    rm -rf "$DATA_DIR" "$JOIN_FILE"
    sleep 10
    join_cluster
    start_etcd
    sleep 5
    continue
  fi
  if ../scripts/etcdctl --endpoints="${ETCD_ENDPOINT}" endpoint health; then
    if [ -n "$PUT_GROUP" ]; then
      put_group
    fi
    # The client waits for its group in etcd.
    if [ -z "$PUT_GROUP" ]; then
      trigger_request
      echo "The apps of ${THIS_NAME} stopped. Starting them again..."
    fi
  else
    echo "Warning: Etcd cluster is not yet healthy or accessible. Retrying..."
  fi

  # Wait for a certain interval before checking again
  sleep 5
done
