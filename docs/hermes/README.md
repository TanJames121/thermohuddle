# ThermoHuddle — Cycle 1 Preflight & Agent Handoff (Antigravity / Hermes)

> **Audience:** Antigravity (recommended on PC) or Hermes (on Raspberry Pi 5). Both agents follow the exact same rules, read-only preflight, and human approval gates.
> - **Branch:** `feature/calibration-config`
> - **Related files on this branch:** [`AGENTS.md`](../../AGENTS.md) · [`CALIBRATION-RUNBOOK.md`](CALIBRATION-RUNBOOK.md)
> - **Scope of this README:** Documentation and operator handoff only. Pushing this file does **not** ship uncommitted software, deploy services, authorize Google Drive, or start a cycle.

---

## 1. Which Agent to Use (PC vs. Raspberry Pi)

- **PC (recommended: Antigravity):** Use for repository review, planning, reading guides/runbooks, verifying downloaded bundles, and preparing next-step checklists. A PC-only agent **cannot** verify Pi hardware, Pi disk space, or Pi systemd services unless it has an authorized Pi terminal/workspace.
- **Raspberry Pi 5 (Hermes, or Antigravity with authorized Pi access):** Use for Pi-side preflight checks, isolated practice rehearsals, and (only after explicit human approval) Cycle 1 capture.
- **Exclusive writer rule:** Never run Antigravity and Hermes against the same working tree or Pi state directory at the same time. Finish and checkpoint one agent before handing off to the other.

---

## 2. Copy-Paste First Prompt (Read-Only Preflight Only)

Paste this exact prompt into **Antigravity** or **Hermes** first. Do **not** start with a blanket `§2–§6` command.

```text
Read AGENTS.md and docs/hermes/README.md. Perform only the read-only preflight for Cycle 1. Report PC vs Pi, branch and SHA, available tools, blockers and next approval. Do not sync, deploy, record, start a cycle or change anything.
```

> **If your agent does not have this file locally yet:** Do **not** tell it to auto-sync or pull blindly. Point it to the exact `feature/calibration-config` branch URL on GitHub or paste this file first, then run the read-only preflight.

---

## 3. Read-Only Preflight Commands (Safe First Step)

Run only read-only checks. Do **not** `git pull`, stash, reset, edit dirty files, install packages, or restart services during preflight.

```bash
git branch --show-current
git rev-parse HEAD
git status --short
```

On the **Raspberry Pi** (read-only existence and disk checks; never print secrets or OAuth tokens):

```bash
df -h ~
for tool in git python3 ffmpeg rclone; do command -v "$tool" || echo "$tool: MISSING"; done
for file in pipeline/operator_server.py tools/research_archive.py; do test -f "$file" && echo "$file: present" || echo "$file: absent"; done
test -x ~/thermohuddle-ai-env/bin/python3 && echo "venv: OK" || echo "venv: MISSING"
ls -la ~/thermohuddle-models/vision_v1/best.onnx ~/thermohuddle-models/audio_v1/chick_distress.onnx 2>&1
```

**Preflight rules:**
- **Dirty working tree:** If `git status --short` is non-empty, **STOP** and report the files. Do not stash, discard, or auto-fix.
- **Missing tools or files:** Missing Python venv, ONNX models, camera/mic, or `rclone` are **blockers to report**, not permission to install or change anything.
- **Report format:** Return (1) Host (`PC` or `Pi`), (2) Branch + exact `HEAD` SHA, (3) Working tree clean/dirty, (4) Available vs. missing tools/models/disk, (5) Blockers, and (6) Exact next human approval needed.

---

## 4. What Is on This Branch Today vs. Later Releases

Be exact about software versions so you do not mix incompatible formats:

| Component | Current committed state on `feature/calibration-config` | Planned / local-only (not shipped by this README) |
|---|---|---|
| **Calibration config schema** | `thermohuddle.config.v2` (`pipeline/calibration_config.py`) | `thermohuddle.config.v3` import & Pi operator UI (`Review from Drive` + USB/WinSCP fallback) |
| **Calibration website (PC)** | Published at `https://tanjames121.github.io/thermohuddle-calibration/` (exports `thermohuddle.config.v3`) | Requires matching Pi v3 release before applying v3 JSON on the Pi |
| **Practice & Cycle 1 runbook** | [`CALIBRATION-RUNBOOK.md`](CALIBRATION-RUNBOOK.md) (`§2` sync/tests, `§3` model hashes, `§4` disk, `§5` still replay, `§6` 10-min live camera+mic practice, `§7` real Cycle 1 using v2) | Automated Google Drive archive CLI, systemd timer, daily/cycle/defense timelapses, and Return Inbox |

**Important compatibility gate:** Do **not** hand-convert a `v3` JSON to `v2`, and do **not** try to activate a `v3` file on a Pi still running the `v2` codebase. Wait until the Pi v3 + archive release is tested, committed, and explicitly approved for Pi update.

---

## 5. Study Structure & Non-Negotiable Safety Rules

- **Study design:** **4 experimental cycles × 10 days each**, **12 chicks per cycle (48 total)**.
  - **Cycle 1:** Calibration & human blind review.
  - **Cycles 2–4:** Frozen validation holdout (never re-tune thresholds from Cycles 2–4).
  - **Brooding age vs. study day:** The 14-day provisional brooding temperature schedule is separate from the 10-day experimental cycle counter.
- **Thermal safety isolation (DO NOT TOUCH):** Never modify `pipeline/th_sensord_core.py`, `pipeline/th_sensord.py`, heaters, 220 V relays, or ESP32 firmware. Camera and microphone AI are strictly observational and never control heaters or fans.
- **Practice isolation:** Keep practice captures in `~/th-practice/` and practice config state in `~/thermohuddle-config-practice/`. Practice photos or internet images are rehearsal only and must **never** be used to pick real brooder thresholds.
- **Data & secrets protection:** Never print credentials or tokens, never run `rclone config` OAuth on behalf of James, and never delete original photos, audio, or `batch.json` without verified backup and explicit human authorization.
- **Circuit breaker:** Maximum **3 attempts** per step. If the **same fix fails twice**, **STOP** immediately and report a concise root-cause summary.

---

## 6. Opt-In Next Prompts (Only After Preflight Passes)

### A. Isolated Rehearsal Only (No Real Cycle 1, No `§7`)

Use only after read-only preflight passes and James approves rehearsal on the Pi:

```text
Preflight passed on the approved Pi revision. Read docs/hermes/CALIBRATION-RUNBOOK.md. Run only the tests from §2 (no sync or checkout), then §3–§5 for still-image practice. Check --help first. Use only ~/th-practice/ and ~/thermohuddle-config-practice/ for practice data. Stop before §6 and report the results. No §7, real config, hardware, service or repository changes.
```

For the **optional 10-minute camera and mic rehearsal**, wait for separate permission and a successful still replay. The previous runbook includes a setup step outside the practice folders; this prompt does not authorize it.

```text
I approve §6 only for a 10-minute camera and microphone rehearsal on the Pi. First check the existing vision settings, device availability and service status. Stop if settings are missing, a service owns either device, prior practice data would be overwritten, or a change outside the practice folders is required. No service changes, real config, §7 or cycle start. Report sample counts, errors, paths and remaining disk space.
```

### B. Human Approval Gates for Later Phases

Every transition below requires a separate, explicit go-ahead from James:

1. **Pre-Buy & Baseline Gate:** Confirm Pre-Buy vision/hardware checks (`AGENTS.md`), ArUco markers, and baseline activation before chicks arrive.
2. **Real Cycle 1 Start:** Start Cycle 1 only when James explicitly says `"start Cycle 1"` with the real flock present.
3. **Daily Inventory & Timelapse Checks (conditional on archive release):** Verify daily uploads, missing-data gaps, and timelapse completeness before relying on any Drive backup.
4. **PC Blind Review & Export:** James downloads/extracts the Cycle 1 bundle on PC, opens it via **Study → Open Pi bundle** (not legacy JSON import), completes all 5 blind checks, and exports the approved config.
5. **Pi Review & Apply:** On a compatible Pi release, James reviews the diff on `http://127.0.0.1:8422`, enters reviewer name, confirms, and verifies the effective config.
6. **Freeze for Cycles 2–4:** Freeze the approved config (`start-cycle 2`) only after James verifies Cycle 1 activation and explicitly approves the validation freeze.
