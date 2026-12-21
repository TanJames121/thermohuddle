"""CLI entrypoint for ThermoHuddle 40-day Research Archive, Drive Sync, Timelapses & Inbox.

Usage (from repo root):
  python3 tools/research_archive.py --archive-dir ~/th-archive init --study-id ThermoHuddle_Thesis_2027
  python3 tools/research_archive.py --archive-dir ~/th-archive tick
  python3 tools/research_archive.py --archive-dir ~/th-archive bundle-c1
  python3 tools/research_archive.py --archive-dir ~/th-archive poll-inbox
  python3 tools/research_archive.py --archive-dir ~/th-archive release-c1 --batch-sha <64-hex> --by james
  python3 tools/research_archive.py --archive-dir ~/th-archive status
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
PIPELINE_DIR = REPO_ROOT / "pipeline"
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

import archive_core as ra


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ThermoHuddle 40-day Research Archive CLI")
    p.add_argument(
        "--archive-dir",
        type=Path,
        default=ra.DEFAULT_ARCHIVE_DIR,
        help=f"Private archive state directory outside webroot (default: {ra.DEFAULT_ARCHIVE_DIR})",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Create default archive_config.json (offline dry-run by default)")
    p_init.add_argument("--study-id", default="ThermoHuddle_Thesis_2027")
    p_init.add_argument("--remote-root", default="", help="rclone remote root e.g. gdrive:ThermoHuddle (empty = offline dry-run)")
    p_init.add_argument("--overwrite", action="store_true")

    sub.add_parser("setup-drive", help="Create the labeled folder hierarchy on Google Drive")

    p_tick = sub.add_parser("tick", help="Run one full ingest -> timelapse -> report -> sync -> retention -> inbox tick")
    p_tick.add_argument(
        "--execute-delete",
        action="store_true",
        help="Execute deletion for eligible items (still requires cleanup_enabled=true in config + all safety gates)",
    )

    p_b1 = sub.add_parser("bundle-c1", help="Build and queue the immutable Cycle 1 review bundle + ZIP")
    p_b1.add_argument("--out-dir", type=Path, default=None)

    sub.add_parser("poll-inbox", help="Poll Drive 03_Calibration/02_Return_Inbox and stage valid v3 JSON")

    p_rel = sub.add_parser("release-c1", help="Explicitly release Cycle 1 media for cleanup after verified review")
    p_rel.add_argument("--batch-sha", required=True)
    p_rel.add_argument("--by", required=True)

    sub.add_parser("status", help="Write and print current archive status JSON")
    sub.add_parser("verify-second-backup", help="Verify verified Drive items against second_backup_root")
    return p


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    archive_dir = Path(args.archive_dir).expanduser()

    if args.cmd == "init":
        cfg_path = archive_dir / "archive_config.json"
        if cfg_path.exists() and not args.overwrite:
            print(json.dumps({"ok": True, "already_exists": True, "config_path": str(cfg_path)}, indent=2))
            return 0
        cfg = ra.default_config_template(study_id=args.study_id)
        cfg["remote_root"] = args.remote_root
        archive = ra.ResearchArchive(archive_dir, config=cfg)
        st = archive.write_status_snapshot()
        print(json.dumps({"ok": True, "config_path": str(archive.config_path), "status": st}, indent=2))
        return 0

    archive = ra.ResearchArchive(archive_dir)

    if args.cmd == "setup-drive":
        res = archive.ensure_remote_structure()
    elif args.cmd == "tick":
        res = archive.run_tick(execute_delete=bool(args.execute_delete))
    elif args.cmd == "bundle-c1":
        res = archive.build_cycle1_bundle(out_dir=args.out_dir)
    elif args.cmd == "poll-inbox":
        res = archive.poll_return_inbox()
        archive.write_status_snapshot()
    elif args.cmd == "release-c1":
        res = archive.release_cycle1_for_cleanup(batch_sha256=args.batch_sha, by=args.by)
        archive.write_status_snapshot()
    elif args.cmd == "verify-second-backup":
        res = archive.verify_second_backup()
        archive.write_status_snapshot()
    elif args.cmd == "status":
        res = archive.write_status_snapshot()
    else:
        raise ValueError(f"unknown command: {args.cmd}")

    print(json.dumps(res, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
