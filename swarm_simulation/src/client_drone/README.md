# client_drone: the drone's client

The ROS 2 package of each drone container (`drone_<n>`): the client and the
policy receiver. `./swarmctl generate` copies this folder into its build
(`shared/client_drone/`), and the drones mount that copy. So a change needs
no image build: run `generate` again, then restart the drones. `trigger_request.sh` runs the client as
`python3 -m client_drone.client`. Design: the

| File | Does |
|---|---|
| `client_drone/client.py` | the ROS 2 node: it reads the drone's entry in `client_config.yaml`, then runs `member.py` |
| `client_drone/member.py` | what every drone does: its group's election, a heartbeat every 2 s, its commands every 3 s. Only the group's leader does the group's work (D34): the counter every 5 s, and the image uploads. |
| `client_drone/election.py` | the leader election on an etcd lease (W6) |
| `client_drone/etcd_admin.py` | etcd's members through `etcdctl -w json` (J2): add a spare as a learner, promote it, remove it. A member's client runs the GCS's `etcd` commands with it, and posts each result. |
| `client_drone/join.py` | a spare's way into etcd (J2): `entrypoint_etcd.sh NAME --join IP` runs `python3 -m client_drone.join NAME` when the spare has no etcd data. It asks the GCS's door, and prints the cluster that etcd starts with. |
| `client_drone/register.py` | a spare's first step (J4, with `generate --spire`): `scripts/onboard.sh` runs `python3 -m client_drone.register NAME` in the spare's `Onboard` window. It asks the GCS's door to join (`POST /register`), then reads the answer (`GET /register`) every 3 s until the GCS accepts the drone. Then it writes `/run/sagely/accepted.json`, which the spare's PX4 and etcd wait for. After a refusal it asks again in 30 s; after 600 s without an accept it ends, and `onboard.sh` starts it again. |
| `client_drone/receive_ftp.py` | the policy receiver: a policy over MAVLink FTP into the drone's OPA |

## client_config.yaml

`generate` writes one entry per drone:

| Key | Meaning |
|---|---|
| `device_id` | the drone's name; opa at the GCS matches it to the drone's address |
| `group_id` | its group at the start |
| `server_url` | the registry: the GCS's drone door, `http://10.43.255.1:1342` (with `registry: edge`, the edge) |
| `send_to` | the cluster for the uploads; the leader asks the door's `GET /services` for its URL |
| `data_url` | instead of `send_to`, with `registry: edge`: the uploads' URL, fixed |
| `ds_path`, `rate` | the images to upload, and how many per second |
| `etcd_host` | the drone's etcd member, `127.0.0.1:2379` |
| `etcdctl` | with `registry: ground`: the image's `etcdctl`, for the GCS's etcd commands (J2) |
| `sysid`, `model` | for a spare that asks to join (J4): its MAVLink ID and model, from the plan. `register.py` says them; the GCS checks them against the plan. |

## In etcd

| Key | Holds |
|---|---|
| `/election/<group>/leader` | the group's leader, on its 6 s lease |
| `/nodes/<drone>/group` | the drone's group after a move, `{"group": ..., "from": ...}`; it counts while `group_id` is still `from`. A spare's entrypoint writes it when it joins (J2), so that the client starts in the group that you admitted it into. |

## Test

The tests run the client without ROS 2, against the real drone door, with an
etcd stand-in:

```
cd swarm_simulation/src/ground_control_station
uv run pytest tests/test_client.py tests/test_etcd.py tests/test_register.py
```

`test_etcd.py` fakes `etcdctl` v3.6.0: its JSON, and its errors.
`test_register.py` runs `register.py` against fake answers, and against the
real door with a real `opa` (it skips without the `opa` binary), and runs
`onboard.sh` with a fake helper.
