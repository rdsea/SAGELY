# Design sketch: versions, drone services, authentication, multi-host

Date: 2026-11-10 · Updated: 2026-11-29 (section 11) · Status: proposal · Commit checked: `7961339`
Builds on: [current status](20261105-swarm-status.md) · [Plan A: GCS control](20261105-plan-gcs-control.md) · [Plan B: identity and registry](20261105-plan-identity-registry.md)
Next: [scenario template for experiments](20261129-scenario-template.md)

This note reviews the two plans again and adds what they do not cover:

- which versions of PX4, ROS 2 and Gazebo fit together;
- how to deploy a new service on a drone (example: the YOLOv8 detector from
  [PX4-ROS2-Gazebo-YOLOv8](https://github.com/monemati/PX4-ROS2-Gazebo-YOLOv8));
- where authentication happens;
- how to run drones on several physical machines with one Gazebo world.

**How this was checked.** I read the repo code again. I read upstream sources
on 2026-11-10: PX4 `v1.17.0`, `v1.18.0-rc1` and `main` (startup scripts, setup
script, docs), the Gazebo docs, the Docker docs, and the YOLOv8 repo. I looked at this
workstation (Ubuntu 22.04, `gz sim` 7.9.0, Docker 29.8.1, Compose 5.5.1). My
session had no access to the Docker socket, so **nothing here was run**. Points
marked *(check)* need a test before you rely on them.

New issue IDs continue the status note (R3–R5, S5–S7, N4; section 11 adds
R6 and N5). New decisions continue Plan A (D7–D13; section 11 adds D14–D18).

## 1. Summary

1. Plans A and B still hold. No code has changed since they were written.
2. The biggest new finding: **Gazebo and PX4 do not match** (R3). The host runs
   Gazebo Garden 7.9, which is end-of-life. The drone image builds PX4 `main`,
   which needs Gazebo Harmonic (gz-sim 8) or newer. Fix this first.
3. Use one pinned set: **Ubuntu 24.04 + ROS 2 Jazzy + Gazebo Harmonic +
   PX4 v1.17.0** (section 3). Run Gazebo from the same image as PX4, not from
   the host.
4. Split the drone image into an **airframe** (PX4 and camera: the "hardware")
   and a **companion** (agent, router, identity, policy agent). Each service
   is its own container (section 4).
5. Use **three networks** that match three trust levels: simulation, inside
   the drone, and uplink. Envoy becomes the drone's only way out, so the
   drone's policy enforcement point finally sees real traffic.
6. A service like the YOLO detector is then one image plus a small manifest.
   It needs no ROS namespace and no credentials (section 5).
7. For several machines, use **Docker overlay networks** and keep one compose
   project per drone. The generator gets a host list (section 8).
8. Authentication differs per plane (section 7). MAVLink signing in PX4 only
   arrives with v1.18.

## 2. Review of the plans

### 2.1 New findings

**R3. Gazebo and PX4 do not match.**
- `swarm_simulation/scripts/simulation-gazebo:179` starts
  `gz sim --force-version 7.9.0`. That is Gazebo Garden. It is the only Gazebo
  on this host, and it reached end-of-life in November 2024.
- The image is Ubuntu 24.04 (`Dockerfile:3`) and builds PX4 `main`
  (`Dockerfile:52-53`). PX4's `ubuntu.sh` installs `gz-harmonic`.
- PX4's `px4-rc.gzsim` refuses gz-sim older than 8.0.0. But it tests the `gz`
  inside the container, not the server it connects to. So nothing reports the
  mismatch.
- `swarm_simulation/docs/README.md:109` already records the symptom
  ("ekf2 missing data ... gazebo 7.9 and 8.9").
- I could not inspect the published image. Confirm with
  `docker run --rm --entrypoint gz <drone image> sim --versions`.

**R4. The world is not in the repo, and it switches off PX4's sensor plugins.**
- `drones_world.sdf` exists only in `~/.simulation-gazebo/worlds/` on this
  host. `docs/README.md:41` points to a path that is not in the repo.
- The file declares nine world plugins and no Magnetometer system. Gazebo
  loads `server.config` only when the world declares no plugins at all
  (gz-sim `SimulationRunner.cc`, "No systems loaded from SDF, loading
  defaults", same in gz-sim 7 and 8). So the Magnetometer system from
  `server.config` is never loaded.
- The `x500` model has a Gazebo magnetometer sensor, and current PX4 reads the
  compass from it. This fits the "compass missing data" note in
  `docs/README.md:111`. The upstream worlds (`default.sdf`) declare no plugins.
- `~/.simulation-gazebo/server.config` also lists `libOpticalFlowSystem.so`
  and `libGstCameraSystem.so`. PX4 builds these for Harmonic. They do not
  exist on the host.

**R5. More unpinned parts** (adds to R1).
- Micro-XRCE-DDS-Agent: default branch (`Dockerfile:59`). The latest release
  is v3.0.2, but the PX4 docs pin v2.4.3.
- `px4_msgs` and `px4_ros_com`: `main` (`Dockerfile:67-68`).

**N4. The simulation link and the uplink share one interface.**
`GZ_IP` is the drone's swarm address (`generate_configs.py:91,100`). So
`scripts/add_latency.sh` (netem on the interface) also delays IMU and motor
traffic between PX4 and Gazebo, not only the "radio" link. That can disturb
flight and it distorts measurements.

**S5. OPA's admin API is open inside the drone.**
OPA listens on `0.0.0.0:8181` without authentication
(`docker-compose-per-drone.j2:38`). Today only four trusted containers can
reach it. Once third-party services join the drone, any of them can replace
the policy with one `PUT`.

**S6. In Plan A, any drone can reach the central router.**
The router's TCP port 5760 is on the shared network, and MAVLink has no sender
authentication. A compromised drone can open its own connection and command
another drone. Signed bundles (Plan B phase 5) protect the policy, but not
flight commands such as arm or land.

**S7. Inside a drone, any ROS 2 node can command the vehicle.**
The XRCE agent bridges `/fmu/in/*` topics (for example `vehicle_command`).
DDS has no authentication, so every service container that can reach the
agent can publish there.

### 2.2 Changes to Plan A

| Plan A | Comment |
|---|---|
| D1, `px4 -i $((SYSID-1))` | Keep it. Do not use `PX4_PARAM_MAV_SYS_ID` instead: v1.17.0 applies `PX4_PARAM_*` before it sets `MAV_SYS_ID`, later versions apply it after. |
| 5.1, namespace `uav_<instance>` | True only on `main`. v1.17.0 and v1.18.0-rc1 use `px4_<instance>`. Always set `PX4_UXRCE_DDS_NS` yourself (section 4: set it to empty). |
| D5, stock MAVLink setup | No image change is needed for an override. `rcS` loads `px4-rc.mavlink` through `PATH` ("user defined mavlink streams for instances can be in PATH"). Mount a small file and put its directory first in `PATH`. This also removes the baked file (G3). |
| 5.2, onboard router next to PX4 | In section 4 PX4 and the router are in different containers. PX4 then needs `-t <companion address>` on its link. |
| 5.4 step 3, `PUT` to OPA | Move OPA's REST API to a Unix socket that only the policy agent can open (S5). OPA supports `--addr unix://<path>`. Envoy keeps using gRPC port 9191. |
| 8, security | Add S6. Services must not reach the router at all. Drones reach it only through their Envoy. |
| Phase 4, MAVLink signing | PX4 has signing in v1.18.0-rc1 and `main`. v1.17.0 and v1.16.2 do not. PX4 uses one shared key per vehicle, and drops unsigned frames instead of forwarding them. pymavlink can sign today, so agent ↔ ground tools can start earlier. |
| Phase 0 | Unchanged. It is still the cheapest first step on the current image. |

### 2.3 Changes to Plan B

| Plan B | Comment |
|---|---|
| 6.2, allocate at register | Allocate earlier, when the join token is created. The token request reserves `uav_id`, `sysid` and the addresses. Reason: with split containers the airframe must know its instance number before the identity agent runs. Then no pane has to wait for `/run/sagely/env`. Registering only binds the key to the reserved record. |
| 4, `capabilities` column | Use it for the services that run on a drone. The identity bundle then carries `uavs[id].services`. |
| 7, tokens in `client.py` | Services should not hold tokens. Envoy adds the token on the way out (credential injector filter, in current Envoy, not in 1.23). The identity agent writes the token file, Envoy reads it. |
| 7, `aud` | Use different audiences for calls to the edge (`sagely-edge`) and calls into a drone (`sagely-uav`). |
| 10, registry in the edge cluster | Consider the ground segment instead, next to the central router. Drone boot and MAVLink addressing then do not depend on Kubernetes, and N2 does not block registration. The edge OPAs can still pull the identity bundle. This is your decision (section 10). |
| 13, clock risk | With several hosts this is real now. Run chrony on every host. |

## 3. Compatible versions

### 3.1 What runs today

| Part | Today | Evidence |
|---|---|---|
| Gazebo server | Garden 7.9.0 on the host (EOL) | `scripts/simulation-gazebo:179`, this host |
| Drone image base | Ubuntu 24.04, ROS 2 Jazzy | `Dockerfile:3` |
| PX4 | `main`, not pinned (today already ahead of v1.18.0-rc1), needs gz-sim ≥ 8 | `Dockerfile:52` |
| px4_msgs, px4_ros_com | `main` | `Dockerfile:67-68` |
| XRCE agent | default branch | `Dockerfile:59` |
| Envoy / OPA | `v1.23-latest` / `latest-envoy`, `latest-istio` | status note R1 |
| Docs | say PX4 1.15, ROS 2 Humble, Gazebo 7.9 | `docs/README.md:126,178` |

The YOLOv8 repo is not a version reference either. It pins nothing: PX4
`main`, the agent's default branch, ROS 2 Humble, and
`ros-humble-ros-gzgarden`.

### 3.2 What the upstream projects support

Gazebo's own table (gazebosim.org, "Installing Gazebo with ROS"):

| | Fortress | Harmonic | Ionic | Jetty |
|---|---|---|---|---|
| ROS 2 Humble (to May 2027) | recommended | possible, with effort | no | no |
| ROS 2 Jazzy (to May 2029) | no | **recommended** | no | no |
| ROS 2 Kilted | no | possible, with effort | recommended | no |
| ROS 2 Lyrical (Ubuntu 26.04) | no | possible, with effort | possible, with effort | recommended |

Gazebo end-of-life: Garden Nov 2024, Ionic Dec 2026, Harmonic May 2029,
Jetty May 2031.

PX4 side:
- v1.17.0 (2026-05-13) is the latest stable release. v1.18.0 is at rc1.
- The setup script supports Ubuntu 22.04 and 24.04 and installs Harmonic.
  PX4 refuses gz-sim older than 8. The v1.17 docs also accept Ionic and Jetty
  on 24.04.
- The v1.17 and v1.18-rc1 docs still recommend ROS 2 Humble on Ubuntu 22.04.
  Only the `main` docs recommend Jazzy on 24.04.

So there are two possible sets: Humble + Harmonic on 22.04, or Jazzy +
Harmonic on 24.04. I suggest Jazzy, for these reasons:
- The only build-time link between PX4 and ROS 2 is `px4_msgs`, which is
  plain message definitions.
- Jazzy + Harmonic is the pair that Gazebo recommends, with ready `ros_gz`
  packages. Humble + Harmonic needs the extra `ros-humble-ros-gzharmonic`
  packages.
- Humble ends in May 2027.
- The image is already on Jazzy, and PX4 `main` has moved its docs to Jazzy.

If the smoke test of step 0 fails on Jazzy, fall back to Humble on 22.04.

### 3.3 Recommended set

| Part | Pin | Note |
|---|---|---|
| Container OS | Ubuntu 24.04 | the host OS no longer matters |
| ROS 2 | Jazzy | already in the image |
| Gazebo | Harmonic (gz-sim 8) | from PX4's `ubuntu.sh` |
| PX4 | `v1.17.0` | move to v1.18 when it is stable |
| px4_msgs | `release/1.17` | matches v1.17.0 file for file; `main` does not (11.2) |
| px4_ros_com | drop, or pin a commit | examples only; no `release/1.17` branch |
| Micro-XRCE-DDS-Agent | `v2.4.3` | PX4 docs; same Fast DDS 2.14 line as Jazzy |
| Camera bridge | `ros-jazzy-ros-gz-bridge` (apt) | built for Harmonic |
| mavlink-router | `v4` | Plan A |
| Envoy | 1.40.x | 1.23 is out of support |
| OPA | 1.22.x, `-envoy-static` and `-istio-static` by tag | not `latest-*`; only `-static` exists for arm64 (11.1) |
| QGroundControl | 5.1.x | |
| k3s, edge and cloud | v1.36.x | Kubernetes 1.33 is end-of-life (R6, 11.2) |
| Cilium | 1.20.x | supports Kubernetes 1.33–1.36 |
| Istio | 1.32.x | supports Kubernetes 1.33–1.37; built on Envoy 1.40, like the drones |

Next set, not now: Ubuntu 26.04 + ROS 2 Lyrical + Gazebo Jetty + PX4 ≥ 1.18.
PX4's setup script does not list 26.04 yet.

**D7. One version set, and one image for Gazebo and PX4.**
1. Keep all pins in one file, `swarm_simulation/versions.env`, and pass them
   as build arguments.
2. Start the Gazebo server from the same image as PX4. The Gazebo version,
   PX4's plugins, the models and the model paths then match by construction.
3. Keep worlds and models in the repo (`swarm_simulation/sim/`). Worlds
   declare no plugin list, so `server.config` from PX4 applies (R4).
4. Write image digests into the generated compose files.
5. Add a smoke test: start one drone, wait for the heartbeat, check that
   preflight passes, and check `ros2 topic hz /fmu/out/vehicle_status`.

### 3.4 Differences between PX4 versions that matter here

The image builds `main` today, so some facts in the status note and in Plan A
describe `main`, not a release. `main` is already ahead of v1.18.0-rc1.

| Topic | v1.17.0 | v1.18.0-rc1 | `main` | What to do |
|---|---|---|---|---|
| Default DDS namespace | `px4_<instance>` | `px4_<instance>` | `uav_<instance>` | set `PX4_UXRCE_DDS_NS` |
| `PX4_PARAM_*` from env | before `MAV_SYS_ID` is set | after | after | use `-i` for the sysid; env is fine for `UXRCE_DDS_AG_IP` |
| Model path sent to Gazebo in standalone mode | model name only; the server looks in its resource path | same | absolute path in the PX4 tree | same image for Gazebo and PX4 |
| MAVLink signing | no | yes | yes | plan signing for v1.18 |
| `PX4_NET_INTERFACE` (broadcast) | not there | optional | optional | no broadcast by default in all three |
| Recommended ROS 2 in the docs | Humble | Humble | Jazzy | section 3.2 |

## 4. Target architecture

### 4.1 Three networks

```
 sim host                 ground host                     edge host
+------------------+     +--------------------------+    +----------------------+
| gazebo           |     | gcs_router    registry   |    | Istio gateway + OPA  |
| (airframe image) |     | gcs_bridge    policy_push|    | platform services    |
+--------+---------+     +------------+-------------+    +-----------+----------+
         |                            |                              |
=========+======= sim_net             |                              |
         |   (gz-transport only)      |                              |
         |              ==============+======== swarm_net ===========+==========
         |                                 (HTTP, MAVLink over TCP)
         |                                        |
+--------|----------------------------------------|---------------------------+
| drone_101: one compose project, on any host     |                           |
|        |                                        |                           |
| +------+---------+                      +-------+--------+     +---------+  |
| | airframe       |                      | envoy          |-----| opa     |  |
| |  PX4 SITL      |                      | (only uplink)  |     +---------+  |
| |  camera bridge |                      +-------+--------+                  |
| +------+---------+                              |                           |
| =======+=========== pod net (bridge, internal) =+========================== |
|        |                  |                   |                 |           |
|   MAVLink, uXRCE-DDS      |                   |                 |           |
|   ROS 2 /camera   +-------+--------+    +-----+------+    +-----+------+    |
|                   | companion      |    | client     |    | detector   |    |
|                   |  XRCE agent    |    +------------+    +------------+    |
|                   |  mavlink-router|                                        |
|                   |  identity agent|                                        |
|                   |  policy agent  |                                        |
|                   +----------------+                                        |
+-----------------------------------------------------------------------------+
```

| Network | Carries | Trust |
|---|---|---|
| `sim_net` | gz-transport: sensors, motor commands, camera frames | Stands in for physics. Not part of the threat model. Isolated, no netem. |
| pod net (one per drone) | ROS 2 (DDS), MAVLink and uXRCE-DDS over UDP, HTTP to Envoy | Inside one drone. Services get least privilege. |
| `swarm_net` | HTTP to the edge, MAVLink over TCP to the ground | The "radio". Untrusted. Everything here is authenticated. netem goes here (N4). |

**D9. Envoy is the drone's only uplink.** Only Envoy has an address on
`swarm_net`. The pod net is `internal`, so nothing else can leave the drone.
- HTTP out: services call `http://envoy:10000`. Envoy asks OPA, adds the
  token, and forwards to the edge.
- HTTP in: Envoy checks the token, asks OPA, and forwards to a service.
- MAVLink: the onboard router connects to `envoy:5760`. Envoy forwards the TCP
  stream to `gcs_router:5760` (plain TCP first, mutual TLS later).

This closes S4 and S6 for services, and it gives netem one clear place.

### 4.2 The drone unit

**D8. Split the drone into airframe, companion and services.** (D14 in
section 11.1 refines this: the camera bridge gets its own container, and the
airframe moves to a small link network per drone.)

| Container | Image | Networks | Runs | On a real drone |
|---|---|---|---|---|
| `airframe_<n>` | `sagely/airframe` | `sim_net`, pod | PX4 SITL, camera bridge | Pixhawk and camera |
| `companion_<n>` | `sagely/companion` | pod | XRCE agent, mavlink-router, identity agent, policy agent | companion computer |
| `envoy_<n>` | Envoy | pod, `swarm_net` | enforcement point, uplink | same |
| `opa_<n>` | OPA | pod | decision point | same |
| `<service>_<n>` | one per service | pod | client, detector, ... | same |

Why split:
- **Builds.** Only the airframe image contains the PX4 build. The companion
  and the services rebuild in seconds.
- **Realism.** The cut is where the hardware cut is. The companion and service
  images can later run on a real companion computer.
- **Security.** Envoy sees all uplink traffic. Services cannot reach other
  drones or the router.

**D10. One DDS island per drone, no ROS namespaces.** Only pod-net members run
DDS, and each pod net is its own bridge. A node in `drone_101` cannot discover
a node in `drone_102`, with default DDS settings. So set `PX4_UXRCE_DDS_NS` to
empty: every drone has plain `/fmu/out/...` topics. Code written for one drone
(such as the YOLOv8 repo, which reads `/camera`) runs unchanged. This removes
the domain and node-name collisions of G6.

One exception: the camera bridge runs in the airframe container, which also
has a `sim_net` interface. Give that container
`ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST` and
`ROS_STATIC_PEERS=companion;detector` *(check)*.

Compose sketch for one drone (generated, not tested):

```yaml
networks:
  sim_net:   {external: true}
  swarm_net: {external: true}
  pod:
    name: drone_101_pod
    internal: true
    ipam: {config: [{subnet: 10.44.101.0/24}]}

services:
  airframe:
    image: sagely/airframe:px4-1.17.0
    networks:
      sim_net: {ipv4_address: 10.42.0.101}
      pod:     {ipv4_address: 10.44.101.2}
    environment:
      GZ_PARTITION: relay
      GZ_IP: 10.42.0.101
      GZ_RELAY: 10.42.255.1                  # the gazebo container
      PX4_GZ_STANDALONE: "1"
      PX4_SYS_AUTOSTART: "4010"
      PX4_SIM_MODEL: gz_x500_mono_cam
      PX4_GZ_MODEL_POSE: "268.08,-128.22,3.86,0,0,-0.7"
      PX4_UXRCE_DDS_NS: ""                   # D10
      PX4_PARAM_UXRCE_DDS_AG_IP: "170681603" # 10.44.101.3 as int32
      COMPANION_IP: 10.44.101.3              # read by the mounted px4-rc.mavlink
    command: px4 -i 100                      # sysid 101 (Plan A D1)

  companion:
    image: sagely/companion:jazzy
    networks: {pod: {ipv4_address: 10.44.101.3}}
    environment: {UAV_ID: drone_101, SYSID: "101", GCS_HOST: envoy, GCS_PORT: "5760"}

  envoy:
    image: envoyproxy/envoy:v1.40.2
    networks:
      pod:       {ipv4_address: 10.44.101.4}
      swarm_net: {ipv4_address: 10.43.0.101, aliases: [drone_101]}

  opa:
    image: openpolicyagent/opa:<pinned>-envoy-static   # -static: the only OPA image for arm64
    networks: {pod: {ipv4_address: 10.44.101.5}}

  detector:
    image: sagely/svc-detector:0.1
    networks: {pod: {ipv4_address: 10.44.101.11}}
    cap_drop: [ALL]
```

The MAVLink override for the airframe is three lines. PX4 sends its GCS link
to the onboard router in the companion:

```sh
# /opt/sagely/rc/px4-rc.mavlink, with /opt/sagely/rc first in PATH
mavlink start -x -u 14550 -o 14550 -t "$COMPANION_IP" -r 4000000
mavlink stream -r 50 -s LOCAL_POSITION_NED -u 14550   # add streams as needed
```

Address plan (replaces N3; pick ranges that are free in your lab):

| Network | Subnet | Addresses |
|---|---|---|
| `sim_net` | 10.42.0.0/16 | airframe *n*: `10.42.0.n`, gazebo: `10.42.255.1` |
| `swarm_net` | 10.43.0.0/16 | Envoy of drone *n*: `10.43.0.n` (alias `drone_<n>`), ground: `10.43.255.x` |
| pod net of drone *n* | 10.44.*n*.0/24 | `.2` airframe, `.3` companion, `.4` Envoy, `.5` OPA, `.11+` services |

With *n* from 1 to 239 this also fits the sysid range.

## 5. Deploying a service on a drone

### 5.1 What the YOLOv8 repo does

One container on the host network with X11 and a GPU. tmuxinator starts six
panes: the XRCE agent, PX4 with `x500_depth`, a `ros_gz_bridge` that maps the
camera topic to `/camera`, `uav_camera_det.py` (YOLOv8m with `cv2.imshow`), a
moving car, and a keyboard controller (MAVSDK).

SAGELY already has copies of three parts: `src/on_device_inference/uav_camera_det.py`,
`src/keyboard_controller/`, and the world. In the design of section 4 the
panes land in different places:

| Their pane | Here |
|---|---|
| XRCE agent | `companion` |
| PX4 | `airframe` |
| camera bridge | `airframe` (it stands for the camera hardware) |
| YOLO node | service container `detector` |
| moving car | a script next to the Gazebo container |
| keyboard control | ground tool, through the central router (Plan A 5.5) |

### 5.2 Service contract

**D11. A service is an image plus a manifest. Adding one is a data change.**

Rules for a service container:
1. It attaches only to the pod net, with a fixed address.
2. It uses ROS 2 with default settings. It sees only its own drone (D10).
3. All HTTP out goes to `http://envoy:10000`. It holds no token and no key.
4. It reads `UAV_ID` and `GROUP_ID` from the environment.
5. It needs no internet at run time. Models and weights are in the image.
6. It runs with `cap_drop: [ALL]`. Then its pod address identifies it well
   enough for policy.

Manifest, `swarm_simulation/services/detector/service.yml`:

```yaml
name: detector
image: sagely/svc-detector:0.1
ros:
  subscribe: [/camera]
  publish:   [/detections]
egress:
  - {method: POST, path: /detections, to: edge}
ingress: []            # nobody calls this service from outside
resources: {cpus: 2, gpu: optional}
```

The generator adds the compose service and writes OPA data for the drone:

```json
{"pod": {"services": {"10.44.101.11": "detector", "10.44.101.12": "client"}},
 "service_perms": {"detector": [{"method": "POST", "path": "^/detections$"}]}}
```

Envoy's `ext_authz` request already contains the source address. The drone
policy maps the address to the service name and checks `service_perms`. So a
new service needs no Envoy change for outgoing calls. An incoming route
(`/svc/<name>/...`) does need an Envoy change. Add that when a service needs it.

### 5.3 Camera path and its cost

```
gazebo --gz-transport, sim_net--> camera bridge --ROS 2 /camera, pod net--> detector
detector --HTTP--> envoy --OPA, token--> edge /detections
```

Bridge command in the airframe, for sysid 101 (instance 100):

```sh
ros2 run ros_gz_bridge parameter_bridge \
  /world/default/model/x500_mono_cam_100/link/camera_link/sensor/imager/image@sensor_msgs/msg/Image[gz.msgs.Image \
  --ros-args -r /world/default/model/x500_mono_cam_100/link/camera_link/sensor/imager/image:=/camera
```

Raw frames are large:

| Camera | Raw data per drone |
|---|---|
| `x500_depth` RGB, 1920×1080 at 30 Hz (YOLOv8 repo) | 187 MB/s |
| `x500_mono_cam`, 1280×960 at 30 Hz | 111 MB/s (885 Mbit/s) |
| 640×480 at 10 Hz | 9.2 MB/s (74 Mbit/s) |
| 320×240 at 10 Hz | 2.3 MB/s (18 Mbit/s) |

- One drone on one host works with the stock model. Several drones, or
  several hosts, do not.
- Add a SAGELY model variant with a small camera (for example 640×480 at
  10 Hz) to `swarm_simulation/sim/models/`.
- Later option: encode H.264 on the simulation side. PX4's `GstCameraSystem`
  plugin does this, but it streams only the first camera it finds, so it needs
  a change for many drones.
- Gazebo renders camera images on the server, so the sim host needs a GPU
  with OpenGL 3.3 or newer. It does not have to be NVIDIA (11.1). Start the
  server with `gz sim -s -r --headless-rendering`.

### 5.4 Changes to `uav_camera_det.py`

| Now | As a service |
|---|---|
| `cv2.imshow` (`:55`) needs a display | publish `/detections`; no window |
| `YOLO("yolov8m.pt")` (`:16`) downloads weights at first start | put the weights in the image; use the nano model on CPU |
| subscription queue of 10 (`:33`) | queue of 1, drop frames while the model is busy |
| results stay local | `POST /detections` to the edge through Envoy |

Two license points to check:
- Ultralytics is AGPL-3.0, and this repo is Apache-2.0. Keep the detector in
  its own image and list it in `THIRD_PARTY_LICENSES.md`. Or use ONNX Runtime
  with an Apache-licensed model, as the edge application already does.
- The YOLOv8 repo has no license file, and files copied from it are in this
  repo.

### 5.5 Deploy flow

```
swarmctl deploy detector --group 0
 1. registry: add "detector" to the services of each drone in group 0
 2. generator: render the compose service and the OPA data for these drones
 3. per drone: docker compose -p drone_<n> up -d detector   (only this container starts)
 4. policy push: new drone data and service_perms (Plan A transfer, Plan B bundle)
 5. edge: the identity bundle now lists the service for these drones
```

`swarmctl` is a thin script around the generator and `docker compose`.

## 6. Ground control station

Plan A stays: address by sysid, onboard and central `mavlink-routerd`, policy
agent as component 191, FTP plus activate command.

**D12. The ground segment is its own compose project.** It holds
`gcs_router`, `registry` (if you accept the change in 2.3), `gcs_bridge`
(`gcs.py`) and `policy_push`. QGroundControl runs on the operator's machine
and connects to the ground host.

MAVLink path for one drone:

```
PX4 (airframe) --UDP, pod net--> mavlink-routerd (companion) --TCP--> envoy
   --TCP, swarm_net--> gcs_router --> QGC, gcs_bridge, policy_push
policy agent (101, 191) <--UDP, localhost--> mavlink-routerd (companion)
```

What changes against Plan A:
1. PX4 is not in the router's container. Use the `px4-rc.mavlink` override
   from section 4.2. The onboard router listens on `0.0.0.0:14550` in the
   companion.
2. The onboard router connects to `envoy:5760`, not to the central router
   directly. `GCS_HOST=envoy` in the companion.
3. For S6, in this order:
   - now: services cannot reach `swarm_net` (D9);
   - step 6: Envoy on the drone opens mutual TLS to an Envoy in front of
     `gcs_router`. The ground side then knows which drone a connection belongs
     to, and can give each drone its own router endpoint with
     `AllowSrcSysIn = <sysid>` (Plan A section 7, step 3);
   - with PX4 v1.18: MAVLink signing with one key per drone.

## 7. Authentication, plane by plane

| Plane | Link | Who proves what | Mechanism | When |
|---|---|---|---|---|
| Simulation | Gazebo ↔ PX4, camera | nobody | separate internal network. gz-transport has only an optional shared user name and password (`GZ_TRANSPORT_USERNAME`, `GZ_TRANSPORT_PASSWORD`). | step 1 |
| In-drone | agent ↔ ROS 2 nodes | nobody (S7) | one bridge per drone; vetted, pinned images. Later: SROS 2 permissions per service. | step 1, research later |
| In-drone | policy agent → OPA | only the agent may write | Unix socket (S5) | step 2 |
| Uplink, HTTP | drone → edge | the drone | access token (ES256, 15 min) from the registry; Envoy adds it; Istio and OPA check it (Plan B) | step 4 |
| Uplink, HTTP | caller → drone | the caller | Envoy `jwt_authn` with the registry's JWKS, then OPA | step 4 |
| Uplink, MAVLink | drone ↔ ground | both ends | mutual TLS between the two Envoys; later MAVLink signing | step 6 |
| Policy content | coordinator → OPA | the coordinator | signed bundles, checked by OPA (Plan B phase 5) | step 5 |
| Join | new drone → registry | the drone | one-time join token, then its own ES256 key (Plan B) | step 4 |
| Deployment | operator → hosts | the operator | SSH for Docker contexts; images pinned by digest | step 3 |

Chain of trust for one drone:

```
operator --join token (1 h, one use)--> identity agent in the companion
identity agent: creates the key pair, registers the public key
registry --access token (15 min)--> token file --> Envoy adds it to outgoing calls
services: no key, no token
```

Notes:
- The private key stays in the companion. Envoy reads only the short-lived
  token from a shared volume.
- For mutual TLS the drone needs a certificate. The registry can sign one for
  the same key at registration, with the SPIFFE ID as the URI name. SPIRE can
  take this over later, as Plan B already says.
- S7 is a real gap. Three options: accept it and state it as an assumption;
  use SROS 2 (the XRCE agent then needs a security-enabled participant
  profile); or reduce the bridged topics in PX4's `dds_topics.yaml`. I suggest
  the first now, and the second as a research item.

## 8. Several physical machines

### 8.1 Networks

**D13. Use Docker overlay networks. Keep one compose project per drone.**

Swarm mode is needed only to create the networks. No swarm services are used.

```sh
# once, on the ground or sim host (the manager)
docker swarm init --advertise-addr <LAN address>
docker network create -d overlay --attachable --internal --subnet 10.42.0.0/16 sim_net
docker network create -d overlay --attachable --subnet 10.43.0.0/16 swarm_net

# once, on every other host
docker swarm join --token <token> <manager LAN address>:2377
```

- Open between the hosts: 2377/tcp, 7946/tcp and udp, 4789/udp.
- `--opt encrypted` on `swarm_net` adds IPsec, at some cost in speed.
- Container names resolve on all hosts. So `gcs_router`, `gazebo` and
  `drone_101` work everywhere, and Plan A's `getent hosts` step is unchanged.
- The pod nets stay local bridges on the drone's host.

Why overlay and not routed bridges: gz-transport opens random TCP ports in
both directions, so every container needs an address that the others can reach
without NAT. Docker's bridge networks filter unpublished ports from other
hosts, and you would need routes and firewall exceptions on every host. An
overlay gives this with two commands. PX4 says that standalone mode across
machines, even over a VPN, is supported.

### 8.2 Generator and deployment

Add a host list and a placement to `input_config.yml`:

```yaml
hosts:
  ws1:   {docker: "unix:///var/run/docker.sock", roles: [sim, ground]}
  hostB: {docker: "ssh://aaltosea@hostB"}
  hostC: {docker: "ssh://aaltosea@hostC"}
drones:
  - {id: 101, host: ws1,   group: "0", services: [client, detector]}
  - {id: 102, host: hostB, group: "1", services: [client]}
  - {id: 103, host: hostC, group: "0", services: [client]}
```

- The generator still writes one compose file per drone. It also writes one
  for `sim` (Gazebo) and one for `ground`.
- Deploy with the Docker endpoint of the drone's host:
  `DOCKER_HOST=ssh://aaltosea@hostB docker compose -p drone_102 -f docker-compose-drone_102.yml up -d`.
- Bind mounts point to paths on the remote host, so today's mounts of
  `envoy_config/`, `tmuxinator_config/` and `policy/` would break. Put these
  files into the compose file as inline configs (`configs: <name>: content:`).
  The compose file is then complete on its own.
- Pull images from a registry: Docker Hub as today, or a local registry on
  the ground host.
- This also replaces the six hand-edited places of I1 with one input file,
  until the registry takes over.

### 8.3 Things that will bite

1. **Compose on a worker.** Compose can report that an overlay network "could
   not be found" until a container on that host uses it (docker/compose
   issues 10588 and 11387). Declare the networks with `external: true` and
   `driver: overlay`, and keep one small anchor container per host attached to
   both networks.
2. **No multicast on overlays** (libnetwork issue 552 is still open). Gazebo
   discovery then needs `GZ_RELAY` and `GZ_IP` in every process that talks
   gz-transport: PX4, the camera bridge, and any `gz topic` command. The
   current `px4_command` already sets both.
3. **Static addresses on an overlay** need a network with its own subnet, as
   above *(check on two hosts first)*. If it does not work, use names and
   resolve them at start.
4. **The sensor loop crosses the LAN.** Gazebo sends IMU data at 250 Hz to
   PX4 and gets motor commands back. Use wired links, and never put netem on
   `sim_net`.
5. **Two clocks.** PX4 follows the Gazebo clock. The companion uses wall time.
   If the sim host cannot hold real-time factor 1.0, flight slows down but HTTP
   timers do not. Log the factor with every experiment
   (`gz topic -e -t /world/default/stats`).
6. **Camera bandwidth** (section 5.3) is the first limit you will hit.
7. **The edge must be reachable from other hosts.** Today the address is the
   minikube IP `192.168.49.2` (`client_config.yaml:4`), which exists on one
   host only. `infrastructure/kind-config.yaml` maps no ports. Expose the Istio
   gateway on the edge host's LAN address and pass it as `EDGE_URL` (fixes N2).
8. **Time.** Run chrony on all hosts, for tokens and for latency numbers.
9. **ARM hosts.** If some hosts are ARM boards, build the companion and
   service images for both architectures (`docker buildx`). OPA has arm64
   only in its `-static` images. Check the Jetson kernel first (N5, 11.1).

### 8.4 Alternative: PX4 next to Gazebo

You can place every `airframe_<n>` on the sim host. Then gz-transport never
leaves that host. What crosses the LAN is MAVLink, uXRCE-DDS and the camera:
the same links that a real companion has to a real flight controller. PX4
finds a remote agent through `PX4_PARAM_UXRCE_DDS_AG_IP`.

The cost: the pod net must then span two hosts, which needs one more overlay
per drone or a shared one. Choose this if the other hosts are small boards
that should not run PX4, or as a step toward hardware in the loop. With
Jetson companions this is now the default (D14, section 11.1). D14 takes the
first option: only a small link network per drone spans the two hosts, and
the pod net stays local.

## 9. Work order

| Step | What | Fixes | Done when |
|---|---|---|---|
| 0 | Pin versions (D7). Build `airframe` and `companion` images. Run Gazebo from the airframe image. Put world and models in the repo. | R1, R3, R4, R5 | One drone on one host passes preflight, arms and takes off from QGC. `ros2 topic hz /fmu/out/vehicle_status` shows data. |
| 1 | Drone unit (D8–D10): three networks, new generator, address plan, onboard and central routers, minimal agent (Plan A phase 1). | G1–G6, N3, N4, S4, S6 (part) | Four drones on one host. QGC shows four vehicles. No published ports per drone. `ros2 topic list` in drone 101 shows only its own topics. The client reaches the edge only through Envoy. |
| 2 | First service (D11): camera bridge, detector, manifest, OPA on a Unix socket. | S5, S4 | Detections of the car in the world arrive at the edge. From the detector container, a direct call to the edge fails, and so does a `PUT` to OPA. |
| 3 | Several hosts (D13): overlays, host list, remote deploy. | N2 | Two hosts with two drones each fly in one world. The real-time factor is logged and stays above 0.9. |
| 4 | Identity: Plan B phases 1–3, with allocation at join-token time. Envoy checks and adds tokens. | I1–I4, S2 | Plan B's criteria. One command adds a fifth drone on any host. |
| 5 | Reliable transfer and policy integrity: Plan A phase 2, Plan B phases 4–5. | G2, S1, S3 | The criteria of both plans. |
| 6 | Hardening: mutual TLS for the MAVLink tunnel, router endpoint per drone, MAVLink signing after PX4 v1.18. | S6 | A rogue pymavlink script in the companion of drone A cannot arm drone B. |

- Plan A phase 0 can run before step 0 on the current image, if you need the
  policy push for a demo.
- After step 1, steps 2, 3 and the transfer part of step 5 do not depend on
  each other.
- Keep the current image tag as a frozen baseline if the ICWS numbers must
  stay reproducible. The new path changes the latency numbers.

## 10. Open questions

Answered: questions 1–4 and 6 (section 11). Question 5 is still open.

1. Which hosts will you use? x86 only, or ARM boards as well? Does the sim
   host have a GPU? This decides the camera settings and section 8.4.
2. PX4 v1.17.0 now (my suggestion), or v1.18 as soon as it is released? v1.18
   brings MAVLink signing.
3. Registry at the ground or in the edge cluster (section 2.3)?
4. Do drones call services on other drones? If not, incoming routes and
   `data.uavs` on the drones can wait (also open in Plan B).
5. Is the trust assumption for S7 acceptable for the next paper, or is
   per-service access control inside the drone part of the research?
6. Which detector, given the AGPL license of Ultralytics?

## 11. Answers to the open questions (2026-11-29)

Your answers to questions 1–4 and 6 lead to decisions D14–D18 below. Two new
findings are added (R6, N5). I checked the new facts upstream on 2026-11-29.
Nothing was run.

### 11.1 Hosts and GPUs

**Gazebo does not need an NVIDIA GPU.** It needs a GPU only to render camera
images (and other rendering sensors, such as depth cameras), and for the GUI
on the machine that shows it. Physics and the IMU, GPS, barometer and
magnetometer run on the CPU. Rendering uses OGRE 2 through OpenGL 3.3 or
newer, or EGL when headless. Any vendor works if its driver works: AMD and
Intel through Mesa, or NVIDIA.

| Machine | As the Gazebo host | Best use |
|---|---|---|
| This workstation (Ryzen 7 255, Radeon 780M) | yes, once the GPU driver loads (below) | Gazebo and all airframes |
| Jetson AGX Orin (64 GB board: 12 cores, 275 TOPS) | possible: Gazebo Harmonic has arm64 packages. GPU rendering in a container on L4T is untested *(check)* | companions of several drones, or the edge node |
| Jetson Orin Nano Super (8 GB, 6 cores, 67 TOPS) | no: 8 GB shared by Gazebo, several PX4 and rendering | the companion of one drone |

The workstation GPU is not usable yet. There is no `/dev/dri`, because the
`amdgpu` driver is not loaded on kernel 5.15.0-179, which is older than this
GPU. The HWE kernel (`linux-generic-hwe-22.04`, 6.8) is available but not
installed. The firmware (`gc_11_0_*`) and Mesa 23.2.1 are present. So the HWE
kernel should be enough *(check after a reboot: `ls /dev/dri`,
`glxinfo -B`)*. Without a GPU, Mesa's software renderer can draw one or two
small cameras, slowly *(check)*.

**D14. Gazebo and the airframes on x86, companions on Jetsons.**

A Jetson is a typical drone companion computer, so this is the realistic
split. It makes section 8.4 the default when Jetsons take part. It refines D8:

| Container | Runs on | Networks | Change against D8 |
|---|---|---|---|
| `airframe_<n>` | sim host | `sim_net`, `link_<n>` | PX4 only; no longer on the pod net |
| `camera_<n>` | companion host | `sim_net`, pod | the camera bridge moves out of the airframe |
| `companion_<n>` | companion host | `link_<n>`, pod | also ends the link to PX4 |
| `envoy_<n>`, `opa_<n>`, services | companion host | as in D8 | none |

- `link_<n>` stands for the cable between the flight controller and the
  companion. It carries MAVLink and uXRCE-DDS, both unicast UDP. It is a local
  bridge when both ends are on one host, and an internal overlay when they are
  not. Subnet `10.45.n.0/24`: `.2` airframe, `.3` companion.
- Services can no longer send MAVLink or XRCE packets to PX4 directly.
- Camera frames cross the LAN as gz-transport, which uses TCP. ROS 2 stays on
  the Jetson's local pod bridge, so DDS never needs multicast on an overlay.
- The same layout works on one host. Only the placement and the driver of
  `link_<n>` change.
- Camera traffic (5.3) now loads the sim host's network link. At 640×480 and
  10 Hz (74 Mbit/s per drone), 1 Gbit/s carries about ten remote cameras. The
  scenario `plan` step checks this.

Jetson notes:
- **OS.** JetPack 6 is Ubuntu 22.04 (L4T r36). JetPack 7 is Ubuntu 24.04
  (L4T r38), and JetPack 7.2 supports both Orin boards. The containers are
  Ubuntu 24.04 with Jazzy either way. On JetPack 6, build on an L4T base with
  Ubuntu 24.04 (jetson-containers has such images for JetPack 6 and 7)
  *(check `cat /etc/nv_tegra_release` on both boards)*.
- **Images.** Everything that runs on a Jetson must also exist for
  `linux/arm64`. The current drone image (`secassured_poc`) is amd64 only.
  `ros:jazzy`, Envoy 1.40 and Gazebo Harmonic have arm64 builds. OPA has arm64
  only in its `-static` images. The repo uses `latest-envoy`
  (`docker-compose-per-drone.j2:29` and the ICWS compose files) and
  `latest-istio` (`opa_controller.yml:157`), which will not run there.
- **N5. The Jetson kernel may lack netem and IPsec.** In the L4T r36.4.4
  kernel config (`arch/arm64/configs/defconfig` in OE4T's mirror of NVIDIA's
  kernel), `VXLAN`, `VETH`, `BRIDGE_NETFILTER` and `NF_TABLES` are modules, so
  overlays should work. `NET_SCH_NETEM`, `INET_ESP` and `XFRM_USER` are not
  set. Then `tc ... netem` fails on the board, and so does an overlay with
  `--opt encrypted` *(check on each board:
  `zcat /proc/config.gz | grep -E 'NETEM|INET_ESP|XFRM_USER|VXLAN'`)*. If they
  are missing: shape links on the x86 hosts (scenario template, section 8),
  keep `swarm_net` unencrypted until mutual TLS (step 6), or build the
  modules.
- **Detector speed** (Ultralytics Jetson benchmarks, YOLO26, ms per image):

  | Model and runtime | Orin Nano Super | AGX Orin 64 GB |
  |---|---|---|
  | n, TensorRT FP16 | 4.57 | 2.62 |
  | n, TensorRT INT8 | 3.80 | 2.30 |
  | s, TensorRT FP16 | 7.17 | 3.76 |
  | n, PyTorch | 15.6 | 11.58 |
  | m, PyTorch | 44.4 | 19.4 |

  At 10 Hz a frame has 100 ms. With TensorRT, n or s uses less than a tenth
  of that on both boards.

### 11.2 PX4 v1.17.0 and the other parts

What I checked, pair by pair:

| Pair | Result | Source |
|---|---|---|
| PX4 v1.17.0 ↔ px4_msgs `release/1.17` | match: all 236 message files are identical | both `msg/` trees |
| PX4 v1.17.0 ↔ px4_msgs `main` | no match: 76 files differ, 12 exist only in PX4, 49 only in px4_msgs. `Dockerfile:67` clones `main` today. | same |
| PX4 v1.17.0 ↔ Gazebo Harmonic | supported. PX4 needs gz-sim ≥ 8. Its bridge builds against gz-transport 13, 14 or 15; `GZ_DISTRO=harmonic` selects 13. | PX4 CMake, `px4-rc.gzsim` |
| ROS 2 Jazzy ↔ Gazebo Harmonic | the recommended pair; `ros-jazzy-ros-gz-*` exists for amd64 and arm64 | Gazebo docs, ROS apt index |
| XRCE agent v2.4.3 ↔ PX4 v1.17.0 | the version the PX4 docs pin; v3.x is not tested with PX4 | PX4 docs |
| XRCE agent v2.4.3 ↔ ROS 2 Jazzy | same DDS line: Fast DDS 2.14.x and Fast CDR 2.2.x in both | agent superbuild; Jazzy `ros2.repos` |
| Envoy 1.40.2 ↔ Istio 1.32 | Istio 1.32 is built on Envoy `release/v1.40`, the same line as on the drones | Istio docs |
| OPA 1.22.2 images | `-envoy`, `-istio`: amd64 only. `-envoy-static`, `-istio-static`: amd64 and arm64 | Docker Hub manifests |
| Istio ↔ Kubernetes | 1.32: 1.33–1.37, support to about June 2027. 1.31: 1.32–1.37. 1.25 (in `deploy_istio.sh`): 1.29–1.32, ended 2025-09-30 | istio.io support data |
| Cilium ↔ Kubernetes | 1.18 (cPouta-to-k3s): 1.30–1.33. 1.20.5 (latest): 1.33–1.36 | Cilium docs |
| Kubernetes | 1.33 ended 2026-06-28; 1.34 has ended; 1.35 until 2027-02-28; 1.36 until 2027-06-28; 1.37 until 2027-10-28 | kubernetes.io release data |
| MAVSDK-Python | pinned `<4` in `pyproject.toml`; 4.1.0 is out. Keep the pin until step 0 passes. | PyPI |

**R6. The cluster side is not pinned, and parts of it are end-of-life.**
- `infrastructure/deploy_istio.sh:1-2` downloads the newest Istio, then runs
  `cd istio-1.25.0 || exit`. The newest is 1.32.0 today, so on a fresh
  machine the script stops at line 2. Pin the download:
  `curl -L https://istio.io/downloadIstio | ISTIO_VERSION="$ISTIO_VERSION" sh -`,
  then `cd "istio-$ISTIO_VERSION"`.
- Istio 1.25 reached end-of-life on 2025-09-30. It supports Kubernetes
  1.29–1.32 only.
- cPouta-to-k3s pins k3s `v1.33.0+k3s1` (`input.yml:50`). Kubernetes 1.33
  ended on 2026-06-28 (last patch 1.33.13), and Cilium 1.18 stops at 1.33.

**D15. One lock for all parts, tested on both architectures.**
1. Move `versions.env` (D7) to the repo root, because `infrastructure/` and
   the scenario runner read it too, and add the cluster side. Kubernetes 1.36
   is the newest version that both Istio 1.32 and Cilium 1.20 support. It is
   supported until 2027-06-28.

   ```sh
   # versions.env (sketch)
   ROS_DISTRO=jazzy
   GZ_DISTRO=harmonic
   PX4_VERSION=v1.17.0
   PX4_MSGS_REF=release/1.17
   XRCE_AGENT_VERSION=v2.4.3
   ENVOY_IMAGE=envoyproxy/envoy:v1.40.2
   OPA_ENVOY_IMAGE=openpolicyagent/opa:1.22.2-envoy-static
   OPA_ISTIO_IMAGE=openpolicyagent/opa:1.22.2-istio-static
   K3S_VERSION=v1.36.6+k3s1
   CILIUM_VERSION=1.20.5
   ISTIO_VERSION=1.32.0    # take the newest 1.32 patch when you pin
   ```
2. Edge and cloud use the same k3s, Cilium and Istio. A comparison between
   them then measures place and network, not software.
3. Run the D7 smoke test on amd64 and on one Jetson.
4. Move to PX4 v1.18 when it is stable (MAVLink signing). Check table 3.4
   again then.

### 11.3 Registry next to the GCS

I agree. Section 2.3 already suggested it.

**D16. The registry runs in the ground compose project, next to the GCS. It
signs; others may serve.**

Why:
- Drone boot, sysid allocation and MAVLink addressing do not depend on
  Kubernetes, or on the edge being reachable.
- The ground is the operator's trust anchor. The signing key stays on the
  ground host.

It needs its SQLite file on a volume with a backup, TLS, and an address on
`swarm_net` (`10.43.255.x`).

The JWKS is public, and the identity and policy bundles are signed (Plan B
phase 5). So any server may hand out copies:

| Consumer | How it gets the JWKS and the identity bundle |
|---|---|
| Drones (LAN) | pull from the registry over `swarm_net` |
| Edge cluster (LAN) | Istio `RequestAuthentication` with `jwksUri` pointing to the registry; edge OPAs pull the bundle |
| Cloud on cPouta | cannot reach the lab LAN (NAT), so push instead: inline JWKS (the `jwks` field of `RequestAuthentication`), and the signed bundle from a place the cloud can reach (object storage, or the runner pushes it) |

- Set `persist: true` on every OPA bundle (with `persistence_directory`). An
  OPA that restarts while the registry is down then starts with the last good
  bundle.
- When the ground host is down, no drone can join and no token is renewed.
  Running drones keep working until their tokens expire (15 min). A real
  ground outage looks the same, so this is worth measuring.
- `registry.place: ground | edge` becomes a scenario parameter.

### 11.4 Drone-to-drone calls

**D17. A call from drone A to drone B passes both Envoys and is checked on
both sides.**

```
service on A:  GET http://envoy:10000/peer/drone_102/detector/latest
Envoy A  -> OPA A: may this service call peers?            (egress rules)
         adds A's token for the audience sagely-uav
         --swarm_net--> drone_102:10001
Envoy B  -> jwt_authn: is the token valid?                  (registry JWKS, audience sagely-uav)
         -> OPA B: may A's group call detector /latest?     (exposed paths, callers)
         --pod net--> detector on B: GET /latest
```

1. **Addressing by path**, so services need no DNS:
   `/peer/<uav_id>/<service>/<path>`. Envoy A routes each peer to a cluster
   `peer_<uav_id>` (`drone_<n>:10001`) and rewrites the path to
   `/svc/<service>/<path>`. The identity agent writes the peer clusters from
   the registry's `/watch` stream into a file for Envoy's file-based CDS, and
   replaces the file with `mv` (Envoy reloads only on a move).
2. **Separate tokens.** The identity agent fetches a second token with
   `aud: sagely-uav`. An edge token (`sagely-edge`) then fails at a drone, and
   the other way round (2.3).
3. **Checks at B.** `jwt_authn` uses the registry's JWKS as a local file
   (refreshed by the identity agent) and `payload_in_metadata`, so OPA sees
   the verified claims. OPA B reads `data.uavs` (group, roles) from the
   identity bundle.
4. **Who may call** is set per group, not per service. The manifest's
   `ingress` lists only the exposed paths, for example
   `- {method: GET, path: ^/latest$}`. The scenario (or the operator) sets
   `callers: [same, relay]` on a group. OPA B allows a call when the path is
   exposed and the caller's group is in `callers`.
5. **Later: mutual TLS between Envoys.** The registry signs a certificate
   with the URI `spiffe://sagely/uav/<uav_id>`. Envoy gives OPA the peer's ID
   (`attributes.source.principal`), and OPA requires it to match the token's
   `sub`. A stolen token then fails from any other drone.

Uses: leader election in a group (this can replace the per-drone etcd,
`tmuxinator.j2:18`), sharing detections, handing over a task. Research
questions: group-scoped policy; what happens while a policy update is half
done (some drones old, some new); the cost of two checks per call. The
scenario template measures `peer_call_rtt`.

### 11.5 Pluggable detectors

**D18. Services have contracts and variants. Plugging one in or out is a
data change.** This replaces the manifest of 5.2.

1. A **contract** fixes the interface, not the model. `detector/v1`:
   subscribe `/camera` (`sensor_msgs/Image`), publish `/detections`
   (`vision_msgs/Detection2DArray`), parameters `rate_hz` and `threshold`,
   health at `GET /healthz`. Any detector that keeps the contract can replace
   another.
2. The manifest lists **variants**. Each host in the site file has a
   `profile`. The generator takes the first variant that matches the host of
   the drone's companion:

   ```yaml
   name: detector
   contract: detector/v1
   egress:  [{method: POST, path: ^/detections$, to: target}]   # target: the group's send_to
   ingress: [{method: GET, path: ^/latest$}]                     # who may call: the group's callers (D17)
   variants:
     - {match: {profile: agx-orin},  image: sagely/svc-detector:0.2-l4t, model: yolo-s, runtime: tensorrt-fp16}
     - {match: {profile: orin-nano}, image: sagely/svc-detector:0.2-l4t, model: yolo-n, runtime: tensorrt-fp16}
     - {match: {arch: amd64},        image: sagely/svc-detector:0.2-cpu, model: yolo-n, runtime: onnxruntime}
   ```
3. **Plug in and out:** `swarmctl deploy detector --group survey` and
   `swarmctl remove detector --group survey`. Each updates the registry,
   starts or stops one container per drone, and pushes the OPA data
   (`service_perms`, exposed paths).
4. **TensorRT engines** depend on the TensorRT version and the GPU. Ship ONNX
   in the image. Build the engine at first start on the board, and keep it in
   a volume named after the model, the TensorRT version and the profile.
5. **License** (question 6). Keep AGPL-3.0 detectors (Ultralytics) in their
   own images. A model under a permissive license, for example YOLOX
   (Apache-2.0), fits the same contract.

### 11.6 Changes to the work order

- Step 0 also builds arm64 images and runs the smoke test on one Jetson
  (D15).
- Step 2 adds contracts and variants (D18).
- Step 3 uses the D14 layout with at least one Jetson. Check N5 first.
- Drone-to-drone calls (D17) come after step 4, which brings the tokens.
- The scenario template ([20261129-scenario-template.md](20261129-scenario-template.md))
  can start now. Its first step needs no Docker.

Question 5 (S7, trust inside the drone) is still open.
