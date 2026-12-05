"""Behavioral contracts for the shared-entrance group queue subsystem.

These tests exercise the same Application dispatch surface as the operator CLI
and HTTP API and pin the rules from the festival entrance-queue specification:

* two guide versions share entrance capacity; a group occupies its full size;
* confirmed groups stay at their original entrance; new arrivals re-sort only
  pending groups while preserving version/language/accessibility;
* the planner seats the maximum number of people, with earlier registration
  winning ties;
* move and confirm are linearized by write-transaction commit order: a move
  posted first is confirmed at the new entrance, a confirmation posted first
  locks the original entrance;
* a successful confirmation retried under the original number never occupies
  capacity twice, and the entrance is read back by that number.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from service.application import Application
from service.domain import entrance_queue
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.scenario import load_steps, play


class EntranceQueueCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "queue.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.t0 = 2_000_000

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def error(self, status, action, data):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def configure(self, slot="S1", entrances=None, **patch):
        data = {"slot": slot, "time": self.t0}
        data["entrances"] = entrances if entrances is not None else [
            {"entrance": "E1", "capacity": 20},
            {"entrance": "E2", "capacity": 20},
        ]
        data.update(patch)
        return self.call("configure-entrances", data)

    def register(self, gid, size, slot="S1", at=0, version="v1",
                language="zh", accessible=False, **patch):
        data = {"group": gid, "slot": slot, "size": size,
                "time": self.t0 + at, "version": version,
                "language": language, "accessible": accessible}
        data.update(patch)
        return self.call("register-group", data)

    def confirm(self, gid, slot=None, **patch):
        data = {"group": gid, "time": self.t0 + 5000}
        if slot is not None:
            data["slot"] = slot
        data.update(patch)
        return self.call("confirm-group", data)

    def status(self, slot="S1"):
        return self.call("entrance-queue-status", {"slot": slot})


class OptimizationRules(EntranceQueueCase):
    def test_max_people_packing_beats_fifo(self):
        # One entrance of capacity 10; FIFO would seat the 6-person group and
        # only 6 people. The optimum seats the two 5-person groups (10).
        self.configure(entrances=[{"entrance": "E1", "capacity": 10}])
        g1 = self.register("G1", 6, at=1)
        g2 = self.register("G2", 5, at=2)
        g3 = self.register("G3", 5, at=3)
        self.assertEqual(g1["entrance"], "E1")  # alone at first arrival
        final = self.status()
        self.assertEqual(final["summary"]["people_planned"], 10)
        self.assertEqual(final["summary"]["unplaced"], ["G1"])
        by_group = {g["group"]: g for g in final["groups"]}
        self.assertIsNone(by_group["G1"]["entrance"])
        self.assertEqual(by_group["G2"]["entrance"], "E1")
        self.assertEqual(by_group["G3"]["entrance"], "E1")
        # The registration response of the newest group already carries the
        # globally re-sorted plan.
        self.assertEqual(g3["entrance"], "E1")

    def test_equal_people_tie_prefers_earlier_registration(self):
        # Capacity 10: {G1(6),G2(4)} and {G2(4),G3(6)} both seat 10.
        # Earlier registration wins, so G1 stays seated and G3 waits.
        self.configure(entrances=[{"entrance": "E1", "capacity": 10}])
        self.register("G1", 6, at=1)
        self.register("G2", 4, at=2)
        self.register("G3", 6, at=3)
        final = self.status()
        self.assertEqual(final["summary"]["people_planned"], 10)
        self.assertEqual(final["summary"]["unplaced"], ["G3"])
        by_group = {g["group"]: g for g in final["groups"]}
        self.assertEqual(by_group["G1"]["entrance"], "E1")
        self.assertEqual(by_group["G2"]["entrance"], "E1")

    def test_groups_are_indivisible_blocks(self):
        # 7 + 4 would exceed capacity 10 on one entrance; with two entrances
        # the whole blocks land separately.
        self.configure(entrances=[
            {"entrance": "E1", "capacity": 10},
            {"entrance": "E2", "capacity": 10}])
        self.register("BIG", 7, at=1)
        self.register("SMALL", 4, at=2)
        final = self.status()
        self.assertEqual(final["summary"]["people_planned"], 11)
        placement = {a["group"]: a["entrance"] for a in final["assignments"]}
        self.assertEqual(len({placement["BIG"], placement["SMALL"]}), 2)
        e1 = next(e for e in final["entrances"] if e["entrance"] == "E1")
        e2 = next(e for e in final["entrances"] if e["entrance"] == "E2")
        # Pending reservations are reported per entrance (confirmed usage is
        # zero here because no group has been confirmed yet).
        reserved = {e["entrance"]: e["pending_reserved"] for e in final["entrances"]}
        self.assertEqual(sum(reserved.values()), 11)
        self.assertIn(7, (e1["pending_reserved"], e2["pending_reserved"]))
        self.assertIn(4, (e1["pending_reserved"], e2["pending_reserved"]))

    def test_dp_tie_break_unit(self):
        entrances = [{"entrance": "E", "capacity": 10, "used": 0,
                      "versions": ["*"], "languages": ["*"], "accessible": True}]
        pending = [
            {"group": "G1", "size": 6, "eligible": [0], "current_index": None},
            {"group": "G2", "size": 4, "eligible": [0], "current_index": None},
            {"group": "G3", "size": 6, "eligible": [0], "current_index": None},
        ]
        result = entrance_queue.optimize_assignments(entrances, pending)
        self.assertEqual(result["people"], 10)
        self.assertEqual(result["assignments"], ["E", "E", None])

    def test_registration_order_can_follow_explicit_time_or_seq(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 10}])
        # Registered call order is A then B, but B carries the earlier
        # registration timestamp and must win the tie.
        self.register("A", 6, at=100)
        self.register("B", 6, at=10)
        self.register("C", 4, at=200)
        final = self.status()
        by_group = {g["group"]: g for g in final["groups"]}
        # Max people: B(6) + C(4) = 10 (B is the earliest by timestamp),
        # versus A(6)+C(4)=10 with A earlier by call order only. The explicit
        # event time defines registration order, so B and C are placed.
        self.assertEqual(by_group["B"]["entrance"], "E1")
        self.assertEqual(by_group["C"]["entrance"], "E1")
        self.assertIsNone(by_group["A"]["entrance"])


class RequirementsAndLocking(EntranceQueueCase):
    def test_version_language_accessibility_constrain_placement(self):
        self.configure(entrances=[
            {"entrance": "STAIR", "capacity": 20, "versions": ["v1"],
             "languages": ["zh"], "accessible": False},
            {"entrance": "SHARED", "capacity": 20, "versions": ["v1", "v2"],
             "languages": ["zh", "en"], "accessible": True},
        ])
        # Accessible English v2 group can only use SHARED.
        g = self.register("ACC-EN", 3, version="v2", language="en",
                          accessible=True, at=1)
        self.assertEqual(g["entrance"], "SHARED")
        read = self.call("read-group-entrance", {"group": "ACC-EN"})
        self.assertEqual((read["version"], read["language"], read["accessible"]),
                         ("v2", "en", True))
        # A Chinese non-accessible v1 group is compatible with both entrances;
        # the deterministic planner picks among eligible entrances.
        g2 = self.register("ZH-V1", 2, version="v1", language="zh",
                           accessible=False, at=2)
        self.assertIn(g2["entrance"], ("STAIR", "SHARED"))
        # An accessible Chinese v1 group is excluded from the stair entrance
        # and lands SHARED.
        g3 = self.register("ACC-ZH", 2, version="v1", language="zh",
                          accessible=True, at=3)
        self.assertEqual(g3["entrance"], "SHARED")

        # Explicit moves enforce the same capability filter.
        moved = self.call("move-group", {"group": "ZH-V1", "entrance": "STAIR"})
        self.assertTrue(moved["moved"])
        self.assertEqual(moved["to_entrance"], "STAIR")
        self.error(409, "move-group", {"group": "ACC-EN", "entrance": "STAIR"})
        self.error(409, "move-group", {"group": "ACC-ZH", "entrance": "STAIR"})
        # Moving the non-accessible group back to SHARED is allowed.
        back = self.call("move-group", {"group": "ZH-V1", "entrance": "SHARED"})
        self.assertTrue(back["moved"])

        final = self.status()
        for group in final["groups"]:
            again = self.call("read-group-entrance", {"group": group["group"]})
            self.assertEqual((again["version"], again["language"],
                              again["accessible"]),
                             (group["version"], group["language"], group["accessible"]))

    def test_confirmed_group_stays_at_original_entrance(self):
        self.configure(entrances=[
            {"entrance": "E1", "capacity": 10},
            {"entrance": "E2", "capacity": 10}])
        g1 = self.register("G1", 6, at=1)
        self.assertEqual(g1["entrance"], "E1")
        confirmed = self.confirm("G1")
        self.assertEqual(confirmed["entrance"], "E1")
        self.assertFalse(confirmed["duplicate"])

        # New large group forces a global re-sort of pending groups; G1 is
        # fixed occupancy at E1 and must not move.
        g2 = self.register("G2", 8, at=2)
        self.assertEqual(g2["entrance"], "E2")  # E1 residual is only 4
        self.call("rearrange-groups", {"slot": "S1", "time": self.t0 + 9})
        read = self.call("read-group-entrance", {"group": "G1"})
        self.assertEqual(read["entrance"], "E1")
        self.assertEqual(read["status"], "confirmed")

        # Explicit move of a confirmed group is rejected.
        self.error(409, "move-group", {"group": "G1", "entrance": "E2"})

        # Direct SQL defense-in-depth trigger also blocks the move.
        with self.app.storage.connection() as db:
            with self.assertRaises(Exception):
                db.execute("UPDATE tour_group SET entrance='E2' WHERE group_id='G1'")
            db.rollback()

        final = self.status()
        e1 = next(e for e in final["entrances"] if e["entrance"] == "E1")
        self.assertEqual(e1["used"], 6)
        self.assertEqual(e1["remaining"], 4)

    def test_new_arrival_rearranges_only_pending(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 10}])
        self.register("C1", 4, at=1)
        self.confirm("C1")  # locks 4 at E1
        # Pending P1 size 4 fits the residual 6; register it.
        p1 = self.register("P1", 4, at=2)
        self.assertEqual(p1["entrance"], "E1")
        # A later pending group reshuffles the pending set around confirmed C1.
        p2 = self.register("P2", 2, at=3)
        p3 = self.register("P3", 2, at=4)
        final = self.status()
        summary = final["summary"]
        self.assertEqual(summary["people_confirmed"], 4)
        # Residual capacity 6 seats the two 2-person groups (P2+P3); P1 (4)
        # also fits with either 2 (4+2=6) but the lex tie-break favors the
        # earlier P1, so the optimal lex solution keeps P1 + one of P2/P3...
        # Total pending demand is 8 > residual 6; max pending people = 6.
        self.assertEqual(summary["people_planned"], 10)
        placed_pending = {g["group"] for g in final["groups"]
                         if g["status"] == "pending" and g["entrance"]}
        self.assertIn("P1", placed_pending)
        self.assertEqual(len(placed_pending), 2)
        c1_read = self.call("read-group-entrance", {"group": "C1"})
        self.assertEqual(c1_read["entrance"], "E1")


class CommitOrderAndIdempotency(EntranceQueueCase):
    def test_move_committed_first_then_confirm_uses_new_entrance(self):
        # Deterministic ordering A: a manual move posts before confirmation.
        self.configure(entrances=[
            {"entrance": "E1", "capacity": 10},
            {"entrance": "E2", "capacity": 10}])
        self.register("G1", 6, at=1)  # initial proposal E1 (stable first)
        moved = self.call("move-group", {"group": "G1", "entrance": "E2",
                                          "time": self.t0 + 100})
        self.assertTrue(moved["moved"])
        self.assertEqual(moved["to_entrance"], "E2")
        self.assertEqual(moved["placement_revision"], 2)

        # The confirmer read revision 1 / entrance E1 before the move posted;
        # the move committed first, so confirmation follows the new entrance
        # and reports the reconciliation.
        confirmed = self.confirm("G1", time=self.t0 + 200,
                                 placement_revision=1, expected_entrance="E1")
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["entrance"], "E2")  # follows the move
        self.assertTrue(confirmed["reconciled"])
        self.assertEqual(confirmed["reconcile_reason"], "move_committed_first")
        read = self.call("read-group-entrance", {"group": "G1"})
        self.assertEqual(read["entrance"], "E2")
        with self.app.storage.connection() as db:
            occ = db.execute("SELECT entrance, size FROM group_occupancy "
                             "WHERE group_id='G1'").fetchone()
            self.assertEqual(tuple(occ), ("E2", 6))
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM group_occupancy").fetchone()["c"], 1)

    def test_confirm_committed_first_keeps_original_entrance(self):
        # Deterministic ordering B: confirmation wins; later replan/move cannot
        # relocate the group even when a new arrival changes the optimum.
        self.configure(entrances=[
            {"entrance": "E1", "capacity": 10},
            {"entrance": "E2", "capacity": 10}])
        self.register("G1", 6, at=1)
        confirmed = self.confirm("G1")
        self.assertEqual(confirmed["entrance"], "E1")

        # Pressure arrival that would otherwise pull G1 toward E2 in a replan.
        self.register("G2", 9, at=2)
        self.call("rearrange-groups", {"slot": "S1", "time": self.t0 + 300})
        read = self.call("read-group-entrance", {"group": "G1"})
        self.assertEqual(read["entrance"], "E1")
        self.error(409, "move-group", {"group": "G1", "entrance": "E2"})
        with self.app.storage.connection() as db:
            occ = db.execute("SELECT entrance FROM group_occupancy "
                             "WHERE group_id='G1'").fetchone()
            self.assertEqual(occ["entrance"], "E1")

    def test_confirm_retry_is_idempotent_and_readback_matches(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 10}])
        self.register("G1", 6, at=1)
        first = self.confirm("G1")
        self.assertFalse(first["duplicate"])
        self.assertTrue(first["inserted"])
        second = self.confirm("G1")
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["entrance"], first["entrance"])
        third = self.call("confirm-group",
                          {"group": "G1", "time": self.t0 + 999})
        self.assertTrue(third["duplicate"])
        self.assertEqual(third["entrance"], "E1")

        read = self.call("read-group-entrance", {"group": "G1"})
        self.assertEqual(read["entrance"], "E1")
        self.assertEqual(read["status"], "confirmed")

        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM group_occupancy WHERE group_id='G1'"
            ).fetchone()["c"], 1)
            self.assertEqual(db.execute(
                "SELECT COALESCE(SUM(size),0) s FROM group_occupancy "
                "WHERE entrance='E1'").fetchone()["s"], 6)

    def test_idempotency_key_retry_does_not_double_occupy(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 10}])
        self.register("G1", 6)
        body = {"group": "G1", "time": self.t0 + 10}
        first, replayed1 = self.app.dispatch("confirm-group", body, "confirm-key-1")
        second, replayed2 = self.app.dispatch("confirm-group", body, "confirm-key-1")
        self.assertFalse(replayed1)
        self.assertTrue(replayed2)
        self.assertEqual(first["entrance"], second["entrance"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM group_occupancy WHERE group_id='G1'"
            ).fetchone()["c"], 1)

    def test_confirm_without_allocation_conflicts_then_succeeds_after_capacity(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 3}])
        self.register("BIG", 5, at=1)  # cannot fit -> unplaced
        read = self.call("read-group-entrance", {"group": "BIG"})
        self.assertIsNone(read["entrance"])
        self.error(409, "confirm-group", {"group": "BIG"})
        # Enlarge capacity and re-sort; the group gets a proposal and confirms.
        self.call("configure-entrances",
                  {"slot": "S1", "time": self.t0 + 10,
                   "entrances": [{"entrance": "E1", "capacity": 10}]})
        placed = self.call("rearrange-groups", {"slot": "S1"})
        self.assertEqual(placed["summary"]["unplaced"], [])
        confirmed = self.confirm("BIG")
        self.assertEqual(confirmed["entrance"], "E1")

    def test_read_unknown_number_is_404(self):
        self.error(404, "read-group-entrance", {"group": "ghost"})
        self.error(404, "confirm-group", {"group": "ghost"})
        self.error(404, "move-group", {"group": "ghost", "entrance": "E1"})


class Concurrency(EntranceQueueCase):
    def test_concurrent_rearrange_and_confirm_keep_invariants(self):
        self.configure(slot="R", entrances=[
            {"entrance": "E1", "capacity": 40},
            {"entrance": "E2", "capacity": 40},
            {"entrance": "E3", "capacity": 40},
        ])
        gids = [f"R{i:02d}" for i in range(12)]
        for i, gid in enumerate(gids):
            self.register(gid, 4 + (i % 5), slot="R", at=i)

        barrier = threading.Barrier(24)

        def worker(index):
            barrier.wait()
            if index < 12:
                gid = gids[index]
                return self.app.dispatch("confirm-group",
                                         {"group": gid, "time": self.t0 + 5000 + index})[0]
            return self.app.dispatch("rearrange-groups",
                                     {"slot": "R", "time": self.t0 + 6000 + index})[0]

        with ThreadPoolExecutor(max_workers=24) as pool:
            outcomes = list(pool.map(worker, range(24)))
        self.assertEqual(len(outcomes), 24)

        with self.app.storage.connection() as db:
            caps = {r["entrance"]: r["capacity"] for r in db.execute(
                "SELECT entrance, capacity FROM queue_entrance WHERE slot='R'")}
            for row in db.execute(
                    "SELECT entrance, COALESCE(SUM(size),0) AS used, "
                    "COUNT(*) AS groups FROM group_occupancy WHERE slot='R' "
                    "GROUP BY entrance"):
                self.assertLessEqual(row["used"], caps[row["entrance"]])
            occupancy_count = db.execute(
                "SELECT COUNT(*) c FROM group_occupancy").fetchone()["c"]
            self.assertEqual(occupancy_count, 12)
            # Every confirmed row's locked entrance equals its occupancy row.
            mismatches = db.execute("""
                SELECT COUNT(*) c FROM tour_group g
                JOIN group_occupancy o ON o.group_id = g.group_id
                WHERE g.status='confirmed' AND g.entrance != o.entrance
            """).fetchone()["c"]
            self.assertEqual(mismatches, 0)
            # No move ledger posting may follow the confirmation ledger posting.
            late_moves = db.execute("""
                SELECT COUNT(*) c FROM group_queue_ledger l
                JOIN group_occupancy o ON o.group_id = l.group_id
                WHERE l.kind IN ('replan','manual-move')
                  AND l.seq > o.ledger_seq
            """).fetchone()["c"]
            self.assertEqual(late_moves, 0)
            confirmed = db.execute(
                "SELECT COUNT(*) c FROM tour_group WHERE slot='R' AND status='confirmed'"
            ).fetchone()["c"]
            self.assertEqual(confirmed, 12)

        # Readback through the public surface agrees with the ledger state.
        for gid in gids:
            read = self.call("read-group-entrance", {"group": gid})
            self.assertEqual(read["status"], "confirmed")
            self.assertIsNotNone(read["entrance"])

    def test_parallel_retry_of_one_confirmation_occupies_once(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 50}])
        self.register("HOT", 12)
        barrier = threading.Barrier(16)

        def worker(_):
            barrier.wait()
            return self.app.dispatch("confirm-group",
                                     {"group": "HOT", "time": self.t0 + 100})[0]

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(worker, range(16)))
        entrances = {r["entrance"] for r in results}
        self.assertEqual(entrances, {"E1"})
        duplicates = sum(1 for r in results if r.get("duplicate"))
        self.assertGreaterEqual(duplicates, 15)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM group_occupancy WHERE group_id='HOT'"
            ).fetchone()["c"], 1)
            self.assertEqual(db.execute(
                "SELECT SUM(size) s FROM group_occupancy WHERE group_id='HOT'"
            ).fetchone()["s"], 12)


class ValidationAliasesPersistence(EntranceQueueCase):
    def test_input_validation(self):
        self.error(422, "configure-entrances", {"slot": "S1", "time": 1})
        self.error(422, "configure-entrances",
                   {"slot": "S1", "entrances": [{"entrance": "E1", "capacity": 0}]})
        self.error(422, "register-group",
                   {"group": "G1", "slot": "S1", "size": 0})
        self.error(422, "register-group",
                   {"group": "G1", "slot": "S1", "size": "big"})
        self.error(422, "register-group",
                   {"group": "bad group!", "size": 2})
        self.error(404, "no-such-entrance-action", {"slot": "S1"})

    def test_duplicate_group_number_conflicts_on_different_requirements(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 20}])
        self.register("G1", 4, version="v1", language="zh")
        # Same number, same payload: natural-key idempotent re-registration.
        again = self.register("G1", 4, version="v1", language="zh")
        self.assertFalse(again["inserted"])
        self.assertTrue(again["duplicate"])
        # Same number with a different size/version is a conflict.
        self.error(409, "register-group",
                   {"group": "G1", "slot": "S1", "size": 5,
                    "version": "v1", "language": "zh"})

    def test_alias_action_names_share_contract(self):
        self.call("setup-entrances", {"slot": "A", "time": self.t0,
                                      "entrances": [{"entrance": "Gate-1", "capacity": 8}]})
        issued = self.call("register-tour-group",
                           {"group": "AL1", "slot": "A", "people": 3,
                            "guide_version": "new", "locale": "en",
                            "accessibility": True})
        self.assertEqual(issued["entrance"], "Gate-1")
        moved = self.call("rebalance-queue", {"slot": "A"})
        self.assertIn("moves", moved)
        confirmed = self.call("confirm-tour-group", {"group": "AL1"})
        self.assertEqual(confirmed["entrance"], "Gate-1")
        read = self.call("inspect-group-entrance", {"group": "AL1"})
        self.assertEqual(read["entrance"], "Gate-1")
        board = self.call("queue-dashboard", {"slot": "A"})
        self.assertEqual(board["summary"]["confirmed_count"], 1)
        ledger = self.call("group-move-ledger", {"slot": "A"})
        self.assertGreaterEqual(ledger["count"], 1)
        groups = self.call("list-tour-groups", {"slot": "A"})
        self.assertEqual([g["group"] for g in groups["groups"]], ["AL1"])

    def test_direct_domain_api_is_available(self):
        with self.app.storage.connection() as db:
            entrance_queue.configure(db)  # idempotent
            cfg = entrance_queue.configure_entrances(
                db, {"slot": "D", "time": 10,
                     "entrances": [{"entrance": "D1", "capacity": 5}]})
            self.assertEqual(cfg["configured"], 1)
            reg = entrance_queue.register_group(
                db, {"group": "D-G1", "slot": "D", "size": 2, "time": 11})
            self.assertTrue(reg["inserted"])
            conf = entrance_queue.confirm_group(db, {"group": "D-G1", "time": 12})
            self.assertEqual(conf["entrance"], "D1")
            read = entrance_queue.read_group(db, {"group": "D-G1"})
            self.assertEqual(read["status"], "confirmed")

    def test_state_survives_application_restart(self):
        self.configure(entrances=[{"entrance": "E1", "capacity": 12}])
        self.register("PERSIST", 7)
        self.confirm("PERSIST")
        reopened = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        read = reopened.dispatch("read-group-entrance", {"group": "PERSIST"})[0]
        self.assertEqual(read["entrance"], "E1")
        self.assertEqual(read["status"], "confirmed")
        status = reopened.dispatch("entrance-queue-status", {"slot": "S1"})[0]
        self.assertEqual(status["summary"]["people_confirmed"], 7)

    def test_documented_demo_scenario_passes(self):
        steps = load_steps(
            Path(__file__).resolve().parent.parent / "fixtures" / "entrance-demo.json")
        result = play(self.app, steps)
        self.assertEqual(result["passed"], len(steps))


if __name__ == "__main__":
    unittest.main()
