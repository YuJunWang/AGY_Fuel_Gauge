import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from providers import agy
from providers.agy import parse_quota

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 23, 15, 0, 0)


def _load(name):
    with open(FIX / name, encoding="utf-8") as f:
        return json.load(f)


def _write_transcript(brain_dir, conv_id, records, mtime=None):
    log_dir = Path(brain_dir) / conv_id / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    p = log_dir / "transcript.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    if mtime is not None:
        ts = mtime.timestamp()
        import os
        os.utime(p, (ts, ts))
    return p


class TestAgyParse(unittest.TestCase):
    def setUp(self):
        self.data = _load("agy_quota_response.json")
        self.legacy = _load("agy_expected_legacy.json")

    def test_matches_legacy_values(self):
        # 防搬家時改壞 AGY 解析：每條 bar 的 pct / reset 必須與舊版逐一相同
        s = parse_quota(self.data)
        self.assertEqual(s["status"], "ok")
        pairs = {"gem_5h": ("gemini", "5hr_percent", "reset_time_5h"),
                 "ext_5h": ("external", "5hr_percent", "reset_time_5h"),
                 "gem_wk": ("gemini", "weekly_percent", "reset_time_weekly"),
                 "ext_wk": ("external", "weekly_percent", "reset_time_weekly"),
                 "arg_wk": ("argon", "weekly_percent", "reset_time_weekly")}
        for bar, (grp, pk, rk) in pairs.items():
            self.assertEqual(s["bars"][bar]["pct"], self.legacy[grp][pk], bar)
            self.assertEqual(s["bars"][bar]["reset"], self.legacy[grp][rk], bar)
        self.assertEqual(s["history"], {"gemini_5h": self.legacy["gemini"]["5hr_percent"],
                                        "external_5h": self.legacy["external"]["5hr_percent"],
                                        "argon_wk": self.legacy["argon"]["weekly_percent"]})
        self.assertEqual(s["extra"], {"argon_available": True})
        self.assertEqual([s["bars"][b]["label"] for b in pairs],
                         ["GEM", "EXT", "GEM", "EXT", "ARG"])

    def test_none_is_offline(self):
        # 防 language_server 未啟動時誤寫一筆 0% 進歷史，造成假的 100% 消耗尖峰
        s = parse_quota(None)
        self.assertEqual(s["status"], "offline")
        self.assertEqual(s["history"], {})


class TestAgyTranscriptScanner(unittest.TestCase):
    def _iso_utc(self, local_dt):
        return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_shared_gemini_pool_weights_models_and_excludes_external(self):
        """Models route into base vs heavy Gemini tiers with token weights; external models do not consume Gemini quota."""
        with tempfile.TemporaryDirectory() as tmp:
            t_flash = NOW - timedelta(hours=2)
            t_hyd = NOW - timedelta(hours=1, minutes=30)
            t_carb = NOW - timedelta(hours=1)
            t_xh = NOW - timedelta(minutes=30)
            t_ext = NOW - timedelta(minutes=15)
            _write_transcript(tmp, "conv-pool", [
                {"step_index": 1, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_flash), "model": "gemini-flash-worker-agy",
                 "input_tokens": 500_000, "output_tokens": 250_000, "cache_read_tokens": 0},
                {"step_index": 2, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_hyd), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 1_000_000, "output_tokens": 250_000, "cache_read_tokens": 2_500_000},
                {"step_index": 3, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_carb), "model": "gemini-4-carbon-medium",
                 "input_tokens": 500_000, "output_tokens": 250_000, "cache_read_tokens": 0},
                {"step_index": 4, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_xh), "model": "gemini-4-hydrogen-xhigh",
                 "input_tokens": 500_000, "output_tokens": 250_000, "cache_read_tokens": 0},
                {"step_index": 5, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_ext), "model": "claude-sonnet-4-5",
                 "input_tokens": 10_000_000, "output_tokens": 5_000_000, "cache_read_tokens": 10_000_000},
                {"step_index": 6, "type": "USER_INPUT",
                 "created_at": self._iso_utc(NOW - timedelta(minutes=5)),
                 "input_tokens": 9_999_999},
            ], mtime=NOW)

            sc = agy.AgyTokenScanner(tmp)
            events = sc.scan(NOW)
            snap = agy.build_transcript_snapshot(events, NOW)

            self.assertEqual(snap["status"], "ok")
            bars = snap["bars"]
            self.assertEqual(set(bars), {"gem_5h", "gem_wk"})
            self.assertEqual(bars["gem_5h"]["label"], "5H")
            self.assertAlmostEqual(bars["gem_5h"]["pct"], 61.2)
            self.assertEqual(bars["gem_5h"]["reset"], self._iso_utc(t_flash + timedelta(hours=5)))

            self.assertEqual(bars["gem_wk"]["label"], "WK")
            self.assertAlmostEqual(bars["gem_wk"]["pct"], 87.4)
            self.assertEqual(bars["gem_wk"]["reset"], self._iso_utc(t_flash + timedelta(days=7)))

            extra = snap["extra"]
            self.assertEqual(len(extra["base_events"]), 2)
            self.assertEqual(len(extra["heavy_events"]), 2)
            self.assertAlmostEqual(sum(v for _, v in extra["base_events"]), 2_100_000.0)
            self.assertAlmostEqual(sum(v for _, v in extra["heavy_events"]), 6_200_000.0)
            self.assertEqual(extra["today_tokens"], 18_500_000)

    def test_overnight_idle_gap_preserves_weekly_quota_and_starts_fresh_5h_window(self):
        """Sleeping >12h must keep accumulating into WK while starting a fresh 5H tumbling window on the first morning turn."""
        with tempfile.TemporaryDirectory() as tmp:
            day1_turn = NOW - timedelta(days=2, hours=5)   # Day 1 morning
            day3_turn = NOW - timedelta(hours=1)           # Today after >12h overnight sleep
            _write_transcript(tmp, "conv-sleep", [
                {"step_index": 1, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(day1_turn), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 6_610_000, "output_tokens": 0, "cache_read_tokens": 0},
                {"step_index": 2, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(day3_turn), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 2_140_000, "output_tokens": 0, "cache_read_tokens": 0},
            ], mtime=NOW)

            events = agy.AgyTokenScanner(tmp).scan(NOW)
            snap = agy.build_transcript_snapshot(events, NOW)

            # 5H uses only day3_turn (2.14M / 21.4M = 10% used -> 90.0%)
            self.assertAlmostEqual(snap["bars"]["gem_5h"]["pct"], 90.0)
            self.assertEqual(snap["bars"]["gem_5h"]["reset"], self._iso_utc(day3_turn + timedelta(hours=5)))

            # WK accumulates BOTH day1 + day3 (8.75M / 66.1M = 13.24% used -> 86.8%) and anchors on day1_turn
            self.assertAlmostEqual(snap["bars"]["gem_wk"]["pct"], 86.8)
            self.assertEqual(snap["bars"]["gem_wk"]["reset"], self._iso_utc(day1_turn + timedelta(days=7)))

    def test_weekly_window_rolls_over_on_first_turn_after_7_days(self):
        """Scanning beyond 7 days detects an old 7-day cycle expiry and starts the new weekly bucket on the next prompt."""
        with tempfile.TemporaryDirectory() as tmp:
            old_wk_start = NOW - timedelta(days=10)
            new_wk_start = NOW - timedelta(days=1)
            _write_transcript(tmp, "conv-rollover", [
                {"step_index": 1, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(old_wk_start), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 40_000_000, "output_tokens": 0, "cache_read_tokens": 0},
                {"step_index": 2, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(new_wk_start), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 6_610_000, "output_tokens": 0, "cache_read_tokens": 0},
            ], mtime=NOW)

            events = agy.AgyTokenScanner(tmp).scan(NOW)
            snap = agy.build_transcript_snapshot(events, NOW)

            # Old 40M fell in [NOW-10d, NOW-3d); new cycle started at NOW-1d -> 6.61M / 66.1M = 10% used -> 90.0%
            self.assertAlmostEqual(snap["bars"]["gem_wk"]["pct"], 90.0)
            self.assertEqual(snap["bars"]["gem_wk"]["reset"], self._iso_utc(new_wk_start + timedelta(days=7)))

    def test_calibration_anchor_locks_official_pct_and_handles_expiry(self):
        """Active calibration locks reset time and deducts incremental usage; expired calibration rolls cleanly."""
        cal_time = NOW - timedelta(minutes=30)
        cal = agy.build_calibration_payload("70", "2h 30m", "85", "4d 6h", cal_time)

        with tempfile.TemporaryDirectory() as tmp:
            t_before = cal_time - timedelta(minutes=10)
            t_after = cal_time + timedelta(minutes=10)
            _write_transcript(tmp, "conv-cal", [
                {"step_index": 1, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_before), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 15_000_000, "output_tokens": 0, "cache_read_tokens": 0},
                {"step_index": 2, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t_after), "model": "gemini-4-hydrogen-high",
                 "input_tokens": 2_140_000, "output_tokens": 0, "cache_read_tokens": 0},
            ], mtime=NOW)
            events = agy.AgyTokenScanner(tmp).scan(NOW)
            snap = agy.build_transcript_snapshot(events, NOW, calibration=cal)

            # Only post-calibration 2.14M is deducted: 70 - (2.14/21.4)*100 = 60.0%; WK = 85 - (2.14/66.1)*100 = 81.8%
            self.assertAlmostEqual(snap["bars"]["gem_5h"]["pct"], 60.0)
            self.assertEqual(snap["bars"]["gem_5h"]["reset"], cal["5h"]["reset_utc"])
            self.assertAlmostEqual(snap["bars"]["gem_wk"]["pct"], 81.8)
            self.assertEqual(snap["bars"]["gem_wk"]["reset"], cal["wk"]["reset_utc"])

            # After the calibrated 5H window expires, natural tumbling window resumes from reset time
            later = NOW + timedelta(hours=3)
            snap_later = agy.build_transcript_snapshot(events, later, calibration=cal)
            self.assertAlmostEqual(snap_later["bars"]["gem_5h"]["pct"], 100.0)
            self.assertEqual(snap_later["bars"]["gem_5h"]["reset"], "")

    def test_in_place_rewrite_picks_up_finalized_tokens(self):
        """When Antigravity rewrites a streaming step (0 tokens -> finalized tokens), scanner must pick it up."""
        with tempfile.TemporaryDirectory() as tmp:
            t1 = NOW - timedelta(minutes=5)
            _write_transcript(tmp, "conv-live", [
                {"step_index": 10, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t1),
                 "model": "gemini-4-hydrogen-high",
                 "status": "RUNNING"},
            ], mtime=t1)
            sc = agy.AgyTokenScanner(tmp)
            self.assertEqual(len(sc.scan(NOW)), 0)

            _write_transcript(tmp, "conv-live", [
                {"step_index": 10, "type": "PLANNER_RESPONSE",
                 "created_at": self._iso_utc(t1),
                 "model": "gemini-4-hydrogen-high",
                 "status": "DONE",
                 "input_tokens": 3000, "output_tokens": 1000, "cache_read_tokens": 250_000},
            ], mtime=NOW)
            events = sc.scan(NOW)
            self.assertEqual(len(events), 1)
            # 1.0 * (3000 + 2.0*1000 + 0.08*250000) = 25000.0 effective, 4000 active
            self.assertAlmostEqual(events[0][2], 25_000.0)
            self.assertEqual(events[0][3], 4_000)


class TestSidecarQuotaRpc(unittest.TestCase):
    def test_parse_quota_unwrapped_and_proto3_exhausted_zero(self):
        """Unwrapped groups payload and proto3-omitted remainingFraction with future resetTime must yield 0.0%."""
        now_utc = datetime(2026, 12, 2, 1, 0, 0, tzinfo=timezone.utc)
        payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "gemini-5h", "resetTime": "2026-12-02T04:00:00Z"},
                        {"bucketId": "gemini-weekly", "remainingFraction": 0.62, "resetTime": "2026-12-05T04:00:00Z"},
                    ],
                }
            ]
        }
        snap = parse_quota(payload, now_utc=now_utc)
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["bars"]["gem_5h"]["pct"], 0.0)
        self.assertEqual(snap["bars"]["gem_5h"]["reset"], "2026-12-02T04:00:00Z")
        self.assertEqual(snap["bars"]["gem_wk"]["pct"], 62.0)
        self.assertEqual(snap["bars"]["gem_wk"]["reset"], "2026-12-05T04:00:00Z")

    def test_fetch_sidecar_quota_validates_loopback_and_parses_json(self):
        """Sidecar RPC requires loopback LS address, sends CSRF header, and parses JSON payload."""
        data, reason = agy.fetch_sidecar_quota(env={})
        self.assertIsNone(data)
        self.assertEqual(reason, "no_env")

        data, reason = agy.fetch_sidecar_quota(env={"ANTIGRAVITY_LS_ADDRESS": "https://example.com:8443"})
        self.assertIsNone(data)
        self.assertEqual(reason, "non_loopback")

        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.read.return_value = b'{"groups": []}'
        with patch("providers.agy.urllib.request.urlopen", return_value=fake_resp) as m_open:
            data, reason = agy.fetch_sidecar_quota(env={
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:41234",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-123",
            })
        self.assertEqual(reason, "ok")
        self.assertEqual(data, {"groups": []})
        req = m_open.call_args.args[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:41234" + agy.GRPC_PATH)
        self.assertEqual(req.get_header("X-codeium-csrf-token"), "tok-123")

    def test_fetch_prefers_sidecar_rpc_and_merges_transcript_extras(self):
        """When Sidecar RPC succeeds, official bars win while transcript scanner still feeds chart extras."""
        official = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.77, "resetTime": "2026-12-02T05:00:00Z"},
                        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.58, "resetTime": "2026-12-04T05:00:00Z"},
                    ],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            now = datetime.now()
            _write_transcript(tmp, "conv-rpc", [
                {"step_index": 1, "type": "PLANNER_RESPONSE",
                 "created_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "model": "gemini-4-hydrogen-high",
                 "input_tokens": 10_000, "output_tokens": 2_000, "cache_read_tokens": 0},
            ], mtime=now)
            sc = agy.AgyTokenScanner(tmp)
            with patch.object(agy, "scanner", sc), \
                 patch.object(agy, "fetch_sidecar_quota", return_value=(official, "ok")), \
                 patch.object(agy, "_log_source"):
                snap = agy.fetch()

        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["bars"]["gem_5h"]["pct"], 77.0)
        self.assertEqual(snap["bars"]["gem_wk"]["pct"], 58.0)
        self.assertEqual(snap["extra"]["source"], "sidecar_rpc")
        self.assertEqual(snap["extra"]["today_tokens"], 12_000)
        self.assertEqual(len(snap["extra"]["base_events"]), 1)


if __name__ == "__main__":
    unittest.main()
