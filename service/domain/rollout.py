"""Shadow-evaluate a candidate colour-difference weighting against the live one.

Handoff inquiries are ranked under both the active policy ("old") and a staged
candidate policy ("new") using only swatch revisions and stock certificates
already booked at inquiry time. An arm counts only when its head lot carries a
dye-check receipt. The candidate may be scheduled for go-live only while its
pass rate is strictly higher; late receipt corrections can reverse that win,
which cancels a pending schedule or switches production back to the old policy
from the correction's booking time.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import spectral_profiles as policy, spectral_search as recall, stock_certificates as constraints

ARMS = ("old", "new")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rollout_trial(
            channel TEXT NOT NULL,
            batch TEXT NOT NULL,
            inquiry_ref TEXT NOT NULL,
            day TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            criteria TEXT NOT NULL,
            old_version TEXT NOT NULL,
            new_version TEXT NOT NULL,
            input_digest TEXT NOT NULL,
            payload TEXT NOT NULL,
            sequence INTEGER PRIMARY KEY,
            UNIQUE(channel,batch,inquiry_ref),
            UNIQUE(channel,recorded_at,input_digest)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rollout_receipt(
            channel TEXT NOT NULL,
            batch TEXT NOT NULL,
            inquiry_ref TEXT NOT NULL,
            arm TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            passed INTEGER NOT NULL CHECK(passed IN (0,1)),
            input_digest TEXT NOT NULL,
            payload TEXT NOT NULL,
            sequence INTEGER PRIMARY KEY,
            FOREIGN KEY(channel,batch,inquiry_ref)
                REFERENCES rollout_trial(channel,batch,inquiry_ref),
            UNIQUE(channel,batch,inquiry_ref,arm,recorded_at,input_digest)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rollout_event(
            channel TEXT NOT NULL,
            batch TEXT NOT NULL,
            kind TEXT NOT NULL,
            starts TEXT NOT NULL,
            version TEXT NOT NULL,
            reason TEXT NOT NULL,
            sequence INTEGER PRIMARY KEY,
            UNIQUE(channel,batch,kind,starts)
        )
    """)


# ---------------------------------------------------------------- validation

def batch_of(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("batch must be a nonempty identifier")
    return policy.version_of(value)


def arm_of(value):
    if value not in ARMS:
        raise ValueError("arm must be old or new")
    return value


def stamp_of(value):
    # Booking order is YYYY-MM-DDTHH:MM:SS (optionally with fractional seconds).
    stamp = policy.day_of(value) if "T" not in value else None
    if stamp is None:
        date_part, _, time_part = value.partition("T")
        policy.day_of(date_part)
        sections = time_part.split(":")
        if len(sections) != 3 or any(not section.isdigit() for section in sections[:2]):
            raise ValueError("recorded_at must be YYYY-MM-DDTHH:MM:SS")
        hour, minute = int(sections[0]), int(sections[1])
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError("recorded_at time is out of range")
        second = sections[2]
        if "." in second:
            whole, _, fraction = second.partition(".")
            if not whole.isdigit() or not fraction.isdigit():
                raise ValueError("recorded_at seconds are invalid")
        elif not second.isdigit():
            raise ValueError("recorded_at seconds are invalid")
        if not 0 <= int(second.split(".", 1)[0]) <= 59:
            raise ValueError("recorded_at seconds are out of range")
    return value


def staged_profile(db, channel, version):
    return policy.definition(db, channel, version)


def ensure_order(db, channel, batch, recorded_at):
    """Later source bookings must advance the trial/receipt total ordering."""
    row = db.execute(
        "SELECT max(recorded_at) FROM ("
        "SELECT recorded_at FROM rollout_trial WHERE channel=? AND batch=? "
        "UNION ALL SELECT recorded_at FROM rollout_receipt WHERE channel=? AND batch=?)",
        (channel, batch, channel, batch),
    ).fetchone()[0]
    if row is not None and recorded_at <= row:
        raise ServiceError(409, "booking_out_of_order",
                           "Records must arrive after the batch's latest booking")


# ---------------------------------------------------------------- evaluation

def arm_head(db, channel, day, criteria_text, version):
    evaluation = recall.evaluate(
        db, {"channel": channel, "day": day, "criteria": json.loads(criteria_text)},
        profile=version,
    )
    if not evaluation.hits:
        return None
    hit = evaluation.hits[0]
    control = constraints.snapshot(db, channel, hit["key"], day)
    return {
        "arm_version": version,
        "key": hit["key"],
        "revision": hit["revision"],
        "policy_version": hit["policy_version"],
        "activation": hit["activation"],
        "control_version": hit["control_version"],
        "control_digest": control["control_digest"],
        "score": hit["score"],
        "proof": hit["proof"],
        "token": hit["token"],
        "receipt": None,
    }


def build_trial(db, data):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    inquiry_ref = policy.version_of(data["inquiry_ref"])
    day = policy.day_of(data["day"])
    recorded_at = stamp_of(data["recorded_at"])
    if not isinstance(data["criteria"], dict):
        raise ValueError("criteria must be an object")
    old = policy.current(db, channel, day)
    new = staged_profile(db, channel, policy.version_of(data["new_version"]))
    if new["version"] == old["version"]:
        raise ServiceError(409, "shadow_version_conflict",
                           "new_version must differ from the active old policy")
    criteria_text = encode(recall.criteria({"criteria": data["criteria"], "day": day}, old))
    arms = {name: arm_head(db, channel, day, criteria_text, version)
            for name, version in (("old", old["version"]), ("new", new["version"]))}
    return {
        "channel": channel, "batch": batch, "inquiry_ref": inquiry_ref, "day": day,
        "recorded_at": recorded_at, "criteria": json.loads(criteria_text),
        "old_version": old["version"], "new_version": new["version"],
        "arms": arms, "counted": False,
    }


def trial(db, data):
    """Book a handoff inquiry and freeze both rankings at inquiry time."""
    planned = build_trial(db, data)
    ensure_order(db, planned["channel"], planned["batch"], planned["recorded_at"])
    digest = payload_hash({
        "channel": planned["channel"], "batch": planned["batch"],
        "inquiry_ref": planned["inquiry_ref"], "day": planned["day"],
        "recorded_at": planned["recorded_at"], "criteria": planned["criteria"],
        "old_version": planned["old_version"], "new_version": planned["new_version"],
    })
    db.execute(
        "INSERT INTO rollout_trial(channel,batch,inquiry_ref,day,recorded_at,criteria,"
        "old_version,new_version,input_digest,payload) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (planned["channel"], planned["batch"], planned["inquiry_ref"], planned["day"],
         planned["recorded_at"], encode(planned["criteria"]), planned["old_version"],
         planned["new_version"], digest, encode(planned)),
    )
    return read_inquiry(db, planned["channel"], planned["batch"], planned["inquiry_ref"])


# ---------------------------------------------------------------- receipts

def attach_receipts(db, view):
    rows = db.execute(
        "SELECT arm,recorded_at,passed,payload FROM rollout_receipt "
        "WHERE channel=? AND batch=? AND inquiry_ref=? ORDER BY sequence",
        (view["channel"], view["batch"], view["inquiry_ref"]),
    ).fetchall()
    for row in rows:
        head = view["arms"][row["arm"]]
        if head is None:
            continue
        head["receipt"] = {
            "recorded_at": row["recorded_at"], "passed": bool(row["passed"]),
            "head_at_receipt": json.loads(row["payload"])["head"],
        }


def receipt(db, data):
    """Book a dye-check receipt; corrections reuse the same arm slot."""
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    inquiry_ref = policy.version_of(data["inquiry_ref"])
    arm = arm_of(data["arm"])
    recorded_at = stamp_of(data["recorded_at"])
    passed = data["passed"]
    if type(passed) is not bool:
        raise ValueError("passed must be a boolean")
    stored = get_trial_row(db, channel, batch, inquiry_ref)
    view = json.loads(stored["payload"])
    head = view["arms"][arm]
    if head is None:
        raise ServiceError(409, "arm_without_head", "The arm has no head lot to verify")
    ensure_order(db, channel, batch, recorded_at)
    digest = payload_hash({
        "channel": channel, "batch": batch, "inquiry_ref": inquiry_ref, "arm": arm,
        "recorded_at": recorded_at, "passed": passed, "head": head["key"],
    })
    db.execute(
        "INSERT INTO rollout_receipt(channel,batch,inquiry_ref,arm,recorded_at,passed,"
        "input_digest,payload) VALUES(?,?,?,?,?,?,?,?)",
        (channel, batch, inquiry_ref, arm, recorded_at, int(passed), digest,
         encode({"head": head["key"], "passed": passed, "recorded_at": recorded_at})),
    )
    after = read_inquiry(db, channel, batch, inquiry_ref)
    after["effect"] = reconcile(db, channel, batch, recorded_at)
    return after


# ---------------------------------------------------------------- scoreboard

def load_views(db, channel, batch):
    rows = db.execute(
        "SELECT payload FROM rollout_trial WHERE channel=? AND batch=? ORDER BY sequence",
        (channel, batch),
    ).fetchall()
    views = [json.loads(row["payload"]) for row in rows]
    for view in views:
        attach_receipts(db, view)
    return views


def evaluate_batch(views):
    """An inquiry counts only when both arm heads carry a receipt."""
    old_pass = new_pass = counted = 0
    pending = []
    for view in views:
        receipts = {name: view["arms"][name]["receipt"] for name in ARMS
                    if view["arms"][name] is not None}
        if not all(receipts.get(name) is not None for name in ARMS):
            pending.append(view["inquiry_ref"])
            view["counted"] = False
            continue
        view["counted"] = True
        counted += 1
        old_pass += int(receipts["old"]["passed"])
        new_pass += int(receipts["new"]["passed"])
    return {"counted": counted, "old_passed": old_pass, "new_passed": new_pass,
            "pending": pending, "old_rate": old_pass / counted if counted else None,
            "new_rate": new_pass / counted if counted else None,
            "new_wins": counted > 0 and new_pass > old_pass}


def scoreboard(db, data, views=None):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    if views is None:
        views = load_views(db, channel, batch)
    stats = evaluate_batch(views)
    return {"channel": channel, "batch": batch,
            "inquiries": len(views), **stats,
            "rollout": rollout_state(db, channel, batch)}


def schedule(db, data):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    starts = policy.day_of(data["starts"])
    reason = _reason(data)
    views = load_views(db, channel, batch)
    stats = evaluate_batch(views)
    if stats["counted"] == 0:
        raise ServiceError(409, "no_verified_inquiry",
                           "At least one inquiry needs receipts on both arm heads")
    if not stats["new_wins"]:
        raise ServiceError(409, "new_arm_not_winning",
                           "New policy pass rate must be strictly higher before scheduling")
    if rollout_state(db, channel, batch)["status"] in {"scheduled", "live"}:
        raise ServiceError(409, "rollout_already_arranged", "Cancel or finish the current arrangement")
    return add_event(db, channel, batch, "go_live", starts,
                     views[0]["new_version"], reason)


def go_live(db, data):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    starts = policy.day_of(data["starts"])
    reason = _reason(data)
    views = load_views(db, channel, batch)
    stats = evaluate_batch(views)
    if not stats["new_wins"]:
        raise ServiceError(409, "new_arm_not_winning",
                           "New policy must still win at go-live booking time")
    if rollout_state(db, channel, batch, as_of=starts)["status"] == "live":
        raise ServiceError(409, "rollout_already_live", "The new policy is already live")
    return add_event(db, channel, batch, "go_live", starts,
                     views[0]["new_version"], reason)


def reconcile(db, channel, batch, recorded_at):
    """Late corrections: cancel pending go-live or switch back once live."""
    views = load_views(db, channel, batch)
    stats = evaluate_batch(views)
    state = rollout_state(db, channel, batch, as_of=recorded_at)
    if stats["new_wins"]:
        return {"changed": False, "status": state["status"]}
    if state["status"] in {"scheduled", "live"}:
        event = latest_event(db, channel, batch)
        kind = "rollback" if state["status"] == "live" else "cancel_go_live"
        add_event(db, channel, batch, kind, recorded_at,
                  event["version"] if kind == "cancel_go_live" else views[0]["old_version"],
                  "late receipt reversed the new arm win")
        return {"changed": True, "status": "rolled_back" if kind == "rollback" else "cancelled"}
    return {"changed": False, "status": state["status"]}


# ---------------------------------------------------------------- event log

def add_event(db, channel, batch, kind, starts, version, reason):
    db.execute(
        "INSERT INTO rollout_event(channel,batch,kind,starts,version,reason) "
        "VALUES(?,?,?,?,?,?)",
        (channel, batch, kind, starts, version, reason),
    )
    return rollout_state(db, channel, batch)


def latest_event(db, channel, batch):
    return db.execute(
        "SELECT * FROM rollout_event WHERE channel=? AND batch=? ORDER BY sequence DESC LIMIT 1",
        (channel, batch),
    ).fetchone()


def rollout_state(db, channel, batch, as_of=None):
    rows = db.execute(
        "SELECT kind,starts,version,reason,sequence FROM rollout_event "
        "WHERE channel=? AND batch=? ORDER BY sequence", (channel, batch),
    ).fetchall()
    if not rows:
        return {"status": "idle", "events": [dict(row) for row in rows]}
    # The last event decides the terminal arrangement state.
    status = {
        "go_live": "scheduled",
        "rollback": "rolled_back",
        "cancel_go_live": "cancelled",
    }.get(rows[-1]["kind"], "idle")
    if status == "scheduled" and as_of is not None and rows[-1]["starts"] <= as_of:
        status = "live"
    return {"status": status, "events": [dict(row) for row in rows]}


def effective_version(db, channel, batch, day):
    """Concurrent correction/go-live conflicts resolve by booking order (sequence)."""
    row = db.execute(
        "SELECT kind,version,starts,sequence FROM rollout_event "
        "WHERE channel=? AND batch=? AND starts<=? ORDER BY sequence DESC LIMIT 1",
        (channel, batch, day),
    ).fetchone()
    if row is None or row["kind"] != "go_live":
        return None
    later = db.execute(
        "SELECT kind FROM rollout_event WHERE channel=? AND batch=? AND sequence>? LIMIT 1",
        (channel, batch, row["sequence"]),
    ).fetchone()
    return None if later is not None and later["kind"] == "rollback" else row["version"]


# ---------------------------------------------------------------- reads

def get_trial_row(db, channel, batch, inquiry_ref):
    row = db.execute(
        "SELECT * FROM rollout_trial WHERE channel=? AND batch=? AND inquiry_ref=?",
        (channel, batch, inquiry_ref),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "inquiry_unknown", "No shadow trial for this inquiry")
    return row


def read_inquiry(db, channel, batch, inquiry_ref):
    row = get_trial_row(db, channel, batch, inquiry_ref)
    view = json.loads(row["payload"])
    attach_receipts(db, view)
    stats = evaluate_batch([view])
    view["counted"] = stats["counted"] == 1
    view["rollout"] = rollout_state(db, channel, batch)
    view["switch_basis"] = switching_basis(db, channel, batch)
    return view


def inquiry_read(db, data):
    return read_inquiry(db, policy.channel_of(data), batch_of(data["batch"]),
                        policy.version_of(data["inquiry_ref"]))


def switching_basis(db, channel, batch):
    rows = db.execute(
        "SELECT kind,starts,version,reason,sequence FROM rollout_event "
        "WHERE channel=? AND batch=? ORDER BY sequence", (channel, batch),
    ).fetchall()
    return [dict(row) for row in rows]


def batch_read(db, data):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    get = db.execute(
        "SELECT 1 FROM rollout_trial WHERE channel=? AND batch=? LIMIT 1",
        (channel, batch),
    ).fetchone()
    if get is None:
        raise ServiceError(404, "batch_unknown", "No shadow trials for this batch")
    return scoreboard(db, data)


def timeline_read(db, data):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    return {"channel": channel, "batch": batch, "rollout": rollout_state(db, channel, batch)}


def effective_read(db, data):
    channel = policy.channel_of(data)
    batch = batch_of(data["batch"])
    day = policy.day_of(data["day"])
    version = effective_version(db, channel, batch, day)
    if version is None:
        active = policy.current(db, channel, day)
        version = active["version"]
        source = "channel_policy"
    else:
        source = "shadow_rollout"
    return {"channel": channel, "batch": batch, "day": day,
            "effective_version": version, "source": source}


def _reason(data):
    reason = data.get("reason", "scheduled")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 240:
        raise ValueError("reason must have 1–240 characters")
    return reason.strip()
