"""The drone's client: a ROS 2 node (step W6; services design, 5.5 and 10.4).

It reads its drone's entry in client_config.yaml, then runs the drone's part
in its group (member.py):
- every drone: the leader election in etcd (election.py), a heartbeat to the
  registry every 2 s, and its commands every 3 s;
- the group's leader (D34): the registry's counter and the image uploads.

trigger_request.sh starts it as `python3 -m client_drone.client --ros-args -p
drone_id:=<drone>`, from the repo's package that generate mounts into the
drone. On SIGINT or SIGTERM it resigns if it leads, so another drone leads at
once.
"""

import logging
import sys
from typing import List, Optional

import etcd3
import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node

from .etcd_admin import EtcdAdmin
from .member import Member, Uploads, load

# Every etcd call ends within this, so that a leader that loses etcd steps
# down before its lease can expire (election.py).
ETCD_TIMEOUT = 1  # s
LEASE_TTL = 6  # s; etcd takes whole seconds


class ClientNode(Node):
    def __init__(self) -> None:
        super().__init__("client_node")
        # drone_launch.py also passes group_id and etcd_host. As before, both
        # come from the YAML file instead.
        for name, default in (
            ("yaml_file", "../config/client_config.yaml"),
            ("drone_id", ""),
            ("group_id", ""),
            ("etcd_host", ""),
        ):
            self.declare_parameter(name, default)
        path = self.get_parameter("yaml_file").get_parameter_value().string_value
        drone = self.get_parameter("drone_id").get_parameter_value().string_value
        settings, etcd_host = load(path, drone)
        settings.ttl = LEASE_TTL
        host, _, port = etcd_host.rpartition(":")
        etcd = etcd3.client(host=host, port=int(port), timeout=ETCD_TIMEOUT)
        uploads = Uploads(settings.images, settings.rate)
        # J2: a member of etcd runs the gcs's etcd commands, with etcdctl.
        admin = (
            EtcdAdmin(settings.etcdctl, endpoint=f"http://{etcd_host}")
            if settings.etcdctl
            else None
        )
        self.member = Member(settings, etcd, uploads=uploads, admin=admin)
        target = settings.data_url or (
            f"cluster {settings.send_to}" if settings.send_to else settings.server_url
        )
        self.get_logger().info(
            f"{settings.name}: group {settings.group}, registry "
            f"{settings.server_url}, etcd {etcd_host}, uploads to {target}"
        )
        self.member.start()


def main(args: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    rclpy.init(args=args)
    try:
        node = ClientNode()
    except (OSError, ValueError) as e:
        print(f"client: {e}", file=sys.stderr)
        rclpy.try_shutdown()
        return 2
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.member.stop()  # resigns if it leads
        node.destroy_node()
        rclpy.try_shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
