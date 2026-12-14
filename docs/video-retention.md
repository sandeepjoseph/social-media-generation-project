# Keep approved finals after publication

`studio_video_retention` implements an opt-in local lifecycle. Keep one canonical
approved corrected master **per edition, language and required delivery variant**.
Only after every intended platform has current, exact-master `public_verified`
evidence may it remove inventoried drafts, retakes, review exports, intermediates
and extra video copies. A title or filename containing “final” proves nothing.

This module makes no uploads and never supplies missing publication evidence.
It does not reduce acting, lip-sync, complete-film, rights or quality gates.

## Operator contract

1. Qualify and register the corrected release, its canonical master hash and real
   owner approval. Keep its intended platform list complete; a one-platform
   derivative cannot authorize whole-story cleanup.
2. Prepare a private request listing every generated video path, size, SHA256 and
   story provenance across the working folder, dated Social archive and matched
   Downloads copies. Include only positively attributed generated videos. Never
   scan or delete unrelated personal videos, browser profiles or provider caches.
3. Record a real owner authorization for this channel, as shown below. The owner
   may authorize this lifecycle once; a new channel needs its own authorization.
4. Run the dry run, review its final/candidate paths, and configure the tracker
   receipt hook. Update the inventory if new exports are produced. Missing files,
   changed bytes, unverified targets and active file use hold cleanup.
5. Keep the request, plan, journal, scripts, captions, review and publication
   evidence in the private repository. Keep media outside Git. Deleted paths stay
   historical inventory entries; tombstones establish their intentional removal.

No directories are recursively removed. Images, music, voice audio, captions,
configuration and documents are preserved. Unlisted/private, owner-reported,
submitted, processing, legacy unbound or missing posts are insufficient. The
latest failed observation supersedes an earlier successful one.

## Private request and authorization

```json
{
  "release_ids": ["weaver.en.v3"],
  "allowed_roots": ["/media/weaver", "/media/Social", "/home/owner/Downloads"],
  "preserve_paths": ["/media/weaver/still-needed-reference.mp4"],
  "superseded_release_ids": [],
  "media": [
    {"path": "/media/weaver/retake.mp4", "bytes": 12345,
     "sha256": "<actual 64-character SHA256>", "story_id": "weaver",
     "provenance": "generated_video"}
  ]
}
```

The selected canonical master is always protected. Other registered masters and
cross-story or unattributed tracker assets are protected. Final protection checks
both resolved paths and file identity, including alternate path spellings; hard
links and repeated path aliases are conservatively kept. To retire a registered
older master, explicitly list its release in `superseded_release_ids`; it must
belong to the same story and locale as a selected final. Never retire a release
or asset still needed by an active job. Keep explicit preserve paths for reusable
video assets. There is no automatic “largest version number” selection.

```json
{
  "mode": "keep_approved_finals_after_all_publication",
  "authorized": true,
  "channel_id": "my-channel",
  "owner_message_reference": "Reference to the actual owner's lifecycle instruction"
}
```

Authorization is separate from portable creative preferences. Fresh channel
setup whitelists retention rules and resets destructive permission. It copies no
old consent, cleanup jobs, paths, publication approvals or media.

```sh
python -m app.services.studio_video_retention \
  --tracker /private/channel/delivery-tracker \
  --request /private/channel/retention/request.json \
  --authorization /private/channel/retention/authorization.json \
  --journal /private/channel/retention/deletions.jsonl \
  --output /private/channel/retention/result.json
```

Default is dry run. `--apply` executes only when all gates and channel consent
pass. An optional `--expected-plan <plan_sha256>` rejects plan drift. Each file
has a durable delete intent and deleted tombstone; retry resumes completed
tombstones without repeating deletions. If a crash leaves an intent without a
tombstone and the path is missing, reconcile it explicitly; never assume success.

## Publication receipt hook

Place this **local, Git-ignored** `retention.local.json` in the tracker directory:

```json
{
  "enabled": true,
  "authorization": {
    "mode": "keep_approved_finals_after_all_publication",
    "authorized": true,
    "channel_id": "my-channel",
    "owner_message_reference": "Actual owner instruction"
  },
  "jobs": [{
    "request": "/private/channel/retention/request.json",
    "journal": "/private/channel/retention/deletions.jsonl",
    "output": "/private/channel/retention/result.json"
  }]
}
```

Every `Tracker.record()` (including the CLI `record`) saves the publication
receipt, then checks matching configured requests. The final qualifying receipt
can trigger cleanup. A failed cleanup raises an explicit error **after** saving
the receipt; `retention-last-run.json` retains the outcome. Reconcile that receipt
instead of reposting the video. Without enabled configuration nothing is deleted.
This is a synchronous hook, not a background watcher. Operators must record real
platform observations through this tracker and surface any blocker in chat.

Rebind roots and local hook paths when moving laptops. Coordinate media writers
at an idle boundary. The deleter checks open files using `lsof` and fails closed
where inspection is unavailable (including an unconfigured Windows environment).
Hash and identity checks stop changed files; they do not replace exclusive media
ownership against uncooperative concurrent writers. No provider-side generations
or cloud files are deleted.

## Optional duplicate storage compaction

`studio_storage_compact.compact_duplicate(source, duplicate, sha256, roots)` is a
separate macOS/APFS operation. It shares identical data using `clonefile`
copy-on-write, while retaining both independent file paths, bytes and metadata.
It never uses hard links or re-encodes a video. Callers must establish generated
provenance and exclude open files. Unsupported volumes, symlinks, hard links,
changed files or metadata mismatch hold the operation; there is no copy fallback.
It can reduce redundant allocation while unfinished projects retain all versions.
Logical shared bytes are not guaranteed physical savings: snapshots and other
disk activity affect measured free space. This is not a media backup.
