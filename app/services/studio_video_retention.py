"""Final-only video retention, gated by exact finals and current publication proof.

Requests, authorization, plans and journals are private operator files. No filename
or version-number heuristic can designate an approved final. No background task
or browser automation is installed by this module.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess

from app.services.studio_delivery_tracker import Tracker, atomic, digest, locked

VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUTHORIZATION_MODE = "keep_approved_finals_after_all_publication"


def assert_idle(paths):
    """Fail closed if open-file inspection is unavailable or a writer is active."""
    command = shutil.which("lsof")
    if not command:
        raise RuntimeError("Open-file inspection unavailable; retention held")
    paths = sorted(set(map(str, paths)))
    for start in range(0, len(paths), 100):
        result = subprocess.run([command, "-nP", "-F", "n", "--", *paths[start:start + 100]],
                                capture_output=True, text=True, timeout=30)
        if result.returncode not in (0, 1) or result.stderr.strip():
            raise RuntimeError("Open-file inspection failed; retention held")
        if result.returncode == 0 or result.stdout.strip():
            raise RuntimeError("A retained or candidate video is open; retention held")


def identity(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def safe_file(raw, roots):
    """Reject directories, symlinks (including parents) and out-of-scope paths."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("absolute_path_required")
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError("symlink_not_allowed")
    path = path.resolve(strict=True)
    if not any(path.is_relative_to(root) for root in roots):
        raise ValueError("outside_allowed_roots")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("regular_file_required")
    return path


def _removed(journal, request_sha256):
    if not journal or not Path(journal).exists():
        return set()
    rows = [json.loads(line) for line in Path(journal).read_text().splitlines() if line]
    return {(r["path"], r["sha256"]) for r in rows
            if r.get("request_sha256") == request_sha256 and r.get("status") == "deleted"}


def retention_plan(tracker, request, *, journal=None):
    """Read current tracker state; hold unless every selected edition is complete.

    One existing canonical master per explicit release/locale/variant is kept.
    All other registered master paths and cross-story assets are protected too.
    Only explicitly inventoried, hash-bound generated videos can be removed.
    """
    tracker._reload()
    roots = [Path(p).expanduser().resolve(strict=True) for p in request["allowed_roots"]]
    if not roots or any(not p.is_dir() for p in roots):
        raise ValueError("Explicit existing media roots are required")
    selected = sorted(set(request["release_ids"]))
    if not selected:
        raise ValueError("Explicit final release IDs are required")
    reports = {r["release_id"]: r for r in tracker.report()["releases"]}
    releases = tracker.catalog["releases"]
    request_sha = identity(request)
    removed = _removed(journal, request_sha)
    issues, missing, kept, candidates, skipped = [], [], [], [], []
    protected = {str(Path(p).expanduser().absolute())
                 for p in request.get("preserve_paths", [])}
    stories = {releases[r]["story_id"] for r in selected}
    retired = set(request.get("superseded_release_ids", []))
    for rid in retired:
        old = releases.get(rid, {})
        if rid in selected or not any(
                old.get("story_id") == releases[current]["story_id"]
                and old.get("locale") == releases[current].get("locale")
                for current in selected):
            issues.append({"release_id": rid, "issue": "invalid_superseded_release"})
    required = {p for r in releases.values() if r["story_id"] in stories for p in r["targets"]}
    covered = {p for rid in selected for p in releases[rid]["targets"]}
    if not required.issubset(covered):
        issues.append({"issue": "whole_story_platform_coverage_required",
                       "uncovered_platforms": sorted(required - covered)})
    # A final belonging to another release must never be a cleanup candidate.
    for rid, release in releases.items():
        if release.get("master") and rid not in retired:
            protected.add(str(tracker.resolve(release["master"])))
    for rid in selected:
        release, row = releases[rid], reports[rid]
        if release.get("quality") != "accepted_ai_review" or not release.get("owner_approval_id"):
            issues.append({"release_id": rid, "issue": "qualified_approved_final_required"})
        for platform, observation in row["platforms"].items():
            if (observation.get("status") != "public_verified"
                    or observation.get("master_sha256") != release.get("master_sha256")):
                missing.append({"release_id": rid, "platform": platform,
                                "status": observation.get("status")})
        try:
            final = safe_file(tracker.resolve(release["master"]), roots)
            if digest(final) != release["master_sha256"]:
                raise ValueError("final_hash_mismatch")
            kept.append({"release_id": rid, "path": str(final),
                         "sha256": release["master_sha256"], "bytes": final.stat().st_size})
        except (KeyError, OSError, ValueError) as exc:
            issues.append({"release_id": rid, "issue": str(exc)})
    shared_hashes = {f["sha256"] for f in tracker.catalog["files"].values()
                     if f.get("story_id") not in stories}
    protected_inodes = set()
    for raw in protected:
        try:
            info = Path(raw).stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("preserve_paths_require_regular_files")
            protected_inodes.add((info.st_dev, info.st_ino))
        except FileNotFoundError:
            continue  # Historical masters may already be unavailable locally.
        except (OSError, ValueError) as exc:
            issues.append({"path": raw, "issue": str(exc)})
    seen = set()
    candidate_inodes = set()
    for item in request["media"]:
        raw = str(Path(item["path"]).expanduser().resolve())
        if raw in seen:
            continue
        seen.add(raw)
        if raw in protected:
            skipped.append({"path": raw, "reason": "registered_final_or_explicit_preserve"})
            continue
        if item.get("sha256") in shared_hashes:
            skipped.append({"path": raw, "reason": "shared_or_unattributed_tracker_asset"})
            continue
        if (item.get("provenance") != "generated_video"
                or item.get("story_id") not in stories
                or Path(raw).suffix.lower() not in VIDEO_SUFFIXES):
            issues.append({"path": raw, "issue": "generated_video_provenance_required"})
            continue
        if (raw, item.get("sha256")) in removed and not Path(raw).exists():
            skipped.append({"path": raw, "reason": "already_removed_with_tombstone"})
            continue
        try:
            path = safe_file(item["path"], roots)
            info = path.stat()
            inode = (info.st_dev, info.st_ino)
            if str(path) in protected or inode in protected_inodes:
                skipped.append({"path": raw, "reason": "registered_final_or_explicit_preserve"})
                continue
            if info.st_nlink != 1 or inode in candidate_inodes:
                skipped.append({"path": raw, "reason": "hard_link_or_duplicate_path_alias"})
                continue
            if info.st_size != item["bytes"] or digest(path) != item["sha256"]:
                raise ValueError("candidate_changed")
            candidate_inodes.add(inode)
            candidates.append({"path": str(path), "sha256": item["sha256"],
                               "bytes": info.st_size, "device": info.st_dev,
                               "inode": info.st_ino, "mtime_ns": info.st_mtime_ns,
                               "ctime_ns": info.st_ctime_ns})
        except (KeyError, OSError, ValueError) as exc:
            issues.append({"path": raw, "issue": str(exc)})
    plan = {"schema_version": 1, "request_sha256": request_sha,
            "channel_id": tracker.catalog["channel_id"], "release_ids": selected,
            "tracker_state_sha256": identity({"catalog": tracker.catalog,
                "last_event": (tracker.events() or [{}])[-1].get("event_sha256")}),
            "kept_finals": kept, "candidates": candidates, "skipped": skipped,
            "missing_publications": missing, "issues": issues,
            "logical_bytes_removable": sum(f["bytes"] for f in candidates),
            "ready": not issues and not missing and len(kept) == len(selected),
            "preserved": ["images", "music", "voices", "captions", "scripts",
                          "configuration", "reviews", "publication_evidence", "code"]}
    plan["plan_sha256"] = identity(plan)
    return plan


def finalize_videos(tracker, request, authorization, journal, *, apply=False, expected_plan=None):
    """Mandatory post-publication step; default is a non-destructive dry run.

    The owner may authorize this channel-scoped lifecycle once. Each execution
    still checks fresh publication state and all final/candidate bytes. A durable
    write-ahead journal preserves partial progress; no directories are removed.
    """
    journal = Path(journal).expanduser().absolute()
    if (journal.suffix != ".jsonl" or any(p.is_symlink() for p in (journal, *journal.parents))
            or (journal.exists() and not journal.is_file())):
        raise ValueError("A regular, non-symlink JSONL journal is required")
    journal.parent.mkdir(parents=True, exist_ok=True)
    with locked(tracker.root):
        plan = retention_plan(tracker, request, journal=journal)
        if expected_plan and plan["plan_sha256"] != expected_plan:
            raise ValueError("Retention plan changed; inspect the fresh plan")
        allowed = (authorization.get("mode") == AUTHORIZATION_MODE
                   and authorization.get("authorized") is True
                   and authorization.get("channel_id") == plan["channel_id"]
                   and str(authorization.get("owner_message_reference", "")).strip())
        if not apply or not plan["ready"] or not allowed:
            return {"status": "dry_run" if not apply else "held", "deleted_count": 0,
                    "authorization_matches": bool(allowed), "plan": plan}
        removed_bytes, deleted = 0, []
        # Re-read every candidate before any deletion; reject a stale inventory.
        for item in plan["candidates"]:
            path = Path(item["path"])
            if digest(path) != item["sha256"]:
                raise ValueError("Candidate changed after planning")
        assert_idle([f["path"] for f in [*plan["kept_finals"], *plan["candidates"]]])
        with journal.open("a", encoding="utf-8") as log:
            os.chmod(journal, 0o600)

            def record(row):
                log.write(json.dumps({"request_sha256": plan["request_sha256"],
                                      "plan_sha256": plan["plan_sha256"], **row}, sort_keys=True) + "\n")
                log.flush()
                os.fsync(log.fileno())

            for item in plan["candidates"]:
                path = safe_file(item["path"], [Path(p).resolve() for p in request["allowed_roots"]])
                info = path.stat()
                if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                        item["device"], item["inode"], item["bytes"], item["mtime_ns"], item["ctime_ns"]):
                    raise ValueError("Candidate changed before deletion")
                for final in plan["kept_finals"]:
                    if digest(Path(final["path"])) != final["sha256"]:
                        raise ValueError("Approved final changed; cleanup stopped")
                actual_hash = digest(path)
                after = path.stat()
                if actual_hash != item["sha256"] or (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns):
                    raise ValueError("Candidate changed before deletion")
                record({"status": "delete_intent", **item})
                path.unlink()
                record({"status": "deleted", **item})
                deleted.append(item)
                removed_bytes += item["bytes"]
            record({"status": "completed", "deleted_count": len(deleted),
                    "logical_bytes_removed": removed_bytes, "kept_finals": plan["kept_finals"]})
        return {"status": "completed", "deleted_count": len(deleted),
                "logical_bytes_removed": removed_bytes, "kept_finals": plan["kept_finals"],
                "journal": str(journal), "plan_sha256": plan["plan_sha256"]}


def run_configured_retention(tracker, *, release_id=None):
    """Publication receipt hook. No local opt-in configuration means no action.

    This is synchronous, not a scheduled daemon. Configuration uses local paths
    and must be rebound on another laptop. Persist each outcome for the operator;
    an exception is raised after the original publication receipt is durable.
    """
    config_path = tracker.root / "retention.local.json"
    if not config_path.exists():
        return []
    if config_path.is_symlink():
        raise ValueError("Retention configuration cannot be a symlink")
    config = json.loads(config_path.read_text())
    if config.get("enabled") is not True:
        return []
    outcomes = []
    try:
        for job in config.get("jobs", []):
            request = json.loads(Path(job["request"]).expanduser().read_text())
            if release_id and release_id not in request["release_ids"]:
                continue
            result = finalize_videos(tracker, request, config.get("authorization", {}),
                                     job["journal"], apply=True)
            atomic(Path(job["output"]).expanduser(), result)
            outcomes.append({"output": job["output"], "status": result["status"],
                             "deleted_count": result["deleted_count"]})
        atomic(tracker.root / "retention-last-run.json", {"results": outcomes})
    except Exception as exc:
        atomic(tracker.root / "retention-last-run.json", {
            "status": "failed", "results": outcomes, "error": str(exc),
            "publication_receipt_preserved": True})
        raise RuntimeError("Publication receipt saved; retention failed. Inspect retention-last-run.json") from exc
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracker", required=True, type=Path)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--authorization", required=True, type=Path)
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-plan")
    args = parser.parse_args()
    result = finalize_videos(Tracker(args.tracker), json.loads(args.request.read_text()),
                            json.loads(args.authorization.read_text()), args.journal,
                            apply=args.apply, expected_plan=args.expected_plan)
    atomic(args.output, result)
    print(json.dumps({"status": result["status"], "deleted_count": result["deleted_count"],
                      "output": str(args.output)}))
    if args.apply and result["status"] == "held":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
