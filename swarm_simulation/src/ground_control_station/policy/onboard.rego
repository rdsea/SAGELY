# The gcs's onboarding policy (step J4; doc/20261203-design-join-and-missions.md,
# 4.5 and 4.6). The gcs asks it twice, with what it knows in the input:
#
# - decision: a drone asks to join (POST /register). The answer is refuse, ask
#   you, or accept. Your conditions (2026-12-04): refuse a drone when its
#   address is not in the GCS's list, its MAC is not known, its name does not
#   match the pattern or a drone has it already, or its group does not exist.
#   J1's checks of the group stay (room, models), and the plan must have a
#   slot for the drone, with the MAVLink ID and the model that the drone says.
#   When all pass, you decide, unless its group says accept: policy, or you
#   approved the drone before it asked. A drone that asks for another group
#   than its slot's always goes to you.
# - status: an accepted drone, as the gcs sees it. ready: PX4 runs and its
#   preflight checks pass, so a member may promote its etcd learner. active:
#   also its etcd member votes and its client calls the door. Only an active
#   drone reaches the clusters and takes commands.
#
# The GCS's settings come in the input too (input.settings), so each decision
# log shows what was checked. OPA keeps no state.
#
# Missing values: a check with a missing value is undefined in Rego, even under
# `not`, so a refusal that needs the value would not fire (OPA 1.21.3). So the
# decision accepts or asks only when `passes` holds: a rule that states each
# condition positively. `hard` gives the reasons, and reads each value with a
# default that refuses.
package gcs.onboard

uav := "spiffe://sagely/uav/"

# ------------------------------------------------------------ the decision

# The input's fields, by type. One that is missing, or of another type, refuses.
texts := [["principal"], ["source"], ["mac"], ["request", "name"], ["request", "group"], ["request", "model"]]

numbers := [["request", "sysid"], ["state", "members"]]

hard contains $"the input has no text {concat(".", path)}" if {
	some path in texts
	not is_string(object.get(input, path, null))
}

hard contains $"the input has no number {concat(".", path)}" if {
	some path in numbers
	not is_number(object.get(input, path, null))
}

hard contains "the input has no list state.drones" if {
	not is_array(object.get(input, ["state", "drones"], null))
}

hard contains "the input has no true or false state.approved" if {
	not is_boolean(object.get(input, ["state", "approved"], null))
}

# The GCS's settings. Without them, everything is refused.
default settings := {}

settings := input.settings if is_object(input.settings)

addresses := object.get(settings, "addresses", [])

macs := object.get(settings, "macs", [])

pattern := object.get(settings, "name_pattern", "^drone_[0-9]{3}$")

name := object.get(input, ["request", "name"], "")

group_name := object.get(input, ["request", "group"], "")

group := object.get(object.get(settings, "groups", {}), group_name, null)

slot := object.get(input, "slot", null)

# Who calls: its SVID's SPIFFE ID (J3) must be the name it gives.
hard contains "the call has no SVID" if object.get(input, "principal", "") == ""

hard contains $"the SVID is {input.principal}, not {uav}{name}" if {
	input.principal != ""
	input.principal != concat("", [uav, name])
}

# 1. Its address is in the GCS's list.
hard contains $"address {input.source} is not in the GCS's list" if {
	not object.get(input, "source", null) in addresses
}

# 2. Its MAC is known: the one that the ground sees for that address.
hard contains $"the ground sees no MAC for {input.source}" if object.get(input, "mac", "") == ""

hard contains $"MAC {input.mac} is not known" if {
	input.mac != ""
	not input.mac in macs
}

# 3. Its name matches the pattern, and no drone has it yet. A drone that
# joined before, and asks again, is not in state.drones.
hard contains $"name {name} does not match {pattern}" if {
	not regex.match(pattern, name)
}

hard contains $"a drone named {name} is there already" if {
	name in object.get(input, ["state", "drones"], [])
}

# 4. The GCS has its group ("cluster").
hard contains $"the GCS has no group {group_name}" if group == null

# J1's checks of the group: its room and its models.
hard contains $"group {group_name} is full: {input.state.members} of {object.get(group, "max_drones", 0)} drones" if {
	is_object(group)
	object.get(input, ["state", "members"], 0) >= object.get(group, "max_drones", 0)
}

hard contains $"group {group_name} does not take {input.request.model}" if {
	is_object(group)
	not object.get(input, ["request", "model"], null) in object.get(group, "models", [])
}

# The plan: generate prepared a slot for it, with its MAVLink ID and port.
hard contains $"the plan has no slot {name}" if not is_object(slot)

hard contains $"the plan gives {name} the MAVLink ID {slot.sysid}, not {input.request.sysid}" if {
	is_object(slot)
	object.get(input, ["request", "sysid"], null) != object.get(slot, "sysid", 0)
}

# The slot's model counts: the group's check must not rest on the drone's word.
hard contains $"the plan gives {name} the model {slot.model}, not {input.request.model}" if {
	is_object(slot)
	object.get(input, ["request", "model"], null) != object.get(slot, "model", null)
}

# Each condition again, stated positively: the decision accepts or asks only
# when all of them hold.
passes if {
	every path in texts {
		is_string(object.get(input, path, null))
	}
	every path in numbers {
		is_number(object.get(input, path, null))
	}
	is_array(input.state.drones)
	is_boolean(input.state.approved)
	input.principal == concat("", [uav, name])
	input.source in addresses
	input.mac != ""
	input.mac in macs
	regex.match(pattern, name)
	not name in input.state.drones
	is_object(group)
	input.state.members < group.max_drones
	input.request.model in group.models
	is_object(slot)
	input.request.sysid == slot.sysid
	input.request.model == slot.model
	is_string(slot.group)
}

# All pass: you decide, unless you approved it, or its group says
# accept: policy.
ask contains "you accept this group's drones" if {
	object.get(input, ["state", "approved"], false) != true
	object.get(group, "accept", "operator") != "policy"
}

# The plan put it in another group: a group that says policy takes only its
# own spares without you.
ask contains $"it asks to join {group_name}, but the plan has it in {slot.group}" if {
	object.get(input, ["state", "approved"], false) != true
	is_object(slot)
	slot.group != group_name
}

default decision := {"result": "refuse", "reasons": {"no decision"}}

decision := {"result": "refuse", "reasons": hard} if count(hard) > 0

decision := {"result": "refuse", "reasons": {"the policy could not check the request"}} if {
	count(hard) == 0
	not passes
}

decision := {"result": "ask", "reasons": ask} if {
	count(hard) == 0
	passes
	count(ask) > 0
}

decision := {"result": "accept", "reasons": set()} if {
	count(hard) == 0
	passes
	count(ask) == 0
}

# -------------------------------------------------------------- the status

# An accepted drone, as the gcs sees it: input.seen (its MAVLink, etcd and
# client) and input.plan (whether it has an etcd member and a client).
default ready := false

ready if {
	input.seen.heartbeat == true
	input.seen.position == true
	input.seen.px4 in {"standby", "active"}
}

default active := false

active if {
	ready
	etcd_votes
	client_calls
}

etcd_votes if input.plan.etcd == false

etcd_votes if {
	input.plan.etcd == true
	input.seen.etcd == "voting"
}

client_calls if input.plan.client == false

client_calls if {
	input.plan.client == true
	input.seen.client == true
}

px4 := object.get(input, ["seen", "px4"], "")

etcd := object.get(input, ["seen", "etcd"], "")

waits contains "no HEARTBEAT from its autopilot" if object.get(input, ["seen", "heartbeat"], null) != true

waits contains "no position from PX4" if object.get(input, ["seen", "position"], null) != true

# PX4 says standby only once its preflight checks pass (HEARTBEAT.hpp).
waits contains $"PX4 is {px4}, not standby: its preflight checks do not pass yet" if {
	not px4 in {"standby", "active"}
}

waits contains $"its etcd member is {etcd}, not voting" if {
	object.get(input, ["plan", "etcd"], null) != false
	etcd != "voting"
}

waits contains "its client has not called the door" if {
	object.get(input, ["plan", "client"], null) != false
	object.get(input, ["seen", "client"], null) != true
}

status := {"ready": ready, "active": active, "waits": waits}
