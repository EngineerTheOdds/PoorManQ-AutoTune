#!/usr/bin/env python3
"""
LuxOS S21 Voltage/Frequency Efficiency Sweep
Sweeps V/F grid, records hashrate/watts/J/TH/temps/chip-health to CSV,
aborts breaching points, skips guaranteed-breach points.

Supports --two-pass: a coarse exploration followed by a fine grid
auto-centered on the best J/TH point. Pass 1 uses the main CLI args
(coarse step / short stabilize); pass 2 uses the --fine-* args.

Defaults: V 11.8->13.0 step 0.15, F 300->440 step 15
Limits: exhaust<=72C, chip<=85C, power<=1200W
Stabilize: 10 min/point; abort point if 5+ unhealthy chips after 7 min.

12-HOUR PRESET (two-pass):
  python3 Poor-Man-Q-Script.py --host <ip> --two-pass \\
      --voltage-step 0.3 --freq-step 35

USAGE:  python3 Poor-Man-Q-Script.py --host 192.168.1.50
        python3 Poor-Man-Q-Script.py --host 192.168.1.50 --dry-run

Disables ATM/AutoTuner during sweep; restores default profile + ATM on
Ctrl+C, exception, or normal exit. Run on test hardware.
"""
import argparse, csv, json, logging, math, signal, socket, statistics, sys, time
from datetime import datetime, timezone
from pathlib import Path


# ---- CLI ---------------------------------------------------------------------
def build_args():
    p = argparse.ArgumentParser(description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=4028)
    p.add_argument("--voltage-start", type=float, default=11.8)
    p.add_argument("--voltage-end",   type=float, default=13.0)
    p.add_argument("--voltage-step",  type=float, default=0.15)
    p.add_argument("--freq-start", type=int, default=300)
    p.add_argument("--freq-end",   type=int, default=440)
    p.add_argument("--freq-step",  type=int, default=15)
    p.add_argument("--max-exhaust-c", type=float, default=72.0)
    p.add_argument("--max-chip-c",    type=float, default=85.0)
    p.add_argument("--max-watts",     type=float, default=1200.0)
    p.add_argument("--max-unhealthy-chips", type=int, default=5,
        help="Abort point if this many or more chips unhealthy after --unhealthy-check-after")
    p.add_argument("--unhealthy-check-after", type=int, default=7*60,
        help="Seconds after which the unhealthy-chip rule applies (default 420 = 7 min)")
    p.add_argument("--stabilize-min", type=int, default=10*60)
    p.add_argument("--stabilize-max", type=int, default=10*60)
    p.add_argument("--poll-interval", type=int, default=30)
    p.add_argument("--csv", default="luxos_sweep_results.csv")
    p.add_argument("--log", default="luxos_sweep.log")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--resume", action="store_true",
        help="Skip (V, F) pairs already present in the CSV and continue from next untested point")

    # Two-pass mode: coarse exploration -> fine grid around best
    p.add_argument("--two-pass", action="store_true",
        help="After pass 1, auto-run a fine pass centered on the best J/TH point")
    p.add_argument("--fine-voltage-step", type=float, default=0.05)
    p.add_argument("--fine-freq-step",    type=int,   default=5)
    p.add_argument("--fine-radius-v", type=float, default=0.10,
        help="Pass 2 explores best_v +/- this many volts")
    p.add_argument("--fine-radius-f", type=int, default=10,
        help="Pass 2 explores best_f +/- this many MHz")
    p.add_argument("--fine-stabilize-min", type=int, default=10*60)
    p.add_argument("--fine-stabilize-max", type=int, default=10*60)
    return p.parse_args()


# ---- LuxOS TCP/JSON client ---------------------------------------------------
class LuxOSClient:
    """Sessions expire after ~60s idle; refresh on demand."""
    def __init__(self, host, port=4028, timeout=15):
        self.host, self.port, self.timeout = host, port, timeout
        self.session_id, self._last_use = None, 0.0

    def _send(self, payload):
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as s:
            s.sendall(json.dumps(payload).encode() + b"\n")
            chunks = []
            while True:
                c = s.recv(65536)
                if not c: break
                chunks.append(c)
        raw = b"".join(chunks).rstrip(b"\x00").decode(errors="replace").strip()
        if not raw:
            raise RuntimeError("Empty response from miner")
        return json.loads(raw)

    def cmd(self, command, parameter=None, with_session=False):
        if with_session:
            self._ensure_session()
            param = self.session_id if parameter is None else f"{self.session_id},{parameter}"
            payload = {"command": command, "parameter": param}
            self._last_use = time.time()
        else:
            payload = {"command": command}
            if parameter is not None: payload["parameter"] = parameter
        return self._send(payload)

    def _ensure_session(self, retries=6, retry_delay=5):
        if self.session_id and (time.time() - self._last_use) < 40:
            return
        self.session_id = None
        for attempt in range(retries):
            resp = self._send({"command": "logon"})
            sess = (resp.get("SESSION") or [{}])[0].get("SessionID")
            if sess:
                self.session_id, self._last_use = sess, time.time()
                logging.info("Acquired session %s", sess)
                return
            msg = (resp.get("STATUS") or [{}])[0].get("Msg", "")
            logging.debug("logon attempt %d/%d failed: %s", attempt+1, retries, msg)
            time.sleep(retry_delay)
        raise RuntimeError(f"logon failed after {retries} attempts: {resp}")

    def logoff(self):
        if not self.session_id: return
        try: self._send({"command": "logoff", "parameter": self.session_id})
        except Exception as e: logging.warning("logoff failed: %s", e)
        finally: self.session_id = None


# ---- Miner control -----------------------------------------------------------
def disable_atm_and_autotuner(client):
    for cmd, param in [("atmset","enabled=false"), ("autotunerset","enabled=false")]:
        try:
            client.cmd(cmd, parameter=param, with_session=True)
            logging.info("%s -> %s", cmd, param)
        except Exception as e:
            logging.warning("%s failed (may already be off): %s", cmd, e)


def _set_freq_all_boards(client, frequency):
    """Send frequencyset to all boards (0-3); silently skip non-existent boards."""
    any_ok = False
    for board_id in range(4):
        try:
            r = client.cmd("frequencyset", parameter=f"{board_id},{frequency}", with_session=True)
            st = (r.get("STATUS") or [{}])[0]
            if st.get("STATUS") == "S":
                any_ok = True
            elif board_id == 0:
                logging.warning("frequencyset board=0 F=%d: %s - %s",
                                frequency, st.get("STATUS"), st.get("Msg"))
        except Exception as e:
            if board_id == 0:
                logging.warning("frequencyset board=0 F=%d exception: %s", frequency, e)
    return any_ok


def restore_safe_state(client):
    logging.info("Restoring V=12.50 F=360 + ATM on")
    try: client.cmd("voltageset", parameter="12.50", with_session=True)
    except Exception as e: logging.warning("voltageset failed: %s", e)
    if not _set_freq_all_boards(client, 360):
        logging.warning("frequencyset 360 failed on all boards")
    try: client.cmd("atmset", parameter="enabled=true", with_session=True)
    except Exception as e: logging.warning("atmset failed: %s", e)


def set_operating_point(client, voltage, frequency, retries=3, retry_delay=30):
    client.cmd("voltageset", parameter=f"{voltage:.2f}", with_session=True)
    # Explicitly log off so LuxOS releases the session; then re-acquire for frequencyset
    client.logoff()
    time.sleep(3)
    for attempt in range(retries):
        if _set_freq_all_boards(client, frequency):
            return
        if attempt < retries - 1:
            logging.info("frequencyset %d failed (attempt %d/%d, boards not ready) — retry in %ds",
                         frequency, attempt + 1, retries, retry_delay)
            time.sleep(retry_delay)
    raise RuntimeError(f"frequencyset {frequency} failed on all boards after {retries} attempts")


# ---- Telemetry ---------------------------------------------------------------
def _f(x, default=None):
    try: return float(x)
    except (TypeError, ValueError): return default


def collect_telemetry(client):
    summary = (client.cmd("summary").get("SUMMARY") or [{}])[0]
    power   = (client.cmd("power").get("POWER")     or [{}])[0]
    ts_resp = client.cmd("tempsensor")
    st_resp = client.cmd("stats")
    try:
        hc_resp = client.cmd("healthchipget", parameter="0", with_session=True)
    except Exception as e:
        logging.debug("healthchipget unavailable, will use stats fallback: %s", e)
        hc_resp = {}

    actual_voltage = None
    for board_id in range(4):
        try:
            vr = client.cmd("voltageget", parameter=f"{board_id}", with_session=True)
            if (vr.get("STATUS") or [{}])[0].get("STATUS") == "S":
                actual_voltage = _f((vr.get("VOLTAGE") or [{}])[0].get("Voltage"))
                if actual_voltage is not None:
                    break
        except Exception:
            pass

    ghs_5s = _f(summary.get("GHS 5s"), 0) or 0
    ghs_av = _f(summary.get("GHS av"), 0) or 0
    hr_5s = ghs_5s / 1000.0   # TH/s
    hr_av = ghs_av / 1000.0
    watts = _f(power.get("Watts"), 0) or 0

    # Read back actual frequency from stats (LuxOS snaps to nearest valid step)
    actual_freq = None
    for _blk in (st_resp.get("STATS") or []):
        actual_freq = _f(_blk.get("freq1")) or _f(_blk.get("frequency"))
        if actual_freq:
            break

    temps = ts_resp.get("TEMPS") or ts_resp.get("TEMPSENSOR") or []
    chip_t, pcb_t, unclassified_t = [], [], []
    intake_c = exhaust_c = None
    for t in temps:
        name = (t.get("Name") or t.get("Sensor") or "").lower()
        val = _f(t.get("Temperature") or t.get("Value") or t.get("Temp"))
        if val is None:
            continue
        classified = False
        if "chip" in name or "asic" in name or "die" in name:
            chip_t.append(val); classified = True
        if "pcb" in name or "board" in name:
            pcb_t.append(val); classified = True
        if "intake" in name or "inlet" in name:
            intake_c = val; classified = True
        if "outlet" in name or "exhaust" in name:
            exhaust_c = val; classified = True
        if not classified:
            unclassified_t.append(val)

    # Sensors with arbitrary names (e.g. "BHB56821 #0") fall through as chip temps
    if not chip_t and unclassified_t:
        chip_t = unclassified_t

    # Fallback: pull exhaust/intake from summary if tempsensor had nothing useful
    if exhaust_c is None:
        for key in ("Temperature", "Temp", "Exhaust Temp", "ExhaustTemp", "outlet_temp"):
            v = _f(summary.get(key))
            if v is not None:
                exhaust_c = v
                break

    fans = []
    for block in st_resp.get("STATS", []):
        for k, v in block.items():
            kl = k.lower()
            if kl.startswith("fan") and kl[3:].isdigit():
                fv = _f(v)
                if fv is not None and fv > 0: fans.append(fv)
            if exhaust_c is None and ("outlet" in kl or "exhaust" in kl):
                exhaust_c = _f(v) or exhaust_c
            if intake_c is None and ("intake" in kl or "inlet" in kl):
                intake_c = _f(v) or intake_c

        # Parse Antminer/LuxOS per-board temp strings: temp_chip1="40-62-62-40"
        for board in range(1, 5):
            chip_str = str(block.get(f"temp_chip{board}") or "")
            if "-" in chip_str:
                for part in chip_str.split("-"):
                    cv = _f(part)
                    if cv and cv > 0: chip_t.append(cv)

            pcb_str = str(block.get(f"temp_pcb{board}") or "")
            if "-" in pcb_str:
                for part in pcb_str.split("-"):
                    pv = _f(part)
                    if pv and pv > 0: pcb_t.append(pv)

            # temp{N} = overall board temperature → use as exhaust proxy
            bt = _f(block.get(f"temp{board}"))
            if bt and bt > 0:
                exhaust_c = max(exhaust_c or 0, bt) or None

        if exhaust_c is None:
            tm = _f(block.get("temp_max"))
            if tm and tm > 0: exhaust_c = tm

    # healthchipget-based chip health (works on some LuxOS builds)
    chips = (hc_resp.get("CHIPS") or hc_resp.get("HEALTHCHIP") or
             hc_resp.get("CHIP") or hc_resp.get("HEALTHCHIPS") or [])
    total = len(chips)

    def _chip_healthy(c):
        for field in ("Healthy", "healthy", "Status", "status", "Health", "health"):
            v = c.get(field)
            if v is not None:
                return str(v).lower() in ("true", "y", "1", "ok", "healthy", "good")
        return False

    healthy = sum(1 for c in chips if _chip_healthy(c))
    unhealthy = total - healthy
    chip_hr = [_f(c.get("Hashrate"), 0) or 0 for c in chips]
    chip_hr_sd = statistics.pstdev(chip_hr) if len(chip_hr) > 1 else 0.0

    # Fallback: derive chip health from chain_acn / chain_acs in stats
    # (used when healthchipget is unsupported or returns an error)
    if total == 0:
        stat_healthy = stat_total = 0
        for block in st_resp.get("STATS", []):
            for board in range(1, 5):
                acn = int(_f(block.get(f"chain_acn{board}"), 0) or 0)
                acs = str(block.get(f"chain_acs{board}") or "")
                if acs:
                    board_total = len(acs.replace(" ", ""))
                    if board_total > 0:
                        stat_healthy += acn
                        stat_total += board_total
        if stat_total > 0:
            total, healthy, unhealthy = stat_total, stat_healthy, stat_total - stat_healthy

    hw_errors = int(_f(summary.get("Hardware Errors"), 0) or 0)
    accepted  = int(_f(summary.get("Accepted"),  0) or 0)
    rejected  = int(_f(summary.get("Rejected"),  0) or 0)

    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "actual_freq_mhz": actual_freq,
        "actual_voltage_v": actual_voltage,
        "hashrate_ths_5s":  hr_5s,
        "hashrate_ths_avg": hr_av,
        "watts": watts,
        "j_per_th": (watts / hr_5s) if hr_5s > 0 else math.inf,
        "exhaust_c": exhaust_c,
        "intake_c":  intake_c,
        "chip_c_max": max(chip_t) if chip_t else None,
        "chip_c_avg": (sum(chip_t)/len(chip_t)) if chip_t else None,
        "pcb_c_max":  max(pcb_t) if pcb_t else None,
        "fan_rpm_max": max(fans) if fans else None,
        "fan_rpm_avg": (sum(fans)/len(fans)) if fans else None,
        "healthy_chips":   healthy,
        "unhealthy_chips": unhealthy,
        "total_chips":     total,
        "healthy_pct":     (healthy/total) if total else 0.0,
        "chip_hr_stdev_ghs": chip_hr_sd,
        "hw_errors": hw_errors,
        "accepted":  accepted,
        "rejected":  rejected,
    }


def safety_breach(t, args, elapsed):
    """Return reason string if any limit is breached, else None.
       Unhealthy-chip rule only applies after `unhealthy_check_after` seconds."""
    if t["watts"] and t["watts"] > args.max_watts:
        return f"watts {t['watts']:.0f}W > {args.max_watts}W"
    if t["exhaust_c"] is not None and t["exhaust_c"] > args.max_exhaust_c:
        return f"exhaust {t['exhaust_c']:.1f}C > {args.max_exhaust_c}C"
    if t["chip_c_max"] is not None and t["chip_c_max"] > args.max_chip_c:
        return f"chip {t['chip_c_max']:.1f}C > {args.max_chip_c}C"
    if elapsed >= args.unhealthy_check_after and t["unhealthy_chips"] >= args.max_unhealthy_chips:
        return f"unhealthy_chips {t['unhealthy_chips']} >= {args.max_unhealthy_chips} (after {elapsed//60}m)"
    # Board thermal shutdown: miner's OTP fires and kills hashrate+power before our temp limit
    if elapsed >= 30 and t["hashrate_ths_5s"] == 0 and t["watts"] == 0:
        return "miner offline (board thermal shutdown)"
    return None


def _resetminer(client):
    """Close any existing session, issue resetminer, then clear the session.
    resetminer kills the active LuxOS session server-side, so we must clear it
    locally too or every subsequent with_session call will use a dead session ID."""
    client.logoff()  # close existing session cleanly before acquiring a new one
    try:
        r = client.cmd("resetminer", with_session=True)
        msg = (r.get("STATUS") or [{}])[0].get("Msg", "")
        ok  = (r.get("STATUS") or [{}])[0].get("STATUS") == "S"
        logging.info("resetminer: %s", msg)
        return ok
    except Exception as e:
        logging.warning("resetminer failed: %s", e)
        return False
    finally:
        client.session_id = None  # resetminer kills the session on the LuxOS side


def wait_for_miner_online(client, timeout=300, poll=30, reset_interval=60):
    """Issue resetminer immediately (and every reset_interval seconds), then block
    until summary GHS 5s > 0 or timeout expires."""
    deadline = time.time() + timeout
    last_reset = 0  # force immediate reset on first iteration

    logging.info("Waiting for miner to recover (timeout %ds)...", timeout)
    while time.time() < deadline:
        if time.time() - last_reset >= reset_interval:
            _resetminer(client)
            last_reset = time.time()

        time.sleep(poll)
        try:
            summary = (client.cmd("summary").get("SUMMARY") or [{}])[0]
            ghs = _f(summary.get("GHS 5s"), 0) or 0
            if ghs > 0:
                # GHS is back — probe frequencyset to confirm boards accept commands
                # (voltageget is unsupported on this hardware)
                try:
                    client.session_id = None
                    probe = client.cmd("frequencyset", parameter="0,300", with_session=True)
                    board_ok = (probe.get("STATUS") or [{}])[0].get("STATUS") == "S"
                except Exception:
                    board_ok = False
                if board_ok:
                    logging.info("Miner back online and boards ready: %.2f TH/s", ghs / 1000)
                    return True
                logging.info("  GHS=%.2f TH/s but boards not ready yet — waiting...", ghs / 1000)
        except Exception as e:
            logging.debug("wait_for_miner_online poll: %s", e)
        logging.info("  Miner still offline, checking again in %ds...", poll)

    logging.warning("Miner did not recover within %ds -- continuing anyway", timeout)
    return False


# ---- Stabilize and measure one (V, F) point ----------------------------------
def wait_for_target_freq(client, target_freq, tolerance=0.05, stable_readings=2,
                         timeout=600, poll=15):
    """Wait until actual freq has stabilized at target_freq, then start the window.

    LuxOS reports the configured target in stats.freq1 immediately after frequencyset,
    even while the hardware is still ramping. We work around this by:
      1. Sleeping one poll cycle first (so the initial target-echo passes)
      2. Requiring `stable_readings` consecutive in-tolerance readings before returning
    """
    time.sleep(poll)  # let the post-frequencyset echo clear before first check
    deadline = time.time() + timeout
    stable = 0
    while time.time() < deadline:
        try:
            st = client.cmd("stats")
            actual = None
            for blk in (st.get("STATS") or []):
                actual = _f(blk.get("freq1")) or _f(blk.get("frequency"))
                if actual:
                    break
            if actual and abs(actual - target_freq) / target_freq <= tolerance:
                stable += 1
                logging.info("  Freq %.0f MHz at target %d (%d/%d stable readings)",
                             actual, target_freq, stable, stable_readings)
                if stable >= stable_readings:
                    logging.info("  Freq stable — starting measurement window")
                    return
            else:
                stable = 0
                if actual:
                    logging.info("  Waiting for freq ramp: %.0f / %d MHz", actual, target_freq)
        except Exception as e:
            logging.debug("wait_for_target_freq poll: %s", e)
        time.sleep(poll)
    logging.info("  Freq ramp timeout — starting window anyway (target %d MHz)", target_freq)


def stabilize_and_measure(client, voltage, freq, args, stab_min, stab_max, pass_num=1):
    samples = []
    start = time.time()
    consecutive_errors = 0
    MAX_CONSECUTIVE_ERRORS = 5
    while True:
        try:
            t = collect_telemetry(client)
            consecutive_errors = 0
        except Exception as e:
            consecutive_errors += 1
            logging.warning("Telemetry error (retry %d/%d): %s", consecutive_errors, MAX_CONSECUTIVE_ERRORS, e)
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                logging.warning("BREACH V=%.2f F=%d: miner offline (%d consecutive telemetry errors)", voltage, freq, consecutive_errors)
                return _aggregate(samples, voltage, freq, "miner offline (persistent telemetry errors)", pass_num), "offline"
            time.sleep(args.poll_interval)
            continue

        samples.append(t)
        elapsed = int(time.time() - start)
        actual_f = t.get("actual_freq_mhz")
        actual_v = t.get("actual_voltage_v")
        freq_tag = f"{actual_f:.0f}MHz" if actual_f else "?MHz"
        volt_tag = f"{actual_v:.2f}V" if actual_v else "?V"
        logging.info(
            "  t+%4ds V=%.2f(%s) F=%d(%s) | %5.2f TH/s | %4.0f W | %5.1f J/TH | exh=%s chip=%s | %d healthy / %d unhealthy",
            elapsed, voltage, volt_tag, freq, freq_tag,
            t["hashrate_ths_5s"], t["watts"], t["j_per_th"],
            f"{t['exhaust_c']:.1f}C" if t["exhaust_c"] is not None else "n/a",
            f"{t['chip_c_max']:.1f}C" if t["chip_c_max"] is not None else "n/a",
            t["healthy_chips"], t["unhealthy_chips"],
        )

        breach = safety_breach(t, args, elapsed)
        if breach:
            logging.warning("BREACH V=%.2f F=%d: %s", voltage, freq, breach)
            return _aggregate(samples, voltage, freq, breach, pass_num), breach

        if elapsed >= stab_max:
            break
        if elapsed >= stab_min and len(samples) >= 3:
            recent = [s["hashrate_ths_5s"] for s in samples[-3:] if s["hashrate_ths_5s"] > 0]
            if len(recent) == 3:
                mean = sum(recent) / 3
                if mean > 0 and (max(recent) - min(recent)) / mean < 0.02:
                    logging.info("  Stable (HR variance <2%% in last 3 samples)")
                    break

        time.sleep(args.poll_interval)

    return _aggregate(samples, voltage, freq, None, pass_num), None


def _aggregate(samples, voltage, freq, abort_reason, pass_num=1):
    if not samples: return None
    cutoff = time.time() - 300
    tail = [s for s in samples
            if datetime.fromisoformat(s["ts"]).timestamp() > cutoff] or samples[-3:]

    def avg(key, src=tail):
        vals = [s[key] for s in src
                if isinstance(s[key], (int,float)) and not math.isinf(s[key])]
        return (sum(vals)/len(vals)) if vals else None

    def mx(key):
        vals = [s[key] for s in samples if isinstance(s[key], (int,float))]
        return max(vals) if vals else None

    hr = avg("hashrate_ths_5s")
    w  = avg("watts")

    return {
        "pass_num":      pass_num,
        "voltage_set":   voltage,
        "frequency_set": freq,
        "ts_start": samples[0]["ts"],
        "ts_end":   samples[-1]["ts"],
        "duration_s": int(datetime.fromisoformat(samples[-1]["ts"]).timestamp()
                          - datetime.fromisoformat(samples[0]["ts"]).timestamp()),
        "n_samples":    len(samples),
        "abort_reason": abort_reason or "",
        "hashrate_ths_avg":   hr,
        "watts_avg":          w,
        "j_per_th_avg":       (w/hr) if hr and hr > 0 else None,
        "hashrate_stdev_ths": statistics.pstdev(
            [s["hashrate_ths_5s"] for s in tail]) if len(tail) > 1 else 0.0,
        "exhaust_c_max":      mx("exhaust_c"),
        "exhaust_c_avg":      avg("exhaust_c"),
        "chip_c_max":         mx("chip_c_max"),
        "chip_c_avg":         avg("chip_c_avg"),
        "pcb_c_max":          mx("pcb_c_max"),
        "intake_c_avg":       avg("intake_c"),
        "fan_rpm_max":        mx("fan_rpm_max"),
        "fan_rpm_avg":        avg("fan_rpm_avg"),
        "healthy_chips":      samples[-1]["healthy_chips"],
        "unhealthy_chips":    samples[-1]["unhealthy_chips"],
        "total_chips":        samples[-1]["total_chips"],
        "healthy_pct":        samples[-1]["healthy_pct"],
        "chip_hr_stdev_ghs":  avg("chip_hr_stdev_ghs"),
        "actual_freq_mhz":    avg("actual_freq_mhz"),
        "actual_voltage_v":   avg("actual_voltage_v"),
        "hw_errors_delta":    samples[-1]["hw_errors"] - samples[0]["hw_errors"],
        "accepted_delta":     samples[-1]["accepted"]  - samples[0]["accepted"],
        "rejected_delta":     samples[-1]["rejected"]  - samples[0]["rejected"],
    }


# ---- CSV ---------------------------------------------------------------------
CSV_FIELDS = [
    "pass_num","voltage_set","frequency_set","actual_freq_mhz","actual_voltage_v",
    "ts_start","ts_end","duration_s","n_samples","abort_reason",
    "hashrate_ths_avg","watts_avg","j_per_th_avg","hashrate_stdev_ths",
    "exhaust_c_max","exhaust_c_avg",
    "chip_c_max","chip_c_avg","pcb_c_max","intake_c_avg",
    "fan_rpm_max","fan_rpm_avg",
    "healthy_chips","unhealthy_chips","total_chips","healthy_pct","chip_hr_stdev_ghs",
    "hw_errors_delta","accepted_delta","rejected_delta",
]


def csv_init(path):
    new = not Path(path).exists()
    f = open(path, "a", newline="")
    if new:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader(); f.flush()
    else:
        # Use the existing file's column order to avoid header/data mismatch
        with open(path, newline="") as rf:
            existing = next(csv.reader(rf), CSV_FIELDS)
        w = csv.DictWriter(f, fieldnames=existing, extrasaction="ignore")
    return f, w


def load_completed_points(csv_path):
    """Return set of (voltage_set, frequency_set) already recorded in the CSV."""
    done = set()
    try:
        with open(csv_path, newline="") as f:
            for row in csv.DictReader(f):
                try:
                    done.add((round(float(row["voltage_set"]), 4),
                               int(float(row["frequency_set"]))))
                except (KeyError, ValueError):
                    pass
    except FileNotFoundError:
        pass
    return done


# ---- Sweep -------------------------------------------------------------------
def frange(start, end, step):
    n = int(round((end - start) / step)) + 1
    return [round(start + i*step, 4) for i in range(n)]


def irange(start, end, step):
    return list(range(start, end + 1, step))


def run_sweep(client, args, voltages, freqs, csv_writer, csv_file,
              stab_min, stab_max, pass_num, completed_points=None):
    """Execute one sweep pass. Returns the best result dict, or None."""
    if completed_points is None:
        completed_points = set()
    total = len(voltages) * len(freqs)
    logging.info("===== PASS %d: %d V x %d F = %d points (stabilize %d-%d s) =====",
                 pass_num, len(voltages), len(freqs), total, stab_min, stab_max)
    logging.info("Voltages: %s", voltages)
    logging.info("Freqs:    %s", freqs)

    tested = breached = skipped = 0
    pass_start = time.time()
    best_jth  = {"j_per_th": math.inf, "v": None, "f": None, "hr": None, "w": None}
    best_hr   = {"hr": 0,              "v": None, "f": None, "j_per_th": None, "w": None}
    all_results = []

    for v in voltages:
        row_breach_freq = math.inf
        consecutive_thermal = 0  # consecutive thermal/offline breaches at this voltage
        for f in freqs:
            idx = tested + breached + skipped + 1

            if (round(v, 4), f) in completed_points:
                logging.info("[P%d %d/%d] SKIP V=%.2f F=%d (already in CSV)",
                             pass_num, idx, total, v, f)
                skipped += 1
                continue

            if f >= row_breach_freq:
                logging.info("[P%d %d/%d] SKIP V=%.2f F=%d (row breached at F>=%d)",
                             pass_num, idx, total, v, f, row_breach_freq)
                skipped += 1
                continue

            logging.info("[P%d %d/%d] === V=%.2f V, F=%d MHz ===",
                         pass_num, idx, total, v, f)
            try:
                set_operating_point(client, v, f)
            except Exception as e:
                logging.error("set_operating_point failed: %s -- skipping", e)
                skipped += 1
                continue

            wait_for_target_freq(client, f)

            result, breach = stabilize_and_measure(
                client, v, f, args, stab_min, stab_max, pass_num)

            if result:
                csv_writer.writerow({k: result.get(k) for k in CSV_FIELDS})
                csv_file.flush()

            if breach:
                breached += 1
                is_thermal = any(kw in breach for kw in ("watts", "exhaust", "chip", "offline"))
                if is_thermal:
                    consecutive_thermal += 1
                    if consecutive_thermal >= 2:
                        logging.warning("2 consecutive thermal breaches at V=%.2f — skipping F>%d", v, f)
                        row_breach_freq = min(row_breach_freq, f)
                    else:
                        logging.info("Thermal breach at V=%.2f F=%d (1st) — will still try next frequency", v, f)
                else:
                    consecutive_thermal = 0
                if "offline" in breach:
                    wait_for_miner_online(client)
                    # ATM may re-enable after resetminer — disable it again before next point
                    disable_atm_and_autotuner(client)
            else:
                consecutive_thermal = 0
                tested += 1
                if result and result.get("j_per_th_avg") and result.get("hashrate_ths_avg"):
                    jth = result["j_per_th_avg"]
                    hr  = result["hashrate_ths_avg"]
                    w   = result["watts_avg"]
                    all_results.append({"v": v, "f": f, "j_per_th": jth, "hr": hr, "w": w})

                    if jth < best_jth["j_per_th"]:
                        best_jth = {"j_per_th": jth, "v": v, "f": f, "hr": hr, "w": w}
                        logging.info("  *** PASS %d NEW BEST EFFICIENCY: %.2f J/TH at V=%.2f F=%d ***",
                                     pass_num, jth, v, f)
                    if hr > best_hr["hr"]:
                        best_hr = {"hr": hr, "v": v, "f": f, "j_per_th": jth, "w": w}
                        logging.info("  *** PASS %d NEW BEST HASHRATE: %.2f TH/s at V=%.2f F=%d ***",
                                     pass_num, hr, v, f)

            elapsed_hr = (time.time() - pass_start) / 3600
            logging.info("Pass %d progress: %d tested, %d breached, %d skipped / %d | %.1fh",
                         pass_num, tested, breached, skipped, total, elapsed_hr)

    logging.info("===== PASS %d done: tested=%d breached=%d skipped=%d in %.1fh =====",
                 pass_num, tested, breached, skipped, (time.time()-pass_start)/3600)

    # Best J/TH among top-25% hashrate points
    best_jth_top25 = None
    if all_results:
        hr_floor = sorted(r["hr"] for r in all_results)[int(len(all_results) * 0.75)]
        top25 = [r for r in all_results if r["hr"] >= hr_floor]
        if top25:
            best_jth_top25 = min(top25, key=lambda r: r["j_per_th"])

    return {
        "best_jth":       best_jth       if best_jth["v"]  is not None else None,
        "best_hr":        best_hr        if best_hr["v"]   is not None else None,
        "best_jth_top25": best_jth_top25,
    }


def build_fine_grid(best, args):
    """Center a fine grid on the best point, clamped to the original sweep bounds."""
    v_lo = max(args.voltage_start, best["v"] - args.fine_radius_v)
    v_hi = min(args.voltage_end,   best["v"] + args.fine_radius_v)
    f_lo = max(args.freq_start,    best["f"] - args.fine_radius_f)
    f_hi = min(args.freq_end,      best["f"] + args.fine_radius_f)
    voltages = frange(v_lo, v_hi, args.fine_voltage_step)
    freqs    = irange(f_lo, f_hi, args.fine_freq_step)
    return voltages, freqs


def main():
    args = build_args()
    logging.basicConfig(level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(args.log), logging.StreamHandler(sys.stdout)])

    client = LuxOSClient(args.host, args.port)

    if args.dry_run:
        logging.info("DRY RUN: telemetry snapshot only")
        t = collect_telemetry(client)
        print(json.dumps(t, indent=2, default=str))
        client.logoff()
        return

    voltages = frange(args.voltage_start, args.voltage_end, args.voltage_step)
    freqs    = irange(args.freq_start,    args.freq_end,    args.freq_step)
    logging.info("Pass 1 grid: %d V x %d F = %d points",
                 len(voltages), len(freqs), len(voltages)*len(freqs))
    logging.info("Limits: <=%.0fW, exhaust<=%.1fC, chip<=%.1fC, unhealthy<=%d after %dmin",
        args.max_watts, args.max_exhaust_c, args.max_chip_c,
        args.max_unhealthy_chips, args.unhealthy_check_after // 60)
    if args.two_pass:
        logging.info("Two-pass mode: fine step V=%.3f F=%d, radius +/-%.2fV +/-%dMHz",
            args.fine_voltage_step, args.fine_freq_step,
            args.fine_radius_v, args.fine_radius_f)

    cleanup_done = {"v": False}
    def cleanup(*_):
        if cleanup_done["v"]: return
        cleanup_done["v"] = True
        logging.info("Cleanup: restoring safe state")
        try: restore_safe_state(client)
        finally: client.logoff()

    signal.signal(signal.SIGINT,  lambda *_: (cleanup(), sys.exit(130)))
    signal.signal(signal.SIGTERM, lambda *_: (cleanup(), sys.exit(143)))

    csv_file, csv_writer = csv_init(args.csv)
    completed_points = load_completed_points(args.csv) if args.resume else set()
    if completed_points:
        logging.info("Resume mode: %d points already in CSV will be skipped", len(completed_points))

    try:
        disable_atm_and_autotuner(client)
        overall_start = time.time()

        # Pass 1: coarse exploration
        p1 = run_sweep(client, args, voltages, freqs,
                       csv_writer, csv_file,
                       args.stabilize_min, args.stabilize_max, pass_num=1,
                       completed_points=completed_points)

        # Pass 2: fine grid around best efficiency point
        if args.two_pass:
            if p1 is None or p1["best_jth"] is None:
                logging.warning("No usable result from pass 1 -- skipping fine pass")
            else:
                fine_v, fine_f = build_fine_grid(p1["best_jth"], args)
                if not fine_v or not fine_f:
                    logging.warning("Fine grid empty (best at edge of bounds) -- skipping")
                else:
                    p2 = run_sweep(client, args, fine_v, fine_f,
                                   csv_writer, csv_file,
                                   args.fine_stabilize_min,
                                   args.fine_stabilize_max, pass_num=2)
                    # Merge pass 2 bests if they improve on pass 1
                    if p2:
                        for key in ("best_jth", "best_hr", "best_jth_top25"):
                            b1, b2 = (p1 or {}).get(key), (p2 or {}).get(key)
                            if b2 and (b1 is None or b2["j_per_th"] < b1["j_per_th"]):
                                p1[key] = b2

        total_hr = (time.time() - overall_start) / 3600
        logging.info("============================================================")
        logging.info("ALL DONE in %.2f hours", total_hr)

        bj  = (p1 or {}).get("best_jth")
        bhr = (p1 or {}).get("best_hr")
        bt  = (p1 or {}).get("best_jth_top25")

        if bj:
            logging.info("1) BEST EFFICIENCY (lowest J/TH):          "
                         "%.2f J/TH  at V=%.2f F=%d MHz  (%.2f TH/s, %.0f W)",
                         bj["j_per_th"], bj["v"], bj["f"], bj["hr"], bj["w"])
        if bhr:
            logging.info("2) HIGHEST HASHRATE:                       "
                         "%.2f TH/s  at V=%.2f F=%d MHz  (%.2f J/TH, %.0f W)",
                         bhr["hr"], bhr["v"], bhr["f"], bhr["j_per_th"], bhr["w"])
        if bt:
            logging.info("3) BEST EFFICIENCY IN TOP 25%% HASHRATE:   "
                         "%.2f J/TH  at V=%.2f F=%d MHz  (%.2f TH/s, %.0f W)",
                         bt["j_per_th"], bt["v"], bt["f"], bt["hr"], bt["w"])

        logging.info("Results: %s", args.csv)

    finally:
        csv_file.close()
        cleanup()


if __name__ == "__main__":
    main()