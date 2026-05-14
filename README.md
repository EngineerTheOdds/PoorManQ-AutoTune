# Poor Man's Q — LuxOS ASIC Efficiency Sweep

Automates a voltage/frequency grid sweep on LuxOS-based ASIC miners (tested on S21)
to find the operating point with the lowest **J/TH** (joules per terahash).
Results are written to CSV for analysis; unsafe points are aborted automatically.

---

## Features

- **Full V/F grid sweep** — configurable voltage range, frequency range, and step sizes
- **Two-pass mode** — coarse exploration in pass 1, fine grid auto-centered on the best J/TH point in pass 2
- **Thermal safety limits** — aborts any point that exceeds exhaust temp, chip temp, watt cap, or unhealthy chip threshold
- **Board thermal shutdown detection** — recognises when the miner's own OTP fires and waits for recovery before continuing
- **Resume** — skips V/F pairs already recorded in the CSV so an interrupted sweep can continue
- **Rich CSV output** — hashrate, watts, J/TH, all temperature sensors, fan RPM, chip health, share counts per point
- **ATM/AutoTuner management** — disables both at sweep start, restores them (along with a safe V/F) on exit

---

## Requirements

- Python 3.8+
- No third-party packages — stdlib only (`argparse`, `csv`, `json`, `socket`, `statistics`, …)
- LuxOS firmware with TCP API enabled (default port 4028)

---

## Quick Start

```bash
# Basic sweep with defaults (V 11.8→13.0 step 0.15, F 300→440 step 15)
python3 Poor-Man-Q-Script.py --host <miner-ip>

# Dry run — pull one telemetry snapshot, no changes made
python3 Poor-Man-Q-Script.py --host <miner-ip> --dry-run

# Two-pass sweep that fits in ~12 hours
python3 Poor-Man-Q-Script.py --host <miner-ip> --two-pass \
    --voltage-step 0.3 --freq-step 35

# Resume an interrupted sweep
python3 Poor-Man-Q-Script.py --host <miner-ip> --resume
```

---

## CLI Reference

| Flag | Default | Description |
|---|---|---|
| `--host` | *(required)* | Miner IP address |
| `--port` | `4028` | LuxOS TCP API port |
| `--voltage-start` | `11.8` | Sweep start voltage (V) |
| `--voltage-end` | `13.0` | Sweep end voltage (V) |
| `--voltage-step` | `0.15` | Voltage step size (V) |
| `--freq-start` | `300` | Sweep start frequency (MHz) |
| `--freq-end` | `440` | Sweep end frequency (MHz) |
| `--freq-step` | `15` | Frequency step size (MHz) |
| `--max-exhaust-c` | `72` | Abort point if exhaust exceeds this (°C) |
| `--max-chip-c` | `85` | Abort point if chip temp exceeds this (°C) |
| `--max-watts` | `1200` | Abort point if power exceeds this (W) |
| `--max-unhealthy-chips` | `5` | Abort if ≥ N chips unhealthy after `--unhealthy-check-after` |
| `--unhealthy-check-after` | `420` | Seconds before the unhealthy-chip rule is enforced |
| `--stabilize-min` | `600` | Minimum measurement window per point (s) |
| `--stabilize-max` | `600` | Maximum measurement window per point (s) |
| `--poll-interval` | `30` | Telemetry poll interval (s) |
| `--csv` | `luxos_sweep_results.csv` | Output CSV path |
| `--log` | `luxos_sweep.log` | Log file path |
| `--dry-run` | off | Snapshot telemetry only, make no changes |
| `--resume` | off | Skip points already in the CSV |
| `--two-pass` | off | Enable fine pass centered on best J/TH |
| `--fine-voltage-step` | `0.05` | Pass 2 voltage step (V) |
| `--fine-freq-step` | `5` | Pass 2 frequency step (MHz) |
| `--fine-radius-v` | `0.10` | Pass 2 voltage search radius ± (V) |
| `--fine-radius-f` | `10` | Pass 2 frequency search radius ± (MHz) |

---

## CSV Output Columns

| Column | Description |
|---|---|
| `pass_num` | Sweep pass (1 = coarse, 2 = fine) |
| `voltage_set` / `frequency_set` | Commanded V and F |
| `actual_freq_mhz` | Frequency reported by LuxOS stats (snaps to nearest valid step) |
| `ts_start` / `ts_end` / `duration_s` | Measurement window timestamps and length |
| `n_samples` | Number of telemetry polls in the window |
| `abort_reason` | Set if the point was aborted; empty on clean completion |
| `hashrate_ths_avg` | Average hashrate over the window (TH/s) |
| `watts_avg` | Average power draw (W) |
| `j_per_th_avg` | Average efficiency (J/TH) — the primary optimization target |
| `hashrate_stdev_ths` | Hashrate standard deviation (TH/s) |
| `exhaust_c_max` / `exhaust_c_avg` | Exhaust temperature (°C) |
| `chip_c_max` / `chip_c_avg` | Chip temperature (°C) |
| `pcb_c_max` / `intake_c_avg` | PCB and intake temperatures (°C) |
| `fan_rpm_max` / `fan_rpm_avg` | Fan speeds (RPM) |
| `healthy_chips` / `unhealthy_chips` / `total_chips` / `healthy_pct` | Chip health summary |
| `chip_hr_stdev_ghs` | Per-chip hashrate standard deviation (GH/s) |
| `hw_errors_delta` / `accepted_delta` / `rejected_delta` | Share counters over the window |

---

## How It Works

1. **Session management** — opens a LuxOS TCP session (`logon`), refreshes it before it expires (~60s idle), logs off cleanly on exit.
2. **ATM/AutoTuner disabled** — prevents the firmware from fighting the sweep settings.
3. **Per-point flow:**
   - Set voltage (`voltageset`) → brief pause → set frequency on all boards (`frequencyset 0..3`)
   - Wait for actual frequency to stabilize within 5% of target (up to 10 minutes)
   - Poll telemetry every `--poll-interval` seconds; abort early if any limit is breached
   - Early-exit window: if hashrate variance is < 2% across the last 3 samples after `--stabilize-min`, move on
4. **Breach handling** — two consecutive thermal breaches at a voltage skip all higher frequencies for that voltage; board offline events trigger `resetminer` + recovery wait.
5. **On exit** — restores `V=12.50 F=360` and re-enables ATM regardless of how the sweep ended.

---

## Running Tests

```bash
python3 -m pytest test_sweep.py -v
```

Tests use mocked TCP responses — no miner connection required.

---

## Safety Notes

- Run on **test hardware** — the sweep intentionally pushes into thermal limits to find them.
- The script **does not** modify pool or wallet settings; it only adjusts voltage and frequency.
- Ctrl+C triggers a clean shutdown: safe V/F is restored before exit.
- Review your miner's warranty terms before running extended out-of-spec testing.
