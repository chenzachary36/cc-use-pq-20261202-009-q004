"""由本机保存的签章投递批次重建已显示的简报与读期。"""

from .. import packet
from ..format import ZERO, Problem, hash_of, parse
from . import shelf


def confirmed_packet(row, code, epoch, key):
    raw, ack = parse(row["dispatched"]), parse(row["result"])
    batch = packet.batch(key, raw, row["packet_at"])
    signed = packet.ack_value(key, ack)
    expected = (code, epoch, row["through"], row["checksum"], batch["head"])
    if (signed["desk"], signed["epoch"], signed["through"], signed["packet"], signed["head"]) != expected:
        raise ValueError("确认不匹配")
    if ((batch["desk"], batch["epoch"], batch["through"], hash_of(raw)) != expected[:4]
            or not batch["from_seq"] <= signed["applied_from"] <= batch["through"]
            or not batch["at"] - packet.SKEW <= signed["at"] < batch["until"]):
        raise ValueError("批次不匹配")
    return batch, signed


def replay(db, code, epoch, key):
    issues = []
    signatures = {}
    batches = db.execute("SELECT * FROM packet_receipts ORDER BY rowid").fetchall()
    high, serial, latest, lease = 0, 0, 0, 0
    checksum = ZERO
    for row in batches:
        try:
            batch, receipt = confirmed_packet(row, code, epoch, key)
            if batch["serial"] <= serial or batch["at"] < latest or receipt["applied_from"] != high:
                raise ValueError("水位或确认时刻变化")
            for frame in batch["frames"]:
                index = frame["link"]["sequence"]
                if index <= high:
                    if hash_of(frame["link"]) != hash_of(signatures[index]["link"]):
                        raise ValueError("重叠片段冲突")
                else:
                    signatures[index] = frame
            high, serial, latest = batch["through"], batch["serial"], batch["at"]
            checksum = row["checksum"]
            lease = batch["until"] if high == batch["tip"] else 0
        except (Problem, TypeError, ValueError, KeyError):
            issues.append({"reason": "receipt", "through": row["through"]})
    return signatures, (high, serial, latest, lease, checksum), issues


def inspect(db, config):
    code, epoch, key = packet.credential(config)
    node = shelf.endpoint(db)
    structural = db.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
    from_delivery, timeline, issues = replay(db, code, epoch, key)
    # 已办理撤回（本机架上移除）的故事不再属于当前书架投影
    processed = {r["story"] for r in db.execute("SELECT story FROM recall_results WHERE outcome='removed-local'")}
    parent, last, expected = ZERO, 0, {}
    for row in db.execute("SELECT * FROM seen ORDER BY seq"):
        try:
            frame = parse(row["item"])
            digest = packet.frame(frame)
            if (row["seq"] != last + 1 or frame["link"]["previous"] != parent
                    or digest != row["digest"] or from_delivery.get(row["seq"]) != frame):
                issues.append({"seq": row["seq"], "reason": "chain"})
            value = frame["item"]
            if value is not None:
                # recall 不改变本机书架投影（移除在分站办理撤回时才发生），只 hide 移除
                if value["kind"] == "hide" or value["story"] in processed:
                    expected.pop(value["story"], None)
                elif value["kind"] == "show":
                    expected[value["story"]] = {k: v for k, v in value.items() if k != "kind"} | {"event": row["seq"]}
        except (Problem, TypeError, KeyError):
            issues.append({"seq": row["seq"], "reason": "payload"})
        parent, last = row["digest"], row["seq"]
    if node:
        if (node["code"], node["epoch"], node["high"], node["head"]) != (code, epoch, last, parent):
            issues.append({"reason": "head"})
        if tuple(node[k] for k in ("high", "serial", "refreshed", "read_until", "last_packet")) != timeline:
            issues.append({"reason": "lease"})
    elif last or from_delivery:
        issues.append({"reason": "head"})
    current = {row["story"]: dict(row) for row in db.execute("SELECT * FROM shelf")}
    if current != expected:
        issues.append({"reason": "projection"})
    check_recalls(db, code, epoch, key, from_delivery, issues)
    return {"ok": structural and not issues, "sqlite": structural, "through": last, "issues": issues[:80],
            "stories": len(current)}


def check_recalls(db, code, epoch, key, signatures, issues):
    for row in db.execute("SELECT * FROM recall_notices"):
        frame = signatures.get(row["event"])
        if frame is None or frame["item"] is None or frame["item"]["kind"] != "recall":
            issues.append({"reason": "recall_notice", "story": row["story"]})
            continue
        item = frame["item"]
        if (item["story"], item["revision"], item["opened"], item["deadline"]) != (
            row["story"], row["revision"], row["opened"], row["deadline"]
        ):
            issues.append({"reason": "recall_notice", "story": row["story"]})
        result = db.execute("SELECT * FROM recall_results WHERE story=?", (row["story"],)).fetchone()
        if result is not None:
            value = packet.recall_result_value(key, parse(result["result"]))
            if (value["desk"], value["epoch"], value["story"], value["sequence"]) != (
                code, epoch, row["story"], row["event"]
            ) or value["at"] != result["at"] or value["outcome"] != result["outcome"]:
                issues.append({"reason": "recall_result", "story": row["story"]})
            exported = db.execute("SELECT 1 FROM story_exports WHERE story=?", (row["story"],)).fetchone() is not None
            if bool(value["exported"]) != exported:
                issues.append({"reason": "recall_export", "story": row["story"]})
    for row in db.execute("SELECT * FROM recall_results"):
        if db.execute("SELECT 1 FROM recall_notices WHERE story=?", (row["story"],)).fetchone() is None:
            issues.append({"reason": "recall_orphan", "story": row["story"]})
