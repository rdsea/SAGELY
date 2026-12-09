# gcs: the ground control station's service

The ground PC's service. It controls the drones (W4), and it keeps their
registry and discovery (W5, W6). Design: the
[ground services plan](../../../doc/20261130-plan-ground-services.md), section
5, and the [services design](../../../doc/20261201-design-services.md),
sections 3.2, 10 and 11.

| Step | What | State |
|---|---|---|
| W4 | the operator door: drone state from MAVLink, commands to one drone or a group | built, tested with fake drones; the commands ran in Docker on 2026-12-03 |
| W5 | the drone door: the client's paths (leader, heartbeat, counter, commands), discovery, lost drones, events; `opa` guards it | built, tested; in Docker on 2026-12-06, the door served drone_105 (J4) |
| W6 | every drone's client calls; a leader that steps down is seen; a group's task parameters reach every member | built, tested with the drone's client against the door; in Docker on 2026-12-06, drone_105's client sent its heartbeat (J4) |
| J1 | the gcs defines the groups; spares join and leave at runtime; opa's data follows the fleet, and the uplink's ways to the clusters ask opa too ([onboarding design](../../../doc/20261203-design-join-and-missions.md)) | built (0.4.0), tested with a real `opa` process; not yet run in Docker |
| J2 | a spare of a client group joins the drones' etcd: a member adds it as a learner, then promotes it; a spare that leaves leaves etcd | built (0.5.0), tested with a fake `etcdctl` and the drone's client against the door; in Docker on 2026-12-06, drone_105 joined the drones' etcd this way (J4) |
| J3 | identity with SPIRE: join tokens for the drones' agents, the drones' workload entries, the uplink's certificate; the door takes mTLS only, and opa matches the SPIFFE ID (`generate --spire`) | built (0.6.0), tested with a fake `spire-server`; in Docker on 2026-12-06, drone_105's agent got its SVID with a token, and its calls passed the door (J4) |
| J4 | with SPIRE, a spare asks to join (`POST /register`) before its PX4 starts; `policy/onboard.rego` checks your conditions; you accept it, or its group's policy does; it reaches the clusters, and takes commands, once the gcs sees it work (`active`) | built (0.7.0), tested with a real `opa` process and the drone's helper against the door; ran in Docker on 2026-12-06: drone_105 asked, was accepted, and became active, after a fix in `generate` (Docker's MAC) |
| W7–W10 | missions, the cloud sync | the services design, section 7 |

## Where it runs

In the ground project that `./swarmctl generate` writes (`ground/compose.yml`).
It shares the network of the `ground` container, next to `uplink`, `gcs_opa`
and `gcs_router`:

```
you (on the ground PC) --HTTP 127.0.0.1:8000--> gcs, operator door (10.46.0.2:8000)
drone n --HTTP 10.43.255.1:1342--> uplink (Envoy) --asks--> gcs_opa
                                   uplink --127.0.0.1:1343--> gcs, drone door
gcs --UDP 127.0.0.1:14551--> gcs_router --UDP :15000+n--> PX4 of drone n
```

- **MAVLink.** One UDP socket to `gcs_router` reaches every drone by its
  sysid. The gcs is sysid 250, which `gcs_router` lets through to the drones.
  It sends a HEARTBEAT every second.
- **The operator door** listens on the ground's `ground_net` address
  (`10.46.0.2:8000`). The ground PC publishes it on its own `127.0.0.1:8000`.
  Drones reach only the radio address `10.43.255.1`, where it does not listen.
  From another machine: `ssh -L 8000:127.0.0.1:8000 <ground PC>`.
- **The drone door** listens on the ground's loopback (`127.0.0.1:1343`). The
  drones call the uplink's listener `10.43.255.1:1342`. The uplink asks
  `gcs_opa` (`policy/door.rego`), then passes the call on. opa lets a drone
  call the registry's paths in its own name only: the name in
  `Authorization: Basic <drone>:<group>` must be the drone whose address made
  the call (`drones.json`).
- **The drones** come from `ground/drones.json`, which `generate` writes from
  the placement. Since J1, spares join at runtime: see "Spares and groups".
- **opa's data** follows the fleet (J1). opa loads `drones.json` when it
  starts; the gcs replaces `data.drones` through opa's API
  (`PUT 127.0.0.1:8181/v1/data/drones`) when a drone joins or leaves, and
  every 10 s, since an opa restart loads the file again.
- **The state** (each group's leader, counter and settings, each drone's
  group, the spares that joined, the commands, the events) is in SQLite,
  `/var/lib/gcs/gcs.db`. A restart keeps it; a new container
  (`docker compose down`, then `up`) starts empty.
- **With SPIRE** (J3, `generate --spire`), a SPIRE server runs next to the
  gcs, and the door changes: see "Identity with SPIRE". And the spares of
  client groups ask to join (J4): see "Asking to join".

## The drone door

The drone's client (`swarm_simulation/src/client_drone`) calls it with its
`server_url`. The paths, bodies and answers are the ones of the edge's
`service_discovery` and `context_management`, so the same client works with
`registry: edge`:

| Call | Does |
|---|---|
| `POST /notify-leader` `{leader_id, group_id}` | the drone won its group's election in etcd. The counter stays: the new leader goes on from it. |
| `POST /heartbeat` `{leader_id, group_id}` | every drone, every 2 s (W6). The leader names itself. A follower names the leader it knows: the drone lives, and if the registry had it as the leader, it has stepped down. |
| `POST /update-counter` `{leader_id, group_id, counter}` | the group's progress; only its leader may (400 otherwise). It does not move a drone: one on its way when the leader moved names the group it left, and gets 400 (W6). |
| `GET /get-counter?group_id=` | `{"counter": n}` |
| `GET /get-leader?group_id=` | `{"leader_id": name or null}` |
| `GET`, `DELETE /get-command/{drone}/{kind}` | the drone's commands, as JSON texts. `change-group-or-id` is its own: a delete removes it. `change-task-parameter` is its group's task parameters: they stay, for every member. The group is the one in the call's header, so a drone that just moved reads its new group's (W6). |
| `GET /services` | discovery: each cluster's URL through the uplink, and whether its gateway answers (checked every 10 s) |
| `POST /etcd/join`, `GET /etcd/join` | a spare's entrypoint, with no etcd data, asks to join etcd, then reads the answer: `waiting` with `why`; `ready` with `initial_cluster_state`, `initial_cluster`, `group` and `planned`; or `failed` with `why`, then it asks again (J2). 409 for a drone that is not a spare of a client group. |
| `GET /get-command/{drone}/etcd` | a member's etcd commands: `{"id", "op": "add" \| "promote" \| "remove", "name", "peer_url"}` (J2) |
| `POST /command-result/{drone}` `{id, ok, retry, result, error}` | what the member did with one. `retry`: etcd refuses for now (the learner is behind, or a member is down); the command stays, and the client tries again at its next poll. |
| `POST /register` `{name, sysid, group, model, time}`, `GET /register` | a spare asks to join, then reads the answer (J4): 202 `pending` or `approved`; 200 `accepted` or `active`, with `group` and `mavlink`; 403 `refused` or `failed`, with `by` and `reasons`; 404 `none` before it asks. With SPIRE only: without it, 404. |

A drone acts in its own name only: it names only itself as a leader (403
otherwise), and reads only its own commands. A leader that the registry missed
(its `notify-leader` was lost, or the gcs restarted) is taken from its next
heartbeat or counter update, if the group has no live leader.

## The operator door

| Call | Gives |
|---|---|
| `GET /drones` | every drone: from MAVLink `connected`, `last_seen` (seconds), `armed`, `mode`, `state`, `position`, `battery`, `status_text`; from the registry `lost`, `client_last_seen`, `leader`; its `stage`, `accepted` or `active` (J4) |
| `GET /drones/{name}` | one drone |
| `POST /drones/{name}/commands` | one command to one drone. 409 for a drone that is not `active` yet (J4). |
| `POST /groups/{group}/commands` | one command to every drone of a group, at once. A drone that is not `active` yet gets `not_active` (J4). |
| `GET /groups`, `GET /groups/{group}` | each group's `leader`, `leader_lost`, `leader_last_seen`, `counter`, `task_parameters`, `members` and `settings` |
| `PUT /groups/{group}/settings` `{"max_drones": 3, "models": ["x500"], "accept": "operator"}` | defines a group, or changes its settings (J1). `accept` (J4): `operator`, the default, or `policy`. |
| `POST /drones/{name}/group` `{"group": "relay"}` | move a drone: queues `change-group-or-id` for its client. Within 3 s the client leaves its group's election and joins the other's. |
| `POST /groups/{group}/task-parameters` `{"counter_increment": 2}` | sets the group's task parameters. Every member reads them, so a new leader goes on with them. They stay until you set others. |
| `GET /slots` | the spares that `generate` prepared, and whether each has joined (J1) |
| `POST /slots/{name}/admit`, optionally `{"group": "inspect"}` | a spare joins: its slot's group, or another (J1). 409 with the reasons when the gcs refuses. 409 too for a spare that asks to join (J4): accept it with `/onboarding`. |
| `DELETE /drones/{name}` | a spare that joined leaves (J1). A drone of `drones.json` cannot: 409. A spare in etcd leaves etcd too (J2): a member removes it. So call this first, then stop the spare. With SPIRE, the answer's `spire_agent` says what happened to its agent (J3). |
| `GET /etcd` | etcd's first members, the spares that may join, and each join: `state`, the member (`executor`) that runs its command, and `why` it waits (J2) |
| `POST /spire/tokens/{name}?ttl=3600` | a join token for a drone or a spare of the plan, and the bundle that its agent trusts (J3). 404 without SPIRE, or for another name; 502 when the SPIRE server fails. |
| `GET /spire` | the uplink's certificate (`minted_ago`, `error`), and the tokens made, without their values (J3) |
| `GET /onboarding` | your lists (`settings`), each group's `accept`, `active_timeout`, and each drone that asked: `state`, `by`, `reasons`, `ready`, `waits`, `request`, `seen` (J4) |
| `PUT /onboarding/settings` `{"addresses": [...], "macs": [...], "name_pattern": "..."}` | your lists. It replaces all three: a list that you leave out becomes empty (J4). |
| `POST /onboarding/{name}/accept`, `POST /onboarding/{name}/refuse` | accept or refuse a drone, before or after it asks. 409 with the reasons when the policy refuses it (J4). |
| `DELETE /onboarding/{name}` | forget a request: the drone asks again, and the policy decides again. 409 for a drone that joined: `DELETE /drones/{name}` (J4). |
| `POST /onboarding/groups/{group}/accept` | the group's `accept` becomes `policy`, and its waiting drones are decided now (J4) |
| `GET /events?after=ID&limit=N` | what happened, oldest first: `joined`, `lost`, `back`, `leader`, `leader_lost`, `leader_back`, `group`, `gcs_started`; since J1 `admitted`, `refused`, `left`, `group_settings`; since J2 `etcd`, with the join's `state`; since J3 `spire_token` (never the token) and `spire_evicted`; since J4 `asks`, `approved`, `accepted`, `refused` (with `by`), `ready`, `active` (both with `after`, the seconds since the accept), `failed`, `forgotten` and `onboard_settings`. The cloud gets them in W10. |
| `GET /health` | messages received, drones connected, vehicles heard that are not in the list, the clusters, opa's data writes |
| `GET /docs` | the API in the browser (FastAPI) |

A command is `{"do": "arm" | "disarm" | "takeoff" | "land" | "rtl" | "hold"}`;
`takeoff` takes `"alt"`, in metres above home (default 10, at most 120). It
arms the drone first if needed.

```
$ curl -s localhost:8000/drones/drone_101
{"name": "drone_101", "sysid": 101, "group": "survey", "connected": true, "armed": false, "mode": "hold", ..., "lost": false, "client_last_seen": 1.2, "leader": true}
$ curl -s -X POST localhost:8000/groups/survey/commands \
    -H 'content-type: application/json' -d '{"do": "takeoff", "alt": 20}'
{"drone_101": {"result": "accepted"}, "drone_102": {"result": "denied", "step": "arm", "reason": "Preflight Fail: ..."}, ...}
$ curl -s localhost:8000/groups
[{"name": "survey", "leader": "drone_101", "leader_lost": false, "leader_last_seen": 2.1, "counter": 37, "members": ["drone_101", ...]}]
```

Each command is a MAVLink `COMMAND_LONG` to the drone's autopilot. The gcs
waits 1 s for its `COMMAND_ACK`, and tries 3 times. Results: `accepted`,
`denied`, `temporarily_rejected`, `unsupported`, `failed`, `timeout`, or
`offline` (no HEARTBEAT for 3 s: nothing is sent). A refusal comes with PX4's
`STATUSTEXT` as `reason`.

## Spares and groups (J1)

The gcs owns its groups. Each has settings: `max_drones`, how many drones it
may hold, and `models`, the models it takes. `generate` seeds them from the
infra file (`ground/onboard/groups.json`). The gcs reads the seed only for the
groups it does not know yet, so your changes stay.

A spare is a drone that `generate` prepared but that starts later
(`spares: 2` in the infra file). Its slot (`ground/onboard/slots.json`) holds
its name, MAVLink ID, group, model, address, host and MAVLink port.
`gcs_router` has its port from the start; the gcs ignores its ID until it
joins. When you admit it, the gcs refuses if:
- the group is not defined, or is full;
- the group does not take the spare's model;
- another drone has the slot's MAVLink ID or address.

Otherwise the spare joins the fleet and the registry, and opa's data. Now its
MAVLink counts, and opa lets it call the door and reach the clusters. In J1,
nothing asks the drone itself. Its own request and an identity that proves it
are later steps.

```
$ curl -s -X POST localhost:8000/slots/drone_105/admit
{"name": "drone_105", "sysid": 105, "group": "survey", "connected": false, ...}
$ curl -s -X POST localhost:8000/slots/drone_106/admit
{"detail": {"refused": ["group survey is full: 6 of 6 drones"]}}
```

## Spares in etcd (J2)

The drones that run the client share one etcd cluster. `generate` starts it
with the client drones of `drones.json`, and lists them, and the spares of
client groups, in `ground/onboard/etcd.json`. A spare of a client group runs
the client too, and joins the cluster after you admit it:

1. Its entrypoint (`entrypoint_etcd.sh NAME --join IP`) has no etcd data, so
   it asks: `POST /etcd/join`.
2. The gcs picks a member whose client called within 6 s, and queues it an
   `etcd` command: add the spare as a learner. The member's client runs
   `etcdctl member add NAME --learner` and posts the result.
3. The spare reads the answer (`GET /etcd/join`) and starts etcd with it. As a
   learner, it gets the data but does not vote.
4. The member promotes it, trying at each poll until etcd says the learner has
   caught up.
5. Now etcd's health check passes. The entrypoint writes the drone's group in
   etcd, and the client starts in it.

```
$ curl -s localhost:8000/etcd
{"members": ["drone_101", ...], "spares": ["drone_105", "drone_106"],
 "joins": [{"drone": "drone_105", "state": "learner", "executor": "drone_101",
            "op": "promote", "why": "promote on drone_101: etcdserver: can only promote a learner member which is in sync with leader", ...}]}
```

- One spare joins at a time: etcd takes one learner (`--max-learners`, 1 by
  default). The others wait, and say so.
- etcd v3.6 adds a member only while the member that asks has reached all
  voting members in the last 5 s. So with a voting member down, a join waits.
- A learner that has not caught up after 120 s fails; a member removes it, and
  the spare asks again. A member that stops calling, or that does not answer
  an add within 30 s, hands the command to another.
- With no client drones in `drones.json` (a group of spares only), the first
  spare that you admit starts a new cluster on its own; the others join it.
- When the spare's etcd stops, because the cluster removed it, the entrypoint
  drops its data and asks again.

## Identity with SPIRE (J3)

With `generate --spire`, a SPIRE server (1.16.0) runs in the ground project,
and each drone that runs the client has a SPIRE agent. The gcs calls the
server's admin socket with the `spire-server` command, which its image
copies from SPIRE's image. Design: section 4.3 of the
[onboarding design](../../../doc/20261203-design-join-and-missions.md).

```
drone n: client --HTTP 10.44.n.4:1342--> its Envoy --mTLS--> uplink 10.43.255.1:1342
         its Envoy <--SDS-- spire_agent_n --TLS--> spire_server (10.43.255.1:8081)
ground:  gcs --admin socket--> spire_server; gcs --x509 mint--> uplink's SDS files
```

- **A join token**, when you ask: `POST /spire/tokens/drone_105`. The gcs
  registers the drone's Envoy (`unix:uid:101`) as
  `spiffe://sagely/uav/drone_105`, under the node
  `spiffe://sagely/node/drone_105`, and makes a token for that node. The
  build's `spire_tokens.sh` copies the token and the bundle into the drone's
  folder.
- **One agent per drone.** Before a new token, the gcs evicts the drone's
  earlier agent, and an unused earlier token loses its alias entry, so that
  it gives no drone's ID. It asks the server for them: the server keeps its
  data in a volume, and the gcs's database is gone after `docker compose
  down`. If that fails, there is no new token. A drone that leaves loses its
  agent the same way.
- **The uplink's certificate**, `spiffe://sagely/ground/uplink`: the gcs
  mints it every 10 minutes (1 hour), and writes it as two Envoy SDS files
  (`svid.json`, `bundle.json`) in `GCS_SPIRE_SDS`. The uplink reloads them.
  So the ground needs no agent. The gcs's healthcheck waits for the first
  files.
- **The door** takes only calls with a drone's SVID, and opa wants the call's
  name (its Basic header) to be the SVID's drone (`policy/door.rego`). The
  ways to the clusters keep the check by address.

```
$ curl -s -X POST localhost:8000/spire/tokens/drone_105
{"drone": "drone_105", "token": "<uuid>", "expires_at": 1796385600.0, "spiffe_id": "spiffe://sagely/uav/drone_105", "node_id": "spiffe://sagely/node/drone_105", "bundle": "-----BEGIN CERTIFICATE-----..."}
$ curl -s localhost:8000/spire
{"server": "/run/spire/server/api.sock", "uplink": {"spiffe_id": "spiffe://sagely/ground/uplink", "sds": "/run/spire/uplink", "minted_ago": 42.0, "error": null}, "workload_selector": "unix:uid:101", "tokens": [{"drone": "drone_105", "token_made": 5.2, "token_expires_in": 3594.8}]}
```

## Asking to join (J4)

With SPIRE, a spare of a client group asks to join before its PX4 starts.
`generate --spire` gives it a first tmux window, `Onboard`, which runs the
drone's helper (`client_drone/register.py`). Design: sections 4.4 to 4.6 of
the [onboarding design](../../../doc/20261203-design-join-and-missions.md).

```
spare n: helper --POST /register--> its Envoy --mTLS--> uplink (door.rego) --> gcs
gcs: SPIFFE ID from x-forwarded-client-cert, address from x-forwarded-for,
     MAC from /proc/net/arp --> gcs_opa (onboard.rego): refuse, ask or accept
```

1. The helper says `{name, sysid, group, model, time}`. The gcs sees the
   rest itself. The door's Envoy sets `x-forwarded-client-cert` with the
   caller's SPIFFE ID, and drops one that the caller sent. It appends the
   caller's address to `x-forwarded-for`; the gcs takes the last one. The
   MAC is the one in the ground's neighbour table for that address: the gcs
   shares the ground's network.
2. opa decides with `policy/onboard.rego`. Its input has your lists, the
   group's settings, the slot of the plan, and the drones there now. It
   answers:
   - **refuse**, with the reasons: a field is missing; the SVID names
     another drone; the address or the MAC is not in your lists; the name
     does not match the pattern, or a drone has it; the gcs has no such
     group, or the group is full, or does not take the model; or the plan
     has no such slot, or gives it another MAVLink ID or model;
   - **ask** you, when all pass: the group says `accept: operator` (the
     default), or the drone asks for another group than its slot's;
   - **accept**, when all pass and the group says `accept: policy`, or you
     accepted the drone before it asked.
3. Accepted: the drone joins the fleet, with the stage `accepted`, and the
   helper writes the file that its PX4 and etcd wait for. It may call the
   door, but only active drones reach the clusters, and take commands.
4. Every second, the gcs asks opa (`gcs/onboard/status`) about each accepted
   drone. `ready`: its PX4 sends HEARTBEAT and a position, and is in
   `standby` or `active` (PX4 says `standby` once its preflight checks
   pass). `active`: ready, and its etcd member votes, and its client calls
   the door. etcd's promote waits for `ready`.
5. Active: the gcs sets the stage and writes opa's data. Not active within
   `GCS_ACTIVE_TIMEOUT` (180 s) after the accept: `failed`. The drone leaves
   the fleet and etcd, and SPIRE evicts its agent.

The gcs keeps one record per drone, in its SQLite file: `pending`,
`approved` (you accepted it before it asked), `accepted`, `active`,
`refused` or `failed`. The policy's refusal lasts until the drone asks
again; the helper asks every 30 s, so a fix of your lists lets it in. Your
refusal lasts until you accept or forget the drone; a failure, until you
forget it. A drone that joined, and asks again (a new container), keeps its
state: the policy checks it again, but does not ask you.

```
$ curl -s localhost:8000/onboarding
{"settings": {"addresses": ["10.43.0.105"], "macs": ["02:42:0a:2b:00:69"], "name_pattern": "^drone_[0-9]{3}$"},
 "accept": {"survey": "operator"}, "active_timeout": 180.0,
 "drones": [{"drone": "drone_105", "state": "pending", "by": null, "approved": false,
             "reasons": ["you accept this group's drones"], "ready": false, "waits": [], "since": 4.2, "asked": 1.1,
             "request": {"name": "drone_105", "sysid": 105, "group": "survey", "model": "x500_sagely_cam", "time": 1796385600.0},
             "seen": {"principal": "spiffe://sagely/uav/drone_105", "source": "10.43.0.105", "mac": "02:42:0a:2b:00:69"}}]}
$ curl -s -X POST localhost:8000/onboarding/drone_105/accept
{"drone": "drone_105", "state": "accepted", "by": "operator", "approved": true, ...}
$ curl -s -X POST localhost:8000/onboarding/groups/inspect/accept
{"group": "inspect", "accept": "policy", "accepted": ["drone_106"], "not_accepted": {}}
```

An accepted drone's `waits` says what the gcs still waits for, e.g.
`PX4 is uninit, not standby: its preflight checks do not pass yet`, or
`its etcd member is learner, not voting`.

## Lost drones and leaders

- **A drone is lost** after 6 s without anything from it: no HEARTBEAT from
  its autopilot, and no call from its client.
- **A group's leader is lost** after 15 s without a call from it, or when its
  drone is lost. The client calls every 2 s (W6). The edge's
  `service_discovery` waited only 4 s for a heartbeat that came every 5 s, so
  it reported healthy leaders as crashed.
- **A new leader** usually tells the registry at once (`/notify-leader`).
  etcd elects it within 6 s of a crash, or at once when the old leader stops
  cleanly or moves.
- A check every second writes the events.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `GCS_DRONES` | `/etc/gcs/drones.json` | the drone list: `{"drones": [{"name", "sysid", "group", "address"}]}` |
| `GCS_ROUTER` | `127.0.0.1:14551` | `gcs_router`'s endpoint for the gcs |
| `GCS_OPERATOR` | `127.0.0.1:8000` | where the operator door listens |
| `GCS_DOOR` | `127.0.0.1:1343` | where the drone door listens, behind the uplink |
| `GCS_DB` | `/var/lib/gcs/gcs.db` | the registry's SQLite file |
| `GCS_CLUSTERS` | none | discovery: `edge=http://10.43.255.1:8080 cloud=http://10.43.255.1:9080` |
| `GCS_SYSID` | `250` | the gcs's MAVLink system id |
| `GCS_SLOTS` | none | the spares' slots: `{"slots": [{"name", "sysid", "group", "model", "address", "host", "mavlink_port"}]}` (J1) |
| `GCS_GROUPS` | none | the groups' first settings: `{"groups": {"survey": {"max_drones": 6, "models": ["x500"]}}}` (J1) |
| `GCS_OPA` | none | opa's API, e.g. `http://127.0.0.1:8181`: the gcs writes `data.drones` there (J1) |
| `GCS_ETCD` | none | etcd's plan: `{"members": [names], "spares": [names], "peer_port": 2380}` (J2). Without it, the door has no `/etcd/join`. |
| `GCS_SPIRE` | none | the SPIRE server's admin socket, e.g. `/run/spire/server/api.sock` (J3). Without it, no `/spire` calls. |
| `GCS_SPIRE_SDS` | none | the folder of the uplink's SDS files (J3). Needs `GCS_SPIRE`. Without it, the gcs mints nothing. |
| `GCS_SPIRE_BIN` | `spire-server` | the SPIRE server's command (J3) |
| `GCS_ONBOARD` | none | your first lists: `{"addresses": [...], "macs": [...], "name_pattern": "..."}` (J4). The gcs reads it only while it has no lists; later, `PUT /onboarding/settings`. Requests to join need `GCS_SPIRE` and `GCS_OPA` too; without slots (`GCS_SLOTS`), the policy refuses each one. |
| `GCS_ARP` | `/proc/net/arp` | the ground's neighbour table, for the MAC of a drone that asks (J4) |
| `GCS_ACTIVE_TIMEOUT` | `180` | the seconds from accept to `active`, from 10 to 3600 (J4). `generate` writes it from the deployment's `params.gcs.active_timeout`. |

## Develop

```
cd swarm_simulation/src/ground_control_station
uv sync
uv run pytest            # fake drones behind a fake gcs_router; both doors in one
                         # process; the drone's client against the door (test_client.py);
                         # spares that join, with a real opa if one is on the PATH
                         # (test_onboard.py); a fake spire-server (test_spire.py);
                         # spares that ask to join, with a real opa, and the drone's
                         # helper against the door (test_register.py)
opa test policy/         # the drone door's policy, and onboard.rego
GCS_DRONES=drones.json GCS_DB=gcs.db GCS_OPERATOR=127.0.0.1:8000 uv run python -m gcs
docker build -t sagely/gcs:0.7.0 .
```
