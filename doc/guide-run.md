# Run guide: Gazebo on the GPU machine, the GCS services, the drone machines, and the app on the cloud

## 1. The machines

| Name | Machine | Runs |
|---|---|---|
| `gpu1` | the GPU machine | Gazebo only, in a container |
| `ground1` | the GCS machine | the GCS services: `uplink`, `gcs_router`, `gcs` |
| `ws1` | this workstation | the drones (3 now, up to 8). You also run `swarmctl` and `kubectl` here. |
| cloud | k3s on cPouta | the object classification app, behind Traefik on port 80 |

```
 gpu1 (GPU machine)         ws1 (drone machine)               ground1 (GCS machine)         cloud
 +--------------+  sim_net  +--------------------+  swarm_net  +--------------------+      +-----------+
 | gazebo       |<--------->| drone_101 .. 103   |<----------->| ground: uplink,    |----->| Traefik   |
 | 10.42.255.1  |           | PX4 at 10.42.0.n   |             | gcs_router, gcs    |  :80 | the app   |
 +--------------+           | Envoy at 10.43.0.n |             | at 10.43.255.1     |      +-----------+
                            +--------------------+             +--------------------+
```

- **Simulation:** Gazebo and each drone's PX4 talk on `sim_net`.
- **Data flow:** the drones' services talk to the GCS on `swarm_net`. Only
  the GCS's `uplink` talks to the cloud.
- Both networks are Docker swarm overlays. Each machine joins one Docker
  swarm, and `ws1` is its manager. An overlay carries its 10.42 or 10.43
  addresses inside UDP, between the machines' own addresses.

Why overlays: ws1 also runs a k3s server with Cilium. Its pods use 10.43.x,
like `swarm_net`, and Cilium watches ws1's wired card. On an overlay, the
drones' addresses never reach that card. Overlays also need no switch
settings, and a new drone machine only joins the swarm.

## 2. The site file, in plain words

`experiments/sites/lab-3pc.yml` lists the machines, and the job of each:

```
hosts:
  gpu1:    roles: [gazebo]                             # runs the simulator
  ground1: roles: [ground]                             # runs the GCS services
  ws1:     roles: [airframes, companions], max_drones: 8   # runs drones
network:
  manager: ws1                                         # starts the Docker swarm
  sim_net, swarm_net: overlays
ground: {host: ground1}
```

- A name means one physical machine. `roles` says its job in this site.
- `airframes`: the drones' PX4 (the simulated flight controller).
  `companions`: the drones' own services (client, etcd, Envoy, OPA). A drone
  machine has both: today one drone is one compose project on one machine.
- `max_drones`: the most drones that this machine runs. It is not how many
  fly: that is the group's `size` in the infra file
  (`experiments/infra/ground-cloud.yml`, now 3). `plan` fills the drone
  machines in file order. A machine without drones has no `max_drones`.
- `network`: you can keep it as it is.

The addresses are in `experiments/sites/lab-3pc.local.yml`, which git
ignores. It holds only `docker` (user and address) and `nic` (the wired
card) for each machine. `plan` checks that file, but does not use it yet:
you type these values in the commands below. Check both files on ws1:

    ./swarmctl check experiments/sites/lab-3pc.yml experiments/sites/lab-3pc.local.yml

## 3. More drones

- **More drones on ws1:** raise the group's `size` in
  `experiments/infra/ground-cloud.yml`, up to ws1's `max_drones` (8). One
  drone needs about 1 CPU thread and 1.5 GB of memory (an estimate, to
  check). Section 3.1 gives every step.
- **Another drone machine:** in `lab-3pc.yml`, copy the commented `drones2`
  block and remove the `#`. Put its user and address in the local file. It
  needs an x86 CPU (the drone image is amd64 only), Docker, and the swarm's
  ports (section 4). `plan` fills ws1 first, then drones2. It joins the
  swarm like gpu1 does (section 7).
- **A KVM virtual machine** is one more drone machine. It needs Docker and
  its own address on the lab network (bridged networking), so that the swarm
  can reach it. Your lab addresses are public, so check that you may use one
  more. More containers on ws1 need nothing new: start there.

### 3.1 Add a drone, step by step

Everything starts again, for three reasons:
- each drone's etcd lists all the drones, so all of them start with the new
  list;
- PX4 adds its drone's model to Gazebo when it starts, so a fresh world
  avoids old models;
- the ground reads the drone list and the MAVLink ports only when it starts.

To add drones without starting the others again, prepare spares: section
3.2.

1. Stop the drones, on ws1:

       cd ~/hong3nguyen/SAGELY/build/lab-3pc
       for d in drone_101 drone_102 drone_103; do docker compose -f drones/$d/compose.yml down; done

2. Stop Gazebo, on gpu1: `./gazebo.sh --stop`.
3. On ws1, in `experiments/infra/ground-cloud.yml`, change `size: 3` to
   `size: 4`. Then run `plan` and `generate` (section 6). `plan` prints
   `airframes ws1 (4 of max 8)`.
4. Copy the build to gpu1 and ground1 (the two `rsync` lines, section 7).
5. Start Gazebo, on gpu1 (section 8).
6. Start the ground again, on ground1, so that it reads the new list:

       cd ~/sagely-build
       docker compose -f ground/compose.yml up -d --force-recreate

7. Start the drones, on ws1. The build's `README.md` lists the new one too:

       for d in drone_101 drone_102 drone_103 drone_104; do docker compose -f drones/$d/compose.yml up -d; done

8. Check, on ground1: `curl -s localhost:8000/drones` lists drone_101 to
   drone_104, each with `"connected": true`.

The swarm and the networks need nothing new. `generate` gives the new drone
its addresses (10.42.0.104, 10.43.1.104), its MAVLink id (104) and its port
on the ground (15104).

### 3.2 Spares: drones that join later (steps J1 and J2, gcs 0.5.0 and later)

A spare is a drone that `generate` prepares but that starts later: its
folder and its MAVLink port on the ground are ready, and the swarm runs
without it. The GCS owns the groups: it admits a spare only if its group has
room and takes its model. Then the spare starts, and the others keep
running. Since J2, a spare of a client group (survey) runs the client too:
it joins the drones' etcd as a learner, a running drone promotes it, and
then its client starts. Design: `doc/20261203-design-join-and-missions.md`.
Built and tested without Docker. In Docker, only through section 3.4 so
far: on 2026-12-06, drone_105 joined the drones' etcd this way.

Once, to prepare two spares:

1. On ws1, in `experiments/infra/ground-cloud.yml`, add `spares: 2` under
   `size: 4`. `plan` prints
   `spares drone_105-106: group survey; join once the gcs admits them`, and
   `airframes ws1 (6 of max 8)`: spares need room too.
2. Run `generate` and copy the build (sections 6 and 7). The build has
   `ground/onboard/etcd.json`: the drones that start etcd, and the spares
   that join it later.
3. Start the ground again on ground1, for gcs 0.5.0, the spares' MAVLink
   ports and the uplink's new check. Envoy has not loaded that check yet
   (section 13), so check the uplink's file first, in the build folder:

       docker run --rm -v "$PWD/ground/uplink.yaml:/etc/envoy/envoy.yaml:ro" envoyproxy/envoy:v1.40.2 --mode validate -c /etc/envoy/envoy.yaml

   It should print `configuration '/etc/envoy/envoy.yaml' OK`. Then:
   `docker compose -f ground/compose.yml up -d --build --force-recreate`.
   Without `--force-recreate`, `uplink` and `gcs_router` keep their old
   files: `rsync` replaces a changed file, and a running container still
   sees the old one. The running drones keep their numbers, addresses and
   ports, so they need nothing.

Then, each time a spare joins:

4. On ground1: `curl -s -X POST localhost:8000/slots/drone_105/admit`. A
   refusal is a 409 with the reasons, e.g. `group survey is full: 6 of 6
   drones`. With `--spire` (gcs 0.7.0), a spare of a client group asks to
   join instead, and the admit answers 409: see section 3.4.
5. On ws1: `docker compose -f drones/drone_105/compose.yml up -d`. It
   appears in Gazebo, and `curl -s localhost:8000/drones/drone_105` shows it
   `connected`. The gcs commands it like the others (section 9.1).
6. Its etcd join (J2), on ground1: `curl -s localhost:8000/etcd` shows the
   join's `state` (`waiting`, `adding`, `learner`, then `voting`), the drone
   that runs it, and `why` it waits. Once it is `voting`, the spare's client
   calls: in `curl -s localhost:8000/drones/drone_105`, `client_last_seen`
   stays under 3 s. On ws1, the spare's own log:
   `docker exec drone_105 tail -n 20 /root/drone/logs/drone_105.log`.
   One spare joins at a time, and only while all the running drones are up.

`curl -s localhost:8000/slots` lists the slots, and `curl -s
localhost:8000/groups` the groups with their settings. To change a group, or
make a new one:

    curl -s -X PUT localhost:8000/groups/inspect/settings \
      -H 'Content-Type: application/json' \
      -d '{"max_drones": 3, "models": ["x500_sagely_cam"]}'

Admit a spare into it with `-d '{"group": "inspect"}'` on the admit call;
its client then starts in that group. To let a spare go: first `curl -s -X
DELETE localhost:8000/drones/drone_105` on ground1, then stop its project
on ws1. In this order, a running drone removes the spare from etcd while
the others keep their majority.

Since J1, the uplink asks `gcs_opa` about each connection to the cloud:
only the drones in its list get through. A spare that has not joined is
refused; `docker logs gcs_opa` shows the decision.

### 3.3 Identity with SPIRE (step J3, gcs 0.6.0)

With SPIRE, each drone that runs the client gets a certificate with its
name: `spiffe://sagely/uav/drone_101` (an X.509 SVID). Its calls to the
gcs's door go through its own Envoy, which adds mTLS. The door takes no
call without such a certificate, and OPA checks that the call names the
certificate's drone. A SPIRE server runs on ground1, next to the gcs. Each
drone gets one more service, `spire_agent_<n>`, like OPA and Envoy. Design:
section 4.3 of `doc/20261203-design-join-and-missions.md`. Built and tested
without Docker. In Docker, it worked for drone_105 on 2026-12-06 (section
3.4): its agent got its certificate, and its Envoy called the gcs with it.

It is opt-in: without `--spire`, nothing changes. Only the door gets mTLS;
the uploads to the cloud keep the check by address.

Once, on any machine: the drone's certificate goes only to uid 101, the
Envoy image's user. Check it:

    docker run --rm --entrypoint id envoyproxy/envoy:v1.40.2 envoy

It should print `uid=101(envoy)`. If not, tell me: the uid is set in two
places.

Then:

1. On ws1, generate with `--spire`, and copy the build (sections 6 and 7):

       ./swarmctl generate build/lab-3pc/placement.yml --images ~/sagely-images --spire

   The summary has an `identity` line. The build has `spire_tokens.sh`.
2. Stop the drones on ws1, then the ground on ground1
   (`docker compose -f ground/compose.yml down`). The clients' door address
   changes, so all start again.
3. On ground1, in the build folder, start the gcs first: its SPIRE server
   starts before it, and the gcs makes the uplink's certificate. Then check
   the uplink's file with that certificate, and start the rest:

       docker compose -f ground/compose.yml up -d --build --wait gcs
       docker run --rm -v "$PWD/ground/uplink.yaml:/etc/envoy/envoy.yaml:ro" -v ground_uplink_sds:/run/spire/uplink:ro envoyproxy/envoy:v1.40.2 --mode validate -c /etc/envoy/envoy.yaml
       docker compose -f ground/compose.yml up -d

   `curl -s localhost:8000/spire` shows the uplink's certificate:
   `minted_ago` is a number, and `error` is `null`.
4. On ws1, in the build folder, get the drones' join tokens. The script
   asks the gcs over ssh, so ws1 needs ssh to ground1:

       ./spire_tokens.sh <you>@ground1

   It prints one line per drone, and writes `drones/<drone>/spire/token`
   and `bundle.pem`. A token works once, within an hour. Keep the files:
   the agent reads the token file at every start.
5. Start the drones on ws1, as before (section 9). Each agent attests:
   `docker logs spire_agent_101` says `Node attestation was successful`.
6. Check, on ws1, from drone_101. Through its Envoy, the first call prints
   200, and the second 403: the certificate names drone_101, not drone_102.
   Straight to the door, without a certificate, curl prints 000:

       docker exec drone_101 curl -s -o /dev/null -w '%{http_code}\n' -H 'Authorization: Basic drone_101:survey' 'http://10.44.101.4:1342/get-counter?group_id=survey'
       docker exec drone_101 curl -s -o /dev/null -w '%{http_code}\n' -H 'Authorization: Basic drone_102:survey' 'http://10.44.101.4:1342/get-counter?group_id=survey'
       docker exec drone_101 curl -s -o /dev/null -w '%{http_code}\n' -H 'Authorization: Basic drone_101:survey' 'http://10.43.255.1:1342/get-counter?group_id=survey'

   On ground1, `docker logs uplink | tail` ends each `drone_door` line with
   the caller's SPIFFE ID. The build's README has the same checks.

A spare with SPIRE gets its token on ws1, `./spire_tokens.sh <you>@ground1
drone_105`, then starts. Since gcs 0.7.0, a spare of a client group then
asks to join, and you accept it: section 3.4. When a drone leaves
(`DELETE /drones/<name>`), the answer has `"spire_agent": "evicted"`: its
agent renews nothing more.

When something fails:
- A new token evicts the drone's earlier agent. Then, on ws1:
  `docker compose -f drones/<name>/compose.yml down -v`, and `up -d`.
- An agent that cannot attest says why in its log. Get a new token, then
  `down -v` and `up -d` as above.
- If a drone's Envoy restarts alone, restart its agent too:
  `docker restart spire_agent_<n>`. The agent uses the Envoy's namespaces.
- `docker compose -f ground/compose.yml down -v` deletes the SPIRE server's
  CA. Then every drone needs a new token, and `down -v`. Without `-v`, the
  server keeps its data.

### 3.4 A spare asks to join (step J4, gcs 0.7.0)

With SPIRE (section 3.3), a spare of a client group asks the gcs to join
before its PX4 starts. The gcs's policy, `ground/opa/onboard.rego`, refuses
it when:
- its address or its MAC is not in the gcs's lists;
- its name does not match `drone_` and 3 digits, or a drone has it already;
- the gcs has no such group, or the group is full, or does not take its
  model.

When all pass, you accept it, unless its group says `accept: policy`. Then
its PX4 starts, and it appears in Gazebo. It reaches the clusters, and takes
commands, only once the gcs sees it work: then it is `active`. Design:
sections 4.4 to 4.6 of `doc/20261203-design-join-and-missions.md`. Built and
tested without Docker. Run in Docker on 2026-12-06: drone_105 joined, after
one fix in `generate` (its MAC; see the failures below).

Once:

1. On ws1, the spares as in section 3.2, step 1. Generate with `--spire`,
   and copy the build, as in section 3.3, step 1. The summary has an
   `onboarding` line. The build has `ground/onboard/onboard.json`: the
   gcs's first lists, with the address and the MAC of each spare's Envoy.
   The MAC is the one that Docker gives that address: `02:42:`, then the
   address in hex. So `10.43.0.105` has `02:42:0a:2b:00:69`.
2. On ground1, if SPIRE runs already: check the uplink's file with the
   `--mode validate` line of section 3.3, step 3. Then:

       docker compose -f ground/compose.yml up -d --build --force-recreate

   If SPIRE does not run yet, do section 3.3 from step 2, with this build.
   The running drones need nothing. The gcs is a new container, so its
   database starts empty; the SPIRE server keeps its data.

Then, each time a spare joins:

3. On ws1, get its token, then start it:

       ./spire_tokens.sh <you>@ground1 drone_105
       docker compose -f drones/drone_105/compose.yml up -d

   Its first tmux window, `Onboard`, asks the gcs. Its PX4 and etcd wait, so
   Gazebo has no drone_105 yet. To see the window:
   `docker exec -it drone_105 tmux attach` (next window: Ctrl-b n; leave:
   Ctrl-b d).
4. On ground1, see its request, then accept it:

       curl -s localhost:8000/onboarding
       curl -s -X POST localhost:8000/onboarding/drone_105/accept

   The request is `pending`, with the reason `you accept this group's
   drones`. `seen` is what the ground saw: the SPIFFE ID, the address
   `10.43.0.105`, and the MAC `02:42:0a:2b:00:69`. If it is `refused`, see
   "When something fails" below.
5. Within a few seconds, the spare reads the accept. Its PX4 starts, and drone_105
   appears in Gazebo. In `curl -s localhost:8000/onboarding`, it is
   `accepted`, and `waits` says what the gcs still waits for:
   - PX4 passes its preflight checks: `ready` becomes `true`;
   - then a member promotes its etcd learner (`curl -s localhost:8000/etcd`);
   - then its client starts and calls the gcs.

   Then the gcs sets it `active`: `curl -s localhost:8000/drones/drone_105`
   shows `"stage": "active"`. `curl -s localhost:8000/events` has `asks`,
   `accepted`, `ready` and `active`; `after` is the seconds since the
   accept. Before `active`, a command to it answers 409.
6. Its uploads: before `active`, the uplink refuses its connections to the
   clusters; after, they pass. `docker logs gcs_opa` shows each decision.

To let a whole group in:

    curl -s -X POST localhost:8000/onboarding/groups/survey/accept

The group's waiting spares are decided now, and its later ones by the
policy alone. A spare that asks for another group than its plan's still
waits for you.

A new group that joins: three spares, with one group accept.

1. On ws1, in `experiments/infra/ground-cloud.yml`, add a group of spares
   only. ws1 runs 8 drones at most, so keep 1 spare in survey (4 + 1 + 3):

   ```yaml
   drones:
     survey:
       size: 4
       spares: 1
       # ... as before
     inspect:
       size: 0
       spares: 3
       model: x500_sagely_cam
       companion: with_airframe
   ```

   Without `spawn`, its drones start by their numbers, away from survey's.
   In `experiments/deployments/cloud-only.yml`, give it the client: add
   `inspect: {services: [client], send_to: cloud}` under `drones:`.
2. Plan, generate with `--spire`, and copy the build (sections 6 and 7).
   Start the ground again, as in step 2 above. The spares are drone_105
   (survey) and drone_106-108 (inspect).
3. On ground1:

       curl -s -X POST localhost:8000/onboarding/groups/inspect/accept

4. On ws1, get the three tokens, then start the three:

       ./spire_tokens.sh <you>@ground1 drone_106 drone_107 drone_108
       for n in 106 107 108; do docker compose -f drones/drone_$n/compose.yml up -d; done

   Each is accepted without you, and appears in Gazebo. They join etcd one
   at a time: watch `curl -s localhost:8000/etcd`. Once all three are
   `active`, `curl -s localhost:8000/groups/inspect` shows their leader.

Each spare has 180 s from its accept to `active`. Three that start at once
wait for each other in etcd. If the last one fails on time, start them one
by one. Or give more time, in the deployment file
(`experiments/deployments/cloud-only.yml`):

    params:
      client: {upload_hz: 1}
      gcs: {active_timeout: 300}

Then generate again, copy the build, and start the ground again (step 2).
The summary's `onboarding` line shows the time.

When something fails:
- `refused`, by `policy`: its `reasons` say which condition failed. The
  spare asks again every 30 s, so a fix lets it in. To change the gcs's
  lists: `curl -s -X PUT localhost:8000/onboarding/settings -H
  'Content-Type: application/json' -d '{"addresses": [...], "macs": [...],
  "name_pattern": "^drone_[0-9]{3}$"}'`. It replaces all three, so start
  from what `curl -s localhost:8000/onboarding` shows in `settings`.
- `MAC ... is not known`: the ground saw another MAC for that address than
  the one in the list. `seen.mac` in `/onboarding` shows it. If it is
  right, put it in the list with `PUT /onboarding/settings` (above).
- The `Onboard` window says `Connection refused` for `10.44.105.4:1342`,
  and `docker logs spire_agent_105` says `i/o timeout` for
  `10.43.255.1:8081`: the spare's Envoy cannot reach ground1, so its agent
  gets no certificate, and the request never leaves the drone. Compare its
  network with a drone's that works, on ws1:

      img=$(docker inspect -f '{{.Config.Image}}' drone_105)
      for e in envoy_105 envoy_101; do
        docker run --rm --network container:$e --entrypoint bash $img -c "timeout 5 bash -c '</dev/tcp/10.43.255.1/8081' && echo $e open || echo $e closed"
      done

  Both should say `open`. In the first run (2026-12-06), only the spare's
  said `closed`: `generate` gave its Envoy its own MAC. It now leaves
  Docker's, and with that, drone_105 joined. If you see this again, tell
  me.
- `failed`: not `active` within 180 s. Its `reasons` say what it waited
  for. It left the fleet and etcd, and SPIRE evicted its agent. To try
  again: on ground1, `curl -s -X DELETE localhost:8000/onboarding/drone_105`.
  Then on ws1: a new token, then
  `docker compose -f drones/drone_105/compose.yml down -v`, and `up -d`.
- The `Onboard` window says `the door refuses the call (403)`: its SPIRE
  agent has no certificate yet. `docker logs spire_agent_105` says why. Get
  a new token (section 3.3).
- Your own refusal (`.../onboarding/drone_105/refuse`) lasts until you
  accept the spare, or forget its request (`DELETE /onboarding/drone_105`).
- To let a spare go: `curl -s -X DELETE localhost:8000/drones/drone_105`,
  then stop its project. To join again, it needs a new token, and `down -v`,
  then `up -d`. Then it asks again.

## 4. Once per machine

**ws1** (this workstation):
- Docker, this repo and `kubectl`: all there.
- A folder of `.jpg` images for the uploads. `generate` copies it into the
  build. One image is enough for a first test:

      mkdir -p ~/sagely-images
      cp ~/hong3nguyen/application/object_classification_v2/src/artifact/model_test/tflite/serve/elephant.jpg ~/sagely-images/

- SSH keys to the two others: `ssh-copy-id <user>@<gpu1 address>` and
  `ssh-copy-id <user>@<gcs address>`.

**gpu1** (the GPU machine):
- Docker, and internet: `gazebo.sh` pulls the Gazebo image once (Gazebo
  only, for amd64 and arm64).
- Gazebo's world and models (103 MB), copied from ws1:

      rsync -a ~/.simulation-gazebo/ <user>@<gpu1 address>:.simulation-gazebo/

  The folder needs nothing more: `gazebo.sh` reads `~/.simulation-gazebo`.
- Your user in the `docker` group (`groups` lists `docker`), so that you run
  `gazebo.sh` without sudo. With sudo, it looks for the world in root's home.
- The GPU: the camera drones will need it. Section 4.1 says how to check it.

**ground1** (the GCS machine):
- Docker Engine 28 or newer (`docker version`): the ground's containers use
  `gw_priority`.
- Internet on the first run: it builds the ground's images.
- QGroundControl, for check 3 of the build's README (optional).
- No old `swarm_net` bridge (from `network_setup.sh` or `lab-gcs`):
  `docker network ls --filter driver=bridge` must not list `swarm_net`. An
  old one hides the swarm's network, with no error. Stop its containers,
  then `docker network rm swarm_net`.

**All three:** `ip -4 route | grep -E '^10\.4[2-6]\.'` must print nothing,
except Cilium's 10.43 lines on ws1. (They are fine: `swarm_net` is an
overlay. The build's bridges use 10.44 to 10.46.)

**All three: Docker's normal daemon, not rootless Docker.** Rootless Docker
has no overlay networks, and the other machines cannot reach it. Its join
works, but each container on `swarm_net` then fails after 20 s ("context
deadline exceeded"). `networks.sh` stops on it.
`docker info -f '{{.SecurityOptions}}'` must not show `name=rootless`. If it
does, switch:

```
docker swarm leave --force                     # first, if it joined
systemctl --user disable --now docker          # stop rootless Docker
sed -i 's|^export DOCKER_HOST=|# export DOCKER_HOST=|' ~/.bashrc
unset DOCKER_HOST                              # rootless Docker's address
docker context use default
sudo systemctl enable --now docker.service docker.socket
sudo usermod -aG docker $USER                  # then log out and in again
```

If `docker.service` is not found, install Docker Engine first
(https://docs.docker.com/engine/install/ubuntu/). The normal daemon has its
own images: the first start builds or pulls them again. The whole case, with
its traps: section 12.1.

**The swarm's ports**, only if ufw is on (`sudo ufw status`). On each
machine, once for each of the two other machines' addresses:

```
sudo ufw allow from <other address> to any port 2377,7946 proto tcp
sudo ufw allow from <other address> to any port 7946,4789 proto udp
```

Open them to the lab machines only. The overlays' traffic (UDP 4789) is not
encrypted, and these machines have public addresses.

### 4.1 The GPU on gpu1

Gazebo runs in a container. A container sees no GPU unless Docker passes it
in. `gazebo.sh` does that by itself, the first way that works:

1. an NVIDIA GPU (a card in a PC, or a Jetson), through NVIDIA's runtime for
   Docker (the Container Toolkit: Docker's add-on for NVIDIA GPUs);
2. else an AMD or Intel GPU, through `/dev/dri` (Linux's GPU device files);
3. else no GPU: the CPU draws.

It prints its choice when it starts: `GPU: nvidia`, `GPU: dri` or
`GPU: none`. `--gpu none` (or `dri`, `nvidia`) forces a choice.

Today's x500 drones do not need the GPU: they have no camera, and Gazebo
computes the flight on the CPU anyway. The camera drone (`x500_sagely_cam`,
not built yet) needs it: Gazebo draws each drone's camera images on gpu1.
So set the GPU up now. It also makes the window (`--gui`) smooth.

To see what gpu1 has, run on gpu1:

    lspci | grep -iE 'vga|3d|display'
    ls /dev/dri
    docker info | grep -i runtimes

| The first command names | Do this, once |
|---|---|
| NVIDIA | 1. `nvidia-smi` must show the card. If not, install the driver: `sudo ubuntu-drivers install`, then `sudo reboot`. 2. Install the toolkit (below). 3. `docker info \| grep -i runtimes` must now list `nvidia`. |
| AMD or Intel | `ls /dev/dri` must show `renderD128`: then nothing to do. If not, the kernel is too old for the GPU. On Ubuntu 22.04: `sudo apt install --install-recommends linux-generic-hwe-22.04`, then `sudo reboot`. |
| nothing, on a Jetson (`uname -m` prints `aarch64`) | nothing: JetPack has NVIDIA's runtime. `docker info \| grep -i runtimes` lists `nvidia`, and `gazebo.sh` uses it. |
| nothing, on a PC, or you skip this | nothing: `gazebo.sh` uses the CPU. |

NVIDIA's Container Toolkit, for an NVIDIA card in a PC (a Jetson has it), from NVIDIA's
[install guide](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
(read on 2026-12-02):

```
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg \
  && curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | \
    sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | \
    sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt-get update
export NVIDIA_CONTAINER_TOOLKIT_VERSION=1.20.2-1
sudo apt-get install -y \
    nvidia-container-toolkit=${NVIDIA_CONTAINER_TOOLKIT_VERSION} \
    nvidia-container-toolkit-base=${NVIDIA_CONTAINER_TOOLKIT_VERSION} \
    libnvidia-container-tools=${NVIDIA_CONTAINER_TOOLKIT_VERSION} \
    libnvidia-container1=${NVIDIA_CONTAINER_TOOLKIT_VERSION}
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
sudo docker run --rm --runtime=nvidia --gpus all ubuntu:24.04 nvidia-smi
```

The last line is the test: it prints the card's table.

## 5. The cloud: the object classification app

The app is in `~/hong3nguyen/application/object_classification_v2`, with the
images that you pushed (`hongtringuyen/preprocessing:v1`, `ensemble:v1`,
`inference:cpu-v1`). Its overlay `deployment/k8s/overlays/sagely-cloud-k3s`
(new, its own README) deploys them, with Traefik in front. On ws1:

```
cd ~/hong3nguyen/application/object_classification_v2
export KUBECONFIG=~/hong3nguyen/SAGELY/infrastructure/k3s.yaml
kubectl apply -k deployment/k8s/overlays/sagely-cloud-k3s
kubectl -n object-classification get pods -o wide -w
```

Wait until 6 pods are `Running` and `1/1` (Ctrl-C ends the watch). The first
pull of the inference image (2.8 GB) takes a few minutes on each node.

Test it from ws1:

```
CLOUD=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}' | sed -E 's#^https?://([^:/]+).*#\1#')
curl -s -o /dev/null -w '%{http_code}\n' http://$CLOUD/preprocessing
curl -s -F file=@src/artifact/model_test/tflite/serve/elephant.jpg http://$CLOUD/preprocessing
```

- The first curl prints `405`: Traefik reached the app, which takes only POST.
  `404` means that the Ingress did not match.
- The second prints `"File accepted"`: preprocessing resized the image, and
  the ensemble took it. The ensemble calls the two models after it answers,
  in the background. So check the models too:

      kubectl -n object-classification logs deploy/inference-mobilenetv2 --tail 3
      kubectl -n object-classification logs deploy/inference-efficientnetb0 --tail 3

  Each prints a `POST /inference` line with `200 OK`.
  `kubectl -n object-classification logs deploy/ensemble | grep -i failed`
  must print nothing.

What the overlay changes from the app's bases:
- The model pods ask for 500m CPU, not 1.5 and 2 CPUs: a node has 2 vCPUs,
  so the bases' requests never fit.
- `SEND_TO_QUEUE=false`: no result store yet. RabbitMQ and ScyllaDB need
  bigger nodes (ScyllaDB alone asks for 2 GiB and Longhorn).

**Security:** port 80 of the cloud answers from any address today. In
cPouta's security group of the k3s nodes, allow TCP 80 only from
`<gcs address>/32` (the uplink's traffic leaves from there) and
`<ws1 address>/32` (for these tests). `<cloud address>` below is the value
of `echo $CLOUD`.

## 6. Plan and generate, on ws1

```
cd ~/hong3nguyen/SAGELY
./swarmctl plan ground-cloud -d cloud-only -s lab-3pc --out build/lab-3pc
./swarmctl generate build/lab-3pc/placement.yml --images ~/sagely-images
```

- `plan` prints `airframes ws1 (3 of max 8)` and `gazebo gpu1 at
  10.42.255.1, world drones_world`.
- `generate` prints `uplink 9080 -> <cloud address>:80` and `swarm manager
  ws1; joins it: gpu1, ground1`. It takes the cloud's address from
  `infrastructure/k3s.yaml`.
- Two warnings are expected: `service client has no manifest yet (D18)`, and
  `x500_sagely_cam ... its drones fly x500`.
- For identity with SPIRE (step J3), add `--spire`: section 3.3.

`build/lab-3pc/` now holds everything, and needs no repo. Its `README.md`
has the same steps, and all 12 checks, each with the machine it runs on.

## 7. The swarm and the networks

On ws1:

```
cd ~/hong3nguyen/SAGELY/build/lab-3pc
./networks.sh ws1 enp3s0
```

It prints:

```
swarm: started; ws1 is its manager
sim_net: created (overlay 10.42.0.0/16 10.42.255.254)
swarm_net: created (overlay 10.43.0.0/16 10.43.255.254)
swarm: on gpu1, once (ADDRESS: its lab address):
  docker swarm join --advertise-addr ADDRESS --token SWMTKN-1-... <ws1 address>:2377
swarm: on ground1, once (ADDRESS: its lab address):
  docker swarm join --advertise-addr ADDRESS --token SWMTKN-1-... <ws1 address>:2377
```

Copy the build to the two others. It holds `gazebo.sh` too, so gpu1 gets
it here. Copy it again after each `generate`:

```
rsync -a ./ <user>@<gpu1 address>:sagely-build/
rsync -a ./ <user>@<gcs address>:sagely-build/
```

On gpu1, then on ground1: join the swarm with the line that ws1 printed,
then check. ADDRESS is that machine's own lab address (`ip -br -4 addr`
shows it). Give the address, not the card's name: ground1's card `br0` has
two addresses, and then a card's name fails.

```
cd ~/sagely-build
docker swarm join --advertise-addr <its lab address> --token SWMTKN-1-... <ws1 address>:2377
./networks.sh gpu1          # on ground1: ./networks.sh ground1
```

Each prints `swarm: ok (gpu1 is in it; the others reach it at ...)`, with
that machine's lab address. If the address is another one, the join used
the wrong one: `docker swarm leave`, then join again. On ws1,
`docker node ls` now shows the three machines as `Ready`. Remove old lines
of a machine that joined again: `docker node rm --force <ID>`.

## 8. Gazebo, on gpu1

```
cd ~/sagely-build
./gazebo.sh --world drones_world --ip 10.42.255.1
```

`gazebo.sh` runs Gazebo in the container `gazebo`, from the Gazebo image
`hongtringuyen/sagely-gazebo:harmonic`: Gazebo Harmonic with the drone
image's PX4 models, for amd64 and arm64, so that Gazebo matches the drones'
PX4 (design sketch R3). It:
1. picks the GPU: NVIDIA's Docker runtime, else `/dev/dri`, else the CPU,
   and prints which (section 4.1);
2. adds the Magnetometer system to a copy of the world, so that PX4 has a
   compass (design sketch R4);
3. pulls the Gazebo image on the first run;
4. waits until the world runs, then prints `gazebo: ready`.

More:
- **The window:** add `--gui`. It shows on gpu1's own screen, drawn by its
  GPU. Run it in a terminal on gpu1's desktop, or from SSH while gpu1's
  desktop is logged in: `DISPLAY=:0 ./gazebo.sh --gui` (`ls /tmp/.X11-unix`
  shows `X0` for `:0`, `X1` for `:1`). With the server running, it opens
  only the window. `docker rm -f gazebo-gui` closes only the window;
  `./gazebo.sh --stop` stops Gazebo too.
  `xhost: unable to open display` means that gpu1 has no desktop running.
- **In your browser, with no screen on gpu1:** Gazebo's web viewer. On gpu1,
  start Gazebo's websocket server in the running container, then print the
  container's addresses (use the `172.x` one, on `docker_gwbridge`):

      docker exec -d gazebo gz launch -v 3 /usr/share/gz/gz-launch7/configs/websocket.gzlaunch
      docker exec gazebo hostname -I

  On your PC: `ssh -N -L 9002:<that 172.x address>:9002 <user>@<gpu1 address>`,
  then open https://app.gazebosim.org/visualization and connect to
  `ws://localhost:9002`. Your browser draws the scene. The server stops with
  Gazebo (`./gazebo.sh --stop`).
- **Not `ssh -X`:** Gazebo's window needs OpenGL 3.3, which X forwarding
  cannot carry, and the window's container cannot reach the SSH display.
- **The real-time factor** (1.0 is real time):
  `docker exec gazebo gz topic -e -n 1 -t /world/default/stats | grep real_time_factor`
- **Logs:** `docker logs -f gazebo`.
- **The Gazebo image** comes from `swarm_simulation/docker/gazebo/Dockerfile`;
  its first lines give the build command. Build it again when the drone
  image changes, so that the models stay the drones' models.

## 9. The ground, then the drones

Start Gazebo first. On ground1:

```
cd ~/sagely-build
docker compose -f ground/compose.yml up -d --build
```

On ws1:

```
cd ~/hong3nguyen/SAGELY/build/lab-3pc
for d in drone_101 drone_102 drone_103; do docker compose -f drones/$d/compose.yml up -d; done
```

Start and stop the three drones together: their etcd cluster needs that.

### 9.1 Control the drones from ground1

There are two ways. Both reach the drones through the ground's MAVLink
router, `gcs_router`.

**The gcs, from a terminal on ground1.** Its operator door is ground1's
`127.0.0.1:8000`:

```
curl -s localhost:8000/drones
curl -s -X POST localhost:8000/drones/drone_101/commands -H 'content-type: application/json' -d '{"do": "takeoff", "alt": 10}'
curl -s -X POST localhost:8000/groups/survey/commands -H 'content-type: application/json' -d '{"do": "land"}'
```

- `/drones` shows each drone: `connected`, `armed`, `mode` and `position`.
- `/drones/<name>/commands` sends a command to one drone.
  `/groups/<group>/commands` sends it to every drone of the group at once,
  with one answer per drone.
- `do` is one of:
  - `arm`, `disarm`;
  - `takeoff`: Takeoff mode first, then it arms, as PX4's own
    `commander takeoff` does (gcs 0.3.1). `alt` is in metres above home, 10
    by default and 120 at most;
  - `land`;
  - `rtl`: back home;
  - `hold`: stay in place.
- The answer is `accepted`, or a refusal with PX4's `reason`. Until
  preflight passes (work-order step 0 in the design sketch), PX4 may refuse
  to arm.
- More calls:
  - move a drone to another group: `POST /drones/<name>/group`;
  - the groups and their leaders: `/groups`;
  - what happened: `/events`.

From your own PC, use a browser. Open a tunnel with
`ssh -N -L 8000:127.0.0.1:8000 <user>@<ground1 address>`, then open
http://localhost:8000/docs. The page lists every call, and "Try it out"
sends one.

**QGroundControl, on ground1's screen**, or on your own PC through ssh
(below). The ground sends every drone's MAVLink to UDP 14550 on ground1.
Start QGroundControl there, and it shows the vehicles 101, 102 and so on.
- Pick a vehicle at the top, then arm, take off or land it.
- To fly waypoints, plan a mission in the Plan view. Missions are in
  QGroundControl only: the gcs has no mission command yet. Step M1 of
  `doc/20261203-design-join-and-missions.md` proposes one.
- When PX4 refuses to arm, click the status at the top left: it lists the
  failing checks.

Install it once, on ground1's desktop, as your user (not with sudo).
`lsb_release -ds` shows the Ubuntu version. QGroundControl 5.1 runs on
Ubuntu 24.04 or newer; on 22.04, take 4.4.5.

```
sudo apt install -y libfuse2 libxcb-xinerama0 libxkbcommon-x11-0 libxcb-cursor0
# Ubuntu 24.04 or newer:
wget https://github.com/mavlink/qgroundcontrol/releases/download/v5.1.5/QGroundControl-x86_64.AppImage
chmod +x QGroundControl-x86_64.AppImage && ./QGroundControl-x86_64.AppImage
# Ubuntu 22.04:
wget https://github.com/mavlink/qgroundcontrol/releases/download/v4.4.5/QGroundControl.AppImage
chmod +x QGroundControl.AppImage && ./QGroundControl.AppImage
```

**QGroundControl on your own PC**, when you are not at ground1. This
worked in the lab on 2026-12-06. The ground sends MAVLink over UDP, but ssh
carries only TCP. So `socat` on ground1 turns that UDP into TCP, and an ssh
tunnel brings the TCP to your PC. The bridge listens only on ground1's loopback, like the
gcs's door. So the drones' MAVLink stays off the lab network, whose
addresses are public.

1. Once, on ground1: `sudo apt install -y socat`.
2. Close QGroundControl on ground1. It holds UDP 14550, which the bridge
   needs. Only one QGroundControl gets the drones at a time.
3. On your PC, this one command opens the tunnel and starts the bridge on
   ground1. Leave it running:

       ssh -t -L 5760:127.0.0.1:5760 <user>@<ground1 address> socat -d -d TCP4-LISTEN:5760,bind=127.0.0.1,reuseaddr UDP4-LISTEN:14550,bind=10.46.0.1,range=10.46.0.2/32

   On ground1, the bridge waits for UDP on ground1's side of `ground_net`
   (`10.46.0.1`), where `gcs_router` sends QGroundControl's MAVLink. It
   takes it only from the ground (`10.46.0.2`).
4. In QGroundControl on your PC: Application Settings, Comm Links, Add.
   Type `TCP`, address `127.0.0.1`, port `5760`. Save, then Connect. The
   vehicles 101, 102 and so on appear.

- The bridge serves one connection. When you disconnect QGroundControl,
  the command ends: run it again to connect again. Also run it again
  after the ground restarts. Ctrl-C stops it.
- Its log shows QGroundControl's TCP connection, then the first UDP packet
  from `10.46.0.2`. If the log stops after the TCP connection, no MAVLink
  comes from the ground: on ground1, check `docker logs gcs_router`.
- `Address already in use` for 14550: a QGroundControl on ground1 still
  holds the port.

When a drone refuses to arm ("Resolve system health failures first"):
- First, its mode (`curl -s localhost:8000/drones`). PX4 does not arm in
  `land` or `rtl` mode, and a `land` leaves a drone that is on the ground
  in `land`. `takeoff` (gcs 0.3.1) leaves that mode first; with gcs 0.3.0,
  or for `arm` alone, send `hold` first. Seen on 2026-12-03: drones 103 and
  104 got a group `land` while on the ground.
- PX4 sends the failing checks to QGroundControl as events. Its console
  shows only `Preflight check: FAILED` (`commander check`).
- PX4's console, on ws1: `docker exec -it drone_103 tmux attach`, then
  `Ctrl-b w`, pick `PX4_Autopilot`, and type `listener failsafe_flags`. The
  lines with `True` show what PX4 misses. Leave with `Ctrl-b d`.
- In Gazebo, on gpu1: is the drone level?
  `docker exec gazebo gz model -m x500_102 -p` prints its position and its
  roll, pitch and yaw. The name is `x500_` plus PX4's instance, which is the
  drone's number minus 1 (`gz model --list` shows them). Roll and pitch
  near 0 mean level.

## 10. Check

The build's `README.md`, section 5, has 12 checks. Start with these:

| # | Where | Command | Good |
|---|---|---|---|
| 1 | ground1 | `curl -s localhost:8000/drones` | 3 drones, each `"connected": true` |
| 2 | ws1 | `for d in drone_101 drone_102 drone_103; do docker exec $d /root/drone/src/object_classification/scripts/etcdctl get /election/survey/leader --print-value-only; done` | the same name 3 times |
| 3 | ground1 | `docker logs uplink 2>&1 \| grep to_cloud_http \| tail -3` | lines from the leader's address |
| 4 | ws1 | `kubectl -n object-classification logs deploy/preprocessing --tail 5` | `POST /preprocessing` lines |
| 5 | ws1 | `kubectl -n object-classification logs deploy/inference-mobilenetv2 --tail 5` | `POST /inference` lines: the models ran |

Traces: on ws1, `kubectl -n object-classification port-forward svc/jaeger
16686:16686`, then open http://localhost:16686.

## 11. Stop

| Where | Command |
|---|---|
| ws1 | `for d in drone_101 drone_102 drone_103; do docker compose -f drones/$d/compose.yml down; done` |
| ground1 | `docker compose -f ground/compose.yml down` |
| gpu1 | `./gazebo.sh --stop` |

The swarm, the networks and the cloud app stay for the next run. To leave
the swarm: `docker swarm leave` on gpu1 and ground1, then
`docker swarm leave --force` on ws1. To remove the app:
`kubectl delete -k deployment/k8s/overlays/sagely-cloud-k3s`, in the app's
repo.

## 12. When something fails

| You see | Likely cause | Fix |
|---|---|---|
| `./networks.sh gpu1`: "not in the swarm yet" | the join was not run | run the join line that ws1 printed |
| `docker swarm join` hangs | the swarm's ports are closed | section 4 |
| `./networks.sh`: "runs rootless Docker" | rootless Docker has no overlay networks | switch to Docker's normal daemon: section 12.1 |
| ground or drones: "attaching to network failed ... context deadline exceeded" | ws1 cannot reach that machine: rootless Docker, a wrong address in its join, or closed ports | section 12.1 (the whole case). `./networks.sh <machine>` says which; ws1's log shows it too: `journalctl -u docker \| grep 7946` |
| `/drones` on ground1: each drone `"connected": false` | the drones cannot reach the ground: an old `swarm_net` bridge on ground1, or UDP 4789 closed | section 4 |
| ground or drones: "network swarm_net (or sim_net) declared as external, but could not be found" | Compose does not see the overlay on a swarm worker | on that machine: `docker run -d --name hold_swarm_net --network swarm_net registry.k8s.io/pause:3.10.1` (or `sim_net`), then start again |
| an address error on `sim_net` or `swarm_net` | fixed addresses on an overlay (not tested yet) | send me the error, and `docker network inspect swarm_net` from ws1 |
| `gazebo.sh`: "no world ..." | the world is not on gpu1, or you ran it with sudo | copy `~/.simulation-gazebo` (section 4); run it without sudo |
| `GPU: dri` on a machine with an NVIDIA card, then errors or a black window | NVIDIA's toolkit is missing | section 4.1, or `./gazebo.sh --gpu none ...` |
| PX4 waits for Gazebo, then stops. See it on ws1 with `docker exec -it drone_101 tmux attach` (leave: Ctrl-b d) | Gazebo was not ready, or its messages do not cross the overlay | on gpu1, `docker exec gazebo gz topic -l` must list `/world/default/clock`; then restart all three drones |
| `gazebo.sh`: "no world clock after 180 s" | the world fails to load | `docker logs gazebo` |
| `gazebo.sh`: an NVIDIA or GPU error when the container starts | the GPU inside the container | `./gazebo.sh --gpu none ...` once, to test the rest; send me the error |
| a cloud pod stays `Pending` | not enough CPU | `kubectl -n object-classification describe pod <pod>` |
| a cloud pod is `OOMKilled` | the 256Mi memory limit of the bases | raise `limits.memory` with a patch in the overlay |
| `curl http://$CLOUD/preprocessing` prints 404 | the Ingress does not match | `kubectl -n object-classification get ingress` |
| no `to_cloud_http` lines, or 503 in the uplink's log | the uplink cannot reach the cloud | on ground1: `curl -s -o /dev/null -w '%{http_code}\n' http://<cloud address>/preprocessing` must print 405; if not, check the security group |

When a step fails, send me its output.

### 12.1 Case: ground1 could not use `swarm_net` (rootless Docker)

The whole case, step by step, so that it is quick to fix next time.

**What we saw.** On ground1, `docker compose -f ground/compose.yml up -d --build`
built the images, then waited on one container and stopped:

```
 ⠸ Container ground  Starting   20.4s
Error response from daemon: failed to set up container networking: attaching to network failed, make sure your network options are correct and check manager logs: context deadline exceeded
```

**What the error means.** `ground` is the container on `swarm_net`, an
overlay. On a swarm worker, Docker asks the manager (ws1) to attach the
container to the overlay, then waits. It waits 20 s at most
(`swarmRequestTimeout` in Docker's code), then prints this error. The usual
reason: ws1 cannot reach the machine.

**How we found the cause.**

1. On ws1, Docker's log shows whether ws1 reaches the other machine's swarm
   port (7946), and the address that each machine joined with:

   ```
   journalctl -u docker --since "1 hour ago" | grep 7946
   journalctl -u docker --since "6 hours ago" | grep -o -E "Node [0-9a-f]{12}/[0-9.]+" | sort | uniq -c
   ```

   - After the first join: `dial tcp 10.0.2.100:7946: i/o timeout`.
     ground1 had joined with 10.0.2.100, not with its lab address.
   - After a new join with `--advertise-addr <ground1 address>`:
     `dial tcp <ground1 address>:7946: connect: connection refused`. The
     address was right now, but nothing on ground1 answered on port 7946.
   - Both times, the log shows ground1 joining the swarm's gossip and
     leaving it again, every 30 s.

2. On ground1:

   ```
   ip -br -4 addr          # the lab address on br0, but no docker0 and no br-...
   systemd-detect-virt     # none: a real PC, not a VM
   sudo ufw status         # inactive: not the firewall
   ```

   The clue: no `docker0`. Docker's normal daemon creates `docker0` on the
   machine when it starts, and a `br-...` for each bridge network (also the
   ground's `ground_net`). So this Docker ran somewhere else.

3. 10.0.2.100 is the default address of rootless Docker's own private
   network (RootlessKit's docs). The check, on ground1:

   ```
   docker info -f '{{.SecurityOptions}}'   # printed [... name=rootless ...]
   docker context ls                       # endpoint unix:///run/user/1000/docker.sock, from DOCKER_HOST
   ```

**The cause: rootless Docker.** It runs in its own private network, inside
the machine:
- It can connect out. So `docker swarm join` (ground1 to ws1, TCP 2377)
  worked, and `docker node ls` on ws1 listed ground1.
- Nothing can connect in. An overlay needs ws1 to reach ground1 on TCP and
  UDP 7946 and on UDP 4789. ws1 got a timeout, then "connection refused".
- Docker's docs list overlay networks as not supported in rootless mode.
- The first join took the address of that private network: 10.0.2.100.

**The fix: Docker's normal daemon.** In this order.

On ground1, first, while `docker` still talks to rootless Docker:

```
cd ~/sagely-build
docker compose -f ground/compose.yml down
docker swarm leave --force
```

Then switch:

```
systemctl --user disable --now docker                             # stop rootless Docker
sed -i 's|^export DOCKER_HOST=|# export DOCKER_HOST=|' ~/.bashrc   # its address, set at each login
unset DOCKER_HOST
docker context use default
sudo systemctl enable --now docker.service docker.socket          # the normal daemon
sudo usermod -aG docker $USER                                     # docker without sudo
```

On ground1, the normal daemon was installed already. If `docker.service` is
not found, install Docker Engine first (section 4). Log out, log in again,
then check:

```
systemctl is-active docker               # active
docker info -f '{{.SecurityOptions}}'    # no name=rootless
```

On ws1, remove ground1's old lines, and print the join command:

```
docker node ls                           # ground1 shows once per join
docker node rm --force <ID>              # each old ground1 line
docker swarm join-token worker
```

On ground1, join with its lab address, check, then start the ground:

```
cd ~/sagely-build
docker swarm join --advertise-addr <ground1 address> --token <token> <ws1 address>:2377
./networks.sh ground1                    # swarm: ok (... reach it at <ground1 address>)
docker compose -f ground/compose.yml up -d --build
```

**Traps on the way.**
- After the switch, `docker` said "Cannot connect to the Docker daemon at
  unix:///run/user/1000/docker.sock". A line `export DOCKER_HOST=...` in
  `~/.bashrc`, from the rootless setup, set the old address again at each
  login. The `sed` line above turns it into a comment.
  `grep -n DOCKER_HOST ~/.bashrc ~/.profile` finds such lines.
- "permission denied ... /var/run/docker.sock": the `docker` group works
  only after a new login (or `newgrp docker`).
- Give `--advertise-addr` the address, not the card's name. ground1's `br0`
  has two addresses, and Docker cannot pick one by itself.
- Each join adds a line to `docker node ls` on ws1. Remove the old ones.
- The normal daemon has its own images: the first `up` builds them again.
  Rootless Docker's images stay on the disk, in `~/.local/share/docker`.

**Watch out after the switch (not seen yet).** ground1's `br0` may also
carry KVM VMs. Docker's normal daemon can set the firewall's forwarding
policy to "drop", which would cut those VMs off. It does that only when it
turns on IP forwarding itself (Docker's docs, "Docker on a router"), and
libvirt has usually turned it on already. If a VM on `br0` loses its
network, send me the output of `sudo iptables -S FORWARD | head -3`.

**So that it shows early next time.** From the next `generate`,
`networks.sh`:
- stops on rootless Docker: "error: ground1 runs rootless Docker. It has no
  overlay networks, and the other hosts cannot reach it. ...";
- prints, on a machine that joined, the address that the others reach it
  at. A wrong one, like 10.0.2.100, shows at once;
- asks, on ws1, for each machine's lab address in the join line, not for
  its card.

**Status (2026-12-03).** Found and switched: ground1 now runs Docker's
normal daemon. Later that day the ground started on ground1, and the gcs
listed the drones and sent them commands (section 9.1).

**Sources.**
- Docker, rootless mode, known limitations (no overlay network):
  https://docs.docker.com/engine/security/rootless/troubleshoot/
- RootlessKit, network drivers (default address 10.0.2.100/24):
  https://github.com/rootless-containers/rootlesskit/blob/master/docs/network.md
- Docker's code (github.com/moby/moby): the 20 s limit is
  `swarmRequestTimeout` in `daemon/cluster/cluster.go`; the error text is in
  `daemon/cluster/networks.go`.
- Docker, packet filtering and firewalls, "Docker on a router":
  https://docs.docker.com/engine/network/packet-filtering-firewalls/

## 14. Two machines only: site `lab-gcs`

Here gpu1 runs Gazebo, and ground1 runs the ground and the three drones. ws1
only runs `swarmctl` and `kubectl`.

1. On ws1: `./swarmctl plan ground-cloud -d cloud-only -s lab-gcs --out
   build/lab-gcs`, then `generate` as in section 6, and copy the build to
   gpu1 and ground1.
2. The swarm's manager is gpu1. On gpu1: `./networks.sh gpu1 <its nic>`. It
   prints the join line for ground1. On ground1: that line, then
   `./networks.sh ground1`.
3. On gpu1: `./gazebo.sh --world drones_world --ip 10.42.255.1`. On ground1:
   the ground, then the drones (`cd ~/sagely-build`).

Here `swarm_net` is a bridge on ground1. To switch between `lab-gcs` and
`lab-3pc`, stop everything first. Then leave the old swarm (`docker swarm
leave` on its workers, `docker swarm leave --force` on its manager), and on
ground1 remove the old `swarm_net` (`docker network rm swarm_net`).
