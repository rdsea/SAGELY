"""The gcs, step W4 (ground services plan, 5.2): drone state from MAVLink, and
commands to one drone or a group, against a fake gcs_router with fake drones.
The registry and the drone door (W5) are in test_registry.py."""

import asyncio
import contextlib
import json
import math
import re

import httpx
import pytest
from fake_swarm import LAND, FakeDrone, FakeSwarm
from pymavlink import mavutil
from pymavlink.dialects.v20 import common as mavlink

from gcs import __main__ as entry
from gcs.api import make_app
from gcs.commands import run
from gcs.config import Settings
from gcs.discovery import Clusters
from gcs.fleet import Drone, Fleet, mode_name
from gcs.link import Link
from gcs.registry import Registry

FAST = Settings(timeout=0.1, retries=3, link_timeout=0.5)
ARM = mavlink.MAV_CMD_COMPONENT_ARM_DISARM


def listed(*sysids: int, group: str = "survey"):
    return [
        Drone(name=f"drone_{n}", sysid=n, group=group, address=f"10.43.1.{n}")
        for n in sysids
    ]


async def until(condition, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not condition():
        if loop.time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def ground(fakes, drones=None, settings: Settings = FAST):
    """A fake swarm, and the gcs's link to it, once the drones are heard."""
    swarm = FakeSwarm(fakes)
    address = await swarm.start()
    fleet = Fleet(
        drones if drones is not None else listed(*(f.sysid for f in fakes)),
        link_timeout=settings.link_timeout,
    )
    link = Link(address, settings.sysid, fleet.update, heartbeat_period=0.05)
    await link.open()
    try:
        await until(
            lambda: all(
                fleet.connected(d) for d in fleet.all() if d.sysid in swarm.drones
            )
        )
        yield swarm, fleet, link
    finally:
        link.close()
        swarm.stop()


def command(fleet, link, name: str, do: str, alt: float = 10.0):
    return run(link, fleet, fleet.get(name), do, alt, FAST)


# ---------------------------------------------------------------- the state


def test_mode_names_match_pymavlink():
    # pymavlink's names, except the ones PX4 and QGC show otherwise.
    ours = {"LOITER": "hold", "FOLLOWME": "follow_target", "RTGS": "auto 7"}
    for name, (_, main, sub) in mavutil.px4_map.items():
        custom = (main << 16) | (sub << 24)
        expected = ours.get(name, name.lower())
        assert mode_name(mavlink.MAV_AUTOPILOT_PX4, custom) == expected, name
    assert mode_name(mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, 5) == "custom 5"


def test_the_gcs_sends_heartbeats_and_sees_the_drones():
    async def scenario():
        async with ground([FakeDrone(101), FakeDrone(102)]) as (swarm, fleet, link):
            beats = [m for m in swarm.heard if m.get_type() == "HEARTBEAT"]
            assert beats and beats[0].get_srcSystem() == 250
            assert beats[0].type == mavlink.MAV_TYPE_GCS
            view = fleet.view(fleet.get("drone_101"))
            assert view["last_seen"] is not None and view["last_seen"] < 0.5
            del view["last_seen"]
            assert view == {
                "name": "drone_101",
                "sysid": 101,
                "group": "survey",
                "address": "10.43.1.101",
                "stage": "active",
                "connected": True,
                "armed": False,
                "mode": "hold",
                "state": "standby",
                "position": {
                    "lat": 60.1867,
                    "lon": 24.8283,
                    "alt": 100.0,
                    "rel_alt": 0.0,
                },
                "battery": {"percent": 87, "voltage": 15.8},
                "status_text": "",
            }
            assert fleet.unknown == set()

    asyncio.run(scenario())


def test_vehicles_that_are_not_listed_are_reported():
    async def scenario():
        fakes = [FakeDrone(101), FakeDrone(150)]
        async with ground(fakes, drones=listed(101)) as (swarm, fleet, link):
            await until(lambda: fleet.unknown == {150})

    asyncio.run(scenario())


def test_a_drone_that_is_not_heard_is_offline():
    async def scenario():
        async with ground([FakeDrone(101)], drones=listed(101, 109)) as (
            swarm,
            fleet,
            link,
        ):
            assert fleet.view(fleet.get("drone_109"))["connected"] is False
            assert await command(fleet, link, "drone_109", "arm") == {
                "result": "offline"
            }
            assert not any(m.get_type() == "COMMAND_LONG" for m in swarm.heard)

    asyncio.run(scenario())


# ------------------------------------------------------------- the commands


def test_a_command_is_acked_and_the_state_follows():
    async def scenario():
        async with ground([FakeDrone(101)]) as (swarm, fleet, link):
            assert await command(fleet, link, "drone_101", "arm") == {
                "result": "accepted"
            }
            assert swarm.drones[101].received == [(ARM, 0, [1, 0, 0, 0, 0, 0, 0])]
            await until(lambda: fleet.get("drone_101").armed)
            assert fleet.get("drone_101").state == "active"

    asyncio.run(scenario())


def test_a_refusal_says_why():
    async def scenario():
        async with ground([FakeDrone(101, behaviour="deny")]) as (swarm, fleet, link):
            assert await command(fleet, link, "drone_101", "arm") == {
                "result": "denied",
                "reason": "Preflight Fail: test",
            }

    asyncio.run(scenario())


def test_a_lost_ack_is_tried_again_with_confirmation_plus_one():
    async def scenario():
        async with ground([FakeDrone(101, behaviour="drop_first")]) as (
            swarm,
            fleet,
            link,
        ):
            assert await command(fleet, link, "drone_101", "arm") == {
                "result": "accepted"
            }
            assert [c for _, c, _ in swarm.drones[101].received] == [0, 1]

    asyncio.run(scenario())


def test_no_ack_after_three_tries_is_a_timeout():
    async def scenario():
        async with ground([FakeDrone(101, behaviour="silent")]) as (swarm, fleet, link):
            assert await command(fleet, link, "drone_101", "arm") == {
                "result": "timeout"
            }
            assert [c for _, c, _ in swarm.drones[101].received] == [0, 1, 2]

    asyncio.run(scenario())


def test_in_progress_waits_without_sending_again():
    async def scenario():
        async with ground([FakeDrone(101, behaviour="in_progress")]) as (
            swarm,
            fleet,
            link,
        ):
            assert await command(fleet, link, "drone_101", "rtl") == {
                "result": "accepted"
            }
            assert len(swarm.drones[101].received) == 1

    asyncio.run(scenario())


def test_takeoff_sets_takeoff_mode_then_arms_and_climbs_from_home():
    async def scenario():
        fake = FakeDrone(101, alt=100.0, rel_alt=0.0)
        async with ground([fake]) as (swarm, fleet, link):
            assert await command(fleet, link, "drone_101", "takeoff", alt=20) == {
                "result": "accepted"
            }
            (takeoff, _, p), (arm, _, arm_params) = fake.received
            assert takeoff == mavlink.MAV_CMD_NAV_TAKEOFF
            assert p[6] == 120.0  # home (100 m above sea level) + 20 m
            assert all(math.isnan(v) for v in p[3:6])  # yaw and place: as they are
            assert (arm, arm_params[0]) == (ARM, 1)
            await until(lambda: fleet.get("drone_101").mode == "takeoff")

    asyncio.run(scenario())


def test_an_armed_drone_takes_off_without_arming_again():
    async def scenario():
        fake = FakeDrone(101, armed=True)
        async with ground([fake]) as (swarm, fleet, link):
            await until(lambda: fleet.get("drone_101").armed)
            assert await command(fleet, link, "drone_101", "takeoff") == {
                "result": "accepted"
            }
            assert [c for c, _, _ in fake.received] == [mavlink.MAV_CMD_NAV_TAKEOFF]

    asyncio.run(scenario())


def test_a_landed_drone_in_land_mode_takes_off():
    # 2026-12-03: a group `land` left the drones on the ground in Land, where
    # PX4 does not arm. `arm` alone is refused; `takeoff` sets Takeoff first.
    async def scenario():
        fake = FakeDrone(101, sub=LAND, behaviour="px4")
        async with ground([fake]) as (swarm, fleet, link):
            await until(lambda: fleet.get("drone_101").mode == "land")
            assert await command(fleet, link, "drone_101", "arm") == {
                "result": "temporarily_rejected",
                "reason": "Arming denied: Resolve system health failures first",
            }
            assert await command(fleet, link, "drone_101", "takeoff") == {
                "result": "accepted"
            }
            assert [c for c, _, _ in fake.received] == [
                ARM,
                mavlink.MAV_CMD_NAV_TAKEOFF,
                ARM,
            ]

    asyncio.run(scenario())


def test_takeoff_says_when_arming_fails():
    async def scenario():
        fake = FakeDrone(101, behaviour="deny_arm")
        async with ground([fake]) as (swarm, fleet, link):
            assert await command(fleet, link, "drone_101", "takeoff") == {
                "result": "temporarily_rejected",
                "step": "arm",
                "reason": "Arming denied: Resolve system health failures first",
            }
            assert [c for c, _, _ in fake.received] == [
                mavlink.MAV_CMD_NAV_TAKEOFF,
                ARM,
            ]

    asyncio.run(scenario())


def test_takeoff_stops_when_px4_refuses_it():
    async def scenario():
        fake = FakeDrone(101, behaviour="deny")
        async with ground([fake]) as (swarm, fleet, link):
            assert await command(fleet, link, "drone_101", "takeoff") == {
                "result": "denied",
                "reason": "Preflight Fail: test",
            }
            assert [c for c, _, _ in fake.received] == [mavlink.MAV_CMD_NAV_TAKEOFF]

    asyncio.run(scenario())


def test_hold_land_and_rtl_set_px4_modes():
    async def scenario():
        fake = FakeDrone(101, armed=True, sub=2)
        async with ground([fake]) as (swarm, fleet, link):
            for do, mode in (("hold", "hold"), ("land", "land"), ("rtl", "rtl")):
                assert await command(fleet, link, "drone_101", do) == {
                    "result": "accepted"
                }
                await until(lambda: fleet.get("drone_101").mode == mode)
            hold = fake.received[0]
            assert (hold[0], hold[2][:3]) == (mavlink.MAV_CMD_DO_SET_MODE, [1, 4, 3])

    asyncio.run(scenario())


# --------------------------------------------------------- the operator door


def test_the_operator_door():
    async def scenario():
        fakes = [
            FakeDrone(101),
            FakeDrone(102, behaviour="deny"),
            FakeDrone(103, behaviour="silent"),
        ]
        async with ground(fakes) as (swarm, fleet, link):
            app = make_app(fleet, link, Registry(fleet), Clusters([]), FAST)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://gcs"
            ) as http:
                drones = (await http.get("/drones")).json()
                assert [d["name"] for d in drones] == [
                    "drone_101",
                    "drone_102",
                    "drone_103",
                ]
                assert all(d["connected"] and d["mode"] == "hold" for d in drones)
                assert (await http.get("/drones/drone_102")).json()["sysid"] == 102
                assert (await http.get("/drones/drone_999")).status_code == 404

                answer = await http.post("/groups/survey/commands", json={"do": "arm"})
                assert answer.status_code == 200
                assert answer.json() == {
                    "drone_101": {"result": "accepted"},
                    "drone_102": {"result": "denied", "reason": "Preflight Fail: test"},
                    "drone_103": {"result": "timeout"},
                }
                one = await http.post("/drones/drone_101/commands", json={"do": "hold"})
                assert one.json() == {"drone_101": {"result": "accepted"}}

                for body in (
                    {"do": "fly"},
                    {"do": "takeoff", "alt": 500},
                    {"do": "arm", "x": 1},
                ):
                    assert (
                        await http.post("/drones/drone_101/commands", json=body)
                    ).status_code == 422
                assert (
                    await http.post("/groups/other/commands", json={"do": "arm"})
                ).status_code == 404

                health = (await http.get("/health")).json()
                assert health["messages"] > 0
                assert (
                    health["connected"],
                    health["drones"],
                    health["unknown_sysids"],
                    health["clusters"],
                ) == (3, 3, [], {})

    asyncio.run(scenario())


# ------------------------------------------------------------ the settings


def test_settings_from_the_environment():
    assert Settings.from_env({}) == Settings()
    settings = Settings.from_env(
        {
            "GCS_DRONES": "/x/drones.json",
            "GCS_ROUTER": "127.0.0.1:14551",
            "GCS_OPERATOR": "10.46.0.2:8000",
            "GCS_DOOR": "127.0.0.1:1343",
            "GCS_DB": "/x/gcs.db",
            "GCS_CLUSTERS": "edge=http://10.43.255.1:8080  cloud=http://10.43.255.1:9080",
            "GCS_SYSID": "250",
        }
    )
    assert (
        str(settings.drones),
        settings.router,
        settings.operator,
        settings.door,
        str(settings.db),
        settings.clusters,
        settings.sysid,
    ) == (
        "/x/drones.json",
        ("127.0.0.1", 14551),
        ("10.46.0.2", 8000),
        ("127.0.0.1", 1343),
        "/x/gcs.db",
        (
            ("edge", "http://10.43.255.1:8080"),
            ("cloud", "http://10.43.255.1:9080"),
        ),
        250,
    )
    assert Settings.from_env({"GCS_CLUSTERS": ""}).clusters == ()
    for env in (
        {"GCS_ROUTER": "127.0.0.1"},
        {"GCS_OPERATOR": "x:0"},
        {"GCS_DOOR": "127.0.0.1:99999"},
        {"GCS_SYSID": "256"},
        {"GCS_CLUSTERS": "edge=https://10.43.255.1:8443"},
        {"GCS_CLUSTERS": "edge=http://10.43.255.1"},
        {"GCS_CLUSTERS": "http://10.43.255.1:8080"},
        {"GCS_CLUSTERS": "edge=http://a:1 edge=http://b:2"},
    ):
        with pytest.raises(ValueError):
            Settings.from_env(env)


def test_the_drone_list(tmp_path):
    path = tmp_path / "drones.json"
    entry_101 = {
        "name": "drone_101",
        "sysid": 101,
        "group": "survey",
        "address": "10.43.1.101",
    }
    path.write_text(json.dumps({"drones": [entry_101]}))
    assert Fleet.load(path).get("drone_101").address == "10.43.1.101"
    for data, message in (
        ({"drones": [entry_101, entry_101]}, "listed twice"),
        ({"drones": [entry_101, {**entry_101, "name": "drone_102"}]}, "the same sysid"),
        ({"drones": [{**entry_101, "sysid": 0}]}, "drones[0]: sysid"),
        ({"drones": [{**entry_101, "colour": "red"}]}, "unknown keys"),
        ({"drones": [{"name": "drone_101"}]}, "drones[0]: 'sysid'"),
        ([], 'write {"drones"'),
    ):
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match=re.escape(message)):
            Fleet.load(path)
    path.write_text("{")
    with pytest.raises(ValueError, match="drones.json"):
        Fleet.load(path)


def test_the_service_stops_on_a_bad_drone_list(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GCS_DRONES", str(tmp_path / "missing.json"))
    assert entry.main() == 2
    assert "gcs: [Errno 2] No such file" in capsys.readouterr().err
