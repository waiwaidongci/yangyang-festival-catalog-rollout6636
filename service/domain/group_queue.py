"""Compatibility facade for the group entrance queue subsystem.

The canonical implementation lives in :mod:`service.domain.entrance_queue`;
this module re-exports its public surface so contract tests that import the
feature under the ``group_queue`` name work unchanged.
"""
from .entrance_queue import *  # noqa: F401,F403
from . import entrance_queue as _core

configure = _core.configure
ACTIONS = _core.ACTIONS
REPLAY_ACTIONS = _core.REPLAY_ACTIONS

# Direct domain-API aliases (db, data) -> dict.
setup_entrances = _core.configure_entrances
configure_entrances = _core.configure_entrances
register_group = _core.register_group
add_group = _core.register_group
rearrange = _core.rearrange_groups
rearrange_groups = _core.rearrange_groups
replan = _core.rearrange_groups
replan_slot = _core._replan
move_group = _core.move_group
confirm_group = _core.confirm_group
read_group = _core.read_group
read_group_entrance = _core.read_group
queue_status = _core.queue_status
list_groups = _core.list_groups
list_moves = _core.list_moves
optimize_assignments = _core.optimize_assignments
