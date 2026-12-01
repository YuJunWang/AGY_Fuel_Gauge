"""
providers/agy.py — AGY Fuel Gauge
100% Deterministic & Instant Credential Discovery Strategy:
  1. Primary: Extract --csrf_token directly from language_server.exe process cmdline (via psutil or PowerShell CIM).
  2. Secondary: Query listening ports for language_server.exe directly.
  3. Tertiary: Probe ports with RetrieveUserQuotaSummary via gRPC-Web HTTPS POST.
  4. Fallback: Parse Antigravity's main.log (for older Antigravity versions).
"""
import json
import os
import re
import ssl
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None

LOG_DIR = os.path.expanduser(r"~\AppData\Roaming\Antigravity\logs")
GRPC_PATH = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"


class QuotaFetcher:
    def __init__(self):
        self.cdp_port = None
        self.grpc_port = None
        self.csrf_token = None

    def _extract_csrf_token(self):
        """
        Extract the latest --csrf_token from:
        1. language_server.exe process command line via psutil
        2. language_server.exe process command line via PowerShell CIM
        3. Antigravity's main.log (legacy fallback)
        """
        # 1. psutil strategy (instant and direct)
        if psutil:
            try:
                for p in psutil.process_iter(['name', 'cmdline']):
                    if p.info['name'] and 'language_server.exe' in p.info['name'].lower():
                        cmd_str = ' '.join(p.info['cmdline'] or [])
                        tokens = re.findall(r'--csrf_token\s+([a-f0-9\-]+)', cmd_str)
                        if tokens:
                            return tokens[-1]
            except Exception:
                pass

        # 2. PowerShell CIM strategy (standard Windows fallback)
        try:
            cmd = 'powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter \\"Name = \'language_server.exe\'\\").CommandLine"'
            out = subprocess.check_output(cmd, shell=True, timeout=3).decode(errors='ignore')
            tokens = re.findall(r'--csrf_token\s+([a-f0-9\-]+)', out)
            if tokens:
                return tokens[-1]
        except Exception:
            pass

        # 3. Legacy log search fallback
        main_log = os.path.join(LOG_DIR, "main.log")
        if not os.path.exists(main_log):
            for root, _, files in os.walk(LOG_DIR):
                if "main.log" in files:
                    main_log = os.path.join(root, "main.log")
                    break

        if os.path.exists(main_log):
            try:
                with open(main_log, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                    tokens = re.findall(r'--csrf_token\s+([a-f0-9\-]+)', content)
                    if tokens:
                        return tokens[-1]
            except Exception:
                pass

        return None

    def _find_antigravity_ports(self):
        """Find gRPC port by directly querying language_server.exe's listening ports."""
        candidate_ports = []

        # 1. psutil strategy
        if psutil:
            try:
                for p in psutil.process_iter(['name']):
                    if p.info['name'] and 'language_server.exe' in p.info['name'].lower():
                        try:
                            for conn in p.net_connections(kind='inet'):
                                if conn.status == psutil.CONN_LISTEN:
                                    candidate_ports.append(conn.laddr.port)
                        except Exception:
                            pass
            except Exception:
                pass

        # 2. tasklist + netstat fallback
        if not candidate_ports:
            try:
                ls_out = subprocess.check_output(
                    'tasklist /FI "IMAGENAME eq language_server.exe"', shell=True, timeout=3
                ).decode(errors='ignore')
                ls_pids = set()
                for line in ls_out.splitlines():
                    if 'language_server.exe' in line:
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            ls_pids.add(parts[1])

                if ls_pids:
                    net_out = subprocess.check_output('netstat -ano', shell=True, timeout=3).decode(errors='ignore')
                    for line in net_out.splitlines():
                        if 'LISTENING' in line:
                            parts = line.split()
                            if len(parts) >= 5 and parts[-1] in ls_pids:
                                port_str = parts[1].split(':')[-1]
                                if port_str.isdigit():
                                    candidate_ports.append(int(port_str))
            except Exception as e:
                print(f"[agy] Error discovering ports via netstat: {e}")

        if not candidate_ports:
            print("[agy] No listening ports found for language_server.exe.")
            return None, None

        candidate_ports = sorted(list(set(candidate_ports)))

        # 3. Probe candidate ports with gRPC-Web request
        csrf_token = self.csrf_token or self._extract_csrf_token()
        if not csrf_token:
            return None, candidate_ports[0]

        ctx = ssl._create_unverified_context()
        for port in candidate_ports:
            try:
                probe_url = f"https://127.0.0.1:{port}{GRPC_PATH}"
                probe_req = urllib.request.Request(
                    probe_url,
                    data=b'\x00\x00\x00\x00\x02{}',
                    headers={
                        "Content-Type": "application/grpc-web+json",
                        "x-grpc-web": "1",
                        "x-codeium-csrf-token": csrf_token,
                    },
                    method="POST"
                )
                with urllib.request.urlopen(probe_req, context=ctx, timeout=2) as resp:
                    resp.read()
                    return None, port
            except urllib.error.HTTPError:
                return None, port
            except Exception:
                continue

        return None, candidate_ports[0]

    def _query_endpoint(self, port, token):
        url = f"https://127.0.0.1:{port}{GRPC_PATH}"
        headers = {
            "Content-Type": "application/grpc-web+json",
            "Accept": "application/grpc-web+json",
            "x-grpc-web": "1",
            "x-codeium-csrf-token": token,
        }
        body = b'\x00\x00\x00\x00\x02{}'
        ctx = ssl._create_unverified_context()
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=3) as resp:
                res_body = resp.read().decode("utf-8", errors="ignore")
                match = re.search(r'({"response":.*?"}})', res_body)
                if match:
                    return json.loads(match.group(1))
        except Exception:
            pass
        return None

    def get_quota(self):
        # 1. Discover Token
        self.csrf_token = self._extract_csrf_token()
        if not self.csrf_token:
            print("[agy] Could not locate CSRF token.")
            return None

        # 2. Try cached port first
        if self.grpc_port:
            data = self._query_endpoint(self.grpc_port, self.csrf_token)
            if data:
                return data

        # 3. Discover Ports
        self.cdp_port, self.grpc_port = self._find_antigravity_ports()
        if not self.grpc_port:
            print("[agy] Could not locate Antigravity gRPC port.")
            return None

        # 4. Query gRPC Endpoint
        return self._query_endpoint(self.grpc_port, self.csrf_token)


# Singleton instance
fetcher = QuotaFetcher()


_BARS = (
    # bar_id, group key, pct key, reset key, label
    ("gem_5h", "gemini", "5hr_percent", "reset_time_5h", "GEM"),
    ("ext_5h", "external", "5hr_percent", "reset_time_5h", "EXT"),
    ("gem_wk", "gemini", "weekly_percent", "reset_time_weekly", "GEM"),
    ("ext_wk", "external", "weekly_percent", "reset_time_weekly", "EXT"),
    ("arg_wk", "argon", "weekly_percent", "reset_time_weekly", "ARG"),
)


def parse_quota(data):
    """Convert a raw quota response into a Snapshot (see providers contract)."""
    if not data or "response" not in data:
        return {"status": "offline", "bars": {}, "history": {}, "extra": {"argon_available": False}}

    groups = {
        "gemini": {"5hr_percent": 0, "weekly_percent": 0, "reset_time_5h": "", "reset_time_weekly": ""},
        "external": {"5hr_percent": 0, "weekly_percent": 0, "reset_time_5h": "", "reset_time_weekly": ""},
        "argon": {"5hr_percent": 0, "weekly_percent": 0, "reset_time_5h": "", "reset_time_weekly": ""},
    }
    argon_available = False

    for group in data["response"].get("groups", []):
        display_name = group.get("displayName", "")
        is_argon = "argon" in display_name.lower()
        is_gemini = ("gemini" in display_name.lower()) and not is_argon

        for bucket in group.get("buckets", []):
            bucket_id = bucket.get("bucketId", "").lower()
            if is_argon or "argon" in bucket_id:
                key = "argon"
                argon_available = True
            elif is_gemini:
                key = "gemini"
            else:
                key = "external"

            remaining_pct = round(bucket.get("remainingFraction", 1) * 100, 1)
            reset = bucket.get("resetTime", "")

            if bucket.get("window") == "5h":
                groups[key]["5hr_percent"] = remaining_pct
                groups[key]["reset_time_5h"] = reset
            elif bucket.get("window") == "weekly":
                groups[key]["weekly_percent"] = remaining_pct
                groups[key]["reset_time_weekly"] = reset

    bars = {
        bar_id: {"label": label, "pct": groups[grp][pk], "reset": groups[grp][rk]}
        for bar_id, grp, pk, rk, label in _BARS
    }
    history = {
        "gemini_5h": groups["gemini"]["5hr_percent"],
        "external_5h": groups["external"]["5hr_percent"],
    }
    if argon_available:
        history["argon_wk"] = groups["argon"]["weekly_percent"]
    return {"status": "ok", "bars": bars, "history": history,
            "extra": {"argon_available": argon_available}}


# ── Local Transcript Scanner (Shared Gemini Pool, Weighted & Calibrated) ─
GEM_5H_BUDGET = 21_400_000
GEM_WK_BUDGET = 66_100_000
SCAN_DAYS = 90

WEIGHT_INPUT = 1.0
WEIGHT_OUTPUT = 2.0
WEIGHT_CACHE_READ = 0.08

CALIBRATION_FILE = Path(__file__).resolve().parent.parent / "agy_calibration.json"

_EXTERNAL_MARKERS = ("claude", "sonnet", "opus", "haiku", "gpt-", "gpt4", "o1-", "o3-", "o4-")
_HEAVY_MARKERS = ("carbon", "neon", "argon", "orchestrator")


def agy_brain_dir():
    return Path(os.environ.get("AGY_BRAIN_DIR") or (Path.home() / ".gemini" / "antigravity" / "brain"))


def classify_agy_model(model_name):
    """Classify an AGY transcript model into (tier, quota_multiplier)."""
    m = (model_name or "").strip().lower()
    if any(tok in m for tok in _EXTERNAL_MARKERS):
        return "ext", 0.0
    if "flash" in m:
        return "base", 0.4
    if any(tok in m for tok in _HEAVY_MARKERS):
        return "heavy", 5.0
    if "xhigh" in m:
        return "heavy", 1.2
    return "base", 1.0


def _parse_transcript_event(line, file_key):
    """One transcript.jsonl line -> (dedup_key, local naive dt, tier, eff_tokens, active_tokens) or None."""
    try:
        rec = json.loads(line)
        if rec.get("type") != "PLANNER_RESPONSE":
            return None
        ts_str = rec["created_at"]
        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if ts.tzinfo is not None:
            ts = ts.astimezone().replace(tzinfo=None)
        inp = int(rec.get("input_tokens") or 0)
        out = int(rec.get("output_tokens") or 0)
        cache = int(rec.get("cache_read_tokens") or 0)
        if inp + out + cache <= 0:
            return None
        tier, mult = classify_agy_model(rec.get("model"))
        eff_tokens = mult * (WEIGHT_INPUT * inp + WEIGHT_OUTPUT * out + WEIGHT_CACHE_READ * cache)
        active_tokens = inp + out
        step_idx = rec.get("step_index")
        key = (file_key, step_idx, ts_str)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return key, ts, tier, eff_tokens, active_tokens


class AgyTokenScanner:
    """Scans Antigravity conversation transcripts (transcript.jsonl) with per-file (mtime, size) caching.
    Re-parses modified files from byte 0 because Antigravity rewrites transcript.jsonl in-place as steps finish."""

    def __init__(self, brain_dir):
        self.brain_dir = Path(brain_dir)
        self._file_cache = {}  # path -> ((mtime_ns, size), [(ts, tier, eff_tokens, active_tokens), ...])
        self.events = []

    def scan(self, now):
        start = now - timedelta(days=SCAN_DAYS)
        try:
            paths = list(self.brain_dir.glob("*/.system_generated/logs/transcript.jsonl"))
        except OSError:
            paths = []
        all_events = []
        active_paths = set()
        for path in paths:
            try:
                st = path.stat()
                if datetime.fromtimestamp(st.st_mtime) < start:
                    continue
                active_paths.add(path)
                sig = (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)
                cached = self._file_cache.get(path)
                if cached is not None and cached[0] == sig:
                    file_events = cached[1]
                else:
                    with open(path, "rb") as f:
                        data = f.read()
                    file_key = str(path)
                    seen_in_file = set()
                    file_events = []
                    for raw in data.splitlines():
                        ev = _parse_transcript_event(raw.decode("utf-8", errors="replace"), file_key)
                        if ev is None:
                            continue
                        key, ts, tier, eff_tok, active_tok = ev
                        if key in seen_in_file:
                            continue
                        seen_in_file.add(key)
                        file_events.append((ts, tier, eff_tok, active_tok))
                    self._file_cache[path] = (sig, file_events)
                for e in file_events:
                    if e[0] >= start:
                        all_events.append(e)
            except OSError:
                continue
        for stale_p in list(self._file_cache.keys()):
            if stale_p not in active_paths:
                del self._file_cache[stale_p]
        all_events.sort(key=lambda x: x[0])
        self.events = all_events
        return list(self.events)


def agy_today_total(events, now):
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return sum(active for ts, _tier, _eff, active in events if midnight <= ts <= now)


def _remaining_pct(used, budget):
    return round(max(0.0, min(100.0, 100.0 - (used / budget) * 100.0)), 1)


def _tumbling_cycle(weighted_events, now, window):
    """Trigger-on-first-use tumbling window: returns (used_in_active_window, reset_utc_iso)."""
    cycle_start = None
    cycle_end = None
    for ts, _eff in weighted_events:
        if cycle_end is None or ts >= cycle_end:
            cycle_start = ts
            cycle_end = ts + window
    if cycle_end is None or cycle_end <= now:
        return 0.0, ""
    used = sum(eff for ts, eff in weighted_events if cycle_start <= ts <= now)
    if used <= 0:
        return 0.0, ""
    return used, cycle_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_calibration(path=None):
    target = Path(path) if path is not None else CALIBRATION_FILE
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_calibration(data, path=None):
    target = Path(path) if path is not None else CALIBRATION_FILE
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")


def clear_calibration(path=None):
    target = Path(path) if path is not None else CALIBRATION_FILE
    try:
        target.unlink()
    except FileNotFoundError:
        pass


def build_calibration_payload(pct_5h_s, rst_5h_s, pct_wk_s, rst_wk_s, now):
    """Validate dialog inputs and build a calibration anchor payload."""
    from display_logic import parse_duration_input

    payload = {}
    now_utc = now.astimezone(timezone.utc)
    for key, label, pct_s, rst_s in (
        ("5h", "5H", pct_5h_s, rst_5h_s),
        ("wk", "WK", pct_wk_s, rst_wk_s),
    ):
        p_raw = (pct_s or "").strip()
        r_raw = (rst_s or "").strip()
        if not p_raw and not r_raw:
            continue
        try:
            pct = float(p_raw.replace("%", "").strip())
        except ValueError as exc:
            raise ValueError(f"{label} % must be between 0 and 100") from exc
        if not (0.0 <= pct <= 100.0):
            raise ValueError(f"{label} % must be between 0 and 100")
        if pct >= 99.9 and r_raw.lower() in ("", "full", "--"):
            delta = timedelta(0)
        else:
            delta = parse_duration_input(r_raw)
            if delta is None:
                raise ValueError(f"{label} reset invalid (use e.g. 3h 20m or 5d 12h)")
        payload[key] = {
            "calibrated_at": now.isoformat(),
            "pct": round(pct, 1),
            "reset_utc": (now_utc + delta).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    if not payload:
        raise ValueError("Enter at least one bucket (5H or WK)")
    return payload


def _resolve_bucket(weighted_events, now, window, budget, cal_entry):
    """Compute (pct, reset_utc_iso) honoring an active calibration anchor until its reset expires."""
    now_utc = now.astimezone(timezone.utc)
    if isinstance(cal_entry, dict):
        try:
            cal_at = datetime.fromisoformat(cal_entry["calibrated_at"])
            if cal_at.tzinfo is not None:
                cal_at = cal_at.astimezone().replace(tzinfo=None)
            cal_pct = float(cal_entry["pct"])
            reset_raw = cal_entry["reset_utc"]
            reset_dt_utc = datetime.fromisoformat(reset_raw[:-1] + "+00:00" if reset_raw.endswith("Z") else reset_raw)
            if reset_dt_utc.tzinfo is None:
                reset_dt_utc = reset_dt_utc.replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            cal_entry = None
        else:
            if reset_dt_utc > now_utc:
                delta_eff = sum(eff for ts, eff in weighted_events if cal_at < ts <= now)
                pct = round(max(0.0, min(100.0, cal_pct - (delta_eff / budget) * 100.0)), 1)
                reset_iso = "" if pct >= 99.9 else reset_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                return pct, reset_iso
            reset_local = reset_dt_utc.astimezone().replace(tzinfo=None)
            weighted_events = [(ts, eff) for ts, eff in weighted_events if ts >= reset_local]

    used, reset_iso = _tumbling_cycle(weighted_events, now, window)
    pct = _remaining_pct(used, budget)
    if pct >= 99.9:
        reset_iso = ""
    return pct, reset_iso


def build_transcript_snapshot(events, now, calibration=None):
    """Build shared Gemini Pool snapshot (5H vs WK vertical bars, base vs heavy burn chart)."""
    weighted = sorted((ts, eff) for ts, tier, eff, _ in events if tier != "ext" and eff > 0 and ts <= now)
    cal = calibration if isinstance(calibration, dict) else {}

    pct_5h, rst_5h = _resolve_bucket(weighted, now, timedelta(hours=5), GEM_5H_BUDGET, cal.get("5h"))
    pct_wk, rst_wk = _resolve_bucket(weighted, now, timedelta(days=7), GEM_WK_BUDGET, cal.get("wk"))

    cut_5h = now - timedelta(hours=5)
    base_events = [(ts, eff) for ts, tier, eff, _ in events if cut_5h <= ts <= now and tier == "base" and eff > 0]
    heavy_events = [(ts, eff) for ts, tier, eff, _ in events if cut_5h <= ts <= now and tier == "heavy" and eff > 0]

    return {
        "status": "ok",
        "bars": {
            "gem_5h": {"label": "5H", "pct": pct_5h, "reset": rst_5h},
            "gem_wk": {"label": "WK", "pct": pct_wk, "reset": rst_wk},
        },
        "history": {
            "gemini_5h": pct_5h,
            "gemini_wk": pct_wk,
        },
        "extra": {
            "today_tokens": agy_today_total(events, now),
            "base_events": base_events,
            "heavy_events": heavy_events,
        },
    }


scanner = AgyTokenScanner(agy_brain_dir())


def fetch():
    if os.environ.get("AGY_ENABLE_LEGACY_GRPC") == "1":
        data = fetcher.get_quota()
        if data and "response" in data:
            return parse_quota(data)
    now = datetime.now()
    try:
        if scanner.brain_dir.exists():
            events = scanner.scan(now)
            return build_transcript_snapshot(events, now, calibration=load_calibration())
    except Exception as e:
        print(f"[agy] transcript scan failed: {type(e).__name__}: {e}")
    return parse_quota(None)
