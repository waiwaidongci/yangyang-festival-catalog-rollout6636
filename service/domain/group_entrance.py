"""Compatibility facade for the group-entrance allocation subsystem."""
from .entrance_queue import *  # noqa: F401,F403
from . import entrance_queue as _core

configure = _core.configure
ACTIONS = _core.ACTIONS
REPLAY_ACTIONS = _core.REPLAY_ACTIONS

configure_entrances = _core.configure_entrances
register_group = _core.register_group
rearrange_groups = _core.rearrange_groups
reassign_pending = _core.rearrange_groups
move_group = _core.move_group
confirm_group = _core.confirm_group
read_group = _core.read_group
read_group_entrance = _core.read_group
group_status = _core.queue_status
queue_status = _core.queue_status
optimize_assignments = _core.optimize_assignments
