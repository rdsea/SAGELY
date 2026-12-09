"""A drone's client in its group (step W6; services design, 5.5 and 10.4).

Every drone, leader or not:
- takes part in its group's election in etcd (election.py), every 0.5 s;
- sends the registry a heartbeat every 2 s. The leader names itself, and a
  follower the leader it knows. So the registry sees every drone, and sees a
  leader step down;
- polls its commands every 3 s: a move to another group, and its group's task
  parameters.

Only the group's leader does the group's work (D34). It tells the registry
that it leads, adds to the group's counter every 5 s, and uploads images to
the cluster of send_to. When it stops leading, its work stops.

The registry is the gcs's drone door (W5). It takes the calls of the edge's
service_discovery and context_management, so with registry: edge (D16) the
client calls those. The edge has no GET /services, so there the uploads go to
a fixed data_url.

A move outlives a restart of the client: etcd keeps the drone's group at
/nodes/<drone>/group, as the client before W6 wrote it.

Since step J2, a drone with etcdctl in its config also runs etcd commands from
the gcs: add a spare as a learner, promote it, remove it (etcd_admin.py). It
posts each result; a promote that etcd refuses for now waits for the next
poll.
"""

import json
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
import yaml

from .election import Election, text
from .etcd_admin import EtcdAdmin, EtcdctlError, NotReady

log = logging.getLogger(__name__)

# The commands that the registry keeps for a drone (the gcs's registry.py).
MOVE = "change-group-or-id"
TASK = "change-task-parameter"
ETCD = "etcd"  # J2: for a member of etcd; each has an id, and gets a result
GROUP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")  # as the gcs checks
PEER_URL = re.compile(r"^http://[0-9.]+:[0-9]{1,5}$")  # an etcd peer, by address
REGISTRY_TIMEOUT = (2, 5)  # s: connect, read
UPLOAD_TIMEOUT = (2, 15)


@dataclass
class Settings:
    """A drone's entry in client_config.yaml, and the periods (seconds)."""

    name: str
    group: str
    server_url: str  # the registry: the gcs's drone door, or the edge
    send_to: Optional[str] = None  # the cluster for the uploads, from GET /services
    data_url: Optional[str] = None  # or a fixed URL (registry: edge)
    images: str = ""  # ds_path: the .jpg files that the leader uploads
    rate: float = 1.0  # uploads per second
    counter_increment: int = 1  # until the group's task parameters set it
    ttl: int = 6  # the leader's lease (election.py); etcd takes whole seconds
    tick: float = 0.5  # one round of the election
    heartbeat: float = 2.0
    commands: float = 3.0
    counter: float = 5.0
    discovery: float = 5.0  # asks GET /services again while it waits
    etcdctl: Optional[str] = None  # J2: runs the gcs's etcd commands with it


def load(path: str, drone_id: str) -> Tuple[Settings, str]:
    """The drone's entry in client_config.yaml, and its etcd endpoint."""
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    entry = data.get(drone_id) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        raise ValueError(f"{path} has no entry for drone {drone_id!r}")
    need = ("device_id", "group_id", "server_url", "ds_path", "rate", "etcd_host")
    missing = [key for key in need if not entry.get(key)]
    if missing:
        raise ValueError(f"{path}: {drone_id} has no {', '.join(missing)}")
    try:
        rate = float(entry["rate"])
    except (TypeError, ValueError):
        rate = 0.0
    if not rate > 0:
        raise ValueError(f"{path}: {drone_id}: rate {entry['rate']!r} is not above 0")
    settings = Settings(
        name=str(entry["device_id"]),
        group=str(entry["group_id"]),
        server_url=str(entry["server_url"]).rstrip("/"),
        send_to=entry.get("send_to"),
        data_url=entry.get("data_url"),
        images=str(entry["ds_path"]),
        rate=rate,
        etcdctl=entry.get("etcdctl"),
    )
    return settings, str(entry["etcd_host"])


def group_key(name: str) -> str:
    return f"/nodes/{name}/group"


def extract_synset_id(image_path: str) -> Optional[str]:
    """The synset id from '<name>_<synset>.(jpg|jpeg)'; None if not there."""
    name = os.path.splitext(os.path.basename(image_path))[0]
    parts = name.rsplit("_", 1)
    if len(parts) == 2 and parts[1]:
        return parts[1]
    return None


def _one(value: Any) -> Any:
    """The edge's context_management answered some values as [value]."""
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


class Door:
    """The registry's calls: the paths and bodies of the client before W6."""

    def __init__(self, url: str, name: str) -> None:
        self.url = url.rstrip("/")
        self.name = name
        self._local = threading.local()  # one session per thread

    def headers(self, group: str) -> Dict[str, str]:
        # Not base64: the gcs's opa and the edge's OPA read it as it is.
        return {"Authorization": f"Basic {self.name}:{group}"}

    def call(self, method: str, path: str, group: str, **kwargs: Any) -> Any:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
        answer = session.request(
            method,
            self.url + path,
            headers=self.headers(group),
            timeout=REGISTRY_TIMEOUT,
            **kwargs,
        )
        answer.raise_for_status()
        try:
            return answer.json()
        except ValueError:
            return None

    def notify(self, group: str) -> None:
        body = {"leader_id": self.name, "group_id": group}
        self.call("POST", "/notify-leader", group, json=body)

    def heartbeat(self, group: str, leader: str) -> Any:
        body = {"leader_id": leader, "group_id": group}
        return self.call("POST", "/heartbeat", group, json=body)

    def counter(self, group: str) -> int:
        answer = self.call("GET", "/get-counter", group, params={"group_id": group})
        value = _one(answer.get("counter") if isinstance(answer, dict) else None)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"no counter in the answer {answer!r}")
        return value

    def update_counter(self, group: str, value: int) -> None:
        body = {"leader_id": self.name, "group_id": group, "counter": value}
        self.call("POST", "/update-counter", group, json=body)

    def commands(self, group: str, kind: str) -> List[Any]:
        answer = self.call("GET", f"/get-command/{self.name}/{kind}", group)
        listed = answer.get("command") if isinstance(answer, dict) else None
        return listed if isinstance(listed, list) else []

    def delete_command(self, group: str, kind: str) -> None:
        try:
            self.call("DELETE", f"/get-command/{self.name}/{kind}", group)
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 404:
                raise  # a 404: there was nothing to delete

    def services(self, group: str) -> Dict[str, Any]:
        answer = self.call("GET", "/services", group)
        clusters = answer.get("clusters") if isinstance(answer, dict) else None
        return clusters if isinstance(clusters, dict) else {}

    def result(self, group: str, report: Dict[str, Any]) -> None:
        """What it did with an etcd command (J2)."""
        self.call("POST", f"/command-result/{self.name}", group, json=report)


class Uploads:
    """The leader's uploads, as before W6: a random .jpg from the folder at
    `rate` per second, in the multipart field "file", with the drone's header
    and a Timestamp in ms. The log line stays the same."""

    def __init__(self, folder: str, rate: float) -> None:
        self.folder = folder
        self.rate = rate

    def images(self) -> List[str]:
        try:
            names = os.listdir(self.folder)
        except OSError as e:
            log.error("cannot list the images in %s: %s", self.folder, e)
            return []
        return sorted(
            name
            for name in names
            if name.lower().endswith((".jpg", ".jpeg"))
            and os.path.isfile(os.path.join(self.folder, name))
        )

    def run(self, url: str, headers: Dict[str, str], stop: threading.Event) -> None:
        images = self.images()
        if not images:
            log.error("No .jpg/.jpeg files found in %s", self.folder)
            return
        log.info("uploading %g images per second to %s", self.rate, url)
        interval = 1.0 / self.rate
        session = requests.Session()  # keep-alive across uploads
        while not stop.is_set():
            path = os.path.join(self.folder, random.choice(images))
            try:
                with open(path, "rb") as f:
                    files = {"file": ("random_image", f.read(), "image/jpeg")}
                start = time.time()
                sent = dict(headers, Timestamp=str(int(start * 1000)))
                answer = session.post(
                    url, headers=sent, files=files, timeout=UPLOAD_TIMEOUT
                )
                answer.raise_for_status()
                try:
                    result = answer.json()
                except ValueError:
                    log.error("Response is not in JSON format")
                    result = None
                synset = extract_synset_id(path) or "unknown"
                log.info(
                    f"Response: {result}, Synset ID: {synset}, "
                    f"Time: {(time.time() - start) * 1000:.2f} ms"
                )
            except (requests.RequestException, OSError) as e:
                log.error(f"Request failed: {e}")
            stop.wait(interval)
        session.close()


class Member:
    """The drone's part in its group. start() runs it in threads; stop()
    resigns if it leads, so that another drone leads at once."""

    def __init__(
        self,
        settings: Settings,
        etcd: Any,
        door: Optional[Door] = None,
        uploads: Optional[Uploads] = None,
        clock: Callable[[], float] = time.monotonic,
        admin: Optional[EtcdAdmin] = None,
    ) -> None:
        self.settings = settings
        self.etcd = etcd
        self.door = door or Door(settings.server_url, settings.name)
        self.uploads = uploads  # None: the leader uploads nothing
        self.admin = admin  # None: it runs no etcd commands
        self.election = Election(etcd, settings.name, ttl=settings.ttl, clock=clock)
        self.group = settings.group
        self.counter_increment = settings.counter_increment
        self.leading = False
        self.registry_leader: Optional[str] = None  # what the heartbeats answer
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ready = threading.Event()  # the group is known
        self._work: Optional[threading.Event] = None  # set: the leader's work stops
        self._move: Optional[Tuple[str, threading.Event]] = None
        self._resign = True
        self._loops: List[threading.Thread] = []
        self._workers: List[threading.Thread] = []  # the leader's work

    def start(self) -> None:
        for loop in (self._elect, self._beat, self._poll):
            self._loops.append(self._spawn(loop))

    def stop(self, resign: bool = True, timeout: float = 5.0) -> None:
        """Stop the loops and the leader's work. With resign=False the lease
        is left to expire, as when the client crashes (for the tests)."""
        self._resign = resign
        self._stop.set()
        deadline = time.monotonic() + timeout
        for thread in self._loops:
            thread.join(max(0.0, deadline - time.monotonic()))
        for thread in list(self._workers):  # the election's loop ended their work
            thread.join(max(0.0, deadline - time.monotonic()))

    def move(self, group: str) -> threading.Event:
        """Move the drone to another group, from the election's thread. The
        event is set once it has moved."""
        done = threading.Event()
        with self._lock:
            self._move = (group, done)
        return done

    # ------------------------------------------------------------- the loops

    def _spawn(self, target: Callable[..., None], *args: Any) -> threading.Thread:
        name = f"{self.settings.name}{target.__name__}"
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        thread.start()
        return thread

    def _elect(self) -> None:
        self._load_group()
        self._ready.set()
        while not self._stop.is_set():
            self._apply_move()
            leads = self.election.step(self.group)
            if leads and not self.leading:
                self._lead()
            elif not leads and self.leading:
                self._follow()
            self._stop.wait(self.settings.tick)
        self._follow()
        if self._resign:
            self.election.resign()

    def _beat(self) -> None:
        self._ready.wait()
        name = self.settings.name
        failing = False
        while not self._stop.is_set():
            with self._lock:
                group = self.group
                leader = name if self.leading else (self.election.leader or "")
            try:
                answer = self.door.heartbeat(group, leader)
            except requests.RequestException as e:
                if not failing:
                    log.warning("%s: heartbeats to the registry fail: %s", name, e)
                failing = True
            else:
                if failing:
                    log.info("%s: heartbeats reach the registry again", name)
                failing = False
                said = answer.get("leader_id") if isinstance(answer, dict) else None
                if said != self.registry_leader:
                    log.info(
                        "%s: the registry names %s as leader of group %s",
                        name,
                        said,
                        group,
                    )
                    self.registry_leader = said
            self._stop.wait(self.settings.heartbeat)

    def _poll(self) -> None:
        self._ready.wait()
        while not self._stop.is_set():
            for kind in (MOVE, TASK):
                with self._lock:
                    group = self.group
                try:
                    # The registry answers for the group in the call's
                    # header: this one, also right after a move.
                    listed = self.door.commands(group, kind)
                except (requests.RequestException, ValueError) as e:
                    log.debug("%s: commands %s: %s", self.settings.name, kind, e)
                    continue
                done = [self._run(kind, command, group) for command in listed]
                if listed and all(done):
                    try:
                        self.door.delete_command(group, kind)
                    except requests.RequestException as e:
                        log.warning(
                            "%s: cannot delete %s: %s", self.settings.name, kind, e
                        )
            if self.admin is not None:
                self._poll_etcd()
            self._stop.wait(self.settings.commands)

    def _poll_etcd(self) -> None:
        """Run the etcd commands, and post each result. The gcs deletes a
        command when it has the result, unless etcd refused it for now."""
        with self._lock:
            group = self.group
        name = self.settings.name
        try:
            listed = self.door.commands(group, ETCD)
        except (requests.RequestException, ValueError) as e:
            log.debug("%s: commands %s: %s", name, ETCD, e)
            return
        for command in listed:
            report = self._run_etcd(command)
            if report is None:
                continue
            try:
                self.door.result(group, report)
            except requests.RequestException as e:
                # It stays queued, so the next poll runs it again: each step
                # can run twice (etcd_admin.py).
                log.warning("%s: cannot post the etcd result: %s", name, e)

    def _run_etcd(self, command: Any) -> Optional[Dict[str, Any]]:
        name = self.settings.name
        try:
            data = json.loads(command) if isinstance(command, str) else command
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            log.warning("%s: dropped an etcd command without an id: %r", name, command)
            return None
        report: Dict[str, Any] = {"id": data["id"]}
        op, spare, url = data.get("op"), data.get("name"), data.get("peer_url")
        if (
            not isinstance(spare, str)
            or not GROUP_NAME.match(spare)
            or not isinstance(url, str)
            or not PEER_URL.match(url)
        ):
            return {**report, "ok": False, "error": f"no drone or peer URL in {data!r}"}
        assert self.admin is not None
        try:
            if op == "add":
                result: Dict[str, Any] = self.admin.add(spare, url)
            elif op == "promote":
                result = {"done": self.admin.promote(url)}
            elif op == "remove":
                result = {"done": self.admin.remove(url)}
            else:
                return {**report, "ok": False, "error": f"no etcd operation {op!r}"}
        except NotReady as e:
            log.info("%s: etcd %s of %s waits: %s", name, op, spare, e)
            return {**report, "ok": False, "retry": True, "error": str(e)}
        except EtcdctlError as e:
            log.warning("%s: etcd %s of %s failed: %s", name, op, spare, e)
            return {**report, "ok": False, "error": str(e)}
        log.info("%s: etcd %s of %s: %s", name, op, spare, result)
        return {**report, "ok": True, "result": result}

    # ---------------------------------------------------------- the commands

    def _run(self, kind: str, command: Any, group: str) -> bool:
        """Run one command, read for this group; True when it is done and can
        be deleted."""
        name = self.settings.name
        try:
            data = json.loads(command) if isinstance(command, str) else command
        except ValueError:
            data = None
        if not isinstance(data, dict):
            log.warning(
                "%s: dropped a %s command that is no JSON object: %r",
                name,
                kind,
                command,
            )
            return True
        if kind == MOVE:
            other = data.get("new_node_id")
            if other and other != name:
                log.warning(
                    "%s ignores new_node_id %s: a drone keeps its name, which the "
                    "GCS's opa matches to its address",
                    name,
                    other,
                )
            target = data.get("new_group_id")
            if target is None or target == self.group:
                return True
            if not isinstance(target, str) or not GROUP_NAME.match(target):
                log.warning(
                    "%s: dropped a move to group %r: not a group name", name, target
                )
                return True
            return self.move(target).wait(10.0)
        increment = data.get("counter_increment")
        if (
            isinstance(increment, int)
            and not isinstance(increment, bool)
            and increment >= 0
        ):
            with self._lock:
                if group != self.group:
                    return True  # it moved after the read: these were its old group's
                if increment != self.counter_increment:
                    log.info(
                        "%s: counter increment %d, from the task parameters of "
                        "group %s",
                        name,
                        increment,
                        group,
                    )
                    self.counter_increment = increment
        elif increment is not None:
            log.warning(
                "%s: dropped counter_increment %r: not a count", name, increment
            )
        return True

    # ------------------------------------------------------------- the group

    def _load_group(self) -> None:
        """A move from before this start, kept in etcd. It counts only while
        client_config.yaml names the group that the drone moved from."""
        name = self.settings.name
        said = False
        while not self._stop.is_set():
            try:
                value = text(self.etcd.get(group_key(name))[0])
            except Exception as e:  # etcd is not up yet
                if not said:
                    log.warning("%s waits for etcd: %s", name, e)
                    said = True
                self._stop.wait(self.settings.tick)
                continue
            try:
                kept = json.loads(value) if value else None
            except ValueError:
                kept = None  # the client before W6 wrote the bare name
            if (
                isinstance(kept, dict)
                and kept.get("from") == self.settings.group
                and isinstance(kept.get("group"), str)
                and kept["group"] != self.group
            ):
                self.group = kept["group"]
                log.info(
                    "%s is in group %s: it moved there before this start",
                    name,
                    self.group,
                )
            return

    def _apply_move(self) -> None:
        with self._lock:
            move, self._move = self._move, None
        if move is None:
            return
        group, done = move
        name = self.settings.name
        if group != self.group:
            self._follow()
            self.election.resign()  # the old group elects another leader at once
            with self._lock:
                before, self.group = self.group, group
                # The task parameters are the group's: the new group's come
                # with the next poll.
                self.counter_increment = self.settings.counter_increment
            log.info("%s moved from group %s to %s", name, before, group)
            kept = json.dumps({"group": group, "from": self.settings.group})
            try:
                self.etcd.put(group_key(name), kept)
            except Exception as e:
                log.warning(
                    "%s cannot keep its group in etcd, so a restart "
                    "forgets the move: %s",
                    name,
                    e,
                )
        done.set()

    # ---------------------------------------------------- the leader's work

    def _lead(self) -> None:
        with self._lock:
            self.leading = True
            group = self.group
        work = self._work = threading.Event()
        self._workers = [t for t in self._workers if t.is_alive()]
        self._workers.append(self._spawn(self._count, group, work))
        if self.uploads is not None:
            self._workers.append(self._spawn(self._upload, group, work))

    def _follow(self) -> None:
        with self._lock:
            self.leading = False
        if self._work is not None:
            self._work.set()
            self._work = None

    def _count(self, group: str, work: threading.Event) -> None:
        """Tell the registry, then add to the group's counter."""
        name = self.settings.name
        try:
            self.door.notify(group)
            log.info("%s told the registry that it leads group %s", name, group)
        except requests.RequestException as e:
            log.warning(
                "%s could not tell the registry that it leads group %s; "
                "its heartbeats claim it: %s",
                name,
                group,
                e,
            )
        while not work.is_set():
            try:
                value = self.door.counter(group)
                if work.is_set():  # it stepped down or moved during the read
                    break
                self.door.update_counter(group, value + self.counter_increment)
            except (requests.RequestException, ValueError) as e:
                # Before W6, a failed read counted from 0: the progress was lost.
                log.warning("%s: the counter of group %s: %s", name, group, e)
            work.wait(self.settings.counter)

    def _upload(self, group: str, work: threading.Event) -> None:
        url = self._upload_url(group, work)
        if url is not None and self.uploads is not None:
            self.uploads.run(url, self.door.headers(group), work)

    def _upload_url(self, group: str, work: threading.Event) -> Optional[str]:
        """The send_to cluster's URL through the uplink, once it answers."""
        s = self.settings
        if s.data_url or not s.send_to:  # registry: edge, or an older config
            return (s.data_url or s.server_url).rstrip("/") + "/preprocessing"
        said = None
        while not work.is_set():
            try:
                clusters = self.door.services(group)
            except (requests.RequestException, ValueError) as e:
                state = f"cannot ask the registry for the clusters: {e}"
            else:
                cluster = clusters.get(s.send_to)
                if not isinstance(cluster, dict) or not cluster.get("url"):
                    known = ", ".join(clusters) or "none"
                    state = (
                        f"the registry knows no cluster {s.send_to} (it knows {known})"
                    )
                elif not cluster.get("answers"):
                    state = (
                        f"cluster {s.send_to} at {cluster['url']} does not answer yet"
                    )
                else:
                    url = str(cluster["url"]).rstrip("/") + "/preprocessing"
                    log.info("%s uploads to cluster %s: %s", s.name, s.send_to, url)
                    return url
            if state != said:
                log.warning("%s waits to upload: %s", s.name, state)
                said = state
            work.wait(s.discovery)
        return None
