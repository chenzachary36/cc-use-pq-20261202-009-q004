"""限时撤回：撤回令扇出、分站处理结果与值班联系的证据链。"""

from .. import packet
from ..format import canonical, choose, fail, fields, hash_of, hidden, ident, number, page, parse, text
from . import distribution, editorial, evidence as evidence_book, registry

MAX_RECALL_WINDOW = 30 * 86400
CONTACT_OUTCOMES = frozenset({"reached", "no-answer", "line-busy", "wrong-number", "other"})


def record(db, code):
    row = db.execute("SELECT * FROM recalls WHERE story=?", (ident(code, "简报"),)).fetchone()
    if row is None:
        hidden()
    return row


def open_recall(db, person, at, raw, audit):
    """复核席通过正常值班台发起带处理期限的撤回。"""
    registry.require(person, "reviewer")
    fields(raw, ("story", "reason", "deadline"))
    row = editorial.story(db, raw["story"])
    why = text(raw["reason"], "撤回原因")
    deadline = number(raw["deadline"], "处理期限", at + 1, at + MAX_RECALL_WINDOW)
    if row["state"] != "retracted":
        db.execute("UPDATE stories SET state='retracted' WHERE code=?", (row["code"],))
        audit.append(db, at, person.code, "story_retracted", row["code"],
                     {"reason": why, "revision": row["live"]})
    existing = db.execute("SELECT * FROM recalls WHERE story=?", (row["code"],)).fetchone()
    if existing:
        return {"story": row["code"], "opened": existing["opened"], "deadline": existing["deadline"],
                "changed": False}
    db.execute("INSERT INTO recalls VALUES(?,?,?,?,?)", (row["code"], row["live"], at, deadline, why))
    audit.append(db, at, person.code, "recall_opened", row["code"],
                 {"revision": row["live"], "deadline": deadline})
    fan_out(db, at, audit, row["code"])
    return {"story": row["code"], "opened": at, "deadline": deadline, "changed": True}


def fan_out(db, at, audit, story=None, desk=None):
    """把撤回令沿正常签章投递流送到真正到过正文的每个记者站。

    判定依据是各站当前代次链路中确曾出现的 show 事件；撤回之后才回到中心的
    收件证据（新确认）会在下一轮推进时补发同一撤回令。
    """
    if story is None and desk is None:
        pending = db.execute("SELECT * FROM recalls").fetchall()
    elif story is not None:
        pending = db.execute("SELECT * FROM recalls WHERE story=?", (story,)).fetchall()
    else:
        pending = db.execute("SELECT * FROM recalls").fetchall()
    delivered = 0
    for recall in pending:
        terms = ["CAST(q.event AS TEXT) GLOB ?", "CAST(q.event AS TEXT) GLOB ?"]
        args = ['*"kind":"show"*', f'*"story":"{recall["story"]}"*']
        if desk is not None:
            terms.append("q.desk=?")
            args.append(desk)
        rows = db.execute(
            f"""SELECT DISTINCT q.desk,q.epoch,q.seq,q.event FROM queue q
                WHERE {' AND '.join(terms)} ORDER BY q.desk,q.seq""", args,
        ).fetchall()
        for row in rows:
            item = parse(row["event"])["item"]
            if item["kind"] != "show" or item["story"] != recall["story"]:
                continue
            already = db.execute(
                """SELECT 1 FROM queue WHERE desk=? AND epoch=?
                   AND CAST(event AS TEXT) GLOB ? AND CAST(event AS TEXT) GLOB ?""",
                (row["desk"], row["epoch"],
                 '*"kind":"recall"*', f'*"story":"{recall["story"]}"*'),
            ).fetchone()
            if already:
                continue
            node = db.execute("SELECT * FROM desks WHERE code=?", (row["desk"],)).fetchone()
            payload = {"kind": "recall", "story": recall["story"], "revision": recall["revision"],
                       "opened": recall["opened"], "deadline": recall["deadline"]}
            position = distribution.append_event(db, at, node, payload)
            db.execute(
                """INSERT INTO projection VALUES(?,?,?,?,?,?) ON CONFLICT(desk,story) DO UPDATE SET
                   revision=excluded.revision,visible=excluded.visible,event=excluded.event,until=excluded.until""",
                (row["desk"], recall["story"], recall["revision"], 0, position, None),
            )
            audit.append(db, at, "scheduler", "recall_dispatched", row["desk"],
                         {"story": recall["story"], "event": position, "deadline": recall["deadline"]})
            delivered += 1
    return delivered


def accept_result(db, at, raw, audit):
    """受理分站就某次撤回提交的本机处理结果，首次结果为准。"""
    node = registry.desk(db, raw["value"].get("desk"))
    if not node or not node["active"]:
        hidden()
    value = packet.recall_result_value(node["material"], raw)
    if value["epoch"] != node["epoch"]:
        fail("epoch", "请使用最新记者站配置")
    if abs(at - value["at"]) > packet.SKEW:
        fail("ack_time", "处理结果时点与中心时刻不符")
    recall = record(db, value["story"])
    notice = db.execute(
        "SELECT * FROM queue WHERE desk=? AND epoch=? AND seq=?",
        (node["code"], node["epoch"], value["sequence"]),
    ).fetchone()
    if notice is None:
        fail("recall_notice", "该序号不属于本记者站的投递流")
    event = parse(notice["event"])["item"]
    if event["kind"] != "recall" or event["story"] != recall["story"] or event["deadline"] != recall["deadline"]:
        fail("recall_notice", "处理结果没有匹配本次撤回通知")
    show_seq = None
    show = None
    for row in db.execute(
        "SELECT seq,event FROM queue WHERE desk=? AND epoch=? AND seq<=? ORDER BY seq",
        (node["code"], node["epoch"], value["sequence"]),
    ):
        candidate = parse(row["event"])["item"]
        if candidate["kind"] == "show" and candidate["story"] == recall["story"]:
            show_seq, show = row["seq"], candidate
            break
    # 收件证据区分：确认到完整正文（payload）与只确认到遮罩占位（mask）。
    # 队列里存在 show 链路事件不代表分站本机取得过正文——无权或撤回后到达时投递的是 None 占位。
    held_payload = evidence_book.first_confirmation(db, node["code"], node["epoch"], show_seq, True) if show_seq else None
    held_mask = evidence_book.first_confirmation(db, node["code"], node["epoch"], show_seq, False) if show_seq else None
    if value["outcome"] == "never-held":
        if held_payload is not None:
            fail("recall_result", "收件证据显示本机确曾取得正文，不能声明从未取得")
        if show_seq is None or held_mask is None:
            fail("recall_result", "缺少与本次撤回对应的占位收件证据，不能办理从未取得结果")
    elif show_seq is None or held_payload is None:
        fail("recall_result", "没有已确认的正文收件证据，不能声明本机移除")
    elif value["digest"] != hash_of(show):
        fail("recall_result", "正文摘要与链路实际投递内容不符")
    previous = db.execute("SELECT * FROM recall_results WHERE story=? AND desk=?",
                          (recall["story"], node["code"])).fetchone()
    if previous:
        return {"story": recall["story"], "desk": node["code"], "changed": False,
                "at": previous["at"], "on_time": bool(previous["on_time"]), "outcome": previous["outcome"]}
    on_time = value["at"] <= recall["deadline"]
    db.execute(
        "INSERT INTO recall_results VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (recall["story"], node["code"], value["at"], int(on_time), value["outcome"], int(value["saved"]),
         int(value["removed"]), int(value["exported"]), value["digest"], value["sequence"],
         canonical(value), raw["proof"]),
    )
    audit.append(db, at, node["code"], "recall_result_recorded", node["code"],
                 {"story": recall["story"], "outcome": value["outcome"], "on_time": on_time})
    return {"story": recall["story"], "desk": node["code"], "changed": True,
            "at": value["at"], "on_time": on_time, "outcome": value["outcome"]}


def log_contact(db, person, at, raw, audit):
    """值班席在期限后依据当时证据发起联系，并在项目中办结该次联系。"""
    registry.require(person, "reviewer")
    fields(raw, ("story", "desk", "outcome"), ("note",))
    recall = record(db, raw["story"])
    node = registry.desk(db, raw["desk"])
    if node is None:
        hidden()
    if at <= recall["deadline"]:
        fail("recall_deadline", "处理期限未到，不能提前办结值班联系")
    outcome = choose(raw["outcome"], CONTACT_OUTCOMES, "联系结果")
    note = text(raw["note"], "联系备注", 400) if "note" in raw else None
    if outcome == "other" and not note:
        fail("fields", "其他联系结果须填写备注")
    db.execute("INSERT INTO recall_contacts(story,desk,at,actor,outcome,note) VALUES(?,?,?,?,?,?)",
               (recall["story"], node["code"], at, person.code, outcome, note))
    audit.append(db, at, person.code, "recall_contact_closed", node["code"],
                 {"story": recall["story"], "outcome": outcome})
    return {"story": recall["story"], "desk": node["code"], "at": at, "outcome": outcome}


def station_state(db, recall, node, at):
    code, epoch = node["code"], node["epoch"]
    show_seq, notice_seq = None, None
    for row in db.execute("SELECT seq,event FROM queue WHERE desk=? AND epoch=? ORDER BY seq", (code, epoch)):
        item = parse(row["event"])["item"]
        if item["story"] != recall["story"]:
            continue
        if item["kind"] == "show":
            show_seq = row["seq"]
        elif item["kind"] == "recall":
            notice_seq = row["seq"]
    if show_seq is None and notice_seq is None:
        return None
    confirmed = (evidence_book.first_confirmation(db, code, epoch, show_seq, True)
                 if show_seq else None)
    masked = (evidence_book.first_confirmation(db, code, epoch, show_seq, False)
              if show_seq else None)
    result = db.execute("SELECT * FROM recall_results WHERE story=? AND desk=?",
                        (recall["story"], code)).fetchone()
    if result is None:
        if confirmed is None:
            # 只确认到摘要占位：未确认收到正文
            state = "placeholder_only" if masked is not None else "body_unconfirmed"
        else:
            state = "result_pending"
        if at > recall["deadline"]:
            state += "_overdue"
    else:
        state = "on_time" if result["on_time"] else "late"
    contacts = [dict(row) for row in db.execute(
        "SELECT ordinal,at,actor,outcome,note FROM recall_contacts WHERE story=? AND desk=? ORDER BY ordinal",
        (recall["story"], code))]
    return {"desk": code, "state": state, "show_event": show_seq,
            "recall_event": notice_seq, "body_confirmed": confirmed is not None,
            "mask_confirmed": masked is not None,
            "confirmation": confirmed,
            "result": None if result is None else {
                "at": result["at"], "on_time": bool(result["on_time"]), "outcome": result["outcome"],
                "saved": bool(result["saved"]), "removed": bool(result["removed"]),
                "exported": bool(result["exported"]), "digest": result["digest"],
                "follow_up_copy": bool(result["exported"]),
            },
            "contacts": contacts}


def status_view(db, person, at, raw, audit):
    registry.require(person, "reviewer", "auditor")
    fields(raw, ("story",), ("after", "limit"))
    recall = record(db, raw["story"])
    after, size = page(raw)
    rows = db.execute("SELECT * FROM desks WHERE code>? ORDER BY code LIMIT ?", (after, size + 1)).fetchall()
    stations = []
    for node in rows[:size]:
        entry = station_state(db, recall, node, at)
        if entry is not None:
            stations.append(entry)
    return {"story": recall["story"], "revision": recall["revision"], "opened": recall["opened"],
            "deadline": recall["deadline"], "reason": recall["reason"], "now": at,
            "stations": stations, "next": rows[size - 1]["code"] if len(rows) > size else None}


def worklist(db, person, at, raw, audit):
    registry.require(person, "reviewer", "auditor")
    fields(raw, optional=("after", "limit", "story"))
    after, size = page(raw)
    terms = ["story>?"]
    args = [after]
    if "story" in raw:
        terms.append("story=?")
        args.append(ident(raw["story"]))
    rows = db.execute(f"SELECT * FROM recalls WHERE {' AND '.join(terms)} ORDER BY story LIMIT ?",
                      (*args, size + 1)).fetchall()
    items = []
    for row in rows[:size]:
        pending = overdue = contacted = 0
        for node in db.execute("SELECT * FROM desks ORDER BY code"):
            entry = station_state(db, row, node, at)
            if entry is None:
                continue
            if entry["result"] is None:
                pending += 1
                if entry["state"].endswith("_overdue"):
                    overdue += 1
            if entry["contacts"]:
                contacted += 1
        items.append({"story": row["story"], "deadline": row["deadline"], "opened": row["opened"],
                      "expired": at > row["deadline"], "pending": pending, "overdue": overdue,
                      "contacted": contacted})
    return {"items": items, "next": rows[size - 1]["story"] if len(rows) > size else None}
