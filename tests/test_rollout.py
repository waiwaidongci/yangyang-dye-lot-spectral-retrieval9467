"""Shadow rollout: dual rankings, dye-check receipts, scheduling and rollback."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from tests.business_support import RoutedCase


OLD_SETTINGS = {"fibers": ["cotton"], "weights": [1, 1, 1, 1, 1, 1], "max_delta": 400}
NEW_SETTINGS = {"fibers": ["cotton"], "weights": [1, 1, 50, 1, 1, 1], "max_delta": 400}
LOT_A = {"fiber": "cotton", "recipe": "INK-A",
         "reflectance": [1000, 1000, 1020, 1000, 1000, 1000], "sampled": "2026-09-01"}
# B is worse on most bands but exact on the heavily reweighted band 3.
LOT_B = {"fiber": "cotton", "recipe": "INK-B",
         "reflectance": [1050, 1050, 1000, 1050, 1050, 1050], "sampled": "2026-09-01"}
TARGET = [1000, 1000, 1000, 1000, 1000, 1000]
CRITERIA = {"fiber": "cotton", "target": TARGET, "grams": 100}
CERT = {"passed": True, "certified_revision": 1, "stock_grams": 9000, "through": "2026-12-31"}


class ShadowCase(RoutedCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.dispatch("stage-spectrum-profile", {"version": "v-old", "settings": OLD_SETTINGS})
        self.dispatch("activate-spectrum-profile", {"version": "v-old", "starts": "2026-10-01"})
        self.dispatch("stage-spectrum-profile", {"version": "v-new", "settings": NEW_SETTINGS})
        self.dispatch("ingest-swatch", {"key": "LOT-A", "revision": 1, "data": LOT_A})
        self.dispatch("ingest-swatch", {"key": "LOT-B", "revision": 1, "data": LOT_B})
        self.dispatch("certify-lot", {"key": "LOT-A", "version": 1,
                                      "starts": "2026-10-02", "config": CERT})
        self.dispatch("certify-lot", {"key": "LOT-B", "version": 1,
                                      "starts": "2026-10-02", "config": CERT})

    def dispatch(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def reject(self, action, data, status=409):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch(action, data)
        self.assertEqual(caught.exception.status, status)
        return caught.exception.code

    def trial(self, ref="q1", stamp="2026-10-09T08:00:00", day="2026-10-09"):
        return self.dispatch("open-shadow-trial", {
            "channel": "primary", "batch": "handoff-1", "inquiry_ref": ref,
            "day": day, "recorded_at": stamp, "criteria": CRITERIA, "new_version": "v-new"})

    def receipt(self, ref, arm, passed, stamp):
        return self.dispatch("record-dye-check", {
            "channel": "primary", "batch": "handoff-1", "inquiry_ref": ref,
            "arm": arm, "passed": passed, "recorded_at": stamp})

    def heads(self, view):
        return {name: view["arms"][name]["key"] for name in ("old", "new")}


class TrialBooking(ShadowCase):
    def test_each_arm_uses_only_booked_sources_and_certificates(self):
        view = self.trial()
        self.assertEqual(self.heads(view), {"old": "LOT-A", "new": "LOT-B"})
        for arm in view["arms"].values():
            self.assertIsNotNone(arm["control_version"])
            self.assertIsNone(arm["receipt"])
            self.assertEqual(len(arm["token"]), 64)
        self.assertFalse(view["counted"])

    def test_arm_without_head_is_represented_but_cannot_count(self):
        # A tighter threshold under the new profile removes every candidate.
        self.dispatch("stage-spectrum-profile",
                      {"version": "v-tight", "settings": NEW_SETTINGS | {"max_delta": 4}})
        view = self.dispatch("open-shadow-trial", {
            "batch": "handoff-1", "inquiry_ref": "q-tight", "day": "2026-10-09",
            "recorded_at": "2026-10-09T09:00:00", "criteria": CRITERIA, "new_version": "v-tight"})
        self.assertIsNone(view["arms"]["new"])
        self.reject("record-dye-check", {
            "batch": "handoff-1", "inquiry_ref": "q-tight", "arm": "new",
            "passed": True, "recorded_at": "2026-10-09T10:00:00"})

    def test_new_version_must_be_staged_and_differ_from_active(self):
        self.reject("open-shadow-trial", {
            "batch": "handoff-1", "inquiry_ref": "qx", "day": "2026-10-09",
            "recorded_at": "2026-10-09T08:00:00", "criteria": CRITERIA,
            "new_version": "v-missing"}, status=404)
        self.reject("open-shadow-trial", {
            "batch": "handoff-1", "inquiry_ref": "qx", "day": "2026-10-09",
            "recorded_at": "2026-10-09T08:00:00", "criteria": CRITERIA,
            "new_version": "v-old"})

    def test_bookings_must_advance_within_a_batch(self):
        self.trial(stamp="2026-10-09T08:00:00")
        self.reject("open-shadow-trial", {
            "batch": "handoff-1", "inquiry_ref": "q2", "day": "2026-10-09",
            "recorded_at": "2026-10-09T08:00:00", "criteria": CRITERIA, "new_version": "v-new"})

    def test_duplicate_inquiry_reference_conflicts(self):
        self.trial()
        self.reject("open-shadow-trial", {
            "batch": "handoff-1", "inquiry_ref": "q1", "day": "2026-10-09",
            "recorded_at": "2026-10-09T11:00:00", "criteria": CRITERIA, "new_version": "v-new"})


class ReceiptAndScoreboard(ShadowCase):
    def test_inquiry_counts_only_after_both_arm_heads_have_receipts(self):
        self.trial()
        self.receipt("q1", "old", True, "2026-10-10T08:00:00")
        board = self.dispatch("shadow-batch-scoreboard", {"batch": "handoff-1"})
        self.assertEqual(board["counted"], 0)
        self.assertEqual(board["pending"], ["q1"])
        self.receipt("q1", "new", True, "2026-10-10T09:00:00")
        board = self.dispatch("shadow-batch-scoreboard", {"batch": "handoff-1"})
        self.assertEqual((board["counted"], board["old_passed"], board["new_passed"]), (1, 1, 1))
        self.assertEqual(board["pending"], [])
        self.assertFalse(board["new_wins"])

    def test_strictly_higher_new_pass_rate_wins_the_batch(self):
        self.trial("q1", "2026-10-09T08:00:00")
        self.trial("q2", "2026-10-09T09:00:00")
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T08:30:00")
        self.receipt("q2", "old", True, "2026-10-10T09:00:00")
        self.receipt("q2", "new", True, "2026-10-10T09:30:00")
        board = self.dispatch("shadow-batch-scoreboard", {"batch": "handoff-1"})
        self.assertEqual((board["old_rate"], board["new_rate"]), (0.5, 1.0))
        self.assertTrue(board["new_wins"])

    def test_equal_pass_rate_does_not_win(self):
        self.trial()
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", False, "2026-10-10T09:00:00")
        board = self.dispatch("shadow-batch-scoreboard", {"batch": "handoff-1"})
        self.assertFalse(board["new_wins"])

    def test_unknown_arm_or_boolean_rejected(self):
        self.trial()
        self.reject("record-dye-check", {
            "batch": "handoff-1", "inquiry_ref": "q1", "arm": "middle",
            "passed": True, "recorded_at": "2026-10-10T08:00:00"}, status=422)
        self.reject("record-dye-check", {
            "batch": "handoff-1", "inquiry_ref": "q1", "arm": "old",
            "passed": "yes", "recorded_at": "2026-10-10T08:00:00"}, status=422)


class SchedulingAndReversal(ShadowCase):
    def win_batch(self):
        self.trial("q1", "2026-10-09T08:00:00")
        self.trial("q2", "2026-10-09T09:00:00")
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T08:30:00")
        self.receipt("q2", "old", True, "2026-10-10T09:00:00")
        self.receipt("q2", "new", True, "2026-10-10T09:30:00")

    def test_schedule_requires_a_verified_winning_batch(self):
        self.trial()
        self.reject("schedule-shadow-go-live",
                    {"batch": "handoff-1", "starts": "2026-11-01"})
        self.receipt("q1", "old", True, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T09:00:00")
        # Fully verified but not winning.
        self.reject("schedule-shadow-go-live",
                    {"batch": "handoff-1", "starts": "2026-11-01"})

    def test_schedule_then_late_correction_cancels_pending_go_live(self):
        self.win_batch()
        state = self.dispatch("schedule-shadow-go-live",
                              {"batch": "handoff-1", "starts": "2026-11-01",
                               "reason": "better band-3 match"})
        self.assertEqual(state["status"], "scheduled")
        self.assertEqual(state["events"][-1]["kind"], "go_live")
        # A late correction flips q2's new-arm receipt from pass to fail.
        effect = self.receipt("q2", "new", False, "2026-10-12T08:00:00")["effect"]
        self.assertTrue(effect["changed"])
        self.assertEqual(effect["status"], "cancelled")
        state = self.dispatch("shadow-rollout-timeline", {"batch": "handoff-1"})["rollout"]
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(state["events"][-1]["kind"], "cancel_go_live")
        board = self.dispatch("shadow-batch-scoreboard", {"batch": "handoff-1"})
        self.assertFalse(board["new_wins"])

    def test_late_correction_after_go_live_switches_back_from_booking_time(self):
        self.win_batch()
        self.dispatch("confirm-shadow-go-live",
                      {"batch": "handoff-1", "starts": "2026-10-11"})
        self.assertEqual(
            self.dispatch("shadow-rollout-timeline", {"batch": "handoff-1"})["rollout"]["status"],
            "scheduled")
        effect = self.receipt("q2", "new", False, "2026-10-13T08:00:00")["effect"]
        self.assertEqual(effect["status"], "rolled_back")
        state = self.dispatch("shadow-rollout-timeline", {"batch": "handoff-1"})["rollout"]
        self.assertEqual(state["status"], "rolled_back")
        rollback = state["events"][-1]
        self.assertEqual((rollback["kind"], rollback["starts"], rollback["version"]),
                         ("rollback", "2026-10-13T08:00:00", "v-old"))

    def test_go_live_booking_rejected_once_new_arm_no_longer_wins(self):
        self.win_batch()
        self.receipt("q2", "new", False, "2026-10-12T08:00:00")
        self.reject("confirm-shadow-go-live",
                    {"batch": "handoff-1", "starts": "2026-10-13"})

    def test_correction_while_winning_leaves_arrangement_untouched(self):
        # Three inquiries: a correction on the third keeps new strictly ahead (2 vs 1).
        self.trial("q1", "2026-10-09T08:00:00")
        self.trial("q2", "2026-10-09T09:00:00")
        self.trial("q3", "2026-10-09T10:00:00")
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T08:30:00")
        self.receipt("q2", "old", True, "2026-10-10T09:00:00")
        self.receipt("q2", "new", True, "2026-10-10T09:30:00")
        self.receipt("q3", "old", False, "2026-10-10T10:00:00")
        self.receipt("q3", "new", True, "2026-10-10T10:30:00")
        self.dispatch("schedule-shadow-go-live",
                      {"batch": "handoff-1", "starts": "2026-11-01"})
        # Correcting q3's old-arm failure into a pass leaves new ahead (2 vs 1).
        effect = self.receipt("q3", "old", True, "2026-10-12T08:00:00")["effect"]
        self.assertFalse(effect["changed"])
        self.assertEqual(
            self.dispatch("shadow-rollout-timeline", {"batch": "handoff-1"})["rollout"]["status"],
            "scheduled")


class ReadbackAndReplay(ShadowCase):
    def test_answered_inquiry_reads_back_heads_receipts_and_switch_basis(self):
        self.trial()
        self.receipt("q1", "old", True, "2026-10-10T08:00:00")
        self.receipt("q1", "new", False, "2026-10-10T09:00:00")
        view = self.dispatch("shadow-inquiry", {"batch": "handoff-1", "inquiry_ref": "q1"})
        self.assertTrue(view["counted"])
        self.assertEqual(view["arms"]["old"]["receipt"]["passed"], True)
        self.assertEqual(view["arms"]["new"]["receipt"]["passed"], False)
        self.assertIn("switch_basis", view)
        self.assertEqual(view["rollout"]["status"], "idle")

    def test_unknown_inquiry_and_batch_are_404(self):
        self.assertEqual(self.reject("shadow-inquiry",
                                    {"batch": "handoff-1", "inquiry_ref": "nope"}, 404),
                         "inquiry_unknown")
        self.assertEqual(self.reject("shadow-batch-scoreboard",
                                    {"batch": "handoff-1"}, 404), "batch_unknown")

    def test_writes_are_idempotent_under_one_request_key(self):
        data = {"batch": "handoff-1", "inquiry_ref": "q1", "day": "2026-10-09",
                "recorded_at": "2026-10-09T08:00:00", "criteria": CRITERIA, "new_version": "v-new"}
        first, replayed_one = self.app.dispatch("open-shadow-trial", data, "trial-key")
        second, replayed_two = self.app.dispatch("open-shadow-trial", data, "trial-key")
        self.assertFalse(replayed_one)
        self.assertTrue(replayed_two)
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))

    def test_read_actions_ignore_idempotency_key(self):
        self.trial()
        first, replayed = self.app.dispatch(
            "shadow-batch-scoreboard", {"batch": "handoff-1"}, "read-key")
        self.assertFalse(replayed)
        self.assertEqual(first["inquiries"], 1)


class EvidenceAndOrdering(ShadowCase):
    def test_head_without_booked_certificate_is_not_recalled(self):
        # A third lot with no certificate must never become an arm head.
        lot_c = {"fiber": "cotton", "recipe": "INK-C",
                 "reflectance": [1000, 1000, 1000, 1000, 1000, 1000],
                 "sampled": "2026-09-01"}
        self.dispatch("ingest-swatch", {"key": "LOT-C", "revision": 1, "data": lot_c})
        view = self.trial()
        for arm in view["arms"].values():
            self.assertIn(arm["key"], {"LOT-A", "LOT-B"})
            self.assertIsNotNone(arm["control_digest"])

    def test_failed_certificate_keeps_lot_off_the_arm_ranking(self):
        block = CERT | {"passed": False}
        self.dispatch("certify-lot", {"key": "LOT-A", "version": 2,
                                      "starts": "2026-10-08", "config": block})
        view = self.trial()
        # Both arms must fall through to LOT-B once LOT-A is quarantined.
        self.assertEqual(self.heads(view), {"old": "LOT-B", "new": "LOT-B"})

    def test_concurrent_correction_and_go_live_resolve_by_booking_order(self):
        # New arm wins, go-live is booked, then a correction is booked later
        # in the same transactional stream: rollback wins on sequence order.
        self.trial("q1", "2026-10-09T08:00:00")
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T09:00:00")
        self.dispatch("confirm-shadow-go-live",
                      {"batch": "handoff-1", "starts": "2026-10-11"})
        # Same-day booking: correction arrives after the go-live arrangement.
        effect = self.receipt("q1", "new", False, "2026-10-11T12:00:00")["effect"]
        self.assertEqual(effect["status"], "rolled_back")
        timeline = self.dispatch("shadow-rollout-timeline",
                                 {"batch": "handoff-1"})["rollout"]["events"]
        self.assertEqual([event["kind"] for event in timeline], ["go_live", "rollback"])
        self.assertEqual(timeline[-1]["starts"], "2026-10-11T12:00:00")

    def test_full_lifecycle_cancel_then_reschedule_after_regaining_win(self):
        self.trial("q1", "2026-10-09T08:00:00")
        self.trial("q2", "2026-10-09T09:00:00")
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T08:30:00")
        self.receipt("q2", "old", True, "2026-10-10T09:00:00")
        self.receipt("q2", "new", True, "2026-10-10T09:30:00")
        self.dispatch("schedule-shadow-go-live",
                      {"batch": "handoff-1", "starts": "2026-11-01"})
        self.receipt("q2", "new", False, "2026-10-12T08:00:00")
        self.assertEqual(
            self.dispatch("shadow-rollout-timeline", {"batch": "handoff-1"})["rollout"]["status"],
            "cancelled")
        # A still-later correction restores the new arm's win; rescheduling is allowed.
        self.receipt("q2", "new", True, "2026-10-13T08:00:00")
        state = self.dispatch("schedule-shadow-go-live",
                              {"batch": "handoff-1", "starts": "2026-12-01"})
        self.assertEqual(state["status"], "scheduled")
        kinds = [event["kind"] for event in state["events"]]
        self.assertEqual(kinds, ["go_live", "cancel_go_live", "go_live"])

    def test_inquiry_snapshot_is_immutable_when_later_sources_arrive(self):
        view = self.trial()
        frozen = json.loads(json.dumps(view["arms"]))
        # A new swatch revision and certificate arrive after the inquiry booking.
        self.dispatch("ingest-swatch", {
            "key": "LOT-A", "revision": 2,
            "data": LOT_A | {"reflectance": [900, 900, 900, 900, 900, 900]}})
        self.dispatch("certify-lot", {
            "key": "LOT-A", "version": 2, "starts": "2026-10-10",
            "config": CERT | {"certified_revision": 2}})
        reread = self.dispatch("shadow-inquiry",
                               {"batch": "handoff-1", "inquiry_ref": "q1"})
        self.assertEqual(reread["arms"]["old"]["revision"], frozen["old"]["revision"])
        self.assertEqual(reread["arms"]["old"]["proof"], frozen["old"]["proof"])

    def test_effective_policy_follows_go_live_and_rollback_booking_points(self):
        self.trial("q1", "2026-10-09T08:00:00")
        self.receipt("q1", "old", False, "2026-10-10T08:00:00")
        self.receipt("q1", "new", True, "2026-10-10T09:00:00")
        self.dispatch("confirm-shadow-go-live",
                      {"batch": "handoff-1", "starts": "2026-10-11"})
        before = self.dispatch("shadow-effective-policy",
                               {"batch": "handoff-1", "day": "2026-10-10"})
        after = self.dispatch("shadow-effective-policy",
                              {"batch": "handoff-1", "day": "2026-10-11"})
        self.assertEqual((before["effective_version"], before["source"]),
                         ("v-old", "channel_policy"))
        self.assertEqual((after["effective_version"], after["source"]),
                         ("v-new", "shadow_rollout"))
        self.receipt("q1", "new", False, "2026-10-13T08:00:00")
        restored = self.dispatch("shadow-effective-policy",
                                 {"batch": "handoff-1", "day": "2026-10-14"})
        self.assertEqual(restored["effective_version"], "v-old")
