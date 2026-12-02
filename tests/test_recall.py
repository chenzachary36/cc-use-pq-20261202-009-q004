from pressmesh import courier, files
from pressmesh.format import Problem, hash_of

from support import RelayCase


class RecallTests(RelayCase):
    def setUp(self):
        super().setUp()
        # third 与 guests 同组，便于构造“受众外只有占位”的记者站
        self.third = self.flow.add("wire-room", "guests")
        self.flow.setup(self.press, self.guests, self.third)

    def timed_retract(self, story="briefing", deadline=None, reason="限时撤回核对"):
        return self.flow.ask("reviewer", "timed-retract", {
            "story": story, "reason": reason,
            "deadline": self.clock.now + 300 if deadline is None else deadline,
        })

    def recall_status(self, story="briefing", **extra):
        return self.flow.ask("reviewer", "recall-status", {"story": story} | extra)

    def states(self, story="briefing"):
        return {row["desk"]: row for row in self.recall_status(story)["stations"]}

    def test_timed_recall_follows_each_station_that_actually_held_the_body(self):
        self.put(audience=("press", "guests"))
        self.flow.pull(self.press)
        # guests 收到正文但回执尚未回到中心；third 同属 guests 组也拿到正文未确认
        guests_packet = self.flow.hub.send(self.guests.request())
        guests_ack = self.guests.apply(guests_packet)
        third_packet = self.flow.hub.send(self.third.request())
        third_ack = self.third.apply(third_packet)
        opened = self.timed_retract()
        self.assertTrue(opened["changed"])
        self.assertFalse(self.timed_retract()["changed"])
        # 撤回令沿普通投递流送达 press
        self.flow.pull(self.press)
        # 撤回之后，guests/third 的原文收件证据才回到中心
        self.flow.hub.confirm(guests_ack)
        self.flow.hub.confirm(third_ack)
        # 分站随后继续同步到撤回令
        self.flow.pull(self.guests)
        self.flow.pull(self.third)
        states = self.states()
        self.assertEqual(set(states), {self.press.code, self.guests.code, self.third.code})
        for code in (self.press.code, self.guests.code, self.third.code):
            entry = states[code]
            self.assertTrue(entry["body_confirmed"])
            self.assertEqual(entry["state"], "result_pending")
            self.assertIsNone(entry["result"])
        # 分站本机可见撤回通知且未处理
        notices = self.press.recalls({})["items"]
        self.assertEqual(notices[0]["story"], "briefing")
        self.assertFalse(notices[0]["processed"])

    def test_placeholder_only_station_still_receives_recall_and_can_report_never_held(self):
        self.put(audience=("guests",))
        # guests 先拿到正文；press 与 third 不在受众内，撤回后领取只有空批次或占位
        self.flow.pull(self.guests)
        self.withdraw()
        self.timed_retract()
        packet, _ = self.flow.pull(self.press)
        self.assertTrue(all(frame["item"] is None for frame in packet["value"]["frames"]))
        # press 链路里没有该简报的 show，不进入跟办范围
        states = self.states()
        self.assertNotIn(self.press.code, states)
        with self.error("not_visible"):
            self.press.process_recall({"story": "briefing"})
        # 占位确认回到中心不会改变跟办范围
        self.flow.pull(self.press)
        self.assertNotIn(self.press.code, self.states())

    def test_station_that_only_saw_placeholder_reports_never_held_against_recall(self):
        # 先让 press 拿到正文并撤回；third（guests 组）在撤回后才领取，只看到遮罩占位
        self.put(audience=("press", "guests"))
        self.flow.pull(self.press)
        self.withdraw()
        self.timed_retract()
        late, _ = self.flow.pull(self.third)
        kinds = [frame["item"]["kind"] for frame in late["value"]["frames"] if frame["item"]]
        self.assertIn("recall", kinds)
        self.assertNotIn("show", kinds)
        # 中心当前只看到占位确认，未确认正文
        states = self.states()
        entry = states[self.third.code]
        self.assertTrue(entry["mask_confirmed"])
        self.assertFalse(entry["body_confirmed"])
        self.assertEqual(entry["state"], "placeholder_only")
        # 分站本机没有正文，办理 never-held
        result = self.third.process_recall({"story": "briefing"})
        self.assertEqual(result["value"]["outcome"], "never-held")
        accepted = self.flow.hub.submit_recall(result)
        self.assertTrue(accepted["on_time"])
        entry = self.states()[self.third.code]
        self.assertEqual(entry["result"]["outcome"], "never-held")
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.third.check()["ok"])

    def test_contact_is_rejected_before_deadline_and_preserved_after(self):
        self.put()
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        with self.error("recall_deadline"):
            self.flow.ask("reviewer", "record-recall-contact", {
                "story": "briefing", "desk": self.press.code, "outcome": "reached"})
        self.clock.now += 301
        contact = self.flow.ask("reviewer", "record-recall-contact", {
            "story": "briefing", "desk": self.press.code, "outcome": "other",
            "note": "号码已改，需人工跟进"})
        self.assertEqual(contact["outcome"], "other")
        self.assertEqual(self.states()[self.press.code]["contacts"][0]["note"], "号码已改，需人工跟进")

    def test_three_evidence_states_are_distinct_and_expiry_is_not_processing(self):
        self.put(audience=("press",))
        # press 完整领取并确认；guests 只领取不确认（同稿也投 press 组的 guests？改用另一站）
        # third 为 guests 组：对 press 受众稿只能拿占位
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        placeholder, _ = self.flow.pull(self.third)
        self.assertTrue(all(frame["item"] is None or frame["item"]["kind"] != "show"
                            for frame in placeholder["value"]["frames"]))
        # 构造“正文未确认”：让 guests 也在受众内，另起一稿
        self.flow.ask("editor", "draft", {"story": "second", "session": "field-visit", "title": "第二份",
                                          "body": "待撤回正文", "audiences": ["guests"],
                                          "embargo": self.clock.now})
        self.flow.ask("reviewer", "review", {"story": "second", "revision": 1, "accept": True})
        held = self.flow.hub.send(self.guests.request())
        self.guests.apply(held)
        self.flow.ask("reviewer", "timed-retract", {"story": "second", "reason": "第二稿撤回",
                                                    "deadline": self.clock.now + 300})
        self.flow.pull(self.guests)
        # 期限未到：正文已确认待处理 / 正文未确认 / 仅占位（不在范围）
        states = self.states()
        self.assertEqual(states[self.press.code]["state"], "result_pending")
        self.assertNotIn(self.third.code, states)
        second = {row["desk"]: row for row in
                  self.flow.ask("reviewer", "recall-status", {"story": "second"})["stations"]}
        self.assertEqual(second[self.guests.code]["state"], "body_unconfirmed")
        # 批次到期/暂无回执不能证明分站已处理
        self.clock.now += 301
        states = self.states()
        self.assertEqual(states[self.press.code]["state"], "result_pending_overdue")
        second = {row["desk"]: row for row in
                  self.flow.ask("reviewer", "recall-status", {"story": "second"})["stations"]}
        self.assertEqual(second[self.guests.code]["state"], "body_unconfirmed_overdue")
        work = {item["story"]: item for item in self.flow.ask("reviewer", "recall-work", {})["items"]}
        self.assertTrue(work["briefing"]["expired"])
        self.assertEqual(work["briefing"]["pending"], 1)
        self.assertEqual(work["briefing"]["overdue"], 1)

    def test_late_processing_cannot_become_on_time_but_contacts_remain(self):
        self.put()
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        self.clock.now += 301
        contact = self.flow.ask("reviewer", "record-recall-contact", {
            "story": "briefing", "desk": self.press.code, "outcome": "reached",
            "note": "值班员电话确认本机已删"})
        self.assertEqual(contact["outcome"], "reached")
        # 期限后分站才办理
        result = self.press.process_recall({"story": "briefing"})
        accepted = self.flow.hub.submit_recall(result)
        self.assertFalse(accepted["on_time"])
        self.assertTrue(accepted["changed"])
        states = self.states()
        entry = states[self.press.code]
        self.assertEqual(entry["state"], "late")
        self.assertEqual(len(entry["contacts"]), 1)
        self.assertEqual(entry["contacts"][0]["outcome"], "reached")
        # 重复提交保留首次证据
        again = self.flow.hub.submit_recall(result)
        self.assertFalse(again["changed"])
        self.assertFalse(again["on_time"])
        self.assertEqual(len(self.recall_status()["stations"][0]["contacts"]), 1)

    def test_on_time_removal_records_saved_and_removed_with_digest(self):
        self.put()
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        result = self.press.process_recall({"story": "briefing"})
        value = result["value"]
        self.assertEqual(value["outcome"], "removed-local")
        self.assertTrue(value["saved"] and value["removed"])
        self.assertIsNotNone(value["digest"])
        accepted = self.flow.hub.submit_recall(result)
        self.assertTrue(accepted["on_time"])
        entry = self.states()[self.press.code]
        self.assertEqual(entry["state"], "on_time")
        self.assertFalse(entry["result"]["follow_up_copy"])
        # 本机架上已移除
        with self.error("not_visible"):
            self.read()

    def test_prior_export_marks_copy_follow_up_for_duty_officer(self):
        self.put()
        self.flow.pull(self.press)
        self.read()  # 导出到文件，留下本机痕迹
        self.timed_retract()
        self.flow.pull(self.press)
        result = self.press.process_recall({"story": "briefing"})
        self.assertTrue(result["value"]["exported"])
        accepted = self.flow.hub.submit_recall(result)
        entry = self.states()[self.press.code]
        self.assertTrue(entry["result"]["follow_up_copy"])
        self.assertEqual(entry["result"]["outcome"], "removed-local")

    def test_never_held_claim_rejected_when_link_contains_show(self):
        self.put()
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        # 篡改本机结果为 never-held：中心链路证据应拒绝
        forged = dict(result := self.press.process_recall({"story": "briefing"}))
        from pressmesh import packet
        forged_value = result["value"] | {"outcome": "never-held", "saved": False,
                                          "removed": False, "digest": None}
        forged = packet.envelope(self.press.key, "recall-result", forged_value)
        with self.error("recall_result"):
            self.flow.hub.submit_recall(forged)

    def test_courier_carries_recall_result_and_duplicate_rerun_is_stable(self):
        self.put()
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        folder = self.directory / "recall-drop"
        folder.mkdir(mode=0o700)
        prepared = courier.edge_recall(self.press, folder, "rr-1", "briefing")
        self.assertEqual(prepared["state"], "prepared")
        self.assertEqual(courier.edge_recall(self.press, folder, "rr-1", "briefing")["state"], "existing")
        accepted = courier.hub_recall(self.flow.hub, folder, "rr-1")
        self.assertTrue(accepted["on_time"])
        self.assertTrue(accepted["changed"])
        # 中心重复受理同一结果保持幂等
        self.assertFalse(courier.hub_recall(self.flow.hub, folder, "rr-1")["changed"])
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_socket_sync_flushes_recall_results_automatically(self):
        from pressmesh.transport import Client, Relay
        from pressmesh.edge.sync import catch_up
        from threading import Thread
        self.put()
        path = self.directory / "hub.sock"
        with Relay(path, self.flow.hub) as server:
            serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            serving.start()
            try:
                client = Client(path)
                catch_up(self.press, client, 18, 3)
                self.timed_retract()
                catch_up(self.press, client, 18, 3)
                self.press.process_recall({"story": "briefing"})
                outcome = catch_up(self.press, client, 18, 3)
            finally:
                server.shutdown()
                serving.join(timeout=3)
        self.assertTrue(outcome["caught_up"])
        self.assertEqual(self.states()[self.press.code]["state"], "on_time")
        self.assertIsNone(self.press.pending_recall())

    def test_legacy_retraction_without_deadline_remains_unchanged(self):
        self.put()
        self.flow.pull(self.press)
        self.withdraw()
        self.flow.pull(self.press)
        with self.error("not_visible"):
            self.flow.ask("reviewer", "recall-status", {"story": "briefing"})
        self.assertEqual(self.flow.ask("auditor", "recall-work", {})["items"], [])
        packet, _ = self.flow.pull(self.press)
        self.assertTrue(all(frame["item"] is None or frame["item"]["kind"] != "recall"
                            for frame in packet["value"]["frames"]))
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])

    def test_edge_ledger_stays_valid_between_recall_receipt_and_processing(self):
        self.put()
        self.flow.pull(self.press)
        self.timed_retract()
        self.flow.pull(self.press)
        # 已收到撤回令但尚未办理：正文仍在架，账本核查不得误报
        self.assertTrue(self.press.check()["ok"])
        self.press.process_recall({"story": "briefing"})
        # 办理后正文已移除，账本核查仍通过
        self.assertTrue(self.press.check()["ok"])

    def test_ledgers_pass_full_verification_after_recall_cycle(self):
        self.put()
        self.flow.pull(self.press)
        self.read()
        self.flow.hub.send(self.third.request())
        self.third.apply(self.flow.hub.send(self.third.request()))
        self.timed_retract()
        self.flow.pull(self.press)
        self.clock.now += 301
        self.flow.ask("reviewer", "record-recall-contact", {
            "story": "briefing", "desk": self.third.code, "outcome": "no-answer"})
        self.press.process_recall({"story": "briefing"})
        result = self.press.process_recall({"story": "briefing"})
        self.flow.hub.submit_recall(result)
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.third.check()["ok"])
