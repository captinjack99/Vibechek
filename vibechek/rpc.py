"""JSON-RPC server for the desktop sidecar.

The Tauri shell spawns `vibechek rpc` as a child process and communicates with
it via line-delimited JSON-RPC 2.0 over stdin/stdout. Long-running operations
emit `progress` notifications during execution.

Protocol (one JSON object per line):

    Request:       {"jsonrpc":"2.0","id":1,"method":"dedupe","params":{"path":"..."}}
    Response:      {"jsonrpc":"2.0","id":1,"result":{...}}
    Error:         {"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"..."}}
    Notification:  {"jsonrpc":"2.0","method":"progress","params":{"current":50,"total":100,"message":"..."}}

Long-op requests MAY carry a client-generated `op_id` string in params. It is
stripped before the handler runs and echoed back — together with the op's
`kind` — on every `progress` / `track_analyzed` notification emitted while the
op runs, so the GUI can attribute events on the shared notification stream to
the exact operation instance that produced them. Both fields are omitted when
unknown (CLI / legacy clients), which consumers must treat as "match anything".

stdout is reserved for protocol traffic only. All logging goes to stderr.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from vibechek import __version__, cancellation
from vibechek.config import (
    AnalysisConfig,
    DuplicateConfig,
    OrganizationConfig,
    TaggingConfig,
    VibechekConfig,
    engine_venv_subdir,
)
from vibechek.errors import UserFacingError
from vibechek.utils import private_stdin

log = logging.getLogger(__name__)

# How many requests can be processed in parallel. Long ops are still gated
# by the cancellation singleton (one at a time), but quick reads (config,
# system_info, preflight) can interleave so the GUI stays responsive.
_DISPATCH_WORKERS = 8

# Held while we check-and-reserve the cancellation singleton — see _dispatch.
# Without this, two cancellable RPCs landing on the thread pool simultaneously
# both pass the `is current_kind() None` check, both call `begin(kind)`, and
# the second clobbers the first's `_current_kind` entry.
_LONG_OP_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Write-path parameter validation
# ---------------------------------------------------------------------------
#
# The CLI clamps numeric inputs via click's FloatRange/IntRange; the RPC
# boundary historically did not, so a GUI bug or a hand-crafted request could
# push out-of-range values straight into the tagger/analyzer. A `0.0` (or
# negative) confidence threshold over-tags the WHOLE library; an inverted vocal
# band misclassifies every track; a negative worker/skip count goes downstream
# undefined; an `id3_text_encoding` outside {0,1,2,3} writes a corrupt encoding
# byte into MP3 frames (or raises per-file). These tiny helpers re-establish the
# same guarantees the CLI already gives, at the RPC seam.

class InvalidParams(ValueError):
    """A genuine caller parameter problem — maps to JSON-RPC INVALID_PARAMS.

    Subclasses ValueError so the many existing `raise ValueError`/`pytest.raises(
    ValueError)` call sites and tests keep working, but it lets the dispatch seam
    tell an EXPLICIT "you sent bad params" from a plain ValueError that bubbled
    up out of deep library code (e.g. a truncated tag-backup JSON that tagger
    raises ValueError for). The latter is an INTERNAL fault, not a caller error;
    labeling it "Invalid params" misdirects the user and support triage. rpc's
    own param validation raises THIS; unmarked ValueErrors get INTERNAL_ERROR.
    """


# Encodings mutagen's ID3 frame constructors accept: 0=ISO-8859-1, 1=UTF-16,
# 2=UTF-16BE, 3=UTF-8. Anything else is corrupt; fall back to UTF-8 (3).
_VALID_ID3_ENCODINGS = frozenset({0, 1, 2, 3})

# Distro names we'll let through to the elevated PowerShell installer. Matches
# the WSL-side allowlist; validated centrally here so a malicious/garbled
# `distro` can't escape the literal and run arbitrary PowerShell behind UAC.
import re as _re

_DISTRO_RE = _re.compile(r"^[A-Za-z0-9._-]+$")


def _clamp01(value: Any, default: float) -> float:
    """Coerce `value` to a float in [0, 1]; fall back to `default` on garbage."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return min(1.0, max(0.0, v))


def _nonneg_int(value: Any, default: int = 0) -> int:
    """Coerce `value` to an int >= 0; fall back to `default` on garbage."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return v if v >= 0 else 0


def _valid_id3_encoding(value: Any, default: int = 3) -> int:
    """Return `value` if it's a valid ID3 text encoding {0,1,2,3}, else `default`."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return v if v in _VALID_ID3_ENCODINGS else default


def _validate_distro(value: Any, default: str = "Ubuntu-24.04") -> str:
    """Validate a WSL distro name against the safe charset.

    Raises ValueError (→ INVALID_PARAMS at the dispatch seam) on anything that
    could break out of the PowerShell command string. An empty/None value falls
    back to the default distro.
    """
    if value is None or value == "":
        return default
    s = str(value)
    if not _DISTRO_RE.match(s):
        raise InvalidParams(
            f"Invalid distro name {s!r}: must match {_DISTRO_RE.pattern}"
        )
    return s


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------

# Single shared writer. Concurrent handler threads write through this; the
# lock guarantees each JSON line lands atomically on stdout.
class _StdoutWriter:
    def __init__(self, stream):
        self.stream = stream
        self.lock = threading.Lock()

    def write(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, default=_json_default) + "\n"
        with self.lock:
            self.stream.write(line)
            self.stream.flush()


# Bootstrapped on serve(); used by all the helpers below.
_writer: _StdoutWriter | None = None


def _write_message(msg: dict[str, Any]) -> None:
    """Write a single JSON-RPC message to stdout, flushed immediately."""
    if _writer is not None:
        _writer.write(msg)
    else:
        # Fallback for tests that import these helpers without calling serve()
        sys.stdout.write(json.dumps(msg, default=_json_default) + "\n")
        sys.stdout.flush()


def _json_default(o: Any) -> Any:
    """Make Path, dataclass, and Enum values JSON-serializable."""
    if isinstance(o, Path):
        return str(o)
    if is_dataclass(o):
        return asdict(o)
    if hasattr(o, "value"):  # IntEnum / StrEnum
        return o.value
    raise TypeError(f"{type(o).__name__} is not JSON serializable")


# Throttle state for _emit_progress. Long ops (analyze) can emit thousands of
# notifications per second; if the Tauri stdout reader falls behind (frontend
# unfocused / OS context switch), the pipe buffer fills and
# `_StdoutWriter.write` blocks the worker thread, stalling the whole analyze.
_LAST_PROGRESS_TIME = 0.0
_PROGRESS_MIN_INTERVAL_SEC = 0.05  # 20/sec cap
_PROGRESS_LOCK = threading.Lock()


def _reset_progress_throttle() -> None:
    """Clear the throttle clock so the first tick of a new long op always lands.

    `_LAST_PROGRESS_TIME` is module-global and shared across ops; without a
    reset, a long op that starts within 50 ms of the previous op's last tick has
    its own first progress frame swallowed by the rate limiter (cosmetic, but it
    makes back-to-back ops look momentarily stalled). Called once when a
    cancellable long op is reserved.
    """
    global _LAST_PROGRESS_TIME
    with _PROGRESS_LOCK:
        _LAST_PROGRESS_TIME = 0.0


def _emit_progress(current: int, total: int, message: str = "") -> None:
    """Send a progress notification, throttled to ~20/sec.

    The final tick (current == total) is always allowed through even if
    rate-limited, so the UI sees completion.
    """
    import time as _time
    global _LAST_PROGRESS_TIME
    now = _time.monotonic()
    is_final = total > 0 and current >= total
    with _PROGRESS_LOCK:
        if not is_final and (now - _LAST_PROGRESS_TIME) < _PROGRESS_MIN_INTERVAL_SEC:
            return  # rate-limited
        _LAST_PROGRESS_TIME = now

    params: dict[str, Any] = {"current": current, "total": total, "message": message}
    kind, op_id = cancellation.current_op()
    if kind is not None:
        params["kind"] = kind
    if op_id is not None:
        params["op_id"] = op_id
    _write_message({"jsonrpc": "2.0", "method": "progress", "params": params})


def _emit_track_analyzed(record: dict, current: int, total: int) -> None:
    """Stream a single track's ML record to the GUI as it completes.

    The frontend's LibraryBrowser subscribes to `sidecar:track_analyzed`
    events and merges incoming records into `useLibraryStore.tracks` in
    real time, so the user sees their library populate live instead of
    waiting for the whole analyze batch to finish. We deliberately do NOT
    rate-limit this — the per-track stream is naturally bounded (workers *
    track-rate ≈ a few events / sec on typical hardware), and each event
    is a unique record we'd lose to a "drop one per N" throttle. Progress
    bars stay throttled via _emit_progress; this channel is purely additive.
    """
    params: dict[str, Any] = {"current": current, "total": total, "track": record}
    kind, op_id = cancellation.current_op()
    if kind is not None:
        params["kind"] = kind
    if op_id is not None:
        params["op_id"] = op_id
    _write_message({"jsonrpc": "2.0", "method": "track_analyzed", "params": params})


def _ok(req_id: Any, result: Any) -> None:
    _write_message({"jsonrpc": "2.0", "id": req_id, "result": result})


def _err(req_id: Any, code: int, message: str, data: Any = None) -> None:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    _write_message({"jsonrpc": "2.0", "id": req_id, "error": error})


# ---------------------------------------------------------------------------
# Method handlers
# ---------------------------------------------------------------------------


def _ping(_params: dict) -> dict:
    return {"pong": True, "version": __version__}


def _version(_params: dict) -> dict:
    return {"version": __version__}


def _scan_directory(params: dict) -> dict:
    """List audio files under params['path']. No ML.

    Result: {count, files: [{path, filename, extension, size_mb, error?}]}.
    `error` is OPTIONAL and present only on an entry we could not stat (the
    file vanished mid-scan, or is unreadable) — `size_mb` is 0.0 there and the
    entry is still listed rather than dropped. Consumers must treat it the way
    the generated ScanDirectoryResult type does: absent on the happy path.
    """
    from vibechek.utils import find_audio_files

    path = Path(params["path"])
    recursive = bool(params.get("recursive", True))
    files = find_audio_files(path, recursive=recursive)
    entries: list[dict] = []
    for p in files:
        entry = {
            "path": str(p),
            "filename": p.name,
            "extension": p.suffix.lower(),
            "size_mb": 0.0,
        }
        try:
            entry["size_mb"] = round(p.stat().st_size / (1024 * 1024), 2)
        except OSError as e:
            # find_audio_files hardens the WALK against one unreadable entry so
            # a single broken file can't abort a 12k-track scan; an unguarded
            # stat here undid that. The whole walk finishes before this pass
            # runs, so a sync client / DJ app deleting a file in that window
            # raised FileNotFoundError, which _dispatch reports as
            # INVALID_PARAMS — i.e. "the folder you picked is missing". Degrade
            # the one file the way _scan_only already does, loudly.
            log.warning("Could not stat %s during scan: %s", p, e)
            entry["error"] = str(e)
        entries.append(entry)
    return {"count": len(entries), "files": entries}


def _scan_only(params: dict) -> dict:
    """Lightweight library load: returns TrackAnalysis-shaped records with
    filename-parsed hints + existing tags, but no ML analysis.

    Lets the user see + browse their library instantly without waiting for
    the full ML run. They can analyze later — or never, and just use Vibechek
    for dedupe / organize / tag-backup workflows.
    """
    from dataclasses import asdict

    from vibechek.analyzer import analyze_track
    from vibechek.utils import find_audio_files

    path = Path(params["path"])
    recursive = bool(params.get("recursive", True))
    files = find_audio_files(path, recursive=recursive)
    total = len(files)
    tracks: list[dict] = []
    for i, fp in enumerate(files):
        # Registered cancellable ("analyze" kind): without this check the
        # Cancel button is inert AND the claimed kind blocks every other long
        # op until the scan finishes (minutes on a big/networked library).
        cancellation.check()
        _emit_progress(i + 1, total, fp.name)
        try:
            # Pass models=None so analyze_track only does the cheap pass
            tracks.append(asdict(analyze_track(fp, models=None)))
        except Exception as e:  # noqa: BLE001
            tracks.append({
                "path": str(fp),
                "filename": fp.name,
                "extension": fp.suffix.lower(),
                "size_mb": 0.0,
                "error": str(e),
            })
    return {
        "status": "complete",
        "summary": {"total_files": total, "analyzed": 0, "errors": sum(1 for t in tracks if t.get("error"))},
        "statistics": {},
        "tracks": tracks,
    }


def _analyze_directory(params: dict) -> dict:
    """Full ML analysis. Emits progress notifications.

    Supports incremental runs via `skip_paths` (list of absolute paths already
    analyzed). The GUI uses this for the 'Analyze new tracks only' button.

    Auto-persists the result to `<data_dir>/analyses/...` and updates the
    recent-libraries index unless `auto_save=False` is passed (e.g. for
    one-off CLI runs that already specify their own --output).
    """
    from vibechek import library_state
    from vibechek.analyzer import analyze_directory

    config = AnalysisConfig(
        # workers >= 0 (0 means "auto" downstream); a negative count is
        # undefined to the pool sizing math.
        workers=_nonneg_int(params.get("workers", 0), 0),
        use_gpu=str(params.get("use_gpu", "auto")),
        hybrid_cpu_gpu=bool(params.get("hybrid_cpu_gpu", True)),
        # Critical: route analyze to the SELECTED engine. Without this the
        # config defaults to essentia_tf, so the ONNX toggle is inert at
        # analyze time (and an onnx-only install fails: wrong venv). The GUI
        # sends this from the config store; default keeps the TF path.
        inference_engine=_valid_engine(params.get("inference_engine")),
        # Existing-tag vs ML genre reconciliation policy (see AnalysisConfig).
        # Validated so a bad value can't silently disable reconciliation.
        genre_source_policy=_valid_genre_policy(params.get("genre_source_policy")),
        # Genre classifier (discogs|clap) + the optional online catalog lookup.
        genre_classifier=_valid_genre_classifier(params.get("genre_classifier")),
        genre_web_lookup=bool(params.get("genre_web_lookup", False)),
        genre_llm_backend=_valid_llm_backend(params.get("genre_llm_backend")),
        # The ML-override floor for prefer_tag reconciliation. Previously this
        # documented config field never reached analyze (no param, no flag) —
        # the hard-coded dataclass default always won.
        genre_ml_override_confidence=_clamp01(
            params.get("genre_ml_override_confidence", 0.90), 0.90,
        ),
    )
    if "models_dir" in params and params["models_dir"]:
        config.models_dir = Path(params["models_dir"])

    skip_paths = params.get("skip_paths")
    skip_set: set[str] | None = set(skip_paths) if skip_paths else None
    library_path = Path(params["path"])

    # Imported tag priors (Rekordbox XML — import_tag_priors) live in a sidecar
    # next to the library's saved analysis; re-merge them on every analyze so a
    # re-scan doesn't lose the import. Best-effort: a broken sidecar must never
    # block analyze.
    tag_priors_map = None
    # Carries any non-silent priors problem (unreadable sidecar, or a 0-match
    # run because the library moved) back to the GUI. Attached to the report at
    # the end so a re-scan never drops a Rekordbox import without a word.
    priors_warning: str | None = None
    try:
        from vibechek.tag_priors import load_priors_status  # noqa: PLC0415

        state = library_state.load_state()
        rec = next((r for r in state.recent if r.path == str(library_path)), None)
        if rec:
            # load_priors_status stays fail-soft (a broken sidecar never blocks
            # analyze) but, unlike load_priors, tells us WHEN it dropped an
            # import it could see — so we can warn instead of failing silent.
            loaded_priors, priors_warning = load_priors_status(rec.analysis_path)
            tag_priors_map = loaded_priors or None
    except Exception as e:  # noqa: BLE001
        log.warning("Could not load the tag-priors sidecar: %s", e)
        priors_warning = (
            "Your imported Rekordbox priors could not be read "
            f"({e}); this analyze ran without them. Re-import the Rekordbox XML "
            "to restore them."
        )

    auto_save = bool(params.get("auto_save", True))
    # analyze_directory checkpoints an incremental report every 50 tracks — but
    # ONLY when it has an output_path, and the GUI never sent one. So hours of
    # GPU work lived solely in the sidecar's RAM and every abort path (Cancel,
    # the stall watchdog) discarded all of it: record_analysis below is never
    # reached, and the streamed track_analyzed records the user can see on
    # screen are persisted nowhere. Give GUI runs a checkpoint file so the
    # analyzer can hand the finished records back on an abort (see the except
    # branch below). Only when we're the one persisting: an auto_save=False
    # caller asked us not to touch library state at all.
    out_param = params.get("output_path")
    checkpoint_path: Path | None = None
    if out_param:
        output_path: Path | None = Path(out_param)
    elif auto_save:
        checkpoint_path = library_state.checkpoint_path_for(str(library_path))
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        output_path = checkpoint_path
    else:
        output_path = None

    _run_started = time.monotonic()
    try:
        report = analyze_directory(
            library_path,
            config=config,
            on_progress=_emit_progress,
            on_track=_emit_track_analyzed,
            output_path=output_path,
            # skip/limit are counts — a negative value would slice unexpectedly.
            skip=_nonneg_int(params.get("skip", 0), 0),
            limit=_nonneg_int(params.get("limit") or 0, 0) or None,
            skip_paths=skip_set,
            tag_priors=tag_priors_map,
        )
    except (cancellation.CancelledError, UserFacingError) as e:
        # A cancel / stall-abort unwinds with the finished records still local
        # to analyze_directory; it attaches what it had as `partial_report`.
        # Persist that before re-raising so the completed tracks survive — the
        # abort still surfaces to the caller, it just no longer costs the user
        # every hour of analysis that DID finish.
        partial = getattr(e, "partial_report", None)
        if partial is not None and auto_save:
            try:
                # An aborted run only ever holds the tracks it actually reached,
                # so its track list is ALWAYS a strict subset of the library —
                # whether or not the run was incremental. Merge EVERY previously
                # saved record back (skip_set=None), not just the ones this run
                # was told to skip: gating this on `skip_set` meant a cancelled
                # full re-analyze (the GUI's primary Analyze button sends no
                # skip_paths) replaced a complete 12k-track analysis with "the
                # 50 tracks we got through", destroying the ML results AND the
                # user-resolved genre decisions stored alongside them.
                partial = _reattach_skipped_records(partial, None, str(library_path))
                # A report reached via an abort is partial by definition; stamp
                # it so the next launch renders it as such instead of "complete".
                partial["status"] = "in_progress"
                library_state.record_analysis(library_path, partial)
                # Only AFTER the merged report is safely on disk — until then
                # the checkpoint is a copy we may still need.
                _discard_checkpoint(checkpoint_path)
            except Exception as persist_err:  # noqa: BLE001
                # Keep the checkpoint file in this case — it is the only copy
                # of the finished work left.
                log.warning(
                    "Could not persist the partial analysis after an abort: %s",
                    persist_err,
                )
        raise
    _run_duration_sec = round(time.monotonic() - _run_started, 1)

    # The WSL / managed-venv routes reconcile inside the subprocess from file
    # tags only — the priors sidecar never reaches them. Re-applying here is
    # idempotent (the in-process route already merged them pre-reconcile), so
    # every route returns the same priors-aware report.
    if tag_priors_map:
        try:
            from vibechek.tag_priors import apply_priors_to_report  # noqa: PLC0415

            _updated, matched = apply_priors_to_report(
                report, tag_priors_map,
                config.genre_source_policy, config.genre_ml_override_confidence,
            )
            # The priors sidecar keys on absolute path. If the DJ moved their
            # library (new drive/reorg) every key misses, merge matches 0 of N,
            # and the curated Rekordbox genre edits silently stop applying —
            # the one field the product trusts over the audio model. Warn so
            # they know to re-import, instead of the import quietly evaporating.
            # Only on a FULL run: an incremental run's report holds just the
            # newly scanned tracks, which legitimately may not be in an older
            # Rekordbox export, so 0 matches there isn't evidence of a move.
            if matched == 0 and not skip_set and not priors_warning:
                priors_warning = (
                    f"Your imported Rekordbox priors ({len(tag_priors_map)} "
                    "tracks) no longer match any track in this library — it was "
                    "likely moved or renamed. Re-import the Rekordbox XML to "
                    "restore them."
                )
        except Exception as e:  # noqa: BLE001
            log.warning("Could not apply tag priors to the analyze report: %s", e)
            if not priors_warning:
                priors_warning = (
                    "Your imported Rekordbox priors could not be applied to "
                    f"this run ({e}). Re-import the Rekordbox XML if the genres "
                    "look wrong."
                )

    # Incremental runs ("Analyze new tracks only") return a report containing
    # ONLY the newly analyzed tracks. Re-attach the previously saved records
    # for the skipped paths so the returned AND persisted report always covers
    # the full library — without this, record_analysis() below would REPLACE a
    # 12k-track analysis with just the new tracks (silent loss of the whole
    # library's ML results on disk), and the GUI's merge — whose contract is
    # "a path missing from report.tracks no longer exists on disk" — would
    # drop every previously analyzed track from view.
    if skip_set:
        report = _reattach_skipped_records(report, skip_set, str(library_path))

    if auto_save:
        try:
            library_state.record_analysis(library_path, report)
            _discard_checkpoint(checkpoint_path)
        except Exception as e:  # noqa: BLE001
            # The analyze itself SUCCEEDED (potentially 30+ min of GPU/CPU work)
            # but persisting it failed — disk full, a OneDrive/Google-Drive or
            # antivirus lock on the analyses JSON, a permissions error. The
            # report we return is correct and the GUI will render it as done,
            # but on the next launch load_analysis() reads the OLD/absent file
            # and the whole run looks like it vanished. A log.warning the user
            # never sees is exactly the silent data loss this guards against, so
            # thread the failure back on the report; the GUI raises a persistent
            # warning telling the user to re-run or export before closing.
            log.warning("Could not auto-save analysis state: %s", e)
            report["persist_error"] = str(e)
            report["persist_path"] = str(
                library_state._analysis_path_for(str(library_path))
            )

    if priors_warning:
        # A non-empty Rekordbox priors import that matched nothing (library
        # moved) or an unreadable sidecar — surfaced so the GUI can warn the DJ
        # their curated genre edits weren't applied this run (see above).
        report["priors_warning"] = priors_warning

    _record_run_history(report, config, _run_duration_sec)

    return report


def _discard_checkpoint(path: Path | None) -> None:
    """Drop the in-flight checkpoint once the report it approximates is saved."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        # Cosmetic leftover only — the authoritative analysis is already saved.
        log.warning("Could not remove the analyze checkpoint %s: %s", path, e)


def _record_run_history(report: dict, config: AnalysisConfig, duration_sec: float) -> None:
    """Append a compact summary of this completed analyze run to the durable
    run-history log (`doctor`'s "last analyze run" section reads it back).

    The entry construction lives in `logging_setup.record_run_history` so the
    CLI analyze appends the identical shape (it used to skip run history
    entirely, leaving doctor's "last analyze run" blind to CLI runs).
    """
    from vibechek import logging_setup  # noqa: PLC0415

    logging_setup.record_run_history(
        report,
        duration_sec=duration_sec,
        fallback_engine=config.inference_engine,
        fallback_classifier=config.genre_classifier,
        fallback_workers=config.workers,
    )


def _reattach_skipped_records(
    report: dict, skip_set: set[str] | None, library_path: str
) -> dict:
    """Merge the previously saved records for skipped paths back into an
    incremental analyze report, rebuilding the summary/statistics over the
    full set.

    Skipped records are re-attached as-is (already final-reconciled;
    re-reconciling would clobber user-resolved review decisions) and the new
    tracks keep whatever the fresh analyze produced. On a COMPLETED run, records
    for files that vanished from disk are dropped, preserving the GUI's
    missing-path-means-deleted contract. Best-effort: with no previous analysis
    there is nothing to re-attach.

    `skip_set=None` means "re-attach every previously saved path the report
    does not itself carry". That is the ABORT contract: an aborted report is a
    subset of the library by construction, so a path's absence from it means
    "we never got there", not "deleted" — the opposite of the completed-run
    contract, where absence really does mean the file is gone. The same reading
    applies to the disk check: on an abort a path we cannot see is UNKNOWN, not
    deleted, because the commonest cause of an abort is the library's volume
    going away. A run that did not finish never gets to delete results.
    """
    from vibechek import library_state  # noqa: PLC0415
    from vibechek.analyzer import _build_report  # noqa: PLC0415

    state = library_state.load_state()
    rec = next((r for r in state.recent if r.path == library_path), None)
    try:
        prev = library_state.load_analysis(rec) if rec else None
    except library_state.AnalysisUnreadable as e:
        # ABORT the incremental merge. The saved analysis EXISTS but we can't
        # read it right now (a transient antivirus / cloud-sync sharing
        # violation, a crash-truncated JSON). Proceeding would re-attach
        # nothing, and the caller's record_analysis() would then overwrite the
        # good-but-unreadable file with ONLY the handful of newly scanned
        # tracks — silently wiping every previously analyzed track. Fail loudly
        # so the user's prior results stay untouched and they can retry once
        # the lock clears (or run a full re-analyze) instead of losing them.
        raise RuntimeError(
            "Incremental analyze was stopped to protect your data: this "
            f"library's saved analysis exists but could not be read ({e.cause}). "
            "Your previous results were NOT changed. Close anything that may be "
            "locking the file (antivirus, OneDrive/Google Drive sync) and try "
            "again, or run a full re-analyze."
        ) from e
    if not prev:
        return report

    new_paths = {t.get("path") for t in report.get("tracks") or []}
    # On the COMPLETED-run contract a saved path that is no longer on disk was
    # deleted, so it is dropped. On the ABORT contract it is only UNKNOWN: the
    # commonest reason a run aborts is the library's volume going away (drive
    # unplugged, NAS share dropped), and that makes every previously saved path
    # invisible at once — the existence filter then re-attached NOTHING and the
    # truncated partial was written over the complete saved analysis. An abort
    # must never be able to delete results it did not produce.
    aborted = skip_set is None
    reattached = [
        t for t in prev.get("tracks") or []
        if (aborted or t.get("path") in skip_set)
        and t.get("path") not in new_paths
        and (aborted or os.path.exists(t.get("path") or ""))
    ]
    if not reattached:
        return report

    merged = reattached + list(report.get("tracks") or [])
    # in_progress=True skips the reconcile pass (see docstring), so rebuild
    # only the summary/statistics — then restore the true status.
    rebuilt = _build_report(merged, total=len(merged), in_progress=True)
    rebuilt["status"] = report.get("status", "complete")
    # _build_report only rebuilds summary/statistics/tracks, so carry the fresh
    # run's out-of-band fields (worker/GPU plan for the durable run log, and the
    # engine self-heal notices) across the rebuild — otherwise an incremental
    # run silently loses them.
    for key in ("run_meta", "runtime_healed", "runtime_heal_warning"):
        if key in report:
            rebuilt[key] = report[key]
    return rebuilt


def _system_info(params: dict) -> dict:
    """Report detected CPU / memory / GPU resources to the GUI.

    The base payload is the host-side view from `vibechek.resources.detect()`.
    On Windows where analyze will route through WSL, the GPU as seen by TF
    inside WSL is the ground truth — but probing it costs ~10s of TF import.
    We do NOT probe TF here so this RPC stays snappy. The GUI calls
    `engine_gpu_status` separately after the first render.

    The per-device acceleration verdict is engine-specific (native = CPU-only
    for every vendor, NVIDIA included; essentia_tf/onnx = NVIDIA-accelerated
    with engine-accurate reasons for the rest), so resolve which engine the
    GPU inventory should describe. The GUI passes its LIVE selection (and
    re-fetches on switch); fall back to the saved config when the param is
    absent so a plain call still reports the configured engine's truth.
    """
    from vibechek.resources import detect, to_dict
    engine = _valid_engine(
        params.get("inference_engine"),
        default=_valid_engine(VibechekConfig.load().analysis.inference_engine),
    )
    return to_dict(detect(engine))


def _engine_gpu_status(params: dict) -> dict:
    """Report what the analyze engine actually sees for GPUs.

    On Linux/macOS (or Windows with native essentia) this just reuses the
    host-side detection. On Windows where analyze routes through WSL, this
    runs a TensorFlow probe *inside the WSL distro* — which is the truth
    for whether GPU acceleration will actually happen.

    Cached for 5 minutes — see vibechek.wsl._ENGINE_GPU_CACHE_TTL_SEC.
    """
    from vibechek.wsl import engine_gpu_info_to_dict, probe_engine_gpu

    distro = params.get("distro")
    force = bool(params.get("force", False))
    engine = _valid_engine(params.get("engine"))
    info = probe_engine_gpu(distro, force=force, engine=engine)
    return engine_gpu_info_to_dict(info)


def _library_longest_track_seconds(library_path: Any) -> float | None:
    """Longest track in `library_path`, or None when we cannot measure one.

    The same measurement the analyze run feeds `compute_worker_budget`, so the
    Settings slider's max and the plan the run actually makes come from the same
    number. Deliberately BEST-EFFORT and silent on failure: this is a slider
    hint, and a library that is missing, unreadable or on a disconnected share
    must answer with the flat budget (what this RPC returned before the
    track-length term existed), never with an error the user has to dismiss
    before they can move a slider.
    """
    if not library_path:
        return None
    from vibechek import resources as _resources  # noqa: PLC0415
    from vibechek.utils import find_audio_files  # noqa: PLC0415

    try:
        files = find_audio_files(Path(str(library_path)))
    except (OSError, ValueError) as e:
        log.debug("worker_budget: could not scan %s: %s", library_path, e)
        return None
    return _resources.probe_longest_track_seconds(files)


def _worker_budget(params: dict) -> dict:
    """Compute the effective worker plan for (engine × genre_classifier × the
    MEASURED environment) so the Settings slider binds its max to what actually
    fits — the slider and the real run share ONE model (resources.compute_
    worker_budget), so they can never disagree.

    Measures the RIGHT RAM pool: for WSL-routed engines (essentia_tf / onnx on
    Windows) the WSL VM's RAM (the pool workers draw from), not the host total.
    The GUI passes the usable `distro` from its preflight; without it we fall
    back to the host total and say so via `ram_pool`. GPU sizing is intentionally
    skipped here (the slider max is RAM/core-bound); the GPU split is a run-time
    concern surfaced separately by `engine_gpu_status`.

    Measures the RIGHT LIBRARY too, when the GUI names one via `library_path`. A
    worker holds its whole track decoded, so the per-worker budget is only flat
    for a library of singles — the analyze run probes the longest track and sizes
    against it (analyzer.py). Without the same probe here the two halves of the
    shared model disagree by construction: on a set-heavy library the slider
    offered 8 while the run planned 6, which is the exact class of bug this
    shared model exists to prevent. `library_path` is optional and best-effort:
    an absent, missing or unreadable library falls back to the flat budget, which
    is what this RPC always answered before.
    """
    import dataclasses

    from vibechek.resources import _MEASURE_AVAILABLE, compute_worker_budget, detect
    from vibechek.wsl import IS_WINDOWS, wsl_vm_available_mb, wsl_vm_memory_mb

    engine = _valid_engine(params.get("engine"))
    genre_classifier = _valid_genre_classifier(params.get("genre_classifier"))
    requested = _nonneg_int(params.get("workers", 0), 0)

    res = detect()
    total_ram_mb: int | None = res.memory_total_mb
    cpu = res.cpu_count
    ram_pool = "host"
    under_wsl = False
    # Default: let the budget measure THIS process's free RAM (the host pool).
    available_mb: int | None | Any = _MEASURE_AVAILABLE

    # essentia_tf/onnx on Windows route through WSL — measure the VM, not the host.
    if IS_WINDOWS and engine in ("essentia_tf", "onnx"):
        distro = params.get("distro")
        vm_mb = wsl_vm_memory_mb(distro) if distro else None
        if vm_mb is not None:
            total_ram_mb = vm_mb
            ram_pool = "wsl_vm"
            under_wsl = True
            # The run happens INSIDE the VM and always feeds the budget its own
            # psutil availability, so leaving this unmeasured made the slider
            # skip the availability cap and offer a worker count the run then
            # silently reduced ("8" on the slider, 5 planned). The budget
            # refuses to measure a wsl_vm pool from here — correctly, this
            # process sees the HOST — so read the VM's own free RAM out of the
            # same cached `free -m` the total came from. None (old procps, probe
            # failure) means "couldn't measure it", which skips the cap exactly
            # as it did before.
            available_mb = wsl_vm_available_mb(distro)
        # else: no distro or probe failed → keep the host total (ram_pool="host").

    budget = compute_worker_budget(
        engine, genre_classifier, requested,
        total_ram_mb=total_ram_mb,
        free_vram_mb=None,
        gpu_registrable=None,
        cpu_count=cpu,
        under_wsl=under_wsl,
        use_gpu="off",  # slider max is RAM/core-bound; GPU split is run-time only
        ram_pool=ram_pool,
        available_mb=available_mb,
        longest_track_seconds=_library_longest_track_seconds(
            params.get("library_path")),
    )
    return dataclasses.asdict(budget)


def _preflight(params: dict) -> dict:
    """Verify essentia + models are ready for `analyze_directory`.

    `quick` (default True) skips per-distro WSL probes for sub-second response.
    Pass `quick=False` after running an install to get the accurate post-install
    state in one call — the GUI uses this in PreflightDialog's reCheck().
    """
    from vibechek.preflight import preflight, to_dict
    models_dir = Path(params["models_dir"]) if params.get("models_dir") else None
    quick = bool(params.get("quick", True))
    engine = _valid_engine(params.get("engine"))
    return to_dict(preflight(models_dir, quick_wsl=quick, engine=engine))


def _wsl_status(params: dict) -> dict:
    """Report WSL detection results.

    `quick=True` returns immediately without probing distros for
    vibechek/essentia (which can take 30+ sec). Default is full probe.
    """
    from vibechek.wsl import detect_wsl, to_dict
    quick = bool(params.get("quick", False))
    engine = _valid_engine(params.get("engine"))
    # Shared mapping (native → venv-onnx): this status must describe the SAME
    # venv preflight gates on and the dispatch runs, or the Settings screen
    # contradicts the preflight rendered next to it.
    venv_subdir = engine_venv_subdir(engine)
    return to_dict(detect_wsl(quick=quick, venv_subdir=venv_subdir))


def _increase_wsl_memory(params: dict) -> dict:
    """Raise the WSL VM's memory limit in `%USERPROFILE%\\.wslconfig`.

    The self-heal behind the "Increase memory available to Vibechek" action on
    the CLAP out-of-memory refusal. Reads + bumps the `memory=` line (preserving
    all other content; creates the file if absent), choosing a safe target from
    measured host RAM. Returns {ok, changed, old, new, restart_required}. It does
    NOT restart WSL — a running analysis or the user's other WSL work could die —
    so `restart_required: true` tells the GUI to offer the restart knowingly.
    """
    from vibechek.wsl import bump_wslconfig_memory
    return bump_wslconfig_memory()


def _install_wsl(params: dict) -> dict:
    """Install WSL + the named distro via elevated PowerShell. Triggers UAC."""
    from vibechek.wsl import install_wsl
    # Validate centrally at the RPC boundary: `distro` is assembled into a
    # PowerShell command string, so a quote/semicolon could escape the literal
    # and run arbitrary PowerShell behind the UAC prompt. Reject anything
    # outside the safe charset before it reaches the installer.
    distro = _validate_distro(params.get("distro"), "Ubuntu-24.04")
    return install_wsl(distro=distro, on_progress=_emit_progress)


def _valid_engine(value: Any, default: str = "essentia_tf") -> str:
    """Whitelist the inference-engine name before it steers install/venv logic."""
    return value if value in ("essentia_tf", "onnx", "native") else default


def _valid_vibechek_source(params: dict) -> str | None:
    """Optional local-directory override for the managed venv's vibechek install.

    CI/dev plumbing: the native-smoke workflow passes the checked-out repo so
    the venv gets the commit under test instead of GitHub main (the hard-coded
    default in `native_install`). Restricted to an existing local directory so
    the RPC can't be steered into installing from an arbitrary URL. Raises
    ValueError (→ INVALID_PARAMS at the dispatch seam) on anything else.
    Linux/macOS only — the WSL install path doesn't honor it.
    """
    src = params.get("vibechek_source")
    if src is None or src == "":
        return None
    p = Path(str(src))
    if not p.is_dir():
        raise InvalidParams(
            f"vibechek_source must be an existing local directory, got {str(src)!r}"
        )
    return str(p)


def _valid_genre_policy(value: Any, default: str = "prefer_tag") -> str:
    """Whitelist the existing-tag-vs-ML genre reconciliation policy."""
    return value if value in ("prefer_tag", "prefer_ml", "tag_only", "ml_only") else default


def _valid_genre_classifier(value: Any, default: str = "discogs") -> str:
    """Whitelist the audio genre classifier (steers which model the worker loads)."""
    return value if value in ("discogs", "clap") else default


def _valid_llm_backend(value: Any, default: str = "ollama") -> str:
    """Whitelist the deprecated genre-lookup backend field (kept for config
    compatibility; the online lookup is deterministic and uses no model)."""
    return value if value in ("ollama",) else default


def _install_vibechek_in_wsl(params: dict) -> dict:
    """Install vibechek + the ML stack + chromaprint inside a WSL distro.

    `engine` picks the stack/venv: "essentia_tf" (default; essentia-tensorflow
    in ~/.vibechek/venv) or "onnx" (plain essentia + onnxruntime in venv-onnx,
    the TF-free engine).
    """
    from vibechek.wsl import install_vibechek_in_wsl
    distro = str(params["distro"])
    engine = _valid_engine(params.get("engine"))
    return install_vibechek_in_wsl(distro, on_progress=_emit_progress, engine=engine)


def _upgrade_vibechek_in_wsl(params: dict) -> dict:
    """Fast-path repair when the WSL install has drifted behind the sidecar.

    Skips the apt + essentia steps (slow, unchanged between betas) and only
    re-installs the vibechek package itself. The analyzer's version-drift
    guard raises a RuntimeError pointing here, so the GUI can surface a
    one-click repair instead of forcing users into the 5-10 minute full
    `install_vibechek_in_wsl` path.
    """
    from vibechek.wsl import upgrade_vibechek_in_wsl
    distro = str(params["distro"])
    # Engine-aware: a manual "Update WSL install" must repair the venv for the
    # CURRENTLY SELECTED engine ("venv" for essentia_tf, "venv-onnx" for onnx).
    # Without this it always updated the default essentia_tf venv, so an
    # out-of-date ONNX install could never be fixed from the button.
    engine = _valid_engine(params.get("engine") or params.get("inference_engine"))
    return upgrade_vibechek_in_wsl(distro, on_progress=_emit_progress, engine=engine)


def _install_essentia_native(params: dict) -> dict:
    """Install the ML stack + vibechek into ~/.vibechek/venv[-onnx]/.

    The Linux/macOS counterpart to install_vibechek_in_wsl. `engine` picks the
    stack/venv ("essentia_tf" default, or "onnx" → plain essentia + onnxruntime
    in venv-onnx). On Windows this short-circuits — Windows uses the WSL path.
    Optional `vibechek_source` (existing local directory only) overrides where
    pip installs vibechek from — CI/dev use; see _valid_vibechek_source.
    """
    from vibechek.native_install import install_essentia_native
    engine = _valid_engine(params.get("engine"))
    source = _valid_vibechek_source(params)
    return install_essentia_native(
        on_progress=_emit_progress, engine=engine, vibechek_source=source,
    )


def _native_venv_status(params: dict) -> dict:
    """Report what's installed in the managed venv for the selected engine."""
    from vibechek.native_install import probe_native_venv, to_dict
    engine = _valid_engine(params.get("engine"))
    return to_dict(probe_native_venv(engine))


def _repair_wsl_shim(params: dict) -> dict:
    """Strip the (broken) cuda-env.sh source line from the venv's vibechek shim.

    Diagnostic + repair tool for users whose install_cuda_libs_in_wsl ran on
    a pre-beta.10 build that incorrectly patched a Python entry point with
    bash. Safe to call repeatedly; no-op if already clean.
    """
    from vibechek.wsl import repair_wsl_shim
    distro = str(params["distro"])
    return repair_wsl_shim(distro)


def _install_cuda_libs_in_wsl(params: dict) -> dict:
    """Install missing CUDA runtime libs (libcublas/libcufft/libcudnn/...) in WSL.

    Called by the GUI's "Enable GPU" button after `engine_gpu_status` reports
    `gpu_hardware_visible=True` but `gpu_available=False` with a populated
    `missing_cuda_libs` list. Adds the NVIDIA apt repo + installs the runtime
    packages essentia's bundled TF needs to register the GPU.
    """
    from vibechek.wsl import install_cuda_libs_in_wsl
    distro = str(params["distro"])
    missing = list(params.get("missing_libs") or [])
    return install_cuda_libs_in_wsl(distro, missing, on_progress=_emit_progress)


def _find_duplicates(params: dict) -> dict:
    from vibechek.duplicates import find_duplicates

    # Accept the threshold under either key: the frontend now forwards
    # `chromaprint_similarity_threshold` (the config field name), older clients
    # send `threshold`. Clamp to [0, 1] — a value outside that range makes the
    # similarity comparison either match everything (0) or nothing (>1).
    threshold = _clamp01(
        params.get(
            "chromaprint_similarity_threshold", params.get("threshold", 0.95)
        ),
        0.95,
    )
    # Same seam guard as _handle_duplicates: this call only SCANS, but the
    # config it builds carries the destructive fields, so a bad value is worth
    # rejecting before a 12k-track scan rather than after. The action itself is
    # always validated here. The review folder is NOT: it is only read by `move`
    # (see _dedupe_review_folder), so it is checked only on a move-scan carrying
    # a non-empty value — a stale relative path in Settings used to block a scan
    # that never looks at the field. So the early-warning promise now covers
    # exactly that one case; a move-scan that omits the key entirely still
    # builds review_folder=None here and only fails at the move itself, which is
    # what the pre-guard code did too.
    action = _validated_dedupe_action(params.get("action", "report"))
    config = DuplicateConfig(
        use_md5=bool(params.get("use_md5", True)),
        use_chromaprint=bool(params.get("use_chromaprint", True)),
        chromaprint_similarity_threshold=threshold,
        action=action,
        review_folder=_dedupe_review_folder(params, action),
        # Variant awareness (see DuplicateConfig). Safe defaults: keep distinct
        # versions, collapse to the single best encoding within a version.
        keep_distinct_versions=bool(params.get("keep_distinct_versions", True)),
        keep_all_formats=bool(params.get("keep_all_formats", False)),
        # Duration tolerance for the "same version?" check (mislabeled-length
        # split). Clamped: 0 would split every variant pair, >1 would merge a
        # radio edit into an extended mix.
        version_duration_tolerance=_clamp01(
            params.get("version_duration_tolerance", 0.12), 0.12,
        ),
    )
    # Default True for safety — the GUI's auto-keeper rules need bitrate/duration.
    # The GUI can pass read_metadata=false for MD5-only dedup with default rules,
    # which saves a per-file mutagen probe (~30s on a 12k-track library).
    read_metadata = bool(params.get("read_metadata", True))
    report = find_duplicates(
        Path(params["path"]),
        config,
        on_progress=_emit_progress,
        read_metadata=read_metadata,
        # Forward explicitly so the configured chromaprint threshold (the
        # previously-dead Settings slider) actually reaches the matcher.
        similarity_threshold=threshold,
    )
    return report.to_dict()


def _validated_dedupe_action(raw: Any) -> str:
    """The dedupe action, or InvalidParams.

    An unknown value used to reach `DuplicateAction(config.action)` deep inside
    duplicates.py and surface as INTERNAL_ERROR + a full traceback — a caller
    mistake reported as a server fault.
    """
    from vibechek.duplicates import DuplicateAction  # noqa: PLC0415

    action = str(raw).strip().lower()
    valid = {a.value for a in DuplicateAction}
    if action not in valid:
        raise InvalidParams(
            f"Unknown dedupe action {action!r}. Expected one of: "
            f"{', '.join(sorted(valid))}."
        )
    return action


def _validated_review_folder(raw: Any) -> Path:
    """The absolute folder duplicates get moved into, or InvalidParams.

    _plan_organization / _organize both fail fast via validate_organize_target
    because "the sidecar is the enforcement point"; the equally destructive
    dedupe-move path had no guard at all. The GUI's only check accepts anything
    containing a slash, so "dupes/review" got through — and a RELATIVE Path
    resolves against the sidecar's working directory, so the files leave the
    library, the summary reports a clean "moved: N", and the journal records a
    relative dst that makes even the one-click undo CWD-dependent.
    """
    text = str(raw).strip()
    if not text:
        raise InvalidParams(
            "Moving duplicates to review needs a review folder."
        )
    folder = Path(text)
    if not folder.is_absolute():
        raise InvalidParams(
            f"Review folder must be an absolute path. Got: {text!r}. A relative "
            "path resolves against Vibechek's working directory, not your "
            "library, so the duplicates would land somewhere you can't find "
            "them. Type the full path (e.g. C:\\Music\\dupes on Windows, "
            "/Users/you/Music/dupes on macOS) or click the folder picker."
        )
    return folder.resolve()


def _dedupe_review_folder(params: dict, action: str) -> Path | None:
    """The validated review folder for `action`, or None when it is irrelevant.

    Only `move` reads the review folder; `report` and `trash` ignore it
    entirely. Validating it for EVERY action meant a stale relative value left
    in the Settings field — which the GUI forwards unconditionally, its own
    trim/looks-like-a-path check running only for `move` — hard-blocked a plain
    Trash with "Review folder must be an absolute path": an operation that
    never touches that folder, and that used to work.
    """
    if action != "move":
        return None
    raw = params.get("review_folder")
    return _validated_review_folder(raw) if raw else None


def _path_key(raw: Any) -> str:
    """Case/separator-normalized key for matching a path against a saved record.

    The same file reaches us spelled several ways — `D:/Music/a.mp3` from the
    GUI's folder picker, a backslash-spelled one from a filesystem walk, and
    Windows compares the two case-insensitively. A bare `==` therefore matches
    NOTHING in the common case, which for _prune_analysis_after_dedupe means
    silently leaving behind the ghost rows it exists to remove.
    """
    return os.path.normcase(os.path.normpath(str(raw)))


def _rewrite_analysis_tracks(
    report: dict, removed: set[str], moved: dict[str, str],
) -> int:
    """Drop `removed` track rows and re-point `moved` ones, in place.

    Returns how many rows changed (0 means "don't bother rewriting the file").
    """
    tracks = report.get("tracks")
    if not isinstance(tracks, list):
        return 0
    kept: list[Any] = []
    changed = 0
    for t in tracks:
        # A hand-edited / older report can carry wrong-shape rows; leave them
        # exactly as found rather than crashing post-dedupe housekeeping.
        if not isinstance(t, dict) or not t.get("path"):
            kept.append(t)
            continue
        key = _path_key(t["path"])
        if key in removed:
            changed += 1
            continue
        dst = moved.get(key)
        if dst is not None:
            t["path"] = dst
            # `filename` is a STORED field, not derived from `path`, and the
            # move renames a colliding duplicate ("a.mp3" -> "a (1).mp3"), so a
            # stale one desyncs every basename-keyed lookup (count_new_tracks
            # matches on basenames precisely so a moved library still reads).
            if "filename" in t:
                t["filename"] = Path(dst).name
            changed += 1
        kept.append(t)
    if not changed:
        return 0
    report["tracks"] = kept
    summary = report.get("summary")
    if isinstance(summary, dict):
        # Counts that no longer describe the rows beneath them are how a
        # "1,200 tracks" header ends up over a 1,150-row list.
        if "total_files" in summary:
            summary["total_files"] = len(kept)
        # Use the analyzer's OWN rule, not a local "has an ml_analysis dict":
        # a decode/embedding failure leaves `error` unset and `ml_analysis` a
        # truthy {"ml_error": …}, so the loose rule counted failures as
        # analyzed. `_build_report` was fixed; this post-dedupe recompute kept
        # the old rule and fed the drifted number to refresh_record_counts, so
        # the recents index quietly re-inflated `analyzed_count`. And `errors`
        # was never recomputed at all — it still described the pre-dedupe rows.
        from vibechek.analyzer import _record_failed  # noqa: PLC0415

        rows = [t for t in kept if isinstance(t, dict)]
        if "analyzed" in summary:
            summary["analyzed"] = sum(
                1 for t in rows if t.get("ml_analysis") and not _record_failed(t)
            )
        if "errors" in summary:
            summary["errors"] = sum(1 for t in rows if _record_failed(t))
    return changed


def _split_moves_by_root(
    moved: dict[str, str], library_root: Any,
) -> tuple[dict[str, str], set[str]]:
    """Partition `moved` into (landed inside `library_root`, left it).

    The saved analysis describes ONE library. Re-pointing a row at a destination
    outside that library's root keeps a track in the analysis that is no longer
    in the library — and organize plans every row it finds, with no containment
    filter, so the next Preview/Execute files them straight back in. That is how
    a dedupe "Move to review" into `D:\\Dupes` got undone: 300 quarantined
    duplicates re-pathed, then organized back under `D:\\Music\\<Genre>\\` where
    they no longer even collide with their keepers. A row whose file left the
    library leaves the analysis instead.

    A blank/unknown root can't decide containment, so everything is treated as
    inside — the behaviour before this split existed.
    """
    if not str(library_root or "").strip():
        return dict(moved), set()
    root = _path_key(library_root)
    prefix = root if root.endswith(os.sep) else root + os.sep
    inside: dict[str, str] = {}
    outside: set[str] = set()
    for src, dst in moved.items():
        if _path_key(dst).startswith(prefix):
            inside[src] = dst
        else:
            outside.add(src)
    return inside, outside


def _sync_saved_analysis_paths(
    removed: set[str], moved: dict[str, str], library_path: Any, what: str,
    *, drop_moves_outside_root: bool = False,
) -> None:
    """Apply a filesystem change to the SAVED analysis JSON of the library.

    `removed` / `moved` are keyed by `_path_key`.

    `drop_moves_outside_root` treats a destination OUTSIDE the library's own
    root as a REMOVAL rather than a re-path — the file left the library, so its
    row leaves the analysis (see `_split_moves_by_root`). Dedupe sets it: a
    quarantined duplicate is redundant with the keeper row that stays behind,
    and keeping it is what let the next organize file it back in. Organize does
    NOT: a user who deliberately organizes into a target outside their library
    has moved their whole library there, and dropping every row would throw away
    the entire ML analysis with nothing to replace it.

    Deliberately BEST-EFFORT: the
    destructive step has already succeeded by the time we get here, so a
    locked/corrupt analysis is logged loudly and the op still returns its
    result. Turning housekeeping into a failed handler would tell the user
    nothing happened when their files really moved.
    """
    if not removed and not moved:
        return

    from vibechek import library_state  # noqa: PLC0415

    state = library_state.load_state()
    explicit = str(library_path or "").strip()
    if explicit:
        records = [r for r in state.recent if r.path == explicit]
    else:
        # No library_path from this client. The GUI sends one now, but the CLI
        # and older builds don't, so the inference stays: a file we just trashed
        # or moved can only be a ghost in a saved analysis whose library
        # CONTAINS it, so match by ancestry — exact, and it correctly hits both
        # rows when the user has nested libraries in recents.
        touched = [*removed, *moved]
        records = [
            r for r in state.recent
            if any(k.startswith(_path_key(r.path) + os.sep) for k in touched)
        ]

    for record in records:
        rewritten: dict | None = None
        # Decided PER RECORD: containment is relative to the library whose
        # analysis we are about to rewrite, and the ancestry fallback above can
        # legitimately return two nested libraries.
        if drop_moves_outside_root:
            repathed, left_library = _split_moves_by_root(moved, record.path)
            record_removed = removed | left_library
        else:
            repathed, record_removed = moved, removed
        try:
            # Same lock resolve_genre_conflicts / import_tag_priors take: all
            # of them do a whole-report load -> mutate -> save, and the last
            # writer would otherwise silently discard the others' work.
            with library_state.analysis_mutation(record) as report:
                if not report:
                    continue
                if _rewrite_analysis_tracks(report, record_removed, repathed):
                    library_state.save_analysis(record, report)
                    rewritten = report
        except (library_state.AnalysisUnreadable, OSError) as e:
            log.warning(
                "Could not sync the saved analysis for %s after %s (%s) — "
                "reload the library or re-analyze to clear stale rows",
                record.path, what, e,
            )
            continue
        if rewritten is None:
            continue
        # OUTSIDE the analysis lock (refresh_record_counts takes _STATE_LOCK;
        # holding both at once is the deadlock the two-lock split exists to
        # avoid). save_analysis deliberately leaves the recents index alone, so
        # after a dedupe prune drops rows the index row still advertises the
        # pre-prune "1,200 tracks" on the startup screen. Best-effort like the
        # rewrite above: the files are already gone, so a failed index touch is
        # logged, not raised.
        try:
            library_state.refresh_record_counts(record, rewritten)
        except OSError as e:
            log.warning(
                "Could not refresh the recent-libraries counts for %s after %s "
                "(%s) — the track count shown on the startup screen stays stale "
                "until the next analyze",
                record.path, what, e,
            )


def _sync_saved_analysis_after_organize(stats: Any, params: dict) -> None:
    """Re-point the saved analysis at where organize actually put the files.

    Sibling of the dedupe prune, and the cause named in _resolve_genre_conflicts'
    "none of the selected tracks are in the saved analysis" branch: organize
    moves the files and the GUI store follows them in memory, but the analysis
    JSON on disk keeps its PRE-move paths. Reload the library and every path
    misses — approvals, tag writes and a second organize all silently match
    nothing. dry-run never reaches here (moved_pairs is empty).
    """
    moved: dict[str, str] = {}
    for pair in getattr(stats, "moved_pairs", None) or []:
        if len(pair) == 2 and all(pair):
            moved[_path_key(pair[0])] = str(pair[1])
    _sync_saved_analysis_paths(set(), moved, params.get("library_path"), "organize")


def _prune_analysis_after_dedupe(summary: dict, params: dict) -> None:
    """Sync the SAVED analysis JSON with what the dedupe just did on disk.

    handle_duplicates acts on the filesystem; the analysis JSON is what the GUI
    reloads on the next launch. Leave them out of step and every trashed
    duplicate comes back as a ghost row pointing at a file that no longer
    exists — and every moved one keeps its pre-move path, so tagging, organize
    and the conflict queue all miss it.

    Reads the per-file lists duplicates.handle_duplicates reports —
    `deleted_paths` (trash branch) and `moved_pairs` (move branch) — via `.get`
    so an older sidecar/summary without them is a no-op rather than a crash.

    The write itself (recents lookup, lock, best-effort failure) is shared with
    the organize path — see `_sync_saved_analysis_paths`.
    """
    deleted = summary.get("deleted_paths") or []
    removed = {_path_key(p) for p in deleted if p}
    moved: dict[str, str] = {}
    for pair in summary.get("moved_pairs") or []:
        # Contract: [src, dst]. Skip a malformed row instead of raising.
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(pair):
            moved[_path_key(pair[0])] = str(pair[1])
    _sync_saved_analysis_paths(
        removed, moved, params.get("library_path"), "dedupe",
        # The review folder is normally OUTSIDE the library (`D:/Dupes`), and a
        # row re-pointed there is a track the analysis still claims is in the
        # library — which the next organize then files straight back in, undoing
        # the quarantine. See `_split_moves_by_root`.
        drop_moves_outside_root=True,
    )


def _handle_duplicates(params: dict) -> dict:
    """Act on a duplicate report: report / move-to-review / trash.

    Returns duplicates.handle_duplicates's summary UNTOUCHED, so its per-file
    lists reach the GUI verbatim: `deleted_paths`, `moved_pairs` (each
    `[src, dst]`) and `journal_incomplete` — the last says the undo journal
    could not record everything that happened, which the GUI must show before
    offering a one-click revert.

    Optional `library_path` names the library whose saved analysis should be
    synced afterwards; without it the library is inferred from the acted-on
    paths. See _prune_analysis_after_dedupe.
    """
    from vibechek.duplicates import (
        handle_duplicates,
    )

    action = _validated_dedupe_action(params.get("action", "report"))
    review_folder = _dedupe_review_folder(params, action)
    if action == "move" and review_folder is None:
        # duplicates.py raises a bare ValueError here, which _dispatch maps to
        # INTERNAL_ERROR; it is plainly a caller error.
        raise InvalidParams("Moving duplicates to review needs a review folder.")
    config = DuplicateConfig(action=action, review_folder=review_folder)
    # Reconstruct the report from its dict form
    report = _rebuild_report(params["report"])
    try:
        summary = handle_duplicates(report, config, on_progress=_emit_progress)
    except cancellation.CancelledError as e:
        # Same contract as _organize: a cancelled move/trash has usually
        # already acted on SOME files and journaled them — return the partial
        # summary (incl. journal_path for one-click undo) tagged cancelled=True
        # instead of an error that strands the half-moved files.
        partial = getattr(e, "partial_summary", None)
        if partial is not None:
            partial["cancelled"] = True
            # A CANCELLED run still trashed/moved real files, so the saved
            # analysis is exactly as stale as after a completed one.
            _prune_analysis_after_dedupe(partial, params)
            return partial
        raise
    _prune_analysis_after_dedupe(summary, params)
    return summary


def _rebuild_report(d: dict) -> Any:
    # `report` is reconstructed from its dict wire form; a non-dict (string,
    # list, null) would blow up deep inside with an opaque AttributeError
    # ('str' object has no attribute 'get'). Validate at the seam so a
    # malformed report returns a clean INVALID_PARAMS instead.
    if not isinstance(d, dict):
        raise InvalidParams("'report' must be an object")
    from vibechek.duplicates import (
        DuplicateGroup,
        DuplicateReport,
        DuplicateSummary,
        FileInfo,
    )

    def _group(g: dict) -> DuplicateGroup:
        keep = FileInfo(**g["keep"])
        dupes = [FileInfo(**x) for x in g["duplicates"]]
        return DuplicateGroup(
            method=g["method"],
            key=g["key"],
            keep=keep,
            duplicates=dupes,
            recoverable_mb=g["recoverable_mb"],
        )

    # Filter the summary dict to fields the dataclass knows about — protects
    # against older clients that might send extra keys.
    raw_summary = d.get("summary", {})
    valid_summary_fields = {f.name for f in dataclasses.fields(DuplicateSummary)}
    summary = DuplicateSummary(**{k: v for k, v in raw_summary.items() if k in valid_summary_fields})

    return DuplicateReport(
        summary=summary,
        exact_duplicates=[_group(g) for g in d.get("exact_duplicates", [])],
        audio_duplicates=[_group(g) for g in d.get("audio_duplicates", [])],
    )


def _normalized_target_root(params: dict) -> Path | None:
    """The organize target the validator actually blessed, or None for "default".

    validate_organize_target decides on the STRIPPED value — a whitespace-only
    string is "blank, use the default", and a leading space is trimmed off
    before the absoluteness probe — but the config that drives the move used to
    take the raw string. `Path("   ")` and `Path(" /Music/Sorted")` are
    RELATIVE, so a green validation could still root the whole genre tree in the
    sidecar's working directory. Normalize once, here, so the check and the move
    can't diverge.
    """
    raw = params.get("target_root")
    if raw is None:
        return None
    text = str(raw).strip()
    return Path(text) if text else None


def _organize_library_root(params: dict) -> str | None:
    """The authoritative library root for planning, or None to infer it.

    `""` is not None, and plan_organization tests `library_root is not None`, so
    an empty string used to mean base_dir = Path("") = "." — the sidecar's CWD.
    Treat blank the same way target_root does: fall through to inference.
    """
    raw = params.get("library_path")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _plan_organization(params: dict) -> dict:
    from vibechek.organizer import plan_organization, validate_organize_target

    # Fail fast on an unusable target BEFORE planning: the GUI has its own
    # client-side checks, but the sidecar is the enforcement point (writability
    # can only be probed here, and non-GUI clients get the same guard).
    check = validate_organize_target(
        params.get("target_root"), source_library=params.get("library_path"),
    )
    if not check["ok"]:
        raise InvalidParams(check["error"])

    config = OrganizationConfig(
        use_subgenres=bool(params.get("use_subgenres", True)),
        min_genre_size=int(params.get("min_genre_size", 10)),
        target_root=_normalized_target_root(params),
    )
    analysis_data = _load_analysis_payload(params)
    # The loaded library's own root is authoritative for where the genre tree
    # goes when no explicit target is set. Without it, planning falls back to
    # guessing from the track paths, which lands one level too deep the moment
    # the library is already sorted into genre folders.
    try:
        plan = plan_organization(
            analysis_data, config, library_root=_organize_library_root(params),
        )
    except ValueError as e:
        # organizer refuses to GUESS a library root it can't infer — tracks
        # spread across two drives have no common ancestor, and the old
        # first-track's-parent fallback silently planned the whole tree inside
        # one genre folder. It raises a finished, user-facing sentence; a plain
        # ValueError out of a handler is INTERNAL_ERROR + a traceback at the
        # dispatch seam, i.e. "Vibechek crashed" for what is really "pick a
        # destination folder". Re-label it as the caller error it is.
        raise InvalidParams(str(e)) from e
    return {
        "base_dir": str(plan.base_dir),
        "small_genres": sorted(plan.small_genres),
        "genre_counts": plan.genre_counts,
        "existing_genre_counts": plan.existing_genre_counts,
        "moves": [
            {
                "source": str(m.source),
                "destination": str(m.destination),
                # The generated PlannedMove type declares these as required and
                # the confirm-modal preview renders relative_destination;
                # hand-building the dict without them silently shipped
                # `undefined` to every consumer. `original_source` is the
                # caller's OWN spelling of the path (the resolved `source` may
                # be a different Unicode normalization), which is what a client
                # keying its store off the plan has to match on — typed
                # `string`, so a missing one compiles and fails only at runtime.
                "relative_destination": m.relative_destination,
                "original_source": m.original_source,
                "genre": m.genre,
                "subgenre": m.subgenre,
                "reason": m.reason,
            }
            for m in plan.moves
        ],
        "errors": plan.errors,
    }


def _organize(params: dict) -> dict:
    from vibechek.organizer import organize_from_analysis, validate_organize_target

    # Same fail-fast as _plan_organization — the EXECUTE path especially must
    # not start moving files toward an unwritable/same-as-source target.
    check = validate_organize_target(
        params.get("target_root"), source_library=params.get("library_path"),
    )
    if not check["ok"]:
        raise InvalidParams(check["error"])

    config = OrganizationConfig(
        use_subgenres=bool(params.get("use_subgenres", True)),
        min_genre_size=int(params.get("min_genre_size", 10)),
        target_root=_normalized_target_root(params),
    )
    analysis_data = _load_analysis_payload(params)
    try:
        stats = organize_from_analysis(
            analysis_data,
            config,
            on_progress=_emit_progress,
            dry_run=bool(params.get("dry_run", False)),
            library_root=_organize_library_root(params),
        )
    except ValueError as e:
        # Same seam as _plan_organization: an un-inferable library root (mixed
        # drives) is a caller problem with a written-out fix, not a server
        # fault. Listed BEFORE CancelledError only for readability — the two
        # hierarchies are disjoint (CancelledError is a RuntimeError).
        raise InvalidParams(str(e)) from e
    except cancellation.CancelledError as e:
        # A cancelled organize has usually already moved SOME files and written a
        # revert journal. Surface those partial stats (incl. journal_path) as a
        # normal result tagged cancelled=True, so the GUI can still offer "Undo
        # this organize" — instead of an APP_ERROR that drops the journal path
        # and strands the half-moved files with no one-click undo.
        partial = getattr(e, "partial_stats", None)
        if partial is not None:
            result = asdict(partial)
            result["cancelled"] = True
            # A CANCELLED organize has still moved real files — the saved
            # analysis is exactly as stale as after a completed one.
            _sync_saved_analysis_after_organize(partial, params)
            return result
        raise
    _sync_saved_analysis_after_organize(stats, params)
    return asdict(stats)


def _prune_empty_folders(params: dict) -> dict:
    """Remove folders an organize emptied. Requires explicit user confirmation.

    Params: {root: str, dirs: [str]}. `dirs` is normally `emptied_dirs` straight
    off the organize result. Deliberately a SEPARATE call rather than an
    organize flag: this is the one place Vibechek removes a directory, so it
    only ever runs because the user asked for it after seeing the list.

    Returns {removed: [...], skipped: [{path, reason}], errors: [...]}.
    """
    from vibechek.organizer import prune_empty_dirs

    root = params.get("root")
    if not root:
        raise InvalidParams("prune_empty_folders needs the library root ('root').")
    dirs = params.get("dirs") or []
    if not isinstance(dirs, list):
        raise InvalidParams("'dirs' must be a list of folder paths.")
    return prune_empty_dirs(dirs, root)


def _apply_ml_tags(params: dict) -> dict:
    from vibechek.tagger import apply_ml_tags

    # Per-field write toggles. `skip_bpm_and_key` is still accepted for
    # backward compatibility (older GUIs / scripts) and maps onto the new
    # write_bpm/write_key pair when the explicit toggles aren't provided.
    legacy_skip = bool(params.get("skip_bpm_and_key", True))

    # Confidence thresholds are probabilities — clamp to [0, 1] so a `0.0`/
    # negative value can't over-tag the entire library and a `>1` value can't
    # silently disable a head.
    genre_conf = _clamp01(params.get("confidence", 0.85), 0.85)
    parent_conf = _clamp01(
        params.get("parent_genre_confidence_threshold", 0.50), 0.50
    )
    # Vocal classification bands (voice probability 0..1). They MUST stay
    # ordered instrumental_max < full_min or every track is misclassified
    # (the "between" Light-Vocal window inverts). Clamp both, then reject an
    # inverted pair rather than silently mangling the whole library.
    vocal_inst_max = _clamp01(params.get("vocal_instrumental_max", 0.72), 0.72)
    vocal_full_min = _clamp01(params.get("vocal_full_min", 0.88), 0.88)
    if vocal_inst_max >= vocal_full_min:
        raise InvalidParams(
            "vocal_instrumental_max "
            f"({vocal_inst_max}) must be < vocal_full_min ({vocal_full_min})"
        )

    config = TaggingConfig(
        genre_confidence_threshold=genre_conf,
        parent_genre_confidence_threshold=parent_conf,
        write_genre=bool(params.get("write_genre", True)),
        write_bpm=bool(params.get("write_bpm", not legacy_skip)),
        write_key=bool(params.get("write_key", not legacy_skip)),
        write_energy=bool(params.get("write_energy", True)),
        write_mood=bool(params.get("write_mood", True)),
        write_timeslot=bool(params.get("write_timeslot", True)),
        write_direction=bool(params.get("write_direction", True)),
        write_vocal=bool(params.get("write_vocal", True)),
        vocal_instrumental_max=vocal_inst_max,
        vocal_full_min=vocal_full_min,
        preserve_rekordbox_frames=bool(params.get("preserve_rekordbox_frames", True)),
        # Forward the Settings toggles so they actually take effect. Both have
        # safe TaggingConfig defaults (True), so omitting them preserves prior
        # behaviour; the GUI's Settings switches were previously dead because
        # the values never reached the config.
        write_subgenre_as_main_genre=bool(
            params.get("write_subgenre_as_main_genre", True)
        ),
        backup_before_write=bool(params.get("backup_before_write", True)),
        # ID3 text-frame encoding: useApplyTags now forwards this from
        # cfg.tagging.id3_text_encoding (added in beta.9, wired in beta.11).
        # 3 = UTF-8 default; 1 = UTF-16 for Rekordbox 5 compat; 0 = ISO-8859-1.
        # Validated to {0,1,2,3} so a stray value can't write a corrupt
        # encoding byte into MP3 frames; anything else falls back to UTF-8 (3).
        id3_text_encoding=_valid_id3_encoding(params.get("id3_text_encoding", 3), 3),
    )
    analysis_data = _load_analysis_payload(params)
    dry = bool(params.get("dry_run", False))

    # "Backup before write" safety net (default ON). Snapshot the EXACT files
    # about to be tagged BEFORE mutating them, so a bad apply is recoverable via
    # restore-tags. Previously this toggle was dead — the value reached the
    # config but nothing acted on it, so users had a false sense of safety.
    backup_path = None
    if config.backup_before_write and not dry:
        backup_path = _auto_backup_before_apply(analysis_data)

    stats = apply_ml_tags(
        analysis_data, config,
        on_progress=_emit_progress,
        dry_run=dry,
    )
    result = asdict(stats)
    if backup_path is not None:
        result["backup_path"] = str(backup_path)
    return result


def _auto_backup_before_apply(analysis_data: dict) -> Path | None:
    """Snapshot the tags of every file in the apply set to a timestamped backup
    under the data dir, and record it in the user's backup history. Returns the
    backup path, or None when there is nothing to back up. Raises if the backup
    file itself can't be written — we must NOT proceed to mutate tags when the
    requested safety backup failed."""
    from datetime import datetime  # noqa: PLC0415

    from vibechek import backup_history  # noqa: PLC0415
    from vibechek.config import DATA_DIR  # noqa: PLC0415
    from vibechek.tagger import backup_tag_files  # noqa: PLC0415

    tracks = analysis_data.get("tracks") or []
    paths = [t.get("path") for t in tracks if isinstance(t, dict) and t.get("path")]
    if not paths:
        return None
    backups_dir = DATA_DIR / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output = backups_dir / f"pre-apply-{stamp}.json"
    stats = backup_tag_files(paths, output, on_progress=_emit_progress)
    try:
        common = os.path.commonpath([str(p) for p in paths])
        backup_history.record(common, output, stats.backed_up)
    except Exception as e:  # noqa: BLE001
        log.warning("Could not record pre-apply backup in history: %s", e)
    return output


def _backup_tags(params: dict) -> dict:
    from vibechek import backup_history
    from vibechek.tagger import backup_tags

    library = Path(params["path"])
    output = Path(params["output_path"])
    stats = backup_tags(library, output, on_progress=_emit_progress)

    # Record in the user's backup history so the Tags view can list it.
    try:
        backup_history.record(library, output, stats.backed_up)
    except Exception as e:  # noqa: BLE001
        log.warning("Could not record backup in history: %s", e)

    return asdict(stats)


def _restore_tags(params: dict) -> dict:
    from vibechek.tagger import restore_tags

    # Forward the user's tagging config so the plain restore path honours
    # id3_text_encoding too (mirrors _restore_tags_with_remap). Without it
    # restore_tags falls back to a fresh TaggingConfig() (UTF-8) and silently
    # re-encodes every MP3 text frame as UTF-8 — empty in Rekordbox 5 / UTF-16
    # setups — on the standard "Restore tags" button.
    cfg = VibechekConfig.load().tagging
    stats = restore_tags(
        Path(params["backup_path"]),
        on_progress=_emit_progress,
        config=cfg,
    )
    return asdict(stats)


def _restore_tags_with_remap(params: dict) -> dict:
    """Restore a tag backup with auto-remap for moved libraries.

    Params: {backup_path: str, library_root: str}. The Tags view exposes this
    as the "Restore (auto-detect moved files)" flow — the user picks both the
    backup JSON and the directory they want to restore *into*, and the tagger
    figures out which on-disk file matches each backup entry.
    """
    from vibechek.tagger import restore_tags_with_remap

    # Forward the user's tagging config so the remap-restore path honours
    # id3_text_encoding (otherwise it defaults to UTF-8 and silently re-encodes
    # MP3 text frames — empty in Rekordbox 5 / UTF-16 setups — on the exact
    # path used after a library move). Loaded from disk so the wired toggle
    # reaches the restorer.
    cfg = VibechekConfig.load().tagging
    stats = restore_tags_with_remap(
        Path(params["backup_path"]),
        Path(params["library_root"]),
        on_progress=_emit_progress,
        config=cfg,
    )
    return asdict(stats)


def _download_models(params: dict) -> dict:
    from vibechek.analyzer import download_models
    from vibechek.config import MODELS_DIR

    target = Path(params["models_dir"]) if params.get("models_dir") else MODELS_DIR
    # Engine-aware: "onnx" fetches the converted .onnx heads + backbone; default
    # essentia_tf fetches the .pb set. Without this the ONNX engine downloads
    # the wrong models and then can't find its .onnx files.
    engine = _valid_engine(params.get("engine"))
    descriptors = download_models(target, on_progress=_emit_progress, engine=engine)
    return {"models_dir": str(target), "models": list(descriptors.keys())}


def _setup_onnx_engine(params: dict) -> dict:
    """One-click, self-healing ONNX engine setup (offline-first).

    Does everything needed for `inference_engine="onnx"` to work, in order, with
    a `progress` notification at each stage so the GUI can show a live dialog:

      1. Stage the BUNDLED converted heads into ``<models>/onnx`` (their own
         subdir, so they never collide with the essentia ``.pb`` set). Cleans
         interrupted ``.partial`` leftovers + overwrites stale heads.
      2. Ensure the ONNX engine environment is installed — the WSL distro
         (Windows) or the native managed venv (Linux/macOS). Installs only if
         not already usable, so a re-click is a fast no-op.
      3. Fetch ONLY the EffNet backbone from essentia (the heads are bundled and
         NOT hosted upstream). The download never deletes a good cached file.
      4. Verify readiness via the ONNX preflight.

    Cancellable. Returns {ok, ready, staged, bundle_source, reasons_not_ready}.
    Optional `vibechek_source` (existing local directory only) overrides where
    the native venv install gets vibechek from — CI/dev use; WSL ignores it.
    """
    from vibechek import onnx_backend  # noqa: PLC0415
    from vibechek.analyzer import download_models  # noqa: PLC0415
    from vibechek.config import MODELS_DIR  # noqa: PLC0415
    from vibechek.platform import IS_WINDOWS  # noqa: PLC0415
    from vibechek.preflight import preflight  # noqa: PLC0415

    # Validate the optional CI/dev source override BEFORE staging starts so a
    # bad param fails fast as INVALID_PARAMS (native install branch only — the
    # WSL branch always installs from GitHub).
    source_override = _valid_vibechek_source(params)

    total = 4

    # 1. Stage bundled heads (local, fast).
    _emit_progress(1, total, "Staging bundled ONNX models…")
    staged = onnx_backend.stage_bundled_onnx_heads(
        MODELS_DIR, on_progress=lambda d, t, m: _emit_progress(1, total, m)
    )

    # 2. Ensure the ONNX engine environment (install only if not already usable).
    _emit_progress(2, total, "Checking the ONNX engine environment…")
    cancellation.check()
    if IS_WINDOWS:
        from vibechek.wsl import detect_wsl, install_vibechek_in_wsl  # noqa: PLC0415

        st = detect_wsl(quick=False, venv_subdir="venv-onnx")
        distro = _validate_distro(params.get("distro"), "") or st.usable_distro
        if not distro and st.distros:
            distro = st.distros[0].name
        if not distro:
            raise RuntimeError(
                "No WSL distro found. Run the standard WSL setup first, then set "
                "up the ONNX engine."
            )
        already = next(
            (d for d in st.distros
             if d.name == distro and d.vibechek_installed and d.essentia_installed),
            None,
        )
        if already is None:
            _emit_progress(2, total, f"Installing the ONNX engine in {distro} (one-time)…")
            res = install_vibechek_in_wsl(
                distro, engine="onnx",
                on_progress=lambda d, t, m: _emit_progress(2, total, m),
            )
            # install_vibechek_in_wsl RETURNS {ok: False, error: ...} on failure
            # (it does not raise). Without checking it we'd continue to the
            # download + preflight and replace the installer's specific, actionable
            # reason (network/disk/pip) with the generic preflight string. Capture
            # and short-circuit so the GUI can show the real cause.
            if isinstance(res, dict) and not res.get("ok"):
                pf = preflight(None, quick_wsl=True, engine="onnx")
                return {
                    "ok": False,
                    "ready": False,
                    "error": res.get("error"),
                    "cancelled": bool(res.get("cancelled")),
                    "staged": staged.get("staged", []),
                    "bundle_source": staged.get("source"),
                    "reasons_not_ready": pf.reasons_not_ready,
                    "analyze_via": pf.analyze_via,
                }
    else:
        from vibechek.native_install import (  # noqa: PLC0415
            install_essentia_native,
            probe_native_venv,
        )

        nv = probe_native_venv("onnx")
        if not (nv.essentia_installed and nv.vibechek_installed):
            _emit_progress(2, total, "Installing the ONNX engine (one-time)…")
            res = install_essentia_native(
                engine="onnx",
                on_progress=lambda d, t, m: _emit_progress(2, total, m),
                vibechek_source=source_override,
            )
            # install_essentia_native also RETURNS {ok: False, error: ...} on
            # failure rather than raising — same short-circuit as the WSL branch.
            if isinstance(res, dict) and not res.get("ok"):
                pf = preflight(None, quick_wsl=False, engine="onnx")
                return {
                    "ok": False,
                    "ready": False,
                    "error": res.get("error"),
                    "cancelled": bool(res.get("cancelled")),
                    "staged": staged.get("staged", []),
                    "bundle_source": staged.get("source"),
                    "reasons_not_ready": pf.reasons_not_ready,
                    "analyze_via": pf.analyze_via,
                }

    # 3. Fetch ONLY the EffNet backbone (heads are bundled/staged).
    _emit_progress(3, total, "Fetching the EffNet backbone…")
    cancellation.check()
    download_models(
        MODELS_DIR, engine="onnx",
        on_progress=lambda d, t, m: _emit_progress(3, total, m),
    )

    # 4. Verify the engine can actually analyze.
    _emit_progress(4, total, "Verifying ONNX engine…")
    pf = preflight(None, quick_wsl=False, engine="onnx")
    return {
        "ok": bool(pf.ready),
        "ready": bool(pf.ready),
        # `error` is part of the schema on every path: None on success, the
        # installer's specific reason on an install-step failure (set in the
        # short-circuit returns above). The frontend prefers res.error when set.
        "error": None,
        "cancelled": False,
        "staged": staged.get("staged", []),
        "bundle_source": staged.get("source"),
        "reasons_not_ready": pf.reasons_not_ready,
        "analyze_via": pf.analyze_via,
    }


def _active_engine(params: dict) -> str:
    """The inference engine whose venv the opt-in genre setup should target.

    An explicit request param wins: the UI sends its LIVE selection, which can
    lead the saved config by the 500 ms autosave debounce (and `VibechekConfig.
    load()` never raises, so a config-based fallback-on-exception was dead
    code that silently ignored the param)."""
    explicit = params.get("inference_engine")
    if explicit in ("essentia_tf", "onnx", "native"):
        return explicit
    try:
        return _valid_engine(VibechekConfig.load().analysis.inference_engine)
    except Exception:  # noqa: BLE001
        return "essentia_tf"


def _setup_genre_engine(params: dict, *, kind: str) -> dict:
    """Shared one-click setup for the opt-in genre engines.

    `kind` is "clap" (pure-audio CLAP+kNN student: torch+laion-clap + 2.2 GB
    checkpoint) or "resolver" (online genre lookup: ddgs + beautifulsoup4, two
    small packages). Both install into the ACTIVE analysis venv so one worker can run them
    alongside essentia/onnx. Cancellable; emits `progress`. Windows → WSL;
    Linux/macOS → the native managed venv (same paths, no WSL).
    """
    from vibechek.platform import IS_WINDOWS  # noqa: PLC0415

    engine = _active_engine(params)
    # The native engine analyzes IN-PROCESS in the frozen sidecar on Windows —
    # a Python that can never import the torch/laion-clap (or the ddgs/bs4)
    # this setup would install into a WSL venv. Without this guard the
    # user sat through a multi-GB "successful" setup whose feature then
    # silently never activated (_maybe_load_clap swallows the ImportError and
    # falls back to Discogs). Refuse honestly instead.
    if IS_WINDOWS and engine == "native":
        return {
            "ok": False, "ready": False,
            "error": (
                "The advanced genre model and the online genre lookup aren't "
                "supported with the native (in-process) engine yet: their extras install "
                "into a WSL environment the native analyzer can't use. "
                "Switch the inference engine to ONNX Runtime or "
                "Essentia·TensorFlow (both analyze via WSL on Windows) to "
                "use them."
            ),
            "cancelled": False,
        }
    if not IS_WINDOWS:
        from vibechek.native_install import (  # noqa: PLC0415
            setup_clap_native,
            setup_resolver_native,
        )

        native_fn = setup_clap_native if kind == "clap" else setup_resolver_native
        res = native_fn(on_progress=_emit_progress, engine=engine)
        ok = bool(res.get("ok"))
        return {
            "ok": ok, "ready": ok,
            "error": res.get("error"),
            "cancelled": bool(res.get("cancelled")),
            "tail": res.get("tail"),
        }

    from vibechek.wsl import (  # noqa: PLC0415
        detect_wsl,
        setup_clap_in_wsl,
        setup_resolver_in_wsl,
    )

    venv_subdir = engine_venv_subdir(engine)
    st = detect_wsl(quick=False, venv_subdir=venv_subdir)
    distro = _validate_distro(params.get("distro"), "") or st.usable_distro
    if not distro and st.distros:
        distro = st.distros[0].name
    if not distro:
        return {"ok": False, "ready": False,
                "error": "No WSL distro found. Run the standard WSL setup first."}

    fn = setup_clap_in_wsl if kind == "clap" else setup_resolver_in_wsl
    res = fn(distro, on_progress=_emit_progress, engine=engine)
    ok = bool(res.get("ok"))
    return {
        "ok": ok, "ready": ok,
        "error": res.get("error"),
        "cancelled": bool(res.get("cancelled")),
        "distro": distro,
        "tail": res.get("tail"),
    }


def _setup_clap_engine(params: dict) -> dict:
    """One-click setup for the pure-audio CLAP genre student (opt-in, ~2.2 GB)."""
    return _setup_genre_engine(params, kind="clap")


def _setup_genre_resolver(params: dict) -> dict:
    """One-click setup for the online genre lookup (opt-in, two small packages)."""
    return _setup_genre_engine(params, kind="resolver")


def _get_config(_params: dict) -> dict:
    """Load config from disk (or defaults if no file exists yet).

    Attaches `config_warnings` at the TRANSPORT level (not a config field, so it
    never round-trips back to disk on save): the notes `VibechekConfig.load()`
    collected while snapping invalid/cross-platform saved values back to
    defaults. Without this the GUI renders a silently-reverted default as if the
    user chose it — Settings shows a one-time "some saved settings were invalid
    and reset" toast off this list.

    Also attaches `load_failed: true` when the config file EXISTS but could not
    be read. That is categorically worse than a snapped-back value: the payload
    below is FACTORY DEFAULTS standing in for settings that are still on disk,
    so a client that treats it as the user's baseline will autosave those
    defaults straight over them. useConfigPersistence reads this flag to hold
    its debounced autosave; the key is omitted entirely on the healthy path.
    """
    cfg = VibechekConfig.load()
    payload = _config_to_jsonable(cfg)
    warnings = getattr(cfg, "load_warnings", None)
    if warnings:
        payload["config_warnings"] = list(warnings)
    if getattr(cfg, "load_failed", False):
        payload["load_failed"] = True
    return payload


def _config_load_failure() -> VibechekConfig | None:
    """The on-disk config's load-failure marker, or None when it reads fine.

    `VibechekConfig.save()` refuses to overwrite the file THAT INSTANCE failed
    to load — a guard that only fires on a load -> mutate -> save round trip.
    Every config the RPC writes is built from the CLIENT's dict instead
    (`_from_dict`), so it carries no marker at all and save()'s guard is
    structurally blind to this path: the GUI's debounced autosave would happily
    flatten an unreadable config.json with factory defaults. Ask disk directly.
    """
    cfg = VibechekConfig.load()
    return cfg if getattr(cfg, "load_failed", False) else None


def _adopt_load_failure(cfg: VibechekConfig, failed: VibechekConfig | None) -> None:
    """Copy a load-failure marker onto a client-built config before a forced save.

    Without this, `save(force=True)` sees no marker, skips the quarantine
    branch, and the unreadable bytes are gone for good. With it, the original
    file is renamed aside as `<name>.corrupt-<timestamp>` first — which is the
    whole point of making "overwrite anyway" an explicit choice.
    """
    if failed is None:
        return
    cfg.load_failed = True
    cfg.load_failed_path = failed.load_failed_path
    cfg.load_failed_reason = failed.load_failed_reason


def _save_config(params: dict) -> dict:
    """Persist a VibechekConfig dict to disk. Returns the saved file path.

    Refuses (INVALID_PARAMS) when the file on disk exists but can't be read,
    unless `force` is set — see `_config_load_failure`. The refusal is raised
    HERE rather than left to `VibechekConfig.save()`'s ConfigSaveRefused so the
    user gets exactly one error for one cause; save()'s own guard stays as the
    library-level backstop for load->mutate->save callers.
    """
    data = params.get("config", {})
    # Guard the payload type explicitly: a non-dict (list/str/number) would hit
    # `_from_dict`'s `.get(...)` and raise AttributeError, which the dispatcher
    # classifies as APP_ERROR (-32000) + a traceback. A malformed `config`
    # payload is a caller bug, so surface it as INVALID_PARAMS instead.
    if not isinstance(data, dict):
        raise InvalidParams("'config' must be an object")
    force = bool(params.get("force"))
    failed = _config_load_failure()
    if failed is not None and not force:
        raise InvalidParams(
            "The saved settings file could not be read; refusing to overwrite "
            f"it. Fix or remove {failed.load_failed_path} first."
        )
    cfg = VibechekConfig._from_dict(data)
    if force:
        _adopt_load_failure(cfg, failed)
    path = cfg.save(force=force)
    return {"saved_to": str(path)}


def _restore_default_config(_params: dict) -> dict:
    """Reset config to defaults and save.

    This IS the deliberate "overwrite it anyway" path for an unreadable config
    (ConfigSaveRefused names it), so it never refuses — but it must still adopt
    the load-failure marker so save() quarantines the unreadable bytes as
    `<name>.corrupt-<timestamp>`. A bare `VibechekConfig().save()` carries no
    marker, so the branch never ran and the user's only copy of their settings
    was destroyed by the button that promises to hand it back.
    """
    cfg = VibechekConfig()
    _adopt_load_failure(cfg, _config_load_failure())
    path = cfg.save(force=True)
    return {"saved_to": str(path), "config": _config_to_jsonable(cfg)}


def _cancel_operation(_params: dict) -> dict:
    """Request cancellation of the currently running long operation."""
    kind = cancellation.cancel()
    return {"cancelled": kind}


# ---------------------------------------------------------------------------
# Library state — recent libraries + auto-load last analysis
# ---------------------------------------------------------------------------


def _library_state(_params: dict) -> dict:
    """Return the recent-libraries list. Used by the GUI's startup screen."""
    from vibechek import library_state

    state = library_state.load_state()
    return {"recent": [asdict(r) for r in state.recent]}


def _forget_library(params: dict) -> dict:
    """Remove a library from the recent list."""
    from vibechek import library_state

    removed = library_state.forget(params["path"])
    return {"removed": removed}


def _rename_library(params: dict) -> dict:
    """Set a friendly display name on a recent library.

    Params: {path: str, name: str}. Returns {renamed: bool, record?: {...}}.
    A no-op `renamed=False` when the path isn't in the recent list — this
    is an instant non-cancellable op so the GUI can fire-and-forget after
    inline edits.
    """
    from vibechek import library_state

    path = params["path"]
    name = str(params.get("name") or "")
    record = library_state.rename_library(path, name)
    if record is None:
        return {"renamed": False}
    return {"renamed": True, "record": asdict(record)}


def _tag_library(params: dict) -> dict:
    """Replace the user-assigned tag list on a recent library.

    Params: {path: str, tags: list[str]}. Returns {tagged: bool, record?:
    {...}}. `tagged=False` when the path isn't in the recent list. Tags
    are de-duplicated and stripped server-side — callers can pass raw
    user input.
    """
    from vibechek import library_state

    path = params["path"]
    tags = params.get("tags") or []
    if not isinstance(tags, list):
        raise InvalidParams("tags must be a list of strings")
    record = library_state.tag_library(path, [str(t) for t in tags])
    if record is None:
        return {"tagged": False}
    return {"tagged": True, "record": asdict(record)}


def _doctor(_params: dict) -> dict:
    """Render the `vibechek doctor` diagnostic report as paste-friendly markdown.

    The UI's planned "Copy diagnostic" button calls this and writes the
    string straight to the clipboard. Schema: {"markdown": str}.
    """
    from vibechek.doctor import build_report, render_markdown
    return {"markdown": render_markdown(build_report())}


def _sha256_file(path: Path) -> str:
    """Stream a file's SHA256 in 1 MiB chunks (avoid slurping 100+ MB weights)."""
    import hashlib as _hashlib

    h = _hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _optional_onnx_filenames() -> set[str]:
    """ONNX files `download-models` fetches BEST-EFFORT, so their absence is not
    a broken install.

    Authoritative source is model_download.py's own `required` expression in
    `_download_onnx_set`: a head's `.onnx` weights are required except
    `genre_discogs400.onnx` (the backbone already emits genre), and a head's
    class-label `.json` is required only for `genre_discogs400` (without those
    400 labels the engine loads "ready" and silently emits no genre).

    Mirrors `vibechek.cli._optional_onnx_filenames`; a test pins the two
    together so they cannot drift.
    """
    from vibechek.analyzer import _ONNX_HEAD_STEMS

    optional = {"genre_discogs400.onnx"}
    optional.update(
        f"{stem}.json" for stem in _ONNX_HEAD_STEMS if stem != "genre_discogs400"
    )
    return optional


def _verify_models(params: dict) -> dict:
    """Verify the downloaded model files' SHA256 against the pinned table.

    Engine-aware: the ONNX-family engines (``onnx`` AND ``native``, which runs
    the same ONNX bundle through the native venv) stage their heads + backbone
    under ``<models>/onnx`` and never download the essentia ``.pb`` set, so
    verifying the flat ``.pb``/``.json`` files for such an install would report
    every file "missing" (a false alarm) while never integrity-checking the
    ``.onnx`` files the analyze pipeline actually loads. `native` is the Windows
    default, so leaving it out of this branch false-alarmed the whole default
    platform. We pick the file set from the active engine (``params['engine']``
    if given, else config.inference_engine).

    Returns {"results": [{name, suffix, ok, expected, computed}, ...], "engine": ...}.
    `ok=True` for files matching the pinned digest, `ok=None` for files we have
    no pin for yet (the essentia table is populated on the release build),
    `ok=False` for actual mismatches or missing required files. The ONNX
    backbone IS pinned (`model_download.BACKBONE_ONNX_SHA256`) and is checked
    like every other file — it is the first thing the ONNX stack loads.
    """
    from vibechek.config import MODELS_DIR

    engine = _valid_engine(
        params.get("engine"), default=VibechekConfig.load().analysis.inference_engine
    )

    results: list[dict] = []

    if engine in ("onnx", "native"):
        from vibechek.analyzer import (
            _ONNX_HEAD_STEMS,
            _ONNX_SUBDIR,
            MODEL_SHA256_ONNX,
        )
        from vibechek.model_download import BACKBONE_ONNX_SHA256
        from vibechek.onnx_backend import BACKBONE_ONNX_FILENAME

        onnx_dir = MODELS_DIR / _ONNX_SUBDIR
        # Backbone (.onnx) + each converted head (.onnx + class-label .json).
        filenames = [BACKBONE_ONNX_FILENAME]
        for stem in _ONNX_HEAD_STEMS:
            filenames.append(f"{stem}.onnx")
            filenames.append(f"{stem}.json")

        # The backbone's pin lives in model_download (it is FETCHED from
        # upstream, not converted here by scripts/convert_heads_to_onnx.py), so
        # it is deliberately absent from MODEL_SHA256_ONNX. Looking it up there
        # therefore always missed, and the GUI integrity check reported the one
        # file the whole ONNX stack loads first as "no pin" — the tamper check
        # it exists for never ran on it. cli.py's verify-models already uses the
        # real pin; this table makes the two agree.
        pins = {**MODEL_SHA256_ONNX, BACKBONE_ONNX_FILENAME: BACKBONE_ONNX_SHA256}
        optional = _optional_onnx_filenames()

        for fname in filenames:
            path = onnx_dir / fname
            expected = pins.get(fname)
            if not path.exists():
                if fname in optional:
                    # download-models fetches these best-effort and does not
                    # error when they fail, so calling them missing here told a
                    # healthy install it was broken. ok=None (not False) keeps
                    # them out of the GUI's failure count.
                    results.append({
                        "name": fname, "suffix": "onnx", "ok": None,
                        "reason": "optional-missing",
                    })
                    continue
                results.append({
                    "name": fname, "suffix": "onnx", "ok": False,
                    "reason": "missing",
                })
                continue
            computed = _sha256_file(path)
            if expected is None:
                # A head we haven't pinned yet (the conversion pass populates
                # these); report informational ok=None rather than a scary
                # failure. The backbone is NOT in this branch any more.
                results.append({
                    "name": fname, "suffix": "onnx", "ok": None,
                    "computed": computed,
                    "reason": "no pin (unpinned head)",
                })
            else:
                results.append({
                    "name": fname, "suffix": "onnx",
                    "ok": computed.lower() == expected.lower(),
                    "expected": expected, "computed": computed,
                })
        return {"results": results, "engine": engine}

    # essentia_tf: the flat .pb / .json set in the models dir.
    from vibechek.analyzer import MODEL_SHA256, MODELS

    for name in MODELS:
        for suffix in ("pb", "json"):
            path = MODELS_DIR / f"{name}.{suffix}"
            if not path.exists():
                results.append({
                    "name": name, "suffix": suffix, "ok": False,
                    "reason": "missing",
                })
                continue
            computed = _sha256_file(path)
            expected = MODEL_SHA256.get(name, {}).get(suffix)
            if expected is None:
                results.append({
                    "name": name, "suffix": suffix, "ok": None,
                    "computed": computed,
                    "reason": "no pin (release-build pass populates these)",
                })
            else:
                results.append({
                    "name": name, "suffix": suffix,
                    "ok": computed.lower() == expected.lower(),
                    "expected": expected, "computed": computed,
                })
    return {"results": results, "engine": engine}


def _list_profiles(_params: dict) -> dict:
    """Return the built-in DJ profiles. Used by Settings to render a picker."""
    from vibechek.profiles import list_profiles
    return {"profiles": list_profiles()}


def _load_profile(params: dict) -> dict:
    """Apply a built-in profile to the user's config + save.

    Params: {name: str}. Returns the new config dict + the profile that was
    applied. Raises INVALID_PARAMS for unknown profile names.
    """
    from vibechek.profiles import load_profile
    try:
        result = load_profile(str(params["name"]))
    except KeyError as e:
        raise InvalidParams(f"Unknown profile: {e}") from e
    return result


def _count_new_tracks(params: dict) -> dict:
    """How many audio files on disk are *not* in the saved analysis?

    Params: {library_path: str}. Returns {new_count, total_count,
    analyzed_count}. Compares the current filesystem against the most
    recent saved analysis report so the GUI can show a "🆕 86 new tracks"
    banner without re-running ML.

    Cheap: just walks the filesystem and reads one JSON file — no decoding,
    no fingerprinting. Safe to call after every library load.
    """
    from vibechek import library_state
    from vibechek.utils import find_audio_files

    library_path = Path(params["library_path"])
    if not library_path.exists():
        # Don't raise — the GUI calls this opportunistically after every
        # library load and we shouldn't blow up if the user just unplugged
        # an external drive.
        return {"new_count": 0, "total_count": 0, "analyzed_count": 0,
                "reason": "library path missing"}

    state = library_state.load_state()
    record = next((r for r in state.recent if r.path == str(library_path)), None)

    # Walk the filesystem first — that's the "total" we're comparing against.
    try:
        on_disk = find_audio_files(library_path)
    except (OSError, FileNotFoundError) as e:
        return {"new_count": 0, "total_count": 0, "analyzed_count": 0,
                "reason": str(e)}
    total = len(on_disk)
    # Compare by basename rather than full path. A library the user MOVED
    # (D:/Music → E:/Music, or renamed the drive) has different absolute paths
    # for the same files, so full-path equality would report every track as
    # "new" the moment the folder moves. Basenames survive the move. Trade-off:
    # two distinct files with the same name in different subfolders collapse to
    # one key — acceptable for a cheap "🆕 N new" banner (the incremental
    # analyze itself still keys on full path).
    on_disk_names = {p.name for p in on_disk}

    if record is None:
        # No prior analysis means every file is "new" — but emitting that as
        # a banner is misleading (the user hasn't analyzed anything yet, so
        # there's nothing to be "new" relative to). Surface zero new so the
        # banner stays hidden; the empty-state UI already handles the "no
        # analysis yet" case.
        return {"new_count": 0, "total_count": total, "analyzed_count": 0,
                "reason": "no prior analysis"}

    try:
        report = library_state.load_analysis(record)
    except library_state.AnalysisUnreadable as e:
        # Present-but-unreadable (locked/corrupt): don't claim the file is
        # simply "missing" (which reads as "never analyzed") — say why the
        # banner can't be computed so the number isn't silently wrong. Plain
        # wording; the raw OS error is DEMOTED to the log.
        log.warning("Saved analysis unreadable (new-count skipped): %s", e.cause)
        return {"new_count": 0, "total_count": total, "analyzed_count": 0,
                "reason": "the saved analysis couldn't be read right now"}
    if not report:
        return {"new_count": 0, "total_count": total, "analyzed_count": 0,
                "reason": "analysis file missing"}

    analyzed_names = {
        Path(t["path"]).name
        for t in (report.get("tracks") or [])
        if t.get("path")
    }
    # "New" = on disk now AND not in the saved analysis (by basename, so a
    # moved library doesn't read as all-new). We don't count tracks that
    # vanished from disk as "new" (a negative number would be silly); the GUI's
    # incremental analyze handles ghost pruning.
    new_count = len(on_disk_names - analyzed_names)
    return {
        "new_count": new_count,
        "total_count": total,
        "analyzed_count": len(analyzed_names & on_disk_names),
    }


def _load_recent_analysis(params: dict) -> dict:
    """Load a saved analysis JSON by library path, or by analysis_path."""
    from vibechek import library_state

    if "library_path" in params:
        state = library_state.load_state()
        record = next(
            (r for r in state.recent if r.path == params["library_path"]),
            None,
        )
        if not record:
            return {"loaded": False, "reason": "library not in recents"}
        try:
            report = library_state.load_analysis(record)
        except library_state.AnalysisUnreadable as e:
            # Plain, actionable reason (the GUI shows it verbatim); the raw
            # OS error is DEMOTED to the log.
            log.warning("Saved analysis unreadable for %s: %s",
                        params["library_path"], e.cause)
            return {
                "loaded": False,
                # A locked/transient read failure — genuinely worth retrying once
                # the lock clears, so flag it for the GUI's "Try again" affordance.
                # (The other failure branches below — not-in-recents, missing,
                # malformed — are terminal and stay non-retryable.)
                "retryable": True,
                "reason": (
                    "Vibechek couldn't read the saved analysis for this library "
                    "right now — close anything that might be locking the file "
                    "(antivirus, cloud sync) and try again."
                ),
            }
    elif "analysis_path" in params:
        path = Path(params["analysis_path"])
        if not path.exists():
            return {"loaded": False, "reason": "file not found"}
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            return {"loaded": False, "reason": str(e)}
    else:
        return {"loaded": False, "reason": "missing library_path or analysis_path"}

    if report is None:
        return {"loaded": False, "reason": "analysis file missing or corrupt"}
    return {"loaded": True, "report": report}


def _resolve_genre_conflicts(params: dict) -> dict:
    """Resolve genre-source conflicts the user has reviewed, persisting the
    decision to the saved analysis so it survives a reload.

    params: {"library_path": str, "items": [{"path": str, "action": "approve"|"revert"}]}
      - "approve": accept the reconciled genre as final (mark source "approved").
      - "revert":  put the genre back to the file's existing tag.
    Either way `ml_genre_conflict` is cleared, so the track leaves the review
    queue. This NEVER writes file tags — it only resolves the in-library review
    state; the existing apply_ml_tags flow (backup-first) writes to disk.

    Returns {"ok", "requested", "matched", "updated": int, "tracks": [updated
    TrackAnalysis...]} so the GUI can sync the exact persisted records. `ok` is
    False when NOTHING was persisted (with a `reason`): a resolve that matched
    none of the selected paths must not look like a success.
    """
    from vibechek import library_state  # noqa: PLC0415
    from vibechek.genres import split_tag_genre  # noqa: PLC0415

    library_path = str(params.get("library_path") or "")
    actions: dict[str, str] = {}
    for it in params.get("items") or []:
        if isinstance(it, dict) and it.get("path"):
            actions[str(it["path"])] = "revert" if it.get("action") == "revert" else "approve"
    # Every ok:false return carries `requested`/`matched` too: the GUI reads
    # them to word its "0 of N resolved" message, and two of the branches used
    # to omit them — so an early refusal arrived with a DIFFERENT payload shape
    # than a late one and those fields read as undefined.
    if not library_path or not actions:
        return {"ok": False, "reason": "missing library_path or items",
                "requested": len(actions), "matched": 0,
                "updated": 0, "tracks": []}

    state = library_state.load_state()
    record = next((r for r in state.recent if r.path == library_path), None)
    if not record:
        return {"ok": False, "reason": "library not in recents",
                "requested": len(actions), "matched": 0,
                "updated": 0, "tracks": []}
    matched = 0
    updated: list[dict] = []
    # Serialized against import_tag_priors (and a second resolve): both do a
    # whole-report load -> mutate -> save, and the last writer used to silently
    # discard the other's decisions.
    try:
        with library_state.analysis_mutation(record) as report:
            if not report:
                return {"ok": False, "reason": "no saved analysis for library",
                        "requested": len(actions), "matched": 0,
                        "updated": 0, "tracks": []}

            for t in report.get("tracks") or []:
                if t.get("path") not in actions:
                    continue
                matched += 1
                ml = t.get("ml_analysis")
                if not ml:
                    continue
                if actions[t["path"]] == "revert":
                    tag = ((t.get("existing_tags") or {}).get("genre") or "").strip()
                    if tag:
                        parent, sub = split_tag_genre(tag)
                        ml["ml_genre"], ml["ml_subgenre"] = parent, sub
                        ml["ml_genre_source"] = "tag"
                else:
                    ml["ml_genre_source"] = "approved"
                ml["ml_genre_conflict"] = False
                updated.append(t)

            if updated:
                library_state.save_analysis(record, report)
    except library_state.AnalysisUnreadable as e:
        # Don't clobber a locked/corrupt saved analysis with a partial resolve —
        # and tell the user why, so they retry once the lock clears instead of
        # thinking their whole analysis is gone.
        return {"ok": False,
                "reason": f"saved analysis is unreadable ({e.cause}) — could not "
                          "resolve; retry once any lock on it clears",
                "requested": len(actions), "matched": 0,
                "updated": 0, "tracks": []}

    if not updated:
        # Nothing was written. Returning ok:true here made the GUI clear the
        # selection and toast "Approved 0 genres" as a success — the DJ's
        # decisions silently didn't persist. The realistic trigger is an
        # in-place organize: the store now holds post-move paths while the saved
        # report still holds the pre-move ones, so every path misses.
        reason = (
            f"none of the {len(actions)} selected tracks are in the saved "
            "analysis — re-analyze this library after organizing it, then "
            "resolve again"
            if matched == 0 else
            f"none of the {matched} matched tracks have ML analysis to resolve"
        )
        return {"ok": False, "reason": reason, "requested": len(actions),
                "matched": matched, "updated": 0, "tracks": []}

    return {"ok": True, "requested": len(actions), "matched": matched,
            "updated": len(updated), "tracks": updated}


def _import_tag_priors(params: dict) -> dict:
    """Import a Rekordbox collection XML as tag-tier priors for a library.

    params: {"library_path": str, "xml_path": str, "genre_source_policy"?: str,
             "genre_ml_override_confidence"?: float}

    Parses the XML (genre / Tonality / MIK "Energy N" in Comments), merges the
    values into the saved analysis records' existing_tags (genre supersedes at
    the tag tier with genre_origin="rekordbox"; key/energy only fill), re-runs
    the genre + key reconciliation on the affected records, persists the
    analysis in place, and saves the priors to a sidecar so every future
    analyze of this library re-applies them (see tag_priors module docstring).
    NEVER writes file tags.

    Returns {"ok", "xml_tracks", "matched", "updated", "tracks": [updated
    TrackAnalysis...]} so the GUI can sync exactly what changed.
    """
    from vibechek import library_state, tag_priors  # noqa: PLC0415
    from vibechek.cdj_export import CdjExportError  # noqa: PLC0415

    library_path = str(params.get("library_path") or "")
    xml_path = str(params.get("xml_path") or "")
    if not library_path or not xml_path:
        return {"ok": False, "reason": "missing library_path or xml_path",
                "xml_tracks": 0, "matched": 0, "updated": 0, "tracks": []}

    state = library_state.load_state()
    record = next((r for r in state.recent if r.path == library_path), None)
    if not record:
        return {"ok": False, "reason": "library not in recents",
                "xml_tracks": 0, "matched": 0, "updated": 0, "tracks": []}
    try:
        priors = tag_priors.parse_rekordbox_collection(xml_path)
    except CdjExportError as e:
        return {"ok": False, "reason": str(e),
                "xml_tracks": 0, "matched": 0, "updated": 0, "tracks": []}
    except OSError as e:
        return {"ok": False, "reason": f"could not read XML: {e}",
                "xml_tracks": 0, "matched": 0, "updated": 0, "tracks": []}

    policy = _valid_genre_policy(params.get("genre_source_policy"))
    override = _clamp01(params.get("genre_ml_override_confidence", 0.90), 0.90)

    # Serialized against resolve_genre_conflicts (and a second import): both do
    # a whole-report load -> mutate -> save, and the last writer used to
    # silently discard the other's work. The priors SIDECAR merge below is the
    # same read-modify-write shape on a second file, so it rides the same lock.
    try:
        with library_state.analysis_mutation(record) as report:
            if not report:
                return {"ok": False, "reason": "no saved analysis for library",
                        "xml_tracks": 0, "matched": 0, "updated": 0, "tracks": []}

            updated, matched = tag_priors.apply_priors_to_report(
                report, priors, policy, override,
            )

            if updated:
                library_state.save_analysis(record, report)
            # Persist (merge over any earlier import) even when nothing changed
            # NOW — the sidecar is what makes future re-analyzes keep the import.
            merged_sidecar = {**tag_priors.load_priors(record.analysis_path), **priors}
            tag_priors.save_priors(record.analysis_path, merged_sidecar)
    except library_state.AnalysisUnreadable as e:
        # Same guard as _resolve_genre_conflicts: a locked/corrupt saved
        # analysis must not be silently overwritten by the import, and the user
        # deserves an actionable reason rather than "no saved analysis".
        return {"ok": False,
                "reason": f"saved analysis is unreadable ({e.cause}) — import "
                          "not applied; retry once any lock on it clears",
                "xml_tracks": 0, "matched": 0, "updated": 0, "tracks": []}

    return {"ok": True, "xml_tracks": len(priors), "matched": matched,
            "updated": len(updated), "tracks": updated}


# ---------------------------------------------------------------------------
# Undo journals (organize / dedupe-move / dedupe-trash)
# ---------------------------------------------------------------------------


def _list_journals(params: dict) -> dict:
    """List recent operation journals so the GUI can offer 'Undo'.

    Returns {"journals": [{path, kind, started_at, root, move_count,
    trash_count}, ...]}, most recent first.
    """
    from vibechek import journal
    limit = int(params.get("limit", 50))
    return {"journals": journal.list_journals(limit=limit)}


def _revert_journal(params: dict) -> dict:
    """Reverse the moves recorded in a journal. Cancellable.

    Params: {journal_path: str}. Moves files back to their original locations
    (skips entries whose destination is gone or whose origin is now occupied).
    Trash entries can't be auto-restored and are reported in
    `trashed_not_reverted`. Returns the revert summary.
    """
    from vibechek import journal
    try:
        return journal.revert_journal(
            Path(params["journal_path"]),
            on_progress=_emit_progress,
        )
    except cancellation.CancelledError as e:
        # Same contract as _organize / _handle_duplicates: a cancelled revert
        # has already moved SOME files back. The GUI rewrites its in-memory
        # track paths from `reverted_pairs`, so dropping the partial summary
        # left the store pointing at organized paths for files that are now
        # back at their originals — silently stale until a re-scan.
        partial = getattr(e, "partial_summary", None)
        if partial is not None:
            partial["cancelled"] = True
            return partial
        raise


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def _get_log_tail(params: dict) -> dict:
    """Return the most recent log lines so the GUI can show them after an error."""
    from vibechek import logging_setup

    n = int(params.get("n", 200))
    return {
        "log_file": str(logging_setup.LOG_FILE),
        "lines": logging_setup.tail(n),
    }


def _backup_history(_params: dict) -> dict:
    """List every tag backup the user has made via Vibechek."""
    from vibechek import backup_history

    return backup_history.to_dict(backup_history.load())


def _forget_backup(params: dict) -> dict:
    """Drop a backup from the history (does not delete the file itself)."""
    from vibechek import backup_history

    removed = backup_history.forget(params["backup_path"])
    return {"removed": removed}


def _config_to_jsonable(cfg: VibechekConfig) -> dict:
    """asdict + stringify Paths so the GUI gets pure JSON."""
    from vibechek.config import _stringify_paths
    return _stringify_paths(asdict(cfg))


def _load_analysis_payload(params: dict) -> dict:
    """Either inline `analysis` or path to JSON file."""
    if "analysis" in params:
        return params["analysis"]
    if "analysis_path" in params:
        # Guard the client-supplied path: a missing file or a directory would
        # otherwise surface as an opaque OSError/IsADirectoryError → APP_ERROR.
        # Classify it as a caller error (ValueError → INVALID_PARAMS) with a
        # clear message instead.
        ap = Path(params["analysis_path"])
        if not ap.exists():
            raise InvalidParams(f"analysis_path does not exist: {ap}")
        if not ap.is_file():
            raise InvalidParams(f"analysis_path is not a file: {ap}")
        return json.loads(ap.read_text(encoding="utf-8"))
    raise InvalidParams("params must include 'analysis' (object) or 'analysis_path' (string)")


METHODS: dict[str, Callable[[dict], Any]] = {
    "ping": _ping,
    "version": _version,
    "system_info": _system_info,
    "engine_gpu_status": _engine_gpu_status,
    "worker_budget": _worker_budget,
    "preflight": _preflight,
    "wsl_status": _wsl_status,
    "install_wsl": _install_wsl,
    "increase_wsl_memory": _increase_wsl_memory,
    "install_vibechek_in_wsl": _install_vibechek_in_wsl,
    "upgrade_vibechek_in_wsl": _upgrade_vibechek_in_wsl,
    "install_cuda_libs_in_wsl": _install_cuda_libs_in_wsl,
    "install_essentia_native": _install_essentia_native,
    "native_venv_status": _native_venv_status,
    "repair_wsl_shim": _repair_wsl_shim,
    "scan_directory": _scan_directory,
    "scan_only": _scan_only,
    "analyze_directory": _analyze_directory,
    "find_duplicates": _find_duplicates,
    "handle_duplicates": _handle_duplicates,
    "plan_organization": _plan_organization,
    "organize": _organize,
    "prune_empty_folders": _prune_empty_folders,
    "apply_ml_tags": _apply_ml_tags,
    "backup_tags": _backup_tags,
    "restore_tags": _restore_tags,
    "restore_tags_with_remap": _restore_tags_with_remap,
    "download_models": _download_models,
    "setup_onnx_engine": _setup_onnx_engine,
    "setup_clap_engine": _setup_clap_engine,
    "setup_genre_resolver": _setup_genre_resolver,
    "get_config": _get_config,
    "save_config": _save_config,
    "restore_default_config": _restore_default_config,
    "cancel_operation": _cancel_operation,
    "library_state": _library_state,
    "forget_library": _forget_library,
    "load_recent_analysis": _load_recent_analysis,
    "resolve_genre_conflicts": _resolve_genre_conflicts,
    "import_tag_priors": _import_tag_priors,
    "rename_library": _rename_library,
    "tag_library": _tag_library,
    "count_new_tracks": _count_new_tracks,
    "get_log_tail": _get_log_tail,
    "backup_history": _backup_history,
    "forget_backup": _forget_backup,
    "doctor": _doctor,
    "verify_models": _verify_models,
    "list_profiles": _list_profiles,
    "load_profile": _load_profile,
    "list_journals": _list_journals,
    "revert_journal": _revert_journal,
}

# Methods that run long ops and should be cancellable.
_CANCELLABLE_METHODS = {
    "analyze_directory": "analyze",
    "scan_only": "analyze",
    "find_duplicates": "dedupe",
    # handle_duplicates physically MOVES/TRASHES files and its loops call
    # cancellation.check() (vibechek.duplicates). Those checks only go live when
    # the dispatcher has begun a cancellation kind for the method — otherwise the
    # Cancel button is inert and a destructive batch can't be stopped. Use a kind
    # distinct from find_duplicates' 'dedupe' so the busy-rejection messaging is
    # accurate and the move/trash op is gated by _LONG_OP_LOCK.
    "handle_duplicates": "dedupe-handle",
    "organize": "organize",
    "apply_ml_tags": "tag",
    "backup_tags": "backup",
    "restore_tags": "restore",
    "restore_tags_with_remap": "restore",
    "download_models": "download-models",
    "install_wsl": "install-wsl",
    "install_vibechek_in_wsl": "install-essentia",
    "upgrade_vibechek_in_wsl": "install-essentia",
    "install_cuda_libs_in_wsl": "install-cuda",
    "install_essentia_native": "install-essentia",
    "setup_onnx_engine": "install-essentia",
    "setup_clap_engine": "install-essentia",
    "setup_genre_resolver": "install-essentia",
    "revert_journal": "revert",
}

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
APP_ERROR = -32000


def _dispatch(request: dict[str, Any]) -> None:
    """Run a single request handler. Called from the thread pool.

    Writes the response (or error) directly via _write_message. Long ops
    register with the cancellation module so the user-facing Cancel button
    works.
    """
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    if not method:
        # Per JSON-RPC 2.0 the server must NOT reply to a notification (no id),
        # even on error. The handler-exception branches already guard this; the
        # early returns must too, or an id-less malformed request gets an illegal
        # {"id": null, ...} error frame.
        if req_id is not None:
            _err(req_id, INVALID_REQUEST, "Missing 'method'")
        return

    handler = METHODS.get(method)
    if handler is None:
        if req_id is not None:
            _err(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")
        return

    # Validate params SHAPE once, before toggling any cancellation state. Every
    # handler immediately does `params.get(...)`; a non-object params (JSON
    # array/string/number) raises AttributeError, which is NOT in the
    # (TypeError, KeyError, ValueError) branch below and would otherwise leak a
    # full traceback as APP_ERROR (-32000) instead of a clean INVALID_PARAMS.
    # Running this before the begin()/end() block keeps cancellation state from
    # being touched for a rejected request.
    if not isinstance(params, dict):
        if req_id is not None:
            _err(req_id, INVALID_PARAMS, "'params' must be an object")
        return

    # Protocol-level correlation id (optional). The GUI stamps long-op requests
    # with a client-generated `op_id`; every progress / track_analyzed
    # notification emitted while that op runs echoes it back (_emit_progress),
    # so each dialog can filter the shared event stream down to ITS op instead
    # of leaning on the single-long-op invariant alone. Popped for EVERY method
    # so handlers never see a protocol-level key; recorded only for cancellable
    # ops — short ops interleave on the thread pool and must not claim the
    # process-wide singleton.
    op_id = params.pop("op_id", None)
    if op_id is not None and not isinstance(op_id, str):
        op_id = str(op_id)  # forgiving — a buggy client shouldn't kill its op
    if op_id:
        op_id = op_id[:128]  # defensive cap: it rides on every progress frame
    else:
        op_id = None

    kind = _CANCELLABLE_METHODS.get(method)
    if kind is not None:
        # The cancellation module is a process-wide singleton (one flag, one
        # `_current_kind`). If a second cancellable op tries to run while one
        # is already in progress, `begin()` would clobber the first's kind and
        # then `end()` from op 1 would clear the flag for op 2. Reject the
        # second op cleanly instead.
        with _LONG_OP_LOCK:
            existing = cancellation.current_kind()
            if existing is not None:
                # Same notification guard as the rest of _dispatch — never reply
                # to an id-less request, even with a busy error.
                if req_id is not None:
                    _err(
                        req_id,
                        INVALID_REQUEST,
                        f"Another long-running operation ({existing!r}) is already "
                        f"in progress. Cancel it before starting {kind!r}.",
                        data={"busy": True, "running": existing},
                    )
                return
            cancellation.begin(kind, op_id)
            # Fresh op → fresh throttle clock, so its first progress tick isn't
            # suppressed by the previous op's last-emit timestamp.
            _reset_progress_throttle()

    try:
        result = handler(params)
    except cancellation.CancelledError as e:
        # Per JSON-RPC 2.0 the server must not reply to a notification (no id),
        # even on failure. The success path already guards this; mirror it on
        # every error branch so a failed notification stays silent.
        if req_id is not None:
            _err(req_id, APP_ERROR, str(e), data={"cancelled": True})
    except UserFacingError as e:
        # A handler shaped this error deliberately: a plain headline, the
        # technical detail DEMOTED (not deleted — logs still get the full
        # traceback), a recovery `kind`, and any machine-readable option flags.
        # The shell renders `data.headline` + a "Try again"/"Restart"/details
        # affordance keyed off `data.kind`; the message stays the headline so a
        # consumer that ignores `data` still shows something readable.
        log.warning("User-facing error in method %s: %s", method, e.headline)
        log.debug("User-facing error detail for %s: %s", method, e.detail)
        if req_id is not None:
            _err(req_id, APP_ERROR, e.headline, data=e.to_error_data())
    except (FileNotFoundError, NotADirectoryError) as e:
        # A missing folder / file or unmounted drive is user input, not a
        # server fault — surface a clean param error, not an APP_ERROR carrying
        # a scary traceback. Common in the GUI when a recent library lives on a
        # removed USB / unmounted network share, or a saved tag-backup file was
        # deleted. (FileNotFoundError/NotADirectoryError are OSError subclasses,
        # so they bypass the ValueError branch below and would otherwise hit the
        # generic Exception handler.)
        log.info("Path not found in method %s: %s", method, e)
        if req_id is not None:
            _err(req_id, INVALID_PARAMS, str(e))
    except InvalidParams as e:
        # rpc's OWN param validation raised this — a genuine caller error.
        log.info("Invalid params to method %s: %s", method, e)
        if req_id is not None:
            _err(req_id, INVALID_PARAMS, f"Invalid params: {e}")
    except (TypeError, KeyError) as e:
        # A missing required key (`params["x"]`) or a wrong-typed param access is
        # caller-shaped — correctly INVALID_PARAMS.
        log.info("Invalid params to method %s: %s", method, e)
        if req_id is not None:
            _err(req_id, INVALID_PARAMS, f"Invalid params: {e}")
    except ValueError as e:
        # A ValueError that ISN'T our explicit InvalidParams marker bubbled up out
        # of deep library code — e.g. a truncated/corrupt tag-backup JSON that
        # tagger raises ValueError for, or a corrupt analysis file json.loads
        # can't parse. That's a server-side INTERNAL fault, not "you sent bad
        # params": mislabeling it INVALID_PARAMS (and logging "Invalid params")
        # misdirects both the user and support triage. Report internal semantics.
        log.exception("Internal error handling method %s", method)
        if req_id is not None:
            _err(req_id, INTERNAL_ERROR, str(e), data={"traceback": traceback.format_exc()})
    except Exception as e:  # noqa: BLE001
        log.exception("Handler raised for method %s", method)
        if req_id is not None:
            _err(req_id, APP_ERROR, str(e), data={"traceback": traceback.format_exc()})
    else:
        if req_id is not None:
            try:
                _ok(req_id, result)
            except Exception as e:  # noqa: BLE001
                # A result that fails to SERIALIZE (a set/bytes json.dumps
                # can't handle, NaN with a strict encoder, …) used to escape
                # into the fire-and-forget executor future — no response frame,
                # no log line, and the GUI's promise for this id hung forever.
                # Always answer: fall back to a structured error (itself
                # guarded — if even that fails there is nothing more we can do
                # beyond logging).
                log.exception("Result serialization failed for method %s", method)
                try:
                    _err(req_id, APP_ERROR, f"Result not serializable: {e}")
                except Exception:  # noqa: BLE001
                    log.exception("Could not send the serialization-error reply")
    finally:
        if kind is not None:
            cancellation.end()


# ---------------------------------------------------------------------------
# Startup hygiene: install-path probe
# ---------------------------------------------------------------------------


# Substrings (case-insensitive) that almost always mean the install lives on a
# virtual filesystem with no mmap support — PyInstaller bootloader can hang
# or crash on first launch loading shared libs from these paths.
_RISKY_PATH_SUBSTRINGS: tuple[str, ...] = (
    "my drive",   # Google Drive File Stream
    "googledrive",
    "onedrive",
    "icloud",
    "dropbox",    # also virtual under "Online-only" mode
)

# Heuristic thresholds. > 200 chars is a real Windows MAX_PATH ceiling concern
# (CreateProcess / dlopen quirks); > 2 spaces is anecdotal but correlates
# strongly with bizarre quoting bugs in downstream Popen invocations.
_RISKY_PATH_MAX_LEN: int = 200
_RISKY_PATH_MAX_SPACES: int = 2


_DEFAULT_EXECUTABLE: Any = object()  # sentinel — see _probe_install_path docstring


def _probe_install_path(executable: Any = _DEFAULT_EXECUTABLE) -> dict | None:
    """Inspect `sys.executable` for known-problematic install locations.

    Returns a `notify`-shaped params dict (without the JSON-RPC envelope), or
    `None` if the path looks fine. Caller wraps in `{"jsonrpc":..., "method":
    "notify", "params": ...}` and writes to stdout.

    The probe is intentionally cheap and conservative — false positives here
    are mildly annoying (a banner appears that the user dismisses), but a
    missed positive means the sidecar may hang on first launch with no
    explanation.

    Pass `None` (or `""`) explicitly to mean "no resolvable path" — that's
    the PyInstaller-frozen edge case where `sys.executable` is falsy and
    we have nothing to inspect.
    """
    if executable is _DEFAULT_EXECUTABLE:
        path = sys.executable
    else:
        path = executable
    if not path:
        return None
    # We compare against a normalized form so e.g. "C:/Users/dj/My Drive"
    # and "C:\\Users\\dj\\My Drive" both match the substring rule.
    norm = path.replace("\\", "/")
    norm_lower = norm.lower()

    reasons: list[str] = []
    for needle in _RISKY_PATH_SUBSTRINGS:
        if needle in norm_lower:
            # Capitalize for the human-readable detail. We don't need to
            # preserve the exact original casing — the path itself is in the
            # `path` field already.
            reasons.append(f"contains '{needle}'")
            break  # one match is enough; further substrings would be redundant
    if path.count(" ") > _RISKY_PATH_MAX_SPACES:
        reasons.append(f"has {path.count(' ')} spaces in the path")
    if len(path) > _RISKY_PATH_MAX_LEN:
        reasons.append(f"is {len(path)} characters long (>{_RISKY_PATH_MAX_LEN})")

    if not reasons:
        return None

    return {
        "level": "warning",
        "message": (
            "Vibechek is installed in a location that may cause launch "
            "issues. If the app behaves erratically, try reinstalling to "
            "a simple path like C:\\Vibechek\\."
        ),
        "detail": "Install path " + ", ".join(reasons) + ".",
        "path": path,
        "reasons": reasons,
    }


def _silence_native_logs() -> None:
    """Reduce native stdout noise that breaks JSON-RPC framing.

    TensorFlow, CUDA, and essentia C++ code write directly to fd 1 via
    `printf()` / `fprintf(stdout, ...)`, bypassing Python's `sys.stdout`
    and our `_StdoutWriter` lock. When that happens mid-frame, the Rust
    side's line-delimited JSON parser sees a malformed line and (until
    the Rust-side fix) loses the response that follows.

    These env vars only suppress the loudest sources — they MUST be set
    before any of the offending libraries import. Setting them here in
    `serve()` is early enough because we only import `tensorflow` /
    `essentia` lazily inside the method handlers.
    """
    # 0=all, 1=info, 2=warning, 3=error+. 3 silences the noisy device-init
    # and op-placement logs TF emits to stdout on startup.
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
    # NVIDIA cuDNN's own logger. 0=disable, 3=error+.
    os.environ.setdefault("CUDNN_LOGLEVEL_DBG", "0")
    # CUDA driver runtime: suppress non-fatal log messages.
    os.environ.setdefault("CUDA_MODULE_LOADING", "LAZY")
    # One math thread, before numpy loads here. The workers inherit it. The note in
    # `vibechek.analyzer` says why.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


def _cleanup_stale_tempfiles() -> None:
    """Best-effort sweep of `vibechek-wsl-*` files older than 24h.

    `_stage_script_for_wsl` and `run_vibechek_in_wsl` write tempfiles
    that are normally `unlink`'d in a `finally` block, but a hard kill (Tauri
    crash, OS reboot, force-quit) leaks them. Sweeps `%TEMP%` so they don't
    accumulate over months.
    """
    import tempfile as _tempfile
    import time as _time
    try:
        tmp = Path(_tempfile.gettempdir())
        cutoff = _time.time() - 24 * 3600
        for pattern in ("vibechek-wsl-*.sh", "vibechek-wsl-pid-*.txt",
                        "vibechek-wsl-*.json"):
            for f in tmp.glob(pattern):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except OSError:
                    pass
    except Exception as e:  # noqa: BLE001
        log.debug("Tempfile sweep failed (non-fatal): %s", e)


def _request_stream():
    """The app's requests, on a handle nothing else in this process uses.

    Whatever looks at standard input waits for the read this loop is always
    blocked in. On Windows that is every analysis worker as it starts, which left
    an analysis without a single finished track.
    """
    try:
        return open(private_stdin(), encoding="utf-8", errors="replace")
    except OSError as e:
        log.warning("Reading requests from the shared standard input: %s", e)
        return sys.stdin


def serve(stdin=None, stdout=None) -> None:
    """Read JSON-RPC requests from stdin and write responses to stdout.

    The dispatch loop is single-threaded (reads from stdin) but each request
    is handed to a thread pool, so a long operation (analyze, dedupe) doesn't
    block fast requests (config, system_info, preflight). The stdout writer
    is mutex-protected so concurrent threads never tear each other's frames.

    Blocks until EOF on stdin (i.e. parent process closes our stdin).
    """
    # Silence native (TF/CUDA/essentia) printf-to-stdout noise BEFORE any
    # of those libraries get a chance to import. Setting these
    # after first import is a no-op — the libs cache the value.
    _silence_native_logs()

    # Configure logging early so anything emitted during startup goes to file
    try:
        from vibechek import logging_setup
        logging_setup.configure()
    except Exception:  # noqa: BLE001
        # Logging is nice-to-have; don't take down the sidecar over it
        pass

    # Sweep stale tempfiles from previous sidecar runs. Cheap;
    # bounded by `vibechek-wsl-*` glob + 24h age cutoff. If sidecar was
    # force-killed mid-WSL-install, these accumulate forever.
    _cleanup_stale_tempfiles()

    out_stream = stdout or sys.stdout
    if stdin:
        _serve_requests(stdin, out_stream)
        return
    with _request_stream() as requests:
        _serve_requests(requests, out_stream)


def _serve_requests(stdin, out_stream) -> None:
    """Say that the engine is ready, then answer requests until they end."""
    # Force UTF-8 on the JSON-RPC channel — do NOT rely on PYTHONUTF8 reaching us.
    # In the packaged desktop app the sidecar is launched WITHOUT a console; in
    # that console-less/frozen configuration Python can still pick the legacy
    # ANSI code page (cp1252 on Windows) for sys.stdin even though the Rust shell
    # sets PYTHONUTF8=1. Non-ASCII track paths the GUI sends back over stdin
    # (accented artist names — "Tiësto", "Ultra Naté", "Années 90") then decode
    # as mojibake ("TiÃ«sto"), so Path.exists() fails and organize/tag report
    # every such file "not found" and silently skip it. cli.py already forces
    # UTF-8 on stdout/stderr but not stdin; pin both here so the channel is
    # UTF-8 regardless of entry point. A test-supplied StringIO/queue stub has no
    # reconfigure() (or is already text) — leave it alone.
    for _stream in (stdin, out_stream):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    global _writer
    _writer = _StdoutWriter(out_stream)

    # Announce ourselves so the host knows the sidecar is alive
    _write_message({
        "jsonrpc": "2.0",
        "method": "ready",
        "params": {"version": __version__, "methods": sorted(METHODS.keys())},
    })

    # Probe our own install path for known-bad locations. If
    # PyInstaller's bootloader is going to hang or crash on first launch
    # (My Drive, OneDrive, iCloud, > 200 char paths, etc.), warn the user
    # so they can move the install before hitting it. Non-blocking: this is
    # a `notify` event the frontend can route to its notification store.
    warning = _probe_install_path()
    if warning is not None:
        _write_message({
            "jsonrpc": "2.0",
            "method": "notify",
            "params": warning,
        })

    log.info("Sidecar serving on stdin/stdout (workers=%d, methods=%d)",
             _DISPATCH_WORKERS, len(METHODS))

    pool = ThreadPoolExecutor(max_workers=_DISPATCH_WORKERS, thread_name_prefix="rpc")
    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue

            try:
                request = json.loads(line)
            except json.JSONDecodeError as e:
                _err(None, PARSE_ERROR, f"Parse error: {e}")
                continue

            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                _err(request.get("id") if isinstance(request, dict) else None,
                     INVALID_REQUEST, "Invalid request (must be JSON-RPC 2.0)")
                continue

            pool.submit(_dispatch, request)
    finally:
        log.info("Sidecar shutting down (stdin closed)")
        # Signal the cooperative cancellation flag BEFORE tearing down the
        # pool. `cancel_futures=True` only drops QUEUED futures, not the one
        # already executing — an in-flight analyze / WSL install would
        # otherwise keep running (and its spawned subprocesses orphaned) after
        # the sidecar's stdin closed. Setting the cancel flag gives the running
        # long-op loop (which checks cancellation.is_cancelled()) a chance to
        # unwind and kill its children.
        try:
            cancellation.cancel()
        except Exception:  # noqa: BLE001
            pass
        pool.shutdown(wait=False, cancel_futures=True)


__all__ = ["serve", "METHODS"]
