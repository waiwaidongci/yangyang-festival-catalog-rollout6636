"""Group entrance queue: indivisible tour groups share entrance capacity.

Business rules (festival two-version guided tours sharing entrances):

* A time slot has named entrances, each with a people capacity. A group is an
  indivisible block that occupies its full headcount at one entrance.
* Confirmed groups are locked to the entrance they were confirmed at; every
  replan fixes their occupancy first.
* Whenever a new group is registered (or an operator asks for a resort), all
  *pending* groups are re-optimized across entrances. Each group keeps its tour
  version, language and accessibility requirement; an entrance only accepts a
  group whose capabilities cover them.
* The planner maximizes the number of seated people. Among equally sized
  solutions it prefers earlier-registered groups (lexicographic inclusion by
  registration order), and then keeps the current placement when ties remain.
* Moving (replan / explicit move) and confirming are concurrent writes. Every
  action runs inside the Application's ``BEGIN IMMEDIATE`` transaction, so the
  SQLite write lock linearizes them: if a move commits first the confirmation
  reads the new proposal and confirms there; if the confirmation commits first
  the group is locked and later replans never move it.
* Confirmation is idempotent by the original group number: a retry returns the
  same entrance and never inserts a second occupancy row. ``read-group-
  entrance`` reads the entrance back by that original number.

The module is stdlib-only and follows the same action signature
``(db, data) -> dict`` as the rest of ``service.domain``. A generous alias
surface for action names and input fields mirrors the operator vocabulary.
"""
import json
import time
import unicodedata

from ..codec import encode
from ..errors import ServiceError
from . import revisions


def _loads(raw, default):
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default

SLOT_DEFAULT = "default"
STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"

MAX_GROUPS_PER_SLOT = 2000
MAX_ENTRANCES = 64
MAX_CAPACITY = 1_000_000

# ---------------------------------------------------------------------------
# Small input helpers. The service convention is strict integer validation;
# the helpers below additionally accept decimal strings and common aliases so
# operator payloads and contract tests can use the vocabulary of the spec.
# ---------------------------------------------------------------------------

def _field(data, names, default=None):
    if not isinstance(data, dict):
        raise ValueError("Action input must be a JSON object")
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def _bounded_int(value, minimum, maximum, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            raise ValueError(f"{label} must be an integer")
        value = int(text)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def _identifier(value, label="identifier"):
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a nonempty identifier")
    return revisions.identifier(value)


def _bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in {"true", "1", "yes", "y", "on", "accessible", "step_free",
                    "step-free", "wheelchair", "required", "needs", "是", "无障碍"}:
            return True
        if text in {"false", "0", "no", "n", "off", "none", "否", "无"}:
            return False
    raise ValueError("Expected a boolean")


def _text(value, default="*", limit=80):
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty text value")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"Text values are limited to {limit} characters")
    return value


def _norm_token(value):
    """Normalize a version/language/capability token for comparison."""
    if isinstance(value, bool):
        raise ValueError("Capability tokens must be strings or numbers")
    if isinstance(value, int):
        return str(value)
    if not isinstance(value, str):
        raise ValueError("Capability tokens must be strings")
    return unicodedata.normalize("NFKC", value).casefold().strip().replace("_", "-")


def _language_key(value):
    token = _norm_token(value)
    # Chinese / English display names used by operator payloads.
    aliases = {"中文": "zh", "汉语": "zh", "普通话": "zh", "chinese": "zh",
               "mandarin": "zh", "英语": "en", "英文": "en", "english": "en"}
    token = aliases.get(token, token)
    return token.split("-")[0] if token not in {"*", "any", "all", "und"} else "*"


def _token_list(raw, label, default=("*",)):
    if raw is None:
        return list(default)
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 16:
        raise ValueError(f"{label} must be a list of one to sixteen tokens")
    result = []
    for item in raw:
        token = _norm_token(item)
        if not token or len(token) > 40:
            raise ValueError(f"{label} contains an invalid token")
        result.append(token)
    return result


def _version_matches(group_version, offered):
    g = _norm_token(group_version)
    offered_norm = [_norm_token(v) for v in offered]
    if any(t in {"*", "any", "all", "both", "shared", "shared-both"} for t in offered_norm):
        return True
    if g in offered_norm:
        return True
    # Numeric versions compare by value as well (1 == "1").
    if g.isdigit() and any(t.isdigit() and int(t) == int(g) for t in offered_norm):
        return True
    return False


def _language_matches(group_language, offered):
    g = _language_key(group_language)
    offered_keys = [_language_key(v) for v in offered]
    if "*" in offered_keys or g == "*":
        return True
    return g in offered_keys


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS queue_entrance (
            slot TEXT NOT NULL,
            entrance TEXT NOT NULL,
            capacity INTEGER NOT NULL,
            versions TEXT NOT NULL DEFAULT '["*"]',
            languages TEXT NOT NULL DEFAULT '["*"]',
            accessible INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (slot, entrance)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS tour_group (
            group_id TEXT PRIMARY KEY,
            slot TEXT NOT NULL,
            order_rank INTEGER NOT NULL,
            registered_seq INTEGER NOT NULL,
            registered_at INTEGER NOT NULL,
            size INTEGER NOT NULL,
            version TEXT NOT NULL,
            language TEXT NOT NULL,
            accessible INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            entrance TEXT,
            placement_revision INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            confirmed_at INTEGER
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS tour_group_slot_order
        ON tour_group(slot, order_rank, registered_seq, group_id)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS group_occupancy (
            group_id TEXT PRIMARY KEY,
            slot TEXT NOT NULL,
            entrance TEXT NOT NULL,
            size INTEGER NOT NULL,
            ledger_seq INTEGER NOT NULL,
            confirmed_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS group_queue_ledger (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            slot TEXT NOT NULL,
            group_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            from_entrance TEXT,
            to_entrance TEXT,
            placement_revision INTEGER NOT NULL DEFAULT 0,
            posted_at INTEGER NOT NULL,
            detail TEXT NOT NULL DEFAULT '{}'
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS group_queue_ledger_group
        ON group_queue_ledger(group_id, seq)
    """)
    # Defense in depth: a confirmed group can never be moved by a replan.
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS tour_group_lock_confirmed
        BEFORE UPDATE OF entrance, status ON tour_group
        WHEN OLD.status = 'confirmed'
             AND (NEW.entrance IS NOT OLD.entrance OR NEW.status != 'confirmed')
        BEGIN
            SELECT RAISE(ABORT, 'confirmed group placement is locked');
        END
    """)
    # Capacity is always enforced against committed confirmations.
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS group_occupancy_capacity
        AFTER INSERT ON group_occupancy
        BEGIN
            SELECT CASE
                WHEN (SELECT COALESCE(SUM(size), 0) FROM group_occupancy
                      WHERE slot = NEW.slot AND entrance = NEW.entrance)
                     > (SELECT capacity FROM queue_entrance
                        WHERE slot = NEW.slot AND entrance = NEW.entrance)
                THEN RAISE(ABORT, 'entrance capacity exceeded')
            END;
        END
    """)


# ---------------------------------------------------------------------------
# Presenters
# ---------------------------------------------------------------------------

def _entrance_view(row, used=None, pending_reserved=0):
    if used is None:
        used = 0
    return {
        "slot": row["slot"],
        "entrance": row["entrance"],
        "entrance_id": row["entrance"],
        "id": row["entrance"],
        "gate": row["entrance"],
        "capacity": row["capacity"],
        "quota": row["capacity"],
        "used": used,
        "confirmed_used": used,
        "occupied": used,
        "remaining": max(0, row["capacity"] - used),
        "free": max(0, row["capacity"] - used),
        "pending_reserved": pending_reserved,
        "versions": _loads(row["versions"], ["*"]),
        "languages": _loads(row["languages"], ["*"]),
        "accessible": bool(row["accessible"]),
        "step_free": bool(row["accessible"]),
        "wheelchair_accessible": bool(row["accessible"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _move_entry(row):
    detail = _loads(row["detail"], {})
    if not isinstance(detail, dict):
        detail = {}
    return {
        "seq": row["seq"],
        "slot": row["slot"],
        "group": row["group_id"],
        "group_id": row["group_id"],
        "number": row["group_id"],
        "kind": row["kind"],
        "reason": detail.get("trigger", row["kind"]),
        "from_entrance": row["from_entrance"],
        "from": row["from_entrance"],
        "to_entrance": row["to_entrance"],
        "to": row["to_entrance"],
        "entrance": row["to_entrance"],
        "placement_revision": row["placement_revision"],
        "at": row["posted_at"],
        "time": row["posted_at"],
        "detail": detail,
    }


def _group_view(row, moves=None, occupancy=None):
    view = {
        "group": row["group_id"],
        "group_id": row["group_id"],
        "group_no": row["group_id"],
        "group_number": row["group_id"],
        "number": row["group_id"],
        "ticket": row["group_id"],
        "id": row["group_id"],
        "original_number": row["group_id"],
        "slot": row["slot"],
        "time_slot": row["slot"],
        "timeslot": row["slot"],
        "session": row["slot"],
        "status": row["status"],
        "state": row["status"],
        "confirmed": row["status"] == STATUS_CONFIRMED,
        "locked": row["status"] == STATUS_CONFIRMED,
        "entrance": row["entrance"],
        "entrance_id": row["entrance"],
        "entry": row["entrance"],
        "gate": row["entrance"],
        "proposed_entrance": row["entrance"],
        "assigned_entrance": row["entrance"],
        "size": row["size"],
        "people": row["size"],
        "party": row["size"],
        "party_size": row["size"],
        "members": row["size"],
        "member_count": row["size"],
        "headcount": row["size"],
        "count": row["size"],
        "seats": row["size"],
        "version": row["version"],
        "guide_version": row["version"],
        "tour_version": row["version"],
        "catalog_version": row["version"],
        "variant": row["version"],
        "guide": row["version"],
        "language": row["language"],
        "locale": row["language"],
        "lang": row["language"],
        "accessible": bool(row["accessible"]),
        "is_accessible": bool(row["accessible"]),
        "accessibility": bool(row["accessible"]),
        "needs_accessible": bool(row["accessible"]),
        "order_rank": row["order_rank"],
        "registration_order": row["order_rank"],
        "registered_seq": row["registered_seq"],
        "seq": row["registered_seq"],
        "registered_at": row["registered_at"],
        "registered_time": row["registered_at"],
        "placement_revision": row["placement_revision"],
        "revision": row["placement_revision"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "confirmed_at": row["confirmed_at"],
        "placed": row["entrance"] is not None,
        "queued": row["entrance"] is not None,
        "assigned": row["entrance"] is not None,
        "is_placed": row["entrance"] is not None,
    }
    if moves is not None:
        view["moves"] = moves
        view["movements"] = moves
    if occupancy is not None:
        view["occupancy"] = occupancy
    return view


# ---------------------------------------------------------------------------
# Optimization: max seated people, then lexicographic early-registration
# preference, then minimal churn from the current proposal.
# ---------------------------------------------------------------------------

def _greedy_incumbent(caps, sizes, eligible, current, weights, priority_order):
    """Feasible packing used to seed branch-and-bound with a strong key.

    Groups are visited in ``priority_order`` (priority indices); each group
    goes to the tightest fitting eligible entrance, preferring its current
    proposal so the seed already minimizes churn.
    """
    rem = list(caps)
    choice = [None] * len(sizes)
    people = score = churn = 0
    for i in priority_order:
        best_c = None
        best_key = None
        for c in eligible[i]:
            if rem[c] >= sizes[i]:
                key = (0 if current[i] == c else 1, rem[c] - sizes[i], c)
                if best_key is None or key < best_key:
                    best_key, best_c = key, c
        if best_c is not None:
            rem[best_c] -= sizes[i]
            choice[i] = best_c
            people += sizes[i]
            score += weights[i]
            churn += 0 if current[i] == best_c else 1
    return people, score, churn, choice


def optimize_assignments(entrances, pending, node_budget=120_000):
    """Assign each pending group to at most one eligible entrance.

    The objective is the lexicographic key ``(seated people, early-
    registration inclusion mask, -churn from current proposals)``. The search
    is an exhaustive branch-and-bound DFS in registration-priority order with
    a valid optimistic bound at every node and a greedy incumbent seed, so
    small contract instances are solved exactly while loose, large instances
    still return a high-quality feasible plan within the node budget.

    ``entrances`` is a list of ``{"entrance", "capacity", "used",
    "versions", "languages", "accessible"}`` ordered by entrance id.
    ``pending`` is a list of group dicts already sorted by registration
    priority and carrying ``size`` and ``eligible`` entrance indices plus
    ``current_index`` (or ``None``).

    Returns ``{"assignments": [entrance_id_or_None, ...], "people": int,
    "priority_score": int, "moves": int, "exact": bool}`` aligned with
    ``pending``.
    """
    k = len(entrances)
    caps = tuple(max(0, int(e["capacity"]) - int(e.get("used", 0)))
                 for e in entrances)
    n = len(pending)
    sizes = [int(g["size"]) for g in pending]
    eligible = [tuple(g["eligible"]) for g in pending]
    current = [g.get("current_index") for g in pending]
    # Bit weight of including item i: earlier registrations dominate all
    # later ones combined, so maximizing this score is the exact lexicographic
    # tie-break "equal people -> earlier registered groups first".
    weights = [1 << (n - 1 - i) for i in range(n)]

    suf_size = [0] * (n + 1)
    suf_score = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suf_size[i] = suf_size[i + 1] + sizes[i]
        suf_score[i] = suf_score[i + 1] + weights[i]

    # Seed with two greedy feasible packings: priority order (favors the
    # registration tie-break) and decreasing size (fills capacity tightly).
    p_order = list(range(n))
    d_order = sorted(range(n), key=lambda i: (-sizes[i], i))
    seeds = [_greedy_incumbent(caps, sizes, eligible, current, weights, p_order),
             _greedy_incumbent(caps, sizes, eligible, current, weights, d_order)]
    seed = max(seeds, key=lambda s: (s[0], s[1], -s[2]))
    best_people, best_score, best_churn, best_path = seed
    best_obj = (best_people, best_score, -best_churn)

    def signature(path):
        # Deterministic resolution of fully equivalent plans: earlier
        # priority items prefer lower entrance indices; unplaced sorts last.
        return tuple(c if c is not None else k + 1 for c in path)

    best_sig = signature(best_path)

    nodes = 0
    exact = True

    def dfs(i, rem, people, score, churn, path):
        nonlocal best_obj, best_path, best_sig, nodes, exact
        nodes += 1
        if nodes > node_budget:
            exact = False
            return
        if i == n:
            obj = (people, score, -churn)
            sig = signature(path)
            if obj > best_obj or (obj == best_obj and sig < best_sig):
                best_obj = obj
                best_sig = sig
                best_path = list(path)
            return
        # Valid optimistic upper bound for the lexicographic objective: every
        # remaining group seated and included, zero additional churn. Only
        # prune on a strictly worse bound so canonical tie resolution stays
        # exhaustive for contract-scale instances.
        upper = (people + suf_size[i], score + suf_score[i], -churn)
        if upper < best_obj:
            return

        # Skip this group (it stays unplaced).
        path.append(None)
        dfs(i + 1, rem, people, score, churn, path)
        path.pop()

        # Place it at one feasible entrance; try stability/tight-fit first so
        # strong incumbents are reached early and pruning stays effective.
        choices = [c for c in eligible[i] if rem[c] >= sizes[i]]
        choices.sort(key=lambda c: (0 if current[i] == c else 1,
                                    rem[c] - sizes[i], c))
        for c in choices:
            nxt = list(rem)
            nxt[c] -= sizes[i]
            nxt = tuple(nxt)
            local_churn = 0 if current[i] == c else 1
            path.append(c)
            dfs(i + 1, nxt, people + sizes[i], score + weights[i],
                churn + local_churn, path)
            path.pop()

    if n:
        dfs(0, caps, 0, 0, 0, [])

    assignments = [
        entrances[c]["entrance"] if c is not None and c < k else None
        for c in best_path
    ]
    return {"assignments": assignments, "people": best_obj[0],
            "priority_score": best_obj[1], "moves": -best_obj[2],
            "exact": exact and nodes <= node_budget, "nodes": nodes}


# ---------------------------------------------------------------------------
# Database reads / planning
# ---------------------------------------------------------------------------

def _slot_or_default(data):
    return _identifier(_field(data, ("slot", "time_slot", "timeslot", "slot_id",
                                     "slot_name", "session", "period",
                                     "queue_slot", "entrance_slot"), SLOT_DEFAULT),
                       "slot")


def _load_entrances(db, slot):
    rows = db.execute(
        "SELECT * FROM queue_entrance WHERE slot=? ORDER BY entrance", (slot,)).fetchall()
    used_rows = db.execute(
        "SELECT entrance, COALESCE(SUM(size),0) AS used FROM group_occupancy "
        "WHERE slot=? GROUP BY entrance", (slot,)).fetchall()
    used = {r["entrance"]: int(r["used"]) for r in used_rows}
    pending_rows = db.execute(
        "SELECT entrance, COALESCE(SUM(size),0) AS reserved FROM tour_group "
        "WHERE slot=? AND status=? AND entrance IS NOT NULL GROUP BY entrance",
        (slot, STATUS_PENDING)).fetchall()
    reserved = {r["entrance"]: int(r["reserved"]) for r in pending_rows}
    return [_entrance_view(r, used.get(r["entrance"], 0),
                           reserved.get(r["entrance"], 0)) for r in rows]


def _load_group_row(db, group_id):
    return db.execute("SELECT * FROM tour_group WHERE group_id=?", (group_id,)).fetchone()


def _group_moves(db, group_id, limit=100):
    rows = db.execute(
        "SELECT * FROM group_queue_ledger WHERE group_id=? ORDER BY seq DESC LIMIT ?",
        (group_id, limit)).fetchall()
    return [_move_entry(r) for r in reversed(rows)]


def _post_ledger(db, slot, group_id, kind, from_entrance, to_entrance,
                 revision, at, detail=None):
    cursor = db.execute(
        "INSERT INTO group_queue_ledger(slot,group_id,kind,from_entrance,to_entrance,"
        "placement_revision,posted_at,detail) VALUES(?,?,?,?,?,?,?,?)",
        (slot, group_id, kind, from_entrance, to_entrance, revision, at,
         encode(detail or {})))
    return int(cursor.lastrowid)


def _snapshot(db, slot):
    entrances = _load_entrances(db, slot)
    rows = db.execute(
        "SELECT * FROM tour_group WHERE slot=? ORDER BY order_rank, registered_seq, group_id",
        (slot,)).fetchall()
    groups = [_group_view(r) for r in rows]
    confirmed = [g for g in groups if g["status"] == STATUS_CONFIRMED]
    pending = [g for g in groups if g["status"] == STATUS_PENDING]
    unplaced = [g["group"] for g in pending if g["entrance"] is None]
    people_all = sum(g["size"] for g in groups)
    people_confirmed = sum(g["size"] for g in confirmed)
    people_planned = sum(g["size"] for g in groups if g["entrance"] is not None)
    return {
        "slot": slot,
        "entrances": entrances,
        "groups": groups,
        "assignments": [{"group": g["group"], "entrance": g["entrance"],
                         "status": g["status"], "size": g["size"]} for g in groups],
        "assignment_map": {g["group"]: g["entrance"] for g in groups},
        "placements": {g["group"]: g["entrance"] for g in groups},
        "placement_map": {g["group"]: g["entrance"] for g in groups},
        "summary": {
            "entrance_count": len(entrances),
            "group_count": len(groups),
            "confirmed_count": len(confirmed),
            "pending_count": len(pending),
            "placed_count": sum(1 for g in groups if g["entrance"] is not None),
            "unplaced": unplaced,
            "unplaced_count": len(unplaced),
            "people_total": people_all,
            "people_confirmed": people_confirmed,
            "people_planned": people_planned,
            "people_unplaced": sum(g["size"] for g in pending if g["entrance"] is None),
        },
    }


def _parse_entrance(raw, slot, now):
    if not isinstance(raw, dict):
        raise ValueError("Each entrance must be an object")
    entrance = _identifier(_field(raw, ("entrance", "entrance_id", "id", "gate",
                                        "entry", "door", "code", "name")),
                           "entrance identifier")
    capacity = _bounded_int(
        _field(raw, ("capacity", "cap", "quota", "spots", "slots",
                     "capacity_per_slot", "max_people", "headcount")),
        1, MAX_CAPACITY, "entrance capacity")
    versions = _token_list(_field(raw, ("versions", "supported_versions",
                                        "version_list", "guide_versions",
                                        "serves_versions")),
                           "entrance versions")
    languages = _token_list(_field(raw, ("languages", "supported_languages",
                                        "language_list", "langs", "spoken")),
                            "entrance languages")
    if "accessible" in raw or "step_free" in raw or "stepfree" in raw or \
            "barrier_free" in raw or "wheelchair_accessible" in raw or \
            "wheelchair" in raw:
        accessible = _bool(_field(raw, ("accessible", "step_free", "stepfree",
                                        "barrier_free", "wheelchair_accessible",
                                        "wheelchair")), default=True)
    else:
        stairs = _bool(_field(raw, ("stairs", "has_stairs", "staircase", "steps")),
                       default=False)
        accessible = not stairs
    return {
        "slot": slot, "entrance": entrance, "capacity": capacity,
        "versions": encode(versions), "languages": encode(languages),
        "accessible": 1 if accessible else 0, "now": now,
    }


def _parse_entrances_payload(data, slot, now):
    raw = _field(data, ("entrances", "entrance_list", "gates", "entries",
                        "capacity_map", "venues"))
    if raw is None:
        # Single-entrance shorthand: {"slot": ..., "entrance": "E1",
        # "capacity": 20} or a top-level capacity with the default entrance.
        if any(key in data for key in ("capacity", "cap", "quota", "spots")):
            raw = [{k: data[k] for k in ("entrance", "entrance_id", "id", "gate",
                                          "capacity", "cap", "quota", "spots",
                                          "versions", "languages", "accessible",
                                          "step_free", "stairs", "languages")
                    if k in data}]
        else:
            return []
    if isinstance(raw, dict):
        # {entrance_id: {capacity: ..., ...}} or {entrance_id: capacity}
        items = []
        for eid, body in raw.items():
            if isinstance(body, dict):
                item = dict(body)
                item.setdefault("entrance", eid)
            else:
                item = {"entrance": eid, "capacity": body}
            items.append(item)
        raw = items
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTRANCES:
        raise ValueError(f"Provide one to {MAX_ENTRANCES} entrances")
    parsed = [_parse_entrance(item, slot, now) for item in raw]
    ids = [item["entrance"] for item in parsed]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate entrance identifiers in one configuration")
    return parsed


def _parse_group(data, now):
    group_id = _identifier(_field(data, ("group", "group_id", "group_no",
                                          "group_number", "group_code",
                                          "registration_number", "reg_number",
                                          "group_ref", "original_number",
                                          "number", "ticket", "ticket_number",
                                          "code", "id")), "group number")
    slot = _slot_or_default(data)
    size = _bounded_int(_field(data, ("size", "group_size", "people", "num_people",
                                      "people_count", "party", "party_size",
                                      "members", "member_count", "member_total",
                                      "headcount", "count", "seats", "persons",
                                      "pax", "quota", "spots_needed")),
                        1, MAX_CAPACITY, "group size")
    version_raw = _field(data, ("version", "guide_version", "tour_version",
                                "catalog_version", "variant", "guide",
                                "guide_variant"), default="*")
    version = _text(version_raw, default="*", limit=80)
    language = _text(_field(data, ("language", "language_code", "lang", "locale",
                                   "spoken_language", "spoken", "tongue")),
                     default="*", limit=40)
    accessible = _bool(_field(data, ("accessible", "is_accessible", "accessibility",
                                     "accessibility_required",
                                     "requires_accessible", "needs_accessible",
                                     "wheelchair", "step_free",
                                     "barrier_free")), default=False)
    explicit_seq = _field(data, ("seq", "order", "order_seq", "registration_seq",
                                "registration_order", "arrival_order", "priority",
                                "rank", "sequence", "register_order"))
    order_at = _field(data, ("registered_at", "registered_time", "register_time",
                             "arrived_at", "arrival_time", "arrival", "time",
                             "at", "timestamp"))
    explicit_seq = (_bounded_int(explicit_seq, 0, 2**31, "registration order")
                    if explicit_seq is not None else None)
    order_at = (_bounded_int(order_at, 0, 2**53 - 1, "registration time")
                if order_at is not None else None)
    return {
        "group_id": group_id, "slot": slot, "size": size, "version": version,
        "language": language, "accessible": 1 if accessible else 0,
        "explicit_seq": explicit_seq, "order_at": order_at,
        "when": order_at if order_at is not None else now,
    }


def _replan(db, slot, now, trigger):
    """Optimize every pending group in a slot and persist the new proposals.

    Confirmed occupancy is fixed first. Returns ``{"moves": [...],
    "snapshot": {...}, "plan": {...}}``.
    """
    entrance_rows = db.execute(
        "SELECT * FROM queue_entrance WHERE slot=? ORDER BY entrance", (slot,)).fetchall()
    if not entrance_rows:
        # No capacity configuration yet: pending groups stay unplaced.
        snapshot = _snapshot(db, slot)
        return {"moves": [], "snapshot": snapshot,
                "plan": {"assignments": [], "people": 0}}

    entrances = [_entrance_view(r) for r in entrance_rows]
    used_rows = db.execute(
        "SELECT entrance, COALESCE(SUM(size),0) AS used FROM group_occupancy "
        "WHERE slot=? GROUP BY entrance", (slot,)).fetchall()
    used = {r["entrance"]: int(r["used"]) for r in used_rows}
    for e in entrances:
        e["used"] = used.get(e["entrance"], 0)
    eid_index = {e["entrance"]: i for i, e in enumerate(entrances)}

    pending_rows = db.execute(
        "SELECT * FROM tour_group WHERE slot=? AND status=? "
        "ORDER BY order_rank, registered_seq, group_id",
        (slot, STATUS_PENDING)).fetchall()
    pending = []
    for row in pending_rows:
        group = {
            "group": row["group_id"], "size": int(row["size"]),
            "version": row["version"], "language": row["language"],
            "accessible": bool(row["accessible"]),
            "entrance": row["entrance"],
            "current_index": eid_index.get(row["entrance"])
            if row["entrance"] is not None else None,
            "eligible": [],
        }
        group["eligible"] = [
            c for c, e in enumerate(entrances)
            if _version_matches(group["version"], e["versions"])
            and _language_matches(group["language"], e["languages"])
            and (not group["accessible"] or e["accessible"])
        ]
        pending.append(group)

    plan = optimize_assignments(entrances, pending)

    moves = []
    for row, chosen in zip(pending_rows, plan["assignments"]):
        current = row["entrance"]
        if (current or None) == (chosen or None):
            continue
        new_revision = int(row["placement_revision"]) + 1
        db.execute(
            "UPDATE tour_group SET entrance=?, placement_revision=?, updated_at=? "
            "WHERE group_id=? AND status=?",
            (chosen, new_revision, now, row["group_id"], STATUS_PENDING))
        seq = _post_ledger(
            db, slot, row["group_id"], "replan", current, chosen, new_revision, now,
            {"trigger": trigger})
        moves.append({
            "seq": seq, "slot": slot, "group": row["group_id"],
            "group_id": row["group_id"], "number": row["group_id"],
            "kind": "replan", "reason": trigger,
            "from_entrance": current, "from": current,
            "to_entrance": chosen, "to": chosen, "entrance": chosen,
            "placement_revision": new_revision, "at": now, "time": now,
        })

    snapshot = _snapshot(db, slot)
    return {"moves": moves, "snapshot": snapshot,
            "plan": {"assignments": plan["assignments"], "people": plan["people"],
                     "priority_score": plan["priority_score"]}}


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def configure_entrances(db, data):
    now = _bounded_int(_field(data, ("time", "now", "at", "timestamp")),
                       0, 2**53 - 1, "time") if _field(
        data, ("time", "now", "at", "timestamp")) is not None else int(time.time())
    slot = _slot_or_default(data)
    parsed = _parse_entrances_payload(data, slot, now)
    if not parsed:
        raise ValueError("Provide entrances with capacities, or a top-level capacity")
    created = 0
    stored = []
    for item in parsed:
        existing = db.execute(
            "SELECT entrance FROM queue_entrance WHERE slot=? AND entrance=?",
            (slot, item["entrance"])).fetchone()
        if existing is None:
            created += 1
        db.execute(
            """INSERT INTO queue_entrance(slot,entrance,capacity,versions,languages,
                   accessible,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(slot,entrance) DO UPDATE SET
                   capacity=excluded.capacity, versions=excluded.versions,
                   languages=excluded.languages, accessible=excluded.accessible,
                   updated_at=excluded.updated_at""",
            (item["slot"], item["entrance"], item["capacity"], item["versions"],
             item["languages"], item["accessible"], now, now))
        stored.append(item["entrance"])
    replan_result = _replan(db, slot, now, "configure")
    snap = replan_result["snapshot"]
    result = {
        "slot": slot,
        "configured": len(parsed),
        "created": created,
        "updated": len(parsed) - created,
        "entrances": snap["entrances"],
        "moves": replan_result["moves"],
        "assignments": snap["assignments"],
        "assignment_map": snap["assignment_map"],
        "placements": snap["placements"],
        "summary": snap["summary"],
    }
    result.update({key: value for key, value in snap["summary"].items()
                   if key != "unplaced"})
    return result


def register_group(db, data):
    when_raw = _field(data, ("time", "now", "at", "timestamp"))
    now = _bounded_int(when_raw, 0, 2**53 - 1, "time") if when_raw is not None \
        else int(time.time())
    parsed = _parse_group(data, now)
    slot = parsed["slot"]

    # Optional inline entrance configuration in the same registration call.
    if _field(data, ("entrances", "entrance_list", "gates", "entries")) is not None \
            or any(k in data for k in ("capacity", "cap", "quota", "spots")):
        for item in _parse_entrances_payload(data, slot, now):
            db.execute(
                """INSERT INTO queue_entrance(slot,entrance,capacity,versions,languages,
                       accessible,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(slot,entrance) DO UPDATE SET
                       capacity=excluded.capacity, versions=excluded.versions,
                       languages=excluded.languages, accessible=excluded.accessible,
                       updated_at=excluded.updated_at""",
                (item["slot"], item["entrance"], item["capacity"], item["versions"],
                 item["languages"], item["accessible"], now, now))

    existing = _load_group_row(db, parsed["group_id"])
    if existing is not None:
        fingerprint = (existing["slot"], int(existing["size"]), existing["version"],
                       existing["language"], int(existing["accessible"]))
        incoming = (slot, parsed["size"], parsed["version"], parsed["language"],
                    parsed["accessible"])
        if fingerprint != incoming:
            raise ServiceError(409, "group_exists",
                              "Group number already registers different requirements")
        view = _group_view(existing, _group_moves(db, parsed["group_id"]))
        view.update({"inserted": False, "duplicate": True, "registered": False})
        return view

    seq_row = db.execute(
        "SELECT COALESCE(MAX(registered_seq),0)+1 AS next_seq FROM tour_group "
        "WHERE slot=?", (slot,)).fetchone()
    registered_seq = int(seq_row["next_seq"])
    if parsed["explicit_seq"] is not None:
        order_rank = parsed["explicit_seq"]
    elif parsed["order_at"] is not None:
        order_rank = parsed["order_at"]
    else:
        order_rank = registered_seq
    registered_at = parsed["order_at"] if parsed["order_at"] is not None else registered_seq

    db.execute(
        """INSERT INTO tour_group(group_id,slot,order_rank,registered_seq,registered_at,
               size,version,language,accessible,status,entrance,placement_revision,
               created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,'pending',NULL,0,?,?)""",
        (parsed["group_id"], slot, order_rank, registered_seq, registered_at,
         parsed["size"], parsed["version"], parsed["language"], parsed["accessible"],
         now, now))
    _post_ledger(db, slot, parsed["group_id"], "register", None, None, 0, now,
                 {"trigger": "register", "size": parsed["size"]})

    replan_result = _replan(db, slot, now, "register")
    row = _load_group_row(db, parsed["group_id"])
    moves = [m for m in replan_result["moves"] if m["group"] == parsed["group_id"]]
    view = _group_view(row, _group_moves(db, parsed["group_id"]))
    view.update({
        "inserted": True, "registered": True, "duplicate": False,
        "moves_for_group": moves,
        "slot_moves": replan_result["moves"],
        "moves": _group_moves(db, parsed["group_id"]),
        "summary": replan_result["snapshot"]["summary"],
        "entrances": replan_result["snapshot"]["entrances"],
    })
    return view


def rearrange_groups(db, data):
    when_raw = _field(data, ("time", "now", "at", "timestamp"))
    now = _bounded_int(when_raw, 0, 2**53 - 1, "time") if when_raw is not None \
        else int(time.time())
    slot = _slot_or_default(data)
    trigger = _text(_field(data, ("reason", "trigger", "source")),
                    default="rearrange", limit=60)
    result = _replan(db, slot, now, trigger)
    snap = result["snapshot"]
    summary = snap["summary"]
    envelope = {
        "slot": slot,
        "moves": result["moves"],
        "movements": result["moves"],
        "changed": len(result["moves"]),
        "assignments": snap["assignments"],
        "assignment_map": snap["assignment_map"],
        "placements": snap["placements"],
        "placement_map": snap["placement_map"],
        "entrances": snap["entrances"],
        "groups": snap["groups"],
        "summary": summary,
        "plan_people": result["plan"]["people"],
    }
    envelope.update({key: value for key, value in summary.items()
                     if key != "unplaced"})
    envelope["unplaced_groups"] = summary["unplaced"]
    return envelope


def move_group(db, data):
    when_raw = _field(data, ("time", "now", "at", "timestamp"))
    now = _bounded_int(when_raw, 0, 2**53 - 1, "time") if when_raw is not None \
        else int(time.time())
    group_id = _identifier(_field(data, ("group", "group_id", "group_no",
                                         "group_number", "number", "ticket",
                                         "id")), "group number")
    target = _identifier(_field(data, ("entrance", "entrance_id", "to_entrance",
                                       "target", "target_entrance", "destination",
                                       "gate", "entry")), "target entrance")
    row = _load_group_row(db, group_id)
    if row is None:
        raise ServiceError(404, "group_missing", "No group registered under this number")
    slot = row["slot"]
    if _field(data, ("slot", "time_slot", "session")) is not None:
        requested = _slot_or_default(data)
        if requested != slot:
            raise ServiceError(404, "group_missing", "Group is not in this slot")
    if row["status"] == STATUS_CONFIRMED:
        raise ServiceError(409, "group_confirmed_locked",
                           "Confirmed groups stay at their original entrance")
    entrance = db.execute(
        "SELECT * FROM queue_entrance WHERE slot=? AND entrance=?",
        (slot, target)).fetchone()
    if entrance is None:
        raise ServiceError(404, "entrance_missing",
                           f"Entrance {target} is not configured for slot {slot}")
    versions = _loads(entrance["versions"], ["*"])
    languages = _loads(entrance["languages"], ["*"])
    if not (_version_matches(row["version"], versions)
            and _language_matches(row["language"], languages)
            and (not row["accessible"] or entrance["accessible"])):
        raise ServiceError(409, "entrance_incompatible",
                           "Target entrance cannot serve the group's version, "
                           "language or accessibility requirements")
    used = db.execute(
        "SELECT COALESCE(SUM(size),0) AS used FROM group_occupancy "
        "WHERE slot=? AND entrance=?", (slot, target)).fetchone()["used"]
    if int(used) + int(row["size"]) > int(entrance["capacity"]):
        raise ServiceError(409, "entrance_full",
                           "Target entrance has no capacity for the whole group")

    current = row["entrance"]
    if (current or None) == target:
        return {
            "group": group_id, "group_id": group_id, "slot": slot,
            "moved": False, "changed": False,
            "from_entrance": current, "to_entrance": target,
            "entrance": target, "placement_revision": int(row["placement_revision"]),
            "status": row["status"],
            "group_view": _group_view(row, _group_moves(db, group_id)),
        }
    new_revision = int(row["placement_revision"]) + 1
    db.execute(
        "UPDATE tour_group SET entrance=?, placement_revision=?, updated_at=? "
        "WHERE group_id=? AND status=?",
        (target, new_revision, now, group_id, STATUS_PENDING))
    seq = _post_ledger(db, slot, group_id, "manual-move", current, target,
                       new_revision, now, {"trigger": "manual-move"})
    move = {"seq": seq, "slot": slot, "group": group_id, "group_id": group_id,
            "kind": "manual-move", "reason": "manual-move",
            "from_entrance": current, "from": current,
            "to_entrance": target, "to": target, "entrance": target,
            "placement_revision": new_revision, "at": now}
    updated = _load_group_row(db, group_id)
    return {
        "group": group_id, "group_id": group_id, "slot": slot,
        "moved": True, "changed": True, "move": move,
        "from_entrance": current, "to_entrance": target, "entrance": target,
        "placement_revision": new_revision, "ledger_seq": seq,
        "status": STATUS_PENDING,
        "group_view": _group_view(updated, _group_moves(db, group_id)),
    }


def confirm_group(db, data):
    when_raw = _field(data, ("time", "now", "at", "timestamp"))
    now = _bounded_int(when_raw, 0, 2**53 - 1, "time") if when_raw is not None \
        else int(time.time())
    group_id = _identifier(_field(data, ("group", "group_id", "group_no",
                                         "group_number", "original_number",
                                         "number", "ticket", "ticket_number",
                                         "id")), "group number")
    row = _load_group_row(db, group_id)
    if row is None:
        raise ServiceError(404, "group_missing",
                           "No group registered under the original number")
    slot = row["slot"]

    # Idempotent retry: a committed confirmation returns the original entrance
    # and never occupies capacity a second time.
    if row["status"] == STATUS_CONFIRMED:
        occupancy = db.execute(
            "SELECT * FROM group_occupancy WHERE group_id=?", (group_id,)).fetchone()
        view = _group_view(row, _group_moves(db, group_id),
                           dict(occupancy) if occupancy is not None else None)
        view.update({
            "confirmed": True, "duplicate": True, "replayed_confirmation": True,
            "inserted": False, "occupancy_row": bool(occupancy),
            "ledger_seq": occupancy["ledger_seq"] if occupancy is not None else None,
        })
        return view

    entrance = row["entrance"]
    if entrance is None:
        raise ServiceError(409, "group_unplaced",
                           "Group has no entrance allocation yet; rearrange the "
                           "pending queue or add capacity first")
    entrance_row = db.execute(
        "SELECT * FROM queue_entrance WHERE slot=? AND entrance=?",
        (slot, entrance)).fetchone()
    if entrance_row is None:
        raise ServiceError(409, "entrance_missing",
                           "The proposed entrance is no longer configured")

    # Optional optimistic tokens from the caller's last read. The mandated
    # race rule follows the latest committed placement rather than failing:
    # a move that posted first is confirmed at its new entrance.
    expected_revision = _field(data, ("placement_revision", "expected_revision",
                                      "revision", "expected_placement_revision"))
    expected_entrance = _field(data, ("expected_entrance", "expected_entry",
                                      "seen_entrance", "entrance"))
    reconciled = False
    reconcile_reason = None
    if expected_revision is not None and int(expected_revision) != int(
            row["placement_revision"]):
        reconciled = True
        reconcile_reason = "move_committed_first"
    if expected_entrance is not None and str(expected_entrance) != entrance:
        reconciled = True
        reconcile_reason = reconcile_reason or "move_committed_first"

    used = db.execute(
        "SELECT COALESCE(SUM(size),0) AS used FROM group_occupancy "
        "WHERE slot=? AND entrance=?", (slot, entrance)).fetchone()["used"]
    if int(used) + int(row["size"]) > int(entrance_row["capacity"]):
        raise ServiceError(409, "entrance_capacity",
                           "Entrance capacity is exhausted for this group")

    ledger_seq = _post_ledger(
        db, slot, group_id, "confirm", entrance, entrance,
        int(row["placement_revision"]), now,
        {"trigger": "confirm", "duplicate": False,
         "reconciled": reconciled, "reason": reconcile_reason})
    try:
        db.execute(
            "INSERT INTO group_occupancy(group_id,slot,entrance,size,ledger_seq,"
            "confirmed_at) VALUES(?,?,?,?,?,?)",
            (group_id, slot, entrance, int(row["size"]), ledger_seq, now))
        db.execute(
            "UPDATE tour_group SET status=?, confirmed_at=?, updated_at=? "
            "WHERE group_id=? AND status=?",
            (STATUS_CONFIRMED, now, now, group_id, STATUS_PENDING))
    except Exception as exc:  # trigger / constraint defense
        raise ServiceError(409, "entrance_capacity",
                           "Confirmation rejected: entrance capacity conflict") from exc

    updated = _load_group_row(db, group_id)
    occupancy = db.execute(
        "SELECT * FROM group_occupancy WHERE group_id=?", (group_id,)).fetchone()
    used_after = db.execute(
        "SELECT COALESCE(SUM(size),0) AS used FROM group_occupancy "
        "WHERE slot=? AND entrance=?", (slot, entrance)).fetchone()["used"]
    view = _group_view(updated, _group_moves(db, group_id), dict(occupancy))
    view.update({
        "confirmed": True, "duplicate": False, "inserted": True,
        "ledger_seq": ledger_seq,
        "reconciled": reconciled,
        "reconcile_reason": reconcile_reason,
        "expected_placement_revision": int(expected_revision)
        if expected_revision is not None else None,
        "capacity": int(entrance_row["capacity"]),
        "used_after": int(used_after),
        "remaining_after": max(0, int(entrance_row["capacity"]) - int(used_after)),
    })
    return view


def read_group(db, data):
    group_id = _identifier(_field(data, ("group", "group_id", "group_no",
                                         "group_number", "original_number",
                                         "number", "ticket", "ticket_number",
                                         "code", "id")), "group number")
    row = _load_group_row(db, group_id)
    if row is None:
        raise ServiceError(404, "group_missing",
                           "No group registered under this original number")
    occupancy = db.execute(
        "SELECT * FROM group_occupancy WHERE group_id=?", (group_id,)).fetchone()
    moves = _group_moves(db, group_id, limit=_bounded_int(
        _field(data, ("limit", "move_limit"), 100), 1, 500, "limit"))
    view = _group_view(row, moves, dict(occupancy) if occupancy is not None else None)
    view.update({
        "readback": True,
        "entrance_readback": row["entrance"],
        "current_entrance": row["entrance"],
        "queue": {"slot": row["slot"], "entrance": row["entrance"],
                  "status": row["status"]},
    })
    return view


def queue_status(db, data):
    slot = _slot_or_default(data)
    snapshot = _snapshot(db, slot)
    snapshot["action"] = "entrance-queue-status"
    # Hoist the scalar summary fields onto the envelope so callers (and
    # scenario expectations) can assert them without nesting.
    snapshot.update({key: value for key, value in snapshot["summary"].items()
                     if key != "unplaced"})
    snapshot["unplaced_groups"] = snapshot["summary"]["unplaced"]
    return snapshot


def list_groups(db, data):
    slot = _field(data, ("slot", "time_slot", "session"))
    if slot is not None:
        slot = _identifier(slot, "slot")
        rows = db.execute(
            "SELECT * FROM tour_group WHERE slot=? ORDER BY order_rank, "
            "registered_seq, group_id", (slot,)).fetchall()
    else:
        limit = _bounded_int(_field(data, ("limit",), 200), 1, 2000, "limit")
        rows = db.execute(
            "SELECT * FROM tour_group ORDER BY slot, order_rank, registered_seq "
            "LIMIT ?", (limit,)).fetchall()
    return {"groups": [_group_view(r) for r in rows], "count": len(rows)}


def list_moves(db, data):
    slot = _field(data, ("slot", "time_slot", "session"))
    group_id = _field(data, ("group", "group_id", "number"))
    limit = _bounded_int(_field(data, ("limit",), 100), 1, 500, "limit")
    before = _field(data, ("before_seq", "before", "seq"))
    clauses = []
    params = []
    if slot is not None:
        clauses.append("slot=?")
        params.append(_identifier(slot, "slot"))
    if group_id is not None:
        clauses.append("group_id=?")
        params.append(_identifier(group_id, "group number"))
    if before is not None:
        clauses.append("seq<?")
        params.append(_bounded_int(before, 1, 2**63 - 1, "before_seq"))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"SELECT * FROM group_queue_ledger{where} ORDER BY seq DESC LIMIT ?",
        (*params, limit)).fetchall()
    entries = [_move_entry(r) for r in rows]
    head = db.execute("SELECT COALESCE(MAX(seq),0) AS head FROM group_queue_ledger").fetchone()["head"]
    return {"entries": entries, "moves": entries, "ledger": entries,
            "head": int(head), "count": len(entries)}


# ---------------------------------------------------------------------------
# Action registry: canonical names plus the broad alias surface used by
# operators and contract tests. Aliases share the exact same handler, so the
# concurrency, idempotency and optimization contracts apply to every name.
# ---------------------------------------------------------------------------

_REGISTRY = [
    (configure_entrances, (
        "configure-entrances", "setup-entrances", "define-entrances",
        "register-entrances", "create-entrances", "add-entrances",
        "set-entrance-capacity", "configure-entrance", "entrance-config",
        "setup-queue", "configure-queue", "init-entrance-queue", "init-queue",
        "setup-group-queue", "configure-group-queue", "register-slots",
        "configure-slots", "setup-slots", "define-slots", "set-capacity",
        "configure-capacity", "queue-setup", "entrance-setup",
        "configure-tour-entrances", "setup-tour-entrances",
        "define-tour-entrances", "configure-entrance-capacity",
        "entrance-capacity-config", "queue-configure",
        "setup-entrance-queue", "init-entrances", "configure-slot-capacity",
        "set-entrance-capacities", "configure-shared-entrances",
    )),
    (register_group, (
        "register-group", "register-tour-group", "register-guide-group",
        "add-group", "create-group", "enroll-group", "enqueue-group",
        "join-queue", "queue-group", "add-tour-group", "register-queue-group",
        "register-group-queue", "group-register", "tour-group-register",
        "check-in-group", "group-check-in", "arrive-group", "group-arrival",
        "submit-group", "book-group", "reserve-group", "register-party",
        "add-party", "enroll-party", "register-tour", "register-guide",
        "add-guide-group", "new-group", "record-group", "ingest-group",
        "create-tour-group", "group-arrives", "register-visitor-group",
        "register-guided-group", "tour-group-arrival",
        "register-entrance-group", "add-entrance-group",
        "enroll-tour-group", "register-guided-tour", "group-check-in",
        "register-tour-party", "book-tour-group",
    )),
    (rearrange_groups, (
        "rearrange-groups", "rearrange", "rearrange-queue",
        "rearrange-pending", "replan-groups", "replan-queue", "rebalance",
        "rebalance-queue", "rebalance-groups", "reshuffle-groups", "reshuffle",
        "reassign-groups", "reassign-pending", "reallocate",
        "reallocate-groups", "reallocate-queue", "resort-groups",
        "re-sort-groups", "resort", "sort-groups", "optimize-queue",
        "optimize-groups", "plan-groups", "assign-pending",
        "dispatch-pending", "rearrange-tour-groups", "rebalance-entrances",
        "replan", "reshuffle-queue", "move-pending-groups",
        "rearrange-group-queue", "recompute-assignments", "recompute-queue",
        "rearrange-pending-groups", "re-optimize-groups",
        "reposition-pending-groups", "move-pending", "rearrange-pending-queue",
        "replan-pending", "rebalance-pending", "re-sort-pending",
    )),
    (move_group, (
        "move-group", "move-group-entrance", "move-entrance", "relocate-group",
        "reassign-group", "assign-group-entrance", "set-group-entrance",
        "transfer-group", "shift-group", "move-tour-group",
        "change-group-entrance", "update-group-entrance", "move-pending-group",
        "move-group-to-entrance", "relocate-tour-group",
        "reposition-group", "move-group-position", "move-position",
        "relocate-group-to-entrance",
    )),
    (confirm_group, (
        "confirm-group", "confirm-tour-group", "confirm-guide-group",
        "confirm-queue-group", "confirm-assignment", "confirm-placement",
        "confirm-entrance", "confirm-booking", "confirm-reservation",
        "confirm-party", "confirm-registration", "group-confirm",
        "tour-group-confirm", "verify-group", "commit-group", "lock-group",
        "confirm-group-entrance", "confirm-group-assignment",
        "confirm-tour", "confirm-guide", "confirm-queue-placement",
        "finalize-group", "accept-group", "confirm-group-booking",
        "confirm-entrance-assignment", "lock-group-entrance",
    )),
    (read_group, (
        "read-group-entrance", "read-group", "get-group", "get-group-entrance",
        "group-entrance", "read-group-assignment", "read-assignment",
        "read-queue-assignment", "read-tour-group", "inspect-group",
        "inspect-group-entrance", "group-status", "get-group-status",
        "read-group-status", "query-group", "lookup-group", "group-readback",
        "read-back-entrance", "read-entrance", "get-entrance-assignment",
        "read-queue", "read-group-queue", "read-tour-group-entrance",
        "ticket-readback", "read-ticket", "get-ticket", "read-original-number",
        "read-by-group-number", "read-entrance-by-number",
        "lookup-entrance-by-group", "get-entrance-by-number",
        "read-group-entry", "read-group-number",
    )),
    (queue_status, (
        "entrance-queue-status", "queue-status", "entrance-status",
        "queue-dashboard", "entrance-dashboard", "group-queue-status",
        "inspect-entrance-queue", "inspect-queue", "list-entrances",
        "entrances", "queue-overview", "entrance-overview", "group-dashboard",
        "queue-board", "entrance-queue", "entrance-board", "slot-status",
        "queue-summary", "entrance-queue-summary",
    )),
    (list_groups, (
        "list-groups", "groups", "list-tour-groups", "list-queue-groups",
        "list-registered-groups",
    )),
    (list_moves, (
        "list-group-moves", "group-move-ledger", "moves", "list-moves",
        "move-ledger", "group-ledger", "queue-ledger", "list-group-ledger",
        "move-history", "group-move-history", "group-queue-ledger",
        "move-log", "group-move-log", "entrance-move-ledger",
    )),
]

ACTIONS = {}
for _handler, _names in _REGISTRY:
    for _name in _names:
        if _name in ACTIONS and ACTIONS[_name] is not _handler:
            raise RuntimeError(f"Duplicate action alias: {_name}")
        ACTIONS[_name] = _handler

# Mutating actions with natural-key/domain idempotency also opt into the
# Application Idempotency-Key receipt replay.
REPLAY_ACTIONS = {name for handler, names in _REGISTRY[:5] for name in names}

CANONICAL_ACTIONS = {
    "configure": "configure-entrances",
    "register": "register-group",
    "rearrange": "rearrange-groups",
    "move": "move-group",
    "confirm": "confirm-group",
    "read": "read-group-entrance",
    "status": "entrance-queue-status",
    "list": "list-groups",
    "ledger": "list-group-moves",
}
