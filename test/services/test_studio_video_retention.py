import hashlib
import json
import os
from pathlib import Path
import sys
import subprocess

import pytest

from app.services.studio_delivery_tracker import Tracker
from app.services.studio_storage_compact import compact_duplicate
from app.services.studio_video_retention import assert_idle, finalize_videos, retention_plan


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def release(tmp_path, monkeypatch):
    # Destructive lifecycle tests use isolated fixture bytes; exercise the real
    # open-file safeguard separately instead of requiring lsof on CI runners.
    monkeypatch.setattr("app.services.studio_video_retention.assert_idle", lambda paths: None)
    media = tmp_path / "media"
    media.mkdir()
    final = media / "approved.mp4"
    final.write_bytes(b"approved corrected final")
    raw = media / "failed-take.mp4"
    raw.write_bytes(b"earlier generation")
    duplicate = media / "download.mp4"
    duplicate.write_bytes(final.read_bytes())
    tracker = Tracker.create(tmp_path / "tracker", "channel-one")
    tracker.bind_root("media", media)
    tracker.add_release({"release_id": "story.en.v3", "story_id": "story", "title": "Story",
                         "version": "v3", "locale": "en", "quality": "accepted_ai_review",
                         "targets": ["youtube_long", "rumble"], "owner_approval_id": "actual-approval",
                         "master": {"root": "media", "relative_path": final.name},
                         "master_sha256": sha(final)})
    for platform in ["youtube_long", "rumble"]:
        tracker.record({"event_id": "published-" + platform, "release_id": "story.en.v3",
                        "platform": platform, "master_sha256": sha(final),
                        "status": "public_verified", "observed_at": "2026-12-14T10:00:00Z",
                        "url": "https://example.com/watch/" + platform,
                        "evidence": {"kind": "native_library", "note": "Actual native public post",
                                     "public_visibility_observed": True}})
    request = {"release_ids": ["story.en.v3"], "allowed_roots": [str(media)],
               "media": [{"path": str(p), "sha256": sha(p), "bytes": p.stat().st_size,
                          "story_id": "story", "provenance": "generated_video"}
                         for p in [final, raw, duplicate]]}
    auth = {"mode": "keep_approved_finals_after_all_publication", "authorized": True,
            "channel_id": "channel-one", "owner_message_reference": "Owner lifecycle instruction"}
    return tracker, request, auth, tmp_path / "journal.jsonl", final, raw, duplicate


def test_final_is_protected_and_identical_extra_copies_are_removed(release):
    tracker, request, auth, journal, final, raw, duplicate = release
    before = sha(final)
    dry = finalize_videos(tracker, request, auth, journal)
    assert dry["status"] == "dry_run" and dry["deleted_count"] == 0
    assert raw.exists() and duplicate.exists()
    result = finalize_videos(tracker, request, auth, journal, apply=True)
    assert result["status"] == "completed" and result["deleted_count"] == 2
    assert final.exists() and sha(final) == before
    assert not raw.exists() and not duplicate.exists()
    rows = [json.loads(s) for s in journal.read_text().splitlines()]
    assert [r["status"] for r in rows] == ["delete_intent", "deleted", "delete_intent", "deleted", "completed"]
    assert all(r["path"] != str(final) for r in rows if "path" in r)
    # Repeated lifecycle finalization is safe and acknowledges tombstones.
    assert finalize_videos(tracker, request, auth, journal, apply=True)["deleted_count"] == 0


@pytest.mark.parametrize("status", ["processing", "held", "failed", "unknown", "owner_reported", "private"])
def test_latest_incomplete_platform_blocks_deletion(release, status):
    tracker, request, auth, journal, final, raw, duplicate = release
    tracker.record({"event_id": "later-observation", "release_id": "story.en.v3", "platform": "rumble",
                    "status": status, "observed_at": "2026-12-14T11:00:00Z",
                    "evidence": {"kind": "native_library", "note": "Latest state is not complete"}})
    result = finalize_videos(tracker, request, auth, journal, apply=True)
    assert result["status"] == "held" and result["plan"]["missing_publications"]
    assert final.exists() and raw.exists() and duplicate.exists()


def test_authorization_does_not_transfer_to_another_channel(release):
    tracker, request, auth, journal, _, raw, _ = release
    auth["channel_id"] = "another-channel"
    assert finalize_videos(tracker, request, auth, journal, apply=True)["status"] == "held"
    assert raw.exists()


@pytest.mark.parametrize("which", ["final", "candidate"])
def test_changed_bytes_stop_all_deletion(release, which):
    tracker, request, auth, journal, final, raw, duplicate = release
    (final if which == "final" else raw).write_bytes(b"changed after inventory")
    assert finalize_videos(tracker, request, auth, journal, apply=True)["status"] == "held"
    assert raw.exists() and duplicate.exists()


def test_documents_and_unrelated_generated_media_are_not_deleted(release):
    tracker, request, auth, journal, final, raw, _ = release
    document = final.parent / "captions.srt"
    document.write_text("Keep captions")
    request["media"].append({"path": str(document), "sha256": sha(document),
                             "bytes": document.stat().st_size, "story_id": "story",
                             "provenance": "generated_video"})
    assert finalize_videos(tracker, request, auth, journal, apply=True)["status"] == "held"
    assert document.exists() and raw.exists()


def test_symlinked_parent_and_outside_paths_are_rejected(release, tmp_path):
    tracker, request, auth, journal, _, raw, _ = release
    alias = tmp_path / "alias"
    alias.symlink_to(raw.parent, target_is_directory=True)
    request["media"][1]["path"] = str(alias / raw.name)
    assert finalize_videos(tracker, request, auth, journal, apply=True)["status"] == "held"
    request["media"][1]["path"] = str(tmp_path / "outside.mp4")
    Path(request["media"][1]["path"]).write_bytes(raw.read_bytes())
    assert finalize_videos(tracker, request, auth, journal, apply=True)["status"] == "held"
    assert raw.exists()


def test_shared_assets_belonging_to_other_jobs_are_protected(release):
    tracker, request, auth, journal, _, raw, _ = release
    tracker.scan("media", story_id="another-unfinished-story")
    result = finalize_videos(tracker, request, auth, journal, apply=True)
    assert result["deleted_count"] == 0 and raw.exists()


def test_stale_plan_stops_before_deleting(release):
    tracker, request, auth, journal, _, raw, _ = release
    plan = retention_plan(tracker, request)
    request["preserve_paths"] = [str(raw)]
    with pytest.raises(ValueError, match="plan changed"):
        finalize_videos(tracker, request, auth, journal, apply=True, expected_plan=plan["plan_sha256"])
    assert raw.exists()


def test_older_registered_final_requires_explicit_same_story_retirement(release):
    tracker, request, auth, journal, final, raw, _ = release
    previous = {**tracker.catalog["releases"]["story.en.v3"], "release_id": "story.en.v1",
                "version": "v1", "master": {"root": "media", "relative_path": raw.name},
                "master_sha256": sha(raw)}
    tracker.add_release(previous)
    assert str(raw) not in {f["path"] for f in retention_plan(tracker, request)["candidates"]}
    request["superseded_release_ids"] = ["story.en.v1"]
    assert finalize_videos(tracker, request, auth, journal, apply=True)["deleted_count"] == 2
    assert final.exists() and not raw.exists()


def test_legacy_unqualified_final_never_triggers_cleanup(release):
    tracker, request, auth, journal, _, raw, _ = release
    changed = json.loads(tracker.catalog_path.read_text())
    changed["releases"]["story.en.v3"]["quality"] = "legacy_not_current_contract"
    tracker.catalog_path.write_text(json.dumps(changed))
    assert finalize_videos(tracker, request, auth, journal, apply=True)["status"] == "held"
    assert raw.exists()


def test_alternate_final_path_cannot_bypass_protection(release):
    tracker, request, auth, journal, final, raw, _ = release
    request["media"][0]["path"] = str(final.parent / ".." / final.parent.name / final.name)
    alias = final.parent / "final-hardlink.mp4"
    os.link(final, alias)
    request["media"].append({**request["media"][0], "path": str(alias)})
    result = finalize_videos(tracker, request, auth, journal, apply=True)
    assert result["status"] == "completed" and result["deleted_count"] == 2
    assert final.exists() and alias.exists() and not raw.exists()


def test_partial_failure_is_durable_and_can_resume(release, monkeypatch):
    tracker, request, auth, journal, final, raw, duplicate = release
    request["media"][1]["path"] = str(raw.parent / ".." / raw.parent.name / raw.name)
    original = Path.unlink

    def fail_one(path, *args, **kwargs):
        if path == duplicate:
            raise OSError("simulated filesystem failure")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_one)
        with pytest.raises(OSError, match="simulated"):
            finalize_videos(tracker, request, auth, journal, apply=True)
    assert final.exists() and not raw.exists() and duplicate.exists()
    result = finalize_videos(tracker, request, auth, journal, apply=True)
    assert result["deleted_count"] == 1 and final.exists() and not duplicate.exists()


def test_receipt_runs_configured_gate_and_preserves_receipt_on_cleanup_failure(release, monkeypatch):
    tracker, request, auth, journal, final, raw, _ = release
    request_path = tracker.root / "request.json"
    request_path.write_text(json.dumps(request))
    config = {"enabled": True, "authorization": auth, "jobs": [{
        "request": str(request_path), "journal": str(journal),
        "output": str(tracker.root / "cleanup-result.json")}]}
    (tracker.root / "retention.local.json").write_text(json.dumps(config))
    event = {"event_id": "hook-receipt", "release_id": "story.en.v3", "platform": "rumble",
             "master_sha256": sha(final), "status": "public_verified",
             "observed_at": "2026-12-14T12:00:00Z", "url": "https://example.com/watch/rumble",
             "evidence": {"kind": "native_public_player", "note": "Public playback observed",
                          "public_visibility_observed": True}}
    with monkeypatch.context() as patch:
        patch.setattr("app.services.studio_video_retention.assert_idle",
                      lambda paths: (_ for _ in ()).throw(RuntimeError("file busy")))
        with pytest.raises(RuntimeError, match="receipt saved"):
            tracker.record(event)
    assert tracker.events()[-1]["event_id"] == event["event_id"] and raw.exists()
    assert json.loads((tracker.root / "retention-last-run.json").read_text())["status"] == "failed"
    # Reconcile the already recorded receipt; idempotency does not duplicate it.
    tracker.record(event)
    assert not raw.exists() and final.exists()
    assert len([e for e in tracker.events() if e["event_id"] == event["event_id"]]) == 1


def test_open_file_inspection_fails_closed(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(RuntimeError, match="unavailable"):
        assert_idle(["/a/video.mp4"])


@pytest.mark.skipif(sys.platform != "darwin", reason="lsof integration requires macOS")
def test_active_video_is_not_removed(tmp_path):
    video = tmp_path / "open.mp4"
    video.write_bytes(b"a video being used")
    with video.open("rb"):
        with pytest.raises(RuntimeError, match="open"):
            assert_idle([video])
    assert video.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS integration requires macOS")
def test_apfs_clone_preserves_paths_metadata_and_independent_writes(tmp_path):
    source, duplicate = tmp_path / "one.mp4", tmp_path / "two.mp4"
    source.write_bytes(b"video" * 100000)
    duplicate.write_bytes(source.read_bytes())
    duplicate.chmod(0o640)
    subprocess.run(["/usr/bin/xattr", "-w", "com.example.retention-test",
                    "keep this attribute", str(duplicate)], check=True)
    before = duplicate.stat()
    result = compact_duplicate(source, duplicate, sha(source), [tmp_path])
    assert result["content_unchanged"] and not result["hard_link"]
    assert duplicate.stat().st_mtime_ns == before.st_mtime_ns
    assert duplicate.stat().st_mode == before.st_mode
    assert subprocess.check_output(["/usr/bin/xattr", "-p", "com.example.retention-test",
                                    str(duplicate)]).strip() == b"keep this attribute"
    assert source.stat().st_ino != duplicate.stat().st_ino
    duplicate.write_bytes(b"independent edit")
    assert source.read_bytes() == b"video" * 100000


def test_compaction_never_uses_copy_fallback_on_other_systems(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(OSError, match="requires macOS"):
        compact_duplicate(tmp_path / "one.mp4", tmp_path / "two.mp4", "a" * 64, [tmp_path])
