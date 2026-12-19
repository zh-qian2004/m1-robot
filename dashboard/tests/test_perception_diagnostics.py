"""Read-only production metadata export; no hardware transports are started."""
import asyncio
import copy
import json
import threading
import unittest
from unittest import mock

from m1_perception_test_fixtures import ApproachPerception, Clock, Sources, make_profile

try:
    import main
    AVAILABLE, REASON = True, ""
except ImportError as error:
    AVAILABLE, REASON = False, str(error)


class PerceptionDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.source = Sources(self.clock)
        self.provider = ApproachPerception(
            self.source, self.source, self.source, self.source.native_target,
            config={"profile": make_profile()}, clock=self.clock)

    def test_history_worker_is_shared_expires_and_can_restart(self):
        p = self.provider
        self.addCleanup(p.close)
        self.assertIsNone(p.thread)
        self.assertFalse(p.status()["running"])
        first_sample = threading.Event()
        original = p.poll_once

        def poll():
            original()
            first_sample.set()

        p.poll_once = poll
        p.sample_for(3.)
        worker = p.thread
        self.assertTrue(first_sample.wait(2))
        self.assertTrue(p.history)
        self.clock.value += 2.
        p.sample_for(3.)
        self.assertIs(p.thread, worker)
        self.assertEqual(p.sample_until, self.clock() + 3.)
        self.clock.value += 4.
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(p.thread)
        self.assertEqual(p.status()["history_records"], 0)
        self.assertEqual(p.search_vision(), {})
        first_sample.clear()
        p.sample_for(3.)
        self.assertTrue(first_sample.wait(2))
        self.assertIsNot(p.thread, worker)
        self.assertFalse(p.close()["running"])
        with self.assertRaises(RuntimeError):
            p.sample_for(3.)

    def forbid_polling(self):
        for owner, name in ((self.source, "latest_tracks"), (self.source, "snapshot"),
                            (self.source, "sensor_snapshot"),
                            (self.provider, "native_target_provider"),
                            (self.provider, "poll_once")):
            patch = mock.patch.object(owner, name, side_effect=AssertionError("unexpected polling"))
            probe = patch.start()
            self.addCleanup(patch.stop)
            self.addCleanup(probe.assert_not_called)

    def test_empty_before_start_is_read_only(self):
        self.forbid_polling()
        result = self.provider.diagnostic_observations()
        self.assertEqual(result, {
            "schema": "m1-perception-observations/v1", "server_mono": 10.,
            "profile_id": "synthetic-only",
            "profile_fingerprint": self.provider.profile_fingerprint,
            "latest_only": False, "records": []})
        self.assertIsNone(self.provider.thread)
        self.assertIsNone(self.provider.last_poll_mono)

    def test_exact_cached_metadata_and_timestamps_are_preserved(self):
        self.source.set_frame(9.25)
        self.source.vision["jpeg"] = "not-exported"
        self.source.vision["result"]["image"] = "not-exported"
        self.source.sound["pcm"] = "not-exported"
        self.assertTrue(self.provider.poll_once())
        cached = copy.deepcopy(self.provider.history[-1])
        self.clock.value = 10.
        self.forbid_polling()
        result = self.provider.diagnostic_observations()
        self.assertEqual(result["server_mono"], 10.)
        self.assertEqual(result["records"], [{key: cached[key] for key in (
            "collected_mono", "vision", "sensors", "native", "errors")}])
        self.assertEqual(result["records"][0]["collected_mono"], 9.25)
        self.assertNotIn("not-exported", json.dumps(result))
        self.assertNotIn("sound", result["records"][0])
        self.assertNotIn("lock_context", result["records"][0])
        result["records"][0]["vision"]["result"]["tracks"][0]["track_id"] = 99
        result["records"][0]["sensors"]["scan"]["ranges"][0] = 99
        self.assertEqual(self.provider.history[-1], cached)

    def test_stale_missing_and_errors_are_not_relabelled(self):
        cached = {"collected_mono": 9.8, "vision": {"available": False, "stale": True},
                  "sensors": {}, "native": {"valid": False, "age_ms": 5000.},
                  "errors": {"vision": "upstream unavailable"}, "sound": {"valid": True}}
        self.provider.history.append(copy.deepcopy(cached))
        self.provider.history.append({"collected_mono": 9.9, "errors": {"sensors": "timeout"}})
        self.forbid_polling()
        result = self.provider.diagnostic_observations()
        self.assertEqual(result["records"][0], {k: v for k, v in cached.items() if k != "sound"})
        self.assertEqual(result["records"][1], {"collected_mono": 9.9, "errors": {"sensors": "timeout"}})

    def test_time_window_includes_boundary_and_excludes_old_and_future(self):
        for stamp in (6., 7., 8., 9., 10., 10.1):
            self.provider.history.append({"collected_mono": stamp})
        self.assertEqual([r["collected_mono"] for r in
                          self.provider.diagnostic_observations(3)["records"]], [7., 8., 9., 10.])
        self.assertEqual([r["collected_mono"] for r in
                          self.provider.diagnostic_observations(.5)["records"]], [10.])
        self.provider.history.clear()
        self.provider.history.append({"collected_mono": 7.})
        self.assertEqual(self.provider.diagnostic_observations()["records"], [])
        self.assertEqual(self.provider._records(recent_seconds=2), [{"collected_mono": 7.}])

    def test_record_limit_applies_before_copying(self):
        class NeverCopy:
            def __deepcopy__(self, memo):
                raise AssertionError("copied records outside diagnostic cap")
        for index in range(200):
            self.provider.history.append({"collected_mono": 8.01 + index*.01,
                "sensors": {"probe": NeverCopy()} if index < 100 else {}})
        result = self.provider.diagnostic_observations()
        self.assertEqual(len(result["records"]), 100)
        self.assertAlmostEqual(result["records"][0]["collected_mono"], 9.01)
        self.assertAlmostEqual(result["records"][-1]["collected_mono"], 10.)

    def test_latest_only_keeps_one_real_record_and_its_original_histories(self):
        for index in range(3):
            self.source.set_frame(9.8+index*.1)
            self.source.sensors["head_history"] = [{"yaw_deg":0., "pitch_deg":0.,
                "sequence":item, "received_mono":9.+item*.01} for item in range(12)]
            self.source.sensors["scan_history"] = [
                {**self.source.sensors["scan"], "sequence":item}
                for item in range(4)]
            self.assertTrue(self.provider.poll_once())
        result = self.provider.diagnostic_observations(.5, latest_only=True)
        self.assertTrue(result["latest_only"])
        self.assertEqual(len(result["records"]), 1)
        self.assertEqual(result["records"][0]["collected_mono"], 10.)
        self.assertEqual([row["sequence"] for row in
            result["records"][0]["sensors"]["scan_history"]], [2, 3])
        self.assertEqual([row["sequence"] for row in
            result["records"][0]["sensors"]["head_history"]], list(range(4, 12)))

    def test_invalid_window_is_rejected_without_polling(self):
        self.forbid_polling()
        for value in (None, True, False, "2", 0., .49, 3.01, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.provider.diagnostic_observations(value)


@unittest.skipUnless(AVAILABLE, REASON)
class PerceptionDiagnosticsApiTest(unittest.TestCase):
    def test_preflight_is_idle_and_only_explicit_sampling_starts_history(self):
        with mock.patch.object(main, "APPROACH_PERCEPTION", None):
            self.assertFalse(main._perception_status()["running"])
            self.assertIsNone(main.APPROACH_PERCEPTION)
            with mock.patch("approach_perception.ApproachPerception") as factory:
                provider = factory.return_value
                asyncio.run(main.approach_diagnostic_observations())
                provider.sample_for.assert_not_called()
                asyncio.run(main.approach_diagnostic_observations(sample=True))
                provider.sample_for.assert_called_once_with(3.)
                factory.assert_called_once()

    def test_route_uses_worker_and_only_the_cache_provider(self):
        main_thread = threading.get_ident()
        def read(*, recent_seconds, latest_only):
            self.assertNotEqual(threading.get_ident(), main_thread)
            return {"seconds": recent_seconds, "latest_only":latest_only, "records": []}
        provider = mock.Mock()
        provider.diagnostic_observations.side_effect = read
        with mock.patch.object(main, "APPROACH_PERCEPTION", provider), \
             mock.patch.object(main, "APPROACH_ROS") as ros, \
             mock.patch.object(main, "APPROACH_SESSION") as native, \
             mock.patch.object(main, "HEAD_TRACKING") as head, \
             mock.patch.object(main, "MOTION") as motion:
            self.assertEqual(asyncio.run(main.approach_diagnostic_observations()),
                             {"seconds": 2., "latest_only":False, "records": []})
            provider.diagnostic_observations.assert_called_once_with(
                recent_seconds=2., latest_only=False)
            for transport in (ros, native, head, motion):
                self.assertEqual(transport.mock_calls, [])
        route = next(r for r in main.app.routes
                     if r.path == "/api/approach/diagnostics/observations")
        self.assertEqual(route.methods, {"GET"})

    def test_invalid_window_returns_422(self):
        provider = mock.Mock()
        provider.diagnostic_observations.side_effect = ValueError("invalid seconds")
        with mock.patch.object(main, "APPROACH_PERCEPTION", provider):
            response = asyncio.run(main.approach_diagnostic_observations(float("nan")))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(json.loads(response.body), {"error": "invalid seconds"})


if __name__ == "__main__":
    unittest.main()
