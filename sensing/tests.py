import json
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from .anomaly import assess_shock
from .models import BaselineSample, Device, Report
from .reliability import credit_corroboration, update_reliability
from .trust import score_cell

PIN = {"latitude": -0.6817, "longitude": 34.7666}   # Kisii town
PIN_CELL = Report.make_cell_id(-0.6817, 34.7666)


def make_report(device_id, fingerprint=None, reliability=0.4, magnitude=20, minutes_ago=0):
    """Create a device and one report from it at the town spot."""
    device, _ = Device.objects.get_or_create(
        device_id=device_id,
        defaults={"fingerprint": fingerprint or device_id, "reliability": reliability},
    )
    report = Report.objects.create(device=device, magnitude=magnitude, **PIN)
    if minutes_ago:
        Report.objects.filter(pk=report.pk).update(created_at=timezone.now() - timedelta(minutes=minutes_ago))
    return report


class TrustEngineTests(TestCase):
    def test_empty_cell_is_normal(self):
        result = score_cell(PIN_CELL)
        self.assertEqual(result["reports"], 0)
        self.assertEqual(result["state"], "normal")

    def test_one_device_is_rejected(self):
        make_report("solo")
        result = score_cell(PIN_CELL)
        self.assertEqual(result["independent_sources"], 1)
        self.assertEqual(result["state"], "rejected")
        self.assertLess(result["score"], 40)

    def test_four_independent_devices_are_high_risk(self):
        for i in range(4):
            make_report(f"phone{i}", reliability=0.8)
        result = score_cell(PIN_CELL)
        self.assertEqual(result["independent_sources"], 4)
        self.assertEqual(result["state"], "high-risk")
        self.assertGreaterEqual(result["score"], 70)

    def test_cloned_devices_count_as_one_source(self):
        for i in range(6):
            make_report(f"bot{i}", fingerprint="clone")
        result = score_cell(PIN_CELL)
        self.assertEqual(result["reports"], 6)
        self.assertEqual(result["independent_sources"], 1)
        self.assertEqual(result["state"], "rejected")

    def test_old_reports_are_ignored(self):
        make_report("old", minutes_ago=10)
        self.assertEqual(score_cell(PIN_CELL)["reports"], 0)


class AnomalyTests(TestCase):
    def test_default_baseline_when_nothing_is_learned(self):
        strength, is_anomaly, learned = assess_shock("nowhere", 14)
        self.assertEqual((strength, is_anomaly, learned), (9.33, True, False))

    def test_weak_shock_is_never_an_anomaly(self):
        self.assertFalse(assess_shock("nowhere", 7)[1])

    def test_same_shock_differs_between_smooth_and_rough_roads(self):
        for _ in range(12):
            BaselineSample.objects.create(cell_id="smooth", rms=1.0)
            BaselineSample.objects.create(cell_id="rough", rms=3.0)
        self.assertTrue(assess_shock("smooth", 14)[1])    # a big surprise on a smooth road
        self.assertFalse(assess_shock("rough", 14)[1])    # normal on a rough road
        self.assertTrue(assess_shock("rough", 20)[1])     # but a harder shock still stands out

    def test_baseline_needs_enough_readings_before_it_is_trusted(self):
        for _ in range(5):
            BaselineSample.objects.create(cell_id="young", rms=3.0)
        self.assertFalse(assess_shock("young", 14)[2])


class ReliabilityTests(TestCase):
    def test_new_device_starts_at_the_prior(self):
        device = Device.objects.create(device_id="new", fingerprint="new")
        self.assertEqual(update_reliability(device), 0.4)

    def test_phones_that_confirm_each_other_earn_trust(self):
        make_report("a")
        make_report("b")
        self.assertTrue(credit_corroboration(PIN_CELL))
        self.assertEqual(Device.objects.get(device_id="a").reliability, 0.6)
        self.assertEqual(Device.objects.get(device_id="b").reliability, 0.6)

    def test_one_source_alone_gets_no_credit(self):
        make_report("alone")
        self.assertFalse(credit_corroboration(PIN_CELL))

    def test_unconfirmed_reports_lower_trust(self):
        device = Device.objects.create(device_id="liar", fingerprint="liar")
        for _ in range(3):
            Report.objects.create(device=device, magnitude=20, **PIN)
        self.assertLess(update_reliability(device), 0.3)


class ApiTests(TestCase):
    def post(self, url, body):
        return self.client.post(url, data=json.dumps(body), content_type="application/json")

    def shake(self, name, magnitude=20, fingerprint=None):
        return self.post("/api/report/", {
            "device_id": name, "fingerprint": fingerprint or name, "magnitude": magnitude, **PIN,
        }).json()

    def test_bad_requests_are_rejected(self):
        self.assertEqual(self.post("/api/report/", {"device_id": "x"}).status_code, 400)
        self.assertEqual(
            self.post("/api/report/", {"device_id": "x", "latitude": 99, "longitude": 0, "magnitude": 5}).status_code, 400
        )
        self.assertEqual(self.client.get("/api/report/").status_code, 405)

    def test_an_anomaly_is_stored(self):
        result = self.shake("p1", 20)
        self.assertTrue(result["accepted"])
        self.assertEqual(Report.objects.count(), 1)

    def test_a_shock_that_is_normal_for_the_place_is_not_stored(self):
        for _ in range(12):
            BaselineSample.objects.create(cell_id=PIN_CELL, rms=3.0)
        result = self.shake("p1", 14)
        self.assertFalse(result["accepted"])
        self.assertEqual(Report.objects.count(), 0)

    def test_repeating_a_shake_counts_once(self):
        first = self.shake("p1")
        second = self.shake("p1")
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(Report.objects.count(), 1)

    def test_four_phones_reach_high_risk(self):
        for name in ["p1", "p2", "p3", "p4"]:
            result = self.shake(name)
        self.assertEqual(result["state"], "high-risk")
        self.assertEqual(result["independent_sources"], 4)

    def test_a_bot_swarm_is_rejected(self):
        for i in range(6):
            result = self.shake(f"bot{i}", 25, fingerprint="clone")
        self.assertEqual(result["reports"], 6)
        self.assertEqual(result["independent_sources"], 1)
        self.assertEqual(result["state"], "rejected")

    def test_baseline_api_rejects_shock_sized_readings(self):
        self.assertEqual(self.post("/api/baseline/", {**PIN, "rms": 50}).status_code, 400)
        self.assertEqual(self.post("/api/baseline/", {**PIN, "rms": 2.0}).status_code, 200)

    def test_cells_api_lists_recent_cells(self):
        self.shake("p1")
        cells = self.client.get("/api/cells/").json()["cells"]
        self.assertEqual([c["cell_id"] for c in cells], [PIN_CELL])

    @override_settings(DEMO_MODE=False)
    def test_demo_is_off_when_demo_mode_is_off(self):
        self.assertEqual(self.client.post("/api/demo/real/").status_code, 404)

    @override_settings(DEMO_MODE=True)
    def test_demo_scenarios_behave_as_the_pitch_says(self):
        self.assertEqual(self.client.post("/api/demo/real/").json()["state"], "high-risk")
        self.assertEqual(self.client.post("/api/demo/fake/").json()["state"], "rejected")
        bots = self.client.post("/api/demo/bot/").json()
        self.assertEqual((bots["reports"], bots["independent_sources"], bots["state"]), (6, 1, "rejected"))