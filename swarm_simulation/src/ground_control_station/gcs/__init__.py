"""SAGELY's ground control station (ground services plan, section 5; services
design, section 3.2).

W4: the operator door, drone state from MAVLink, and commands to one drone or a
group. W5: the registry and discovery behind the drone door, which the uplink's
Envoy and opa guard. W6: every drone's client calls; a leader that steps down
is seen, and a group's task parameters reach every member. J1: the gcs owns
the groups, and spares join and leave at runtime. J2: a spare of a client
group joins the drones' etcd as a learner, and a member promotes it. J3: the
gcs makes SPIRE join tokens for the drones, and mints the uplink's
certificate, so that the drones call the door with mTLS. J4: with SPIRE, a
spare asks to join before its PX4 starts; a policy, and you, accept it; and it
reaches the clusters once the gcs sees it work.
"""

__version__ = "0.7.0"
