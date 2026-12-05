"""Compatibility facade for the tour-groups entrance queue."""
from .entrance_queue import *  # noqa: F401,F403
from . import entrance_queue as _core

configure = _core.configure
ACTIONS = _core.ACTIONS
REPLAY_ACTIONS = _core.REPLAY_ACTIONS

configure_entrances = _core.configure_entrances
register_tour_group = _core.register_group
register_group = _core.register_group
rearrange_tour_groups = _core.rearrange_groups
rearrange_groups = _core.rearrange_groups
move_tour_group = _core.move_group
move_group = _core.move_group
confirm_tour_group = _core.confirm_group
confirm_group = _core.confirm_group
read_tour_group = _core.read_group
read_group_entrance = _core.read_group
queue_status = _core.queue_status
list_tour_groups = _core.list_groups
optimize_assignments = _core.optimize_assignments
