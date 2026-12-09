"""Step J3 (doc/20261203-design-join-and-missions.md, 4.3): join tokens from
the SPIRE server, the drones' workload entries, the uplink's certificate as
Envoy SDS files, and evictions when a drone leaves.

FakeSpire answers as spire-server 1.16.0 does with -output json (checked in
its sources: cmd/spire-server/cli and pkg/common/cliprinter): proto field
names, int64 numbers as strings, bytes as base64; an error is "Error: ..." on
stderr with exit code 1. BatchCreateEntry's and BatchDeleteEntry's failed
results still exit 0. Evicting a join-token agent deletes its alias entry
(createJoinTokenRegistrationEntry, in pkg/server/api/agent/v1/service.go).
"""

import asyncio
import base64
import json
import subprocess
import time
import uuid
from pathlib import Path

import httpx
import pytest

from gcs.api import make_app
from gcs.config import Settings
from gcs.discovery import Clusters
from gcs.link import Link
from gcs.spire import (
    AGENT_PREFIX,
    BUNDLE_FILE,
    BUNDLE_SECRET,
    ENVOY_SELECTOR,
    SECRET,
    SVID_FILE,
    UPLINK_ID,
    UPLINK_SECRET,
    Identity,
    Minted,
    NotPlanned,
    SpireError,
    SpireServer,
    node_id,
    pem,
    sds_files,
    uav_id,
    write_sds,
)

from test_onboard import ground  # isort: skip

SOCKET = Path("/run/spire/server/api.sock")
CA = b"\x30\x82ca-der"  # stands for DER: the gcs only moves the bytes
LEAF = b"\x30\x82leaf-der"
KEY = b"\x30\x82key-der"


def _id(text: str) -> dict:
    trust_domain, _, path = text.removeprefix("spiffe://").partition("/")
    return {"trust_domain": trust_domain, "path": "/" + path}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class FakeSpire:
    """The spire-server command, as subprocess.run runs it."""

    def __init__(self, now: float = 5000.0) -> None:
        self.now = now
        self.entries: list = []
        self.tokens: dict = {}  # value -> expires
        self.agents: set = set()  # attested agents
        self.calls: list = []
        self.down = False
        self.late_entry = False  # another caller makes the entry meanwhile
        self.evict_fails = False
        self.delay = 0.0  # seconds per call, as a real process takes
        self.mint_ttls: list = []

    def attest(self, token: str) -> str:
        """The drone's agent uses its token, once."""
        assert token in self.tokens, "the token is unknown or used"
        del self.tokens[token]
        agent = AGENT_PREFIX + token
        self.agents.add(agent)
        return agent

    def __call__(self, command, capture_output, text, timeout):
        assert capture_output and text and timeout > 0
        assert command[0] == "spire-server"
        assert command[-4:] == ["-socketPath", str(SOCKET), "-output", "json"]
        self.calls.append(command[1:-4])
        time.sleep(self.delay)
        if self.down:
            return self._error(
                'connection error: desc = "transport: Error while dialing: dial unix '
                f'{SOCKET}: connect: no such file or directory"'
            )
        words, flags = command[1:3], self._flags(command[3:-4])
        handler = {
            ("token", "generate"): self._token,
            ("entry", "show"): self._show,
            ("entry", "create"): self._create,
            ("entry", "delete"): self._delete,
            ("agent", "evict"): self._evict,
            ("bundle", "show"): self._bundle,
            ("x509", "mint"): self._mint,
        }[tuple(words)]
        answer = handler(flags)
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        return subprocess.CompletedProcess(command, 0, json.dumps(answer) + "\n", "")

    @staticmethod
    def _flags(args):
        flags: dict = {}
        for name, value in zip(args[::2], args[1::2]):
            assert name.startswith("-"), args
            flags.setdefault(name[1:], []).append(value)
        return {k: v if k == "selector" else v[0] for k, v in flags.items()}

    @staticmethod
    def _error(text: str) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 1, "", f"Error: {text}\n")

    def _entry(self, spiffe_id, parent_id, selectors, entry_id=None):
        types = [s.split(":", 1) for s in selectors]
        entry = {
            "spiffe_id": _id(spiffe_id),
            "parent_id": _id(parent_id),
            "selectors": [{"type": t, "value": v} for t, v in types],
            "x509_svid_ttl": 0,
            "federates_with": [],
            "admin": False,
            "downstream": False,
            "expires_at": "0",
            "dns_names": [],
            "revision_number": "0",
            "store_svid": False,
            "jwt_svid_ttl": 0,
            "hint": "",
            "created_at": str(int(self.now)),
        }
        if entry_id is not None:
            entry = {"id": entry_id, **entry}
        return entry

    def _token(self, flags):
        value = str(uuid.uuid4())
        self.tokens[value] = self.now + int(flags["ttl"])
        parent = AGENT_PREFIX + value
        # SPIRE's alias entry (pkg/server/api/agent/v1/service.go).
        self.entries.append(
            self._entry(
                flags["spiffeID"], parent, [f"spiffe_id:{parent}"], f"alias-{value}"
            )
        )
        return {"value": value, "expires_at": str(int(self.tokens[value]))}

    def _show(self, flags):
        found = [
            e
            for e in self.entries
            if f"spiffe://{e['spiffe_id']['trust_domain']}{e['spiffe_id']['path']}"
            == flags["spiffeID"]
        ]
        return {"entries": found, "next_page_token": ""}

    def _create(self, flags):
        new = self._entry(flags["spiffeID"], flags["parentID"], flags["selector"])
        if self.late_entry:
            self.late_entry = False
            self.entries.append({"id": "made-meanwhile", **new})
        for entry in self.entries:
            same = {k: entry[k] for k in ("spiffe_id", "parent_id", "selectors")}
            if same == {k: new[k] for k in same}:
                status = {"code": 6, "message": "similar entry already exists"}
                return {"results": [{"status": status, "entry": new}]}
        made = {"id": str(uuid.uuid4()), **new}
        self.entries.append(made)
        return {"results": [{"status": {"code": 0, "message": "OK"}, "entry": made}]}

    def _delete(self, flags):
        entry_id = flags["entryID"]
        before = len(self.entries)
        self.entries = [e for e in self.entries if e.get("id") != entry_id]
        if len(self.entries) == before:
            status = {"code": 5, "message": "entry not found"}
        else:
            status = {"code": 0, "message": "OK"}
        return {"results": [{"status": status, "id": entry_id}]}

    def _evict(self, flags):
        agent = flags["spiffeID"]
        if self.evict_fails:
            return self._error(
                "rpc error: code = Internal desc = failed to remove agent"
            )
        if agent not in self.agents:
            return self._error("rpc error: code = NotFound desc = agent not found")
        self.agents.discard(agent)
        # The alias entry goes with the agent (deleteAttestedNodeAndSelectors).
        self.entries = [e for e in self.entries if e["parent_id"] != _id(agent)]
        return {}

    def aliases(self, name: str) -> list:
        """The tokens whose alias entries give the drone's node ID."""
        return [
            e["parent_id"]["path"].rsplit("/", 1)[-1]
            for e in self.entries
            if e["spiffe_id"] == _id(node_id(name))
        ]

    def _bundle(self, flags):
        return {
            "trust_domain": "sagely",
            "x509_authorities": [{"asn1": _b64(CA), "tainted": False}],
            "jwt_authorities": [],
            "refresh_hint": "0",
            "sequence_number": "1",
            "wit_authorities": [],
        }

    def _mint(self, flags):
        assert flags["spiffeID"] == UPLINK_ID
        self.mint_ttls.append(flags["ttl"])
        return {
            "x509_svid": [_b64(LEAF)],
            "private_key": _b64(KEY),
            "root_cas": [_b64(CA)],
        }


def server(fake: FakeSpire) -> SpireServer:
    return SpireServer(SOCKET, run=fake)


def identity(tmp_path: Path, fake: FakeSpire, sds=None):
    fleet, registry, onboarding, _ = ground(tmp_path)
    registry.wall = lambda: fake.now
    return (
        Identity(server(fake), fleet, registry, onboarding.slots, sds),
        registry,
        onboarding,
    )


# ------------------------------------------------------------ the command


def test_a_token_names_its_agent():
    fake = FakeSpire()
    token, expires = server(fake).token(node_id("drone_105"), 600)
    assert token in fake.tokens and expires == 5600.0
    assert fake.calls == [
        [
            "token",
            "generate",
            "-spiffeID",
            "spiffe://sagely/node/drone_105",
            "-ttl",
            "600",
        ]
    ]
    # SPIRE maps the token's agent to the drone's node ID.
    alias = fake.entries[0]
    assert alias["parent_id"] == _id(AGENT_PREFIX + token)
    assert alias["spiffe_id"] == _id("spiffe://sagely/node/drone_105")


def test_an_entry_is_made_once():
    fake = FakeSpire()
    spire = server(fake)
    first = spire.ensure_entry(
        uav_id("drone_105"), node_id("drone_105"), [ENVOY_SELECTOR]
    )
    again = spire.ensure_entry(
        uav_id("drone_105"), node_id("drone_105"), [ENVOY_SELECTOR]
    )
    assert first == again
    assert [c[:2] for c in fake.calls] == [
        ["entry", "show"],
        ["entry", "create"],
        ["entry", "show"],
    ]
    assert fake.calls[1] == [
        "entry",
        "create",
        "-spiffeID",
        "spiffe://sagely/uav/drone_105",
        "-parentID",
        "spiffe://sagely/node/drone_105",
        "-selector",
        "unix:uid:101",
    ]
    # Another selector is another entry.
    other = spire.ensure_entry(
        uav_id("drone_105"), node_id("drone_105"), ["unix:uid:0"]
    )
    assert other != first


def test_an_entry_made_meanwhile_is_found():
    fake = FakeSpire()
    fake.late_entry = True
    found = server(fake).ensure_entry(
        uav_id("drone_105"), node_id("drone_105"), [ENVOY_SELECTOR]
    )
    assert found == "made-meanwhile"


def test_evict():
    fake = FakeSpire()
    spire = server(fake)
    token, _ = spire.token(node_id("drone_105"), 600)
    agent = fake.attest(token)
    assert spire.evict(agent) is True
    assert spire.evict(agent) is False  # NotFound: gone already
    fake.down = True
    with pytest.raises(SpireError, match="no such file"):
        spire.evict(agent)


def test_aliases_and_delete_entry():
    fake = FakeSpire()
    spire = server(fake)
    node = node_id("drone_105")
    one, _ = spire.token(node, 600)
    two, _ = spire.token(node, 600)
    spire.ensure_entry(uav_id("drone_105"), node, [ENVOY_SELECTOR])  # not an alias
    found = spire.aliases(node)
    assert found == [
        (f"alias-{one}", AGENT_PREFIX + one),
        (f"alias-{two}", AGENT_PREFIX + two),
    ]
    assert spire.aliases(node_id("drone_104")) == []
    assert spire.delete_entry(f"alias-{one}") is True
    assert spire.delete_entry(f"alias-{one}") is False  # NotFound
    assert [c[:4] for c in fake.calls[-2:]] == [
        ["entry", "delete", "-entryID", f"alias-{one}"]
    ] * 2
    assert fake.aliases("drone_105") == [two]


@pytest.mark.parametrize(
    "out, message",
    [
        (
            {"results": [{"status": {"code": 7, "message": "no"}, "id": "x"}]},
            "code 7: no",
        ),
        ({"results": []}, "without a result"),
        ({}, "without a result"),
    ],
)
def test_a_delete_answer_that_the_gcs_cannot_use(out, message):
    answer = subprocess.CompletedProcess([], 0, json.dumps(out), "")
    with pytest.raises(SpireError, match=message):
        SpireServer(SOCKET, run=lambda *a, **k: answer).delete_entry("x")


def test_the_bundle_and_a_minted_svid_are_pem():
    fake = FakeSpire()
    spire = server(fake)
    assert spire.bundle() == pem("CERTIFICATE", CA)
    assert pem("CERTIFICATE", CA).startswith("-----BEGIN CERTIFICATE-----\n")
    assert base64.b64encode(CA).decode() in pem("CERTIFICATE", CA)
    minted = spire.mint(UPLINK_ID, 3600)
    assert minted == Minted(
        chain=pem("CERTIFICATE", LEAF),
        key=pem("PRIVATE KEY", KEY),
        bundle=pem("CERTIFICATE", CA),
    )
    assert fake.mint_ttls == ["3600s"]  # a Go duration


def test_long_pem_lines_wrap_at_64():
    text = pem("CERTIFICATE", bytes(range(256)))
    body = text.splitlines()[1:-1]
    assert all(len(line) == 64 for line in body[:-1]) and len(body[-1]) <= 64
    assert base64.b64decode("".join(body)) == bytes(range(256))


@pytest.mark.parametrize(
    "answer, message",
    [
        (subprocess.CompletedProcess([], 1, "", "Error: boom\n"), "boom"),
        (subprocess.CompletedProcess([], 2, "", ""), "exited with 2"),
        (subprocess.CompletedProcess([], 0, "Token: x\n", ""), "not JSON"),
        (subprocess.CompletedProcess([], 0, '{"value": "a b"}', ""), "no token"),
        (subprocess.CompletedProcess([], 0, '{"value": "abcdefgh"}', ""), "expires_at"),
        (subprocess.CompletedProcess([], 0, "[]", ""), "no token"),
    ],
)
def test_answers_that_the_gcs_cannot_use(answer, message):
    spire = SpireServer(SOCKET, run=lambda *a, **k: answer)
    with pytest.raises(SpireError, match=message):
        spire.token(node_id("drone_105"), 600)


def test_a_missing_command_or_a_slow_one():
    def missing(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "spire-server")

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    for run, message in ((missing, "No such file"), (slow, "timed out")):
        with pytest.raises(SpireError, match=message):
            SpireServer(SOCKET, run=run).bundle()


@pytest.mark.parametrize(
    "out, message",
    [
        ({"x509_svid": [], "private_key": "", "root_cas": []}, "no certificates"),
        (
            {"x509_svid": ["%%"], "private_key": "a2V5", "root_cas": ["Y2E="]},
            "not base64",
        ),
        ({"x509_svid": ["bGVhZg=="], "root_cas": ["Y2E="]}, "private_key"),
    ],
)
def test_a_mint_answer_that_the_gcs_cannot_use(out, message):
    answer = subprocess.CompletedProcess([], 0, json.dumps(out), "")
    with pytest.raises(SpireError, match=message):
        SpireServer(SOCKET, run=lambda *a, **k: answer).mint(UPLINK_ID, 60)


# ----------------------------------------------------------- the SDS files


def test_the_sds_files(tmp_path):
    minted = Minted(chain="CHAIN\n", key="KEY\n", bundle="BUNDLE\n")
    files = sds_files(minted)
    assert list(files) == [BUNDLE_FILE, SVID_FILE]  # the bundle first
    bundle = json.loads(files[BUNDLE_FILE])
    assert bundle == {
        "resources": [
            {
                "@type": SECRET,
                "name": BUNDLE_SECRET,
                "validation_context": {"trusted_ca": {"inline_string": "BUNDLE\n"}},
            }
        ]
    }
    svid = json.loads(files[SVID_FILE])["resources"][0]
    assert svid["name"] == UPLINK_SECRET
    assert svid["tls_certificate"] == {
        "certificate_chain": {"inline_string": "CHAIN\n"},
        "private_key": {"inline_string": "KEY\n"},
    }
    write_sds(tmp_path, minted)
    assert sorted(p.name for p in tmp_path.iterdir()) == [BUNDLE_FILE, SVID_FILE]
    assert json.loads((tmp_path / SVID_FILE).read_text()) == json.loads(
        files[SVID_FILE]
    )
    # Readable by the uplink's Envoy (uid 101), in the volume that only the
    # gcs and the uplink mount.
    assert (tmp_path / SVID_FILE).stat().st_mode & 0o044 == 0o044


# -------------------------------------------------------------- identity


def test_a_token_for_a_drone_of_the_plan(tmp_path):
    async def scenario():
        fake = FakeSpire()
        ids, registry, _ = identity(tmp_path, fake)
        answer = await ids.token("drone_105", 600)  # a slot
        assert answer["drone"] == "drone_105"
        assert answer["spiffe_id"] == "spiffe://sagely/uav/drone_105"
        assert answer["node_id"] == "spiffe://sagely/node/drone_105"
        assert answer["expires_at"] == 5600.0
        assert answer["bundle"] == pem("CERTIFICATE", CA)
        assert answer["token"] in fake.tokens
        # The Envoy of the drone's agent gets the drone's SVID.
        workload = [e for e in fake.entries if e["selectors"][0]["type"] == "unix"]
        assert [(e["spiffe_id"], e["parent_id"]) for e in workload] == [
            (
                _id("spiffe://sagely/uav/drone_105"),
                _id("spiffe://sagely/node/drone_105"),
            )
        ]
        assert (await ids.token("drone_101"))["drone"] == "drone_101"  # in drones.json
        with pytest.raises(NotPlanned, match="drone_199"):
            await ids.token("drone_199")
        # The events never hold a token.
        events = json.dumps(registry.events())
        assert answer["token"] not in events
        spire = [e for e in registry.events() if e["kind"] == "spire_token"]
        assert [(e["drone"], e["group"]) for e in spire] == [
            ("drone_105", "inspect"),
            ("drone_101", "survey"),
        ]

    asyncio.run(scenario())


def test_a_new_token_evicts_the_earlier_agent(tmp_path):
    async def scenario():
        fake = FakeSpire()
        ids, registry, _ = identity(tmp_path, fake)
        first = await ids.token("drone_105")
        assert "earlier" not in registry.events()[-1]["detail"]
        second = await ids.token("drone_105")  # the first was never used
        last = [e for e in registry.events() if e["kind"] == "spire_token"][-1]
        assert last["detail"]["earlier"] == "token revoked"
        # SPIRE lets an unused token expire, but it gives no drone's ID now.
        assert first["token"] in fake.tokens
        assert fake.aliases("drone_105") == [second["token"]]
        agent = fake.attest(second["token"])
        third = await ids.token("drone_105")
        assert agent not in fake.agents
        last = [e for e in registry.events() if e["kind"] == "spire_token"][-1]
        assert last["detail"]["earlier"] == "evicted"
        assert fake.aliases("drone_105") == [third["token"]]

    asyncio.run(scenario())


def test_the_server_knows_the_agents_that_the_gcs_forgot(tmp_path):
    """The gcs's database goes with `docker compose down`; the server's
    volume stays. A new gcs still evicts the drone's agent."""

    async def scenario():
        fake = FakeSpire()
        ids, _, _ = identity(tmp_path, fake)
        agent = fake.attest((await ids.token("drone_105"))["token"])
        ids, registry, _ = identity(tmp_path, fake)  # a new, empty database
        assert ids.view()["tokens"] == []
        fresh = await ids.token("drone_105")
        assert agent not in fake.agents
        assert registry.events()[-1]["detail"]["earlier"] == "evicted"
        assert fake.aliases("drone_105") == [fresh["token"]]
        ids, _, _ = identity(tmp_path, fake)
        assert await ids.leave("drone_105") == "token revoked"
        assert fake.aliases("drone_105") == []

    asyncio.run(scenario())


def test_no_new_token_while_the_earlier_agent_stays(tmp_path):
    async def scenario():
        fake = FakeSpire()
        ids, _, _ = identity(tmp_path, fake)
        agent = fake.attest((await ids.token("drone_105"))["token"])
        fake.evict_fails = True
        with pytest.raises(SpireError, match="failed to remove agent"):
            await ids.token("drone_105")
        assert fake.tokens == {} and agent in fake.agents

    asyncio.run(scenario())


def test_two_tokens_at_once_leave_one(tmp_path):
    async def scenario():
        fake = FakeSpire()
        fake.delay = 0.01  # without the lock, the calls overlap
        ids, _, _ = identity(tmp_path, fake)
        made = await asyncio.gather(*(ids.token("drone_105") for _ in range(3)))
        assert len(fake.aliases("drone_105")) == 1
        assert fake.aliases("drone_105")[0] in [m["token"] for m in made]

    asyncio.run(scenario())


def test_a_drone_that_leaves_loses_its_agent(tmp_path):
    async def scenario():
        fake = FakeSpire()
        ids, registry, onboarding = identity(tmp_path, fake)
        onboarding.admit("drone_105")
        token = (await ids.token("drone_105"))["token"]
        agent = fake.attest(token)
        assert await ids.leave("drone_105") == "evicted"
        assert agent not in fake.agents
        assert await ids.leave("drone_105") is None  # no token any more
        assert await ids.leave("drone_103") is None  # never had one
        evicted = [e for e in registry.events() if e["kind"] == "spire_evicted"]
        assert [(e["drone"], e["detail"]) for e in evicted] == [
            ("drone_105", {"agent": "evicted"})
        ]
        # The server is down: the drone still leaves, and the event says so.
        await ids.token("drone_104")
        fake.down = True
        what = await ids.leave("drone_104")
        assert what.startswith("not evicted: connection error")

    asyncio.run(scenario())


def test_the_tokens_outlive_a_restart(tmp_path):
    async def scenario():
        fake = FakeSpire()
        db = tmp_path / "gcs.db"
        fleet, registry, onboarding, _ = ground(tmp_path, db)
        registry.wall = lambda: fake.now
        ids = Identity(server(fake), fleet, registry, onboarding.slots)
        agent = fake.attest((await ids.token("drone_105"))["token"])
        registry.close()
        fleet, registry, onboarding, _ = ground(tmp_path, db)
        ids = Identity(server(fake), fleet, registry, onboarding.slots)
        assert await ids.leave("drone_105") == "evicted"
        assert agent not in fake.agents
        registry.close()

    asyncio.run(scenario())


def test_the_uplinks_certificate(tmp_path):
    async def scenario():
        fake = FakeSpire()
        fake.down = True
        ids, _, _ = identity(tmp_path, fake, sds=tmp_path)
        ids.mint_every = 0.05
        task = asyncio.create_task(ids.run(retry=0.01))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if ids.mint_error:
                break
        assert "no such file" in ids.mint_error
        assert not (tmp_path / SVID_FILE).exists()
        assert ids.view()["uplink"]["minted_ago"] is None
        fake.down = False
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(fake.mint_ttls) >= 2:
                break
        task.cancel()
        assert len(fake.mint_ttls) >= 2  # again after mint_every
        svid = json.loads((tmp_path / SVID_FILE).read_text())["resources"][0]
        assert svid["tls_certificate"]["private_key"]["inline_string"] == pem(
            "PRIVATE KEY", KEY
        )
        view = ids.view()["uplink"]
        assert view["error"] is None and view["minted_ago"] == 0.0
        assert view["spiffe_id"] == "spiffe://sagely/ground/uplink"

    asyncio.run(scenario())


def test_without_a_folder_no_mint(tmp_path):
    async def scenario():
        fake = FakeSpire()
        ids, _, _ = identity(tmp_path, fake)
        await asyncio.wait_for(ids.run(), 1)  # returns at once
        assert fake.mint_ttls == []

    asyncio.run(scenario())


# ------------------------------------------------------- the operator door


def test_the_operator_door(tmp_path):
    async def scenario():
        fake = FakeSpire()
        ids, registry, onboarding = identity(tmp_path, fake)
        fleet = onboarding.fleet
        link = Link(("127.0.0.1", 9), 250, fleet.update)  # not opened
        app = make_app(
            fleet, link, registry, Clusters([]), Settings(), onboarding, identity=ids
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gcs"
        ) as http:
            answer = await http.post("/spire/tokens/drone_105?ttl=900")
            assert answer.status_code == 200, answer.text
            token = answer.json()["token"]
            assert answer.json()["expires_at"] == 5900.0
            assert (await http.post("/spire/tokens/drone_199")).status_code == 404
            assert (
                await http.post("/spire/tokens/drone_105?ttl=10")
            ).status_code == 422
            view = (await http.get("/spire")).json()
            assert [t["drone"] for t in view["tokens"]] == ["drone_105"]
            assert token not in json.dumps(view)

            assert (await http.post("/slots/drone_105/admit")).status_code == 200
            fake.attest(token)
            answer = await http.delete("/drones/drone_105")
            assert answer.json() == {
                "left": "drone_105",
                "group": "inspect",
                "spire_agent": "evicted",
            }
            fake.down = True
            answer = await http.post("/spire/tokens/drone_105")
            assert answer.status_code == 502
            assert "the SPIRE server" in answer.json()["detail"]

        plain = make_app(fleet, link, registry, Clusters([]), Settings(), onboarding)
        transport = httpx.ASGITransport(app=plain)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gcs"
        ) as http:
            assert (await http.post("/spire/tokens/drone_105")).status_code == 404
            assert (await http.get("/spire")).status_code == 404
            assert (await http.post("/slots/drone_105/admit")).status_code == 200
            answer = await http.delete("/drones/drone_105")
            assert "spire_agent" not in answer.json()

    asyncio.run(scenario())


def test_the_settings():
    settings = Settings.from_env(
        {
            "GCS_SPIRE": "/run/spire/server/api.sock",
            "GCS_SPIRE_SDS": "/run/spire/uplink",
        }
    )
    assert settings.spire == Path("/run/spire/server/api.sock")
    assert settings.spire_sds == Path("/run/spire/uplink")
    assert settings.spire_bin == "spire-server"
    assert Settings.from_env({}).spire is None
    with pytest.raises(ValueError, match="GCS_SPIRE"):
        Settings.from_env({"GCS_SPIRE_SDS": "/run/spire/uplink"})
