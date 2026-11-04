"""Background worker service for motus.leap."""

import asyncio
import inspect
import json
from core.utils import fast_dumps
import logging
import os
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, List, Dict

from models.config import TubeManagerConfig
from models.scheduled_job import ScheduledJob
from core.config_manager import ConfigManager
from services import cron_util
from services.job_store import load_jobs, update_job

# Reused for secret redaction in scheduler error surfacing (M3, P3 contract).
try:
    from services.ai_chat import _redact as _redact
except Exception:  # pragma: no cover
    def _redact(text):
        return text or ""

log = logging.getLogger(__name__)

# Socket timeouts do not bound the complete fetch (DNS, pagination, lock waits).
READ_JOB_TIMEOUT_SECONDS = 15 * 60
READ_JOB_ACTIONS = frozenset({"sync_playlists", "scan_duplicates", "scan_misplaced", "full_cluster_scan", "diagnose_failures"})


def _best_thumbnail_local(thumbs: Optional[dict]) -> str:
    """Prefer the highest-resolution YouTube thumbnail available (no API cost).

    Local copy of youtube_service._best_thumbnail so the worker need not import
    the service module at module load time.
    """
    if not thumbs:
        return ""
    for key in ("maxres", "standard", "high", "medium", "default"):
        url = (thumbs or {}).get(key, {}).get("url") if isinstance(thumbs, dict) else None
        if url:
            return url
    return ""

def _is_retryable_error(exc: Exception) -> bool:
    """Check if an exception is retryable (429 rate limit or 5xx server errors)."""
    # Check for HTTP status codes in common exception patterns
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code is not None:
        return status_code == 429 or (500 <= status_code < 600)

    # Check for googleapiclient HttpError
    if hasattr(exc, "resp") and hasattr(exc.resp, "status"):
        status = exc.resp.status
        return status == 429 or (500 <= status < 600)

    # Check exception message for rate-limit / server-error indicators
    msg = str(exc).lower()
    return "429" in msg or "rate limit" in msg or "500" in msg or "503" in msg or "502" in msg or "504" in msg


async def _retry_with_backoff(coro_fn, max_retries: int = 3, base_delay: float = 1.0, label: str = "API call") -> Any:
    """Execute a coroutine with exponential backoff retry for retryable errors.

    Args:
        coro_fn: A callable that returns a coroutine (not yet awaited).
        max_retries: Maximum number of retry attempts.
        base_delay: Base delay in seconds (doubles each retry).
        label: Human-readable label for logging.

    Returns:
        The result of the coroutine.

    Raises:
        The last exception if all retries are exhausted.
    """
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            return await coro_fn()
        except Exception as e:
            last_exc = e
            if attempt < max_retries and _is_retryable_error(e):
                delay = base_delay * (2 ** attempt)  # 1s, 2s, 4s
                log.warning(f"[WORKER] {label} failed (attempt {attempt + 1}/{max_retries + 1}): {e}. Retrying in {delay}s...")
                await asyncio.sleep(delay)
            else:
                raise
    raise last_exc  # should not reach here, but safety net


def get_formatted_mappings(config) -> dict[str, Any]:
    raw = config.channel_mappings if hasattr(config, "channel_mappings") else {}
    formatted: list[dict[str, Any]] = []
    
    if isinstance(raw, dict):
        formatted.extend(
            {
                "channel": channel_id,
                "channel_id": channel_id,
                "playlist": playlist_id,
            }
            for channel_id, playlist_id in raw.items()
        )
    elif isinstance(raw, list):
        for item in raw:
            channel_id = item.get("channel_id") or item.get("channel") or ""
            playlist_id = item.get("playlist") or item.get("playlist_id") or ""
            formatted.append({
                "channel": channel_id,
                "channel_id": channel_id,
                "playlist": playlist_id,
            })
    return {"mappings": formatted}


def _load_staging_sort_rules(playlist_titles: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Load the existing channel-name/keyword sorter and add live playlist titles.

    The maintenance scan previously consulted only ``config.channel_mappings``
    (channel IDs). That omitted sortable staging videos whose destination is
    known by the long-standing channel-name or title keyword rules.
    """
    try:
        from services.watch_later_service import load_rules_and_mappings
        channel_rules, category_to_id = load_rules_and_mappings()
    except Exception as exc:
        log.warning("[SCAN] Could not load staging sort rules: %s", exc)
        channel_rules, category_to_id = {}, {}

    for playlist_id, title in playlist_titles.items():
        if playlist_id and title:
            category_to_id.setdefault(str(title), str(playlist_id))
    return channel_rules, category_to_id


def _resolve_misplaced_target(
    *,
    video_title: str,
    channel_id: str,
    channel_title: str,
    current_playlist_id: str,
    current_playlist_title: str,
    channel_id_mappings: dict[str, str],
    playlist_titles: dict[str, str],
    channel_name_rules: dict[str, str],
    category_to_id: dict[str, str],
) -> tuple[str | None, str | None, str | None]:
    """Return a safe suggested destination, reason, and match type."""
    from services.playlist_protection import is_staging_playlist

    target = None
    reason = None
    match_type = None
    if isinstance(channel_id_mappings, dict):
        target = channel_id_mappings.get(channel_id) or channel_id_mappings.get(channel_title)
        if target:
            reason = f"Channel {channel_title or channel_id} maps to {playlist_titles.get(target, target)}"
            match_type = "channel_id"

    # Category playlists remain protected. Broader name/keyword classification
    # is intentionally limited to inbox-style playlists such as 1~Sort.
    if not target and is_staging_playlist(current_playlist_id, current_playlist_title):
        try:
            from services.watch_later_service import classify_video
            match = classify_video(
                video_title or "",
                channel_title or "",
                channel_name_rules,
                category_to_id,
            )
            target = match.get("target_playlist_id")
            reason = match.get("matched_by")
            match_type = match.get("match_type")
        except Exception as exc:
            log.warning("[SCAN] Could not classify staging video %s: %s", video_title, exc)

    target_title = playlist_titles.get(target, target) if target else ""
    if (
        not target
        or target == current_playlist_id
        or is_staging_playlist(target, target_title)
    ):
        return None, None, None
    return str(target), str(reason or "Sorting rule matched"), str(match_type or "rule")


class BackgroundWorker:
    def __init__(self, youtube_service, manager, config_manager, task_queue):
        self._youtube_service = youtube_service
        self.manager = manager
        self.config_manager = config_manager
        self.task_queue = task_queue
        self.background_tasks_running = False
        self.current_task_name = None
        self._current_task: Optional[asyncio.Task] = None
        self._cancel_requested = False
        self._progress_path = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) / "job_progress.json"
        self._progress: dict[str, Any] = self._load_progress()
        if self._progress.get("state") == "running":
            self._progress.update({"state": "interrupted", "message": "Interrupted by service restart; retry is available."})
            self._save_progress()
        # Playlist cache for AI mode

    def _load_progress(self) -> dict[str, Any]:
        try:
            return json.loads(self._progress_path.read_text(encoding="utf-8"))
        except Exception:
            return {"state": "idle", "completed": 0, "total": 0, "failures": []}

    def _save_progress(self) -> None:
        try:
            self._progress_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._progress_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._progress, indent=2), encoding="utf-8")
            os.replace(tmp, self._progress_path)
        except Exception as exc:
            log.warning("[WORKER] Unable to persist job progress: %s", exc)

    def progress_snapshot(self) -> dict[str, Any]:
        return dict(self._progress)

    async def _record_progress(self, **updates: Any) -> None:
        self._progress.update(updates)
        self._progress["updated_at"] = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(self._save_progress)
        try:
            await self.manager.broadcast(fast_dumps({"type": "job_progress", **self._progress}))
        except Exception:
            pass

    async def start(self) -> None:
        """Launch the in-process scheduler ticker (P3).

        Started once from app lifespan alongside process_background_tasks().
        The scheduler fires due enabled jobs directly through ``_execute_job``
        — it does NOT enqueue them on the interactive task_queue.
        """
        if getattr(self, "_scheduler_task", None) is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())
            log.info("[SCHED] job scheduler started")

    async def stop(self) -> None:
        """Cancel the scheduler ticker (best-effort shutdown)."""
        task = getattr(self, "_scheduler_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _scheduler_loop(self) -> None:
        """Wake at the soonest enabled job's next_run and fire it.

        Never lets an exception escape — a crash here would kill scheduling,
        so every iteration is wrapped and logged.
        """
        while True:
            try:
                jobs = load_jobs()
                enabled = [j for j in jobs if j.enabled]
                # Recompute next_run for any job missing it (e.g. after edits).
                for j in enabled:
                    if j.next_run is None and cron_util.cron_valid(j.cron):
                        nxt = cron_util.next_run(j.cron)
                        j.next_run = nxt.isoformat() if nxt else None
                        update_job(j)

                if not enabled:
                    await asyncio.sleep(30)
                    continue

                now = datetime.now()
                due = [j for j in enabled
                       if j.next_run and datetime.fromisoformat(j.next_run) <= now]
                upcoming = sorted(
                    (j for j in enabled if j.next_run
                     and datetime.fromisoformat(j.next_run) > now),
                    key=lambda j: j.next_run or "",
                )

                if due:
                    for job in due:
                        try:
                            await self._execute_job(job)
                        except asyncio.CancelledError:
                            # The scheduler task itself was cancelled (shutdown).
                            # Let it propagate so the loop stops cleanly.
                            raise
                        except Exception as e:
                            log.error("[SCHED] job %s failed: %s", job.id, _redact(str(e)))
                    # Loop immediately to catch anything else now due.
                    continue

                if upcoming:
                    sleep_s = max(1.0, (
                        datetime.fromisoformat(upcoming[0].next_run) - now
                    ).total_seconds())
                    # Cap the wake-up so restarts/edits are noticed within a minute.
                    sleep_s = min(sleep_s, 60.0)
                else:
                    sleep_s = 30.0
                await asyncio.sleep(sleep_s)
            except asyncio.CancelledError:
                log.info("[SCHED] scheduler cancelled")
                raise
            except Exception as e:
                log.error("[SCHED] scheduler loop error (continuing): %s", _redact(str(e)))
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    raise

    async def _execute_job(self, job: "ScheduledJob") -> None:
        """Run a single scheduled job through the shared handler dispatch.

        Tracks last_run/last_status, bumps last_scan_time for scan actions, and
        recomputes next_run so the schedule rolls forward (P3 §4).

        The dispatch runs as a tracked ``self._current_task`` (mirroring the
        interactive queue consumer) so an in-flight scheduled run can be
        hard-cancelled via ``cancel_in_flight()`` (Dave's "hard cancel").
        """
        action = job.task.type
        payload = job.task.payload or {}
        self.current_task_name = f"scheduled:{job.name}"
        try:
            log.info("[SCHED] firing job %s (%s)", job.name, action)
            self._current_task = asyncio.create_task(self._dispatch_action(action, payload))
            try:
                await self._current_task
                job.last_status = "ok"
            except asyncio.CancelledError:
                # A hard-cancel (cancel_in_flight) stopped this run. Swallow the
                # CancelledError here so it does NOT propagate out of _execute_job
                # (which would kill the whole _scheduler_loop — its outer handler
                # catches Exception, not BaseException/CancelledError). The
                # finally block below already resets task state + persists.
                job.last_status = "cancelled"
                log.info("[SCHED] job %s cancelled", job.id)
            except Exception as e:
                job.last_status = f"error: {_redact(str(e))[:200]}"
                log.error("[SCHED] job %s error: %s", job.id, job.last_status)
        finally:
            self.current_task_name = None
            self._current_task = None
            self._cancel_requested = False
            job.last_run = datetime.now(timezone.utc).isoformat()
            nxt = cron_util.next_run(job.cron) if cron_util.cron_valid(job.cron) else None
            job.next_run = nxt.isoformat() if nxt else None
            try:
                update_job(job)
            except Exception as e:
                log.error("[SCHED] failed to persist job %s: %s", job.id, e)

    async def _dispatch_action(self, action: str, payload: dict) -> Any:
        """Single source of truth for running an action (scheduled or Run-now).

        Mirrors the action->handler mapping in process_background_tasks
        (background_worker.py:194-207) so the same handler set is exercised.
        """
        if action == "full_cluster_scan":
            return await self.full_cluster_scan(payload)
        if action == "diagnose_failures":
            return await self.diagnose_failures(payload)
        if action == "apply_rules":
            return await self.apply_rules(payload)
        if action == "sync_playlists":
            return await self.sync_playlists(payload)
        if action == "scan_duplicates":
            result = await self.scan_duplicates(payload)
            await self.manager.broadcast(fast_dumps({"type": "result", "data": result}))
            return result
        if action == "scan_misplaced":
            result = await self.scan_misplaced(payload)
            await self.manager.broadcast(fast_dumps({"type": "result", "data": result}))
            return result
        # Destructive actions (move_video/delete_video/remove_duplicates) are
        # only reachable here if a job was created WITH the confirm_destructive
        # gate (P1-2). Per the informed-consent boundary they execute WITHOUT a
        # per-run confirm. They are executed via the bulk-ops service.
        if action in ("move_video", "delete_video", "remove_duplicates"):
            from api.bulk_operations_impl import BulkOperationsService
            svc = BulkOperationsService(self.config_manager.config, self.config_manager)
            if action == "move_video":
                return await svc.move_video(
                    payload["video_id"],
                    target_playlist_id=payload.get("to_playlist"),
                    source_playlist_id=payload.get("from_playlist"),
                )
            if action == "delete_video":
                return await svc.delete_video(payload["video_id"], payload["playlist_id"])
            if action == "remove_duplicates":
                # If dupe ids were captured at schedule time, delete those; else
                # scan now (best-effort), then delete.
                del_ids = payload.get("duplicate_video_ids") or []
                pid = payload.get("playlist_id", "")
                if not del_ids and self.youtube_service:
                    try:
                        from services.ai_chat import _tool_find_duplicates
                        dup = _tool_find_duplicates(self.youtube_service, pid)
                        for g in dup.get("duplicate_groups", []):
                            del_ids.extend(g.get("video_ids", []))
                    except Exception:
                        pass
                deleted = 0
                for vid in del_ids:
                    ok = await svc.delete_video(vid, pid)
                    if ok:
                        deleted += 1
                return {"deleted": deleted}
        raise ValueError(f"unknown job action '{action}'")

    def cancel_current_task(self):
        """Request cancellation of the currently running task.

        Does two things:
        1. Sets the cooperative cancel flag so long-running handlers can stop
           at their next checkpoint (they check ``self._cancel_requested``).
        2. Drains the queue so tasks waiting to run are dropped.
        3. Hard-cancels the in-flight asyncio.Task so it stops even if a
           handler is blocked and not checking the flag.
        """
        self._cancel_requested = True
        self.current_task_name = None
        # Drain the queue so pending tasks are cleared
        while not self.task_queue.empty():
            try:
                self.task_queue.get_nowait()
                self.task_queue.task_done()
            except asyncio.QueueEmpty:
                break
        # Hard-cancel the in-flight task (cooperative checks may be mid-await)
        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()
        log.info("[WORKER] Cancel requested — current task will stop, queue drained")

    def cancel_in_flight(self) -> bool:
        """Hard-cancel the currently running scheduled/Run-now job (Dave's
        "hard cancel"), if one is in flight.

        Mirrors the cooperative flag + hard asyncio.Task.cancel() of
        cancel_current_task(), but deliberately does NOT drain the manual
        task_queue (scheduled jobs run outside that queue, so there is nothing
        to drain) — this only stops a run that is actively executing.

        Returns True if a run was cancelled, False if none was in flight.
        """
        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()
            self._cancel_requested = True
            log.info("[SCHED] in-flight job cancelled")
            return True
        return False

    @property
    def youtube_service(self):
        try:
            import app
            return getattr(app, "youtube_service", self._youtube_service)
        except Exception:
            return self._youtube_service

    async def _broadcast_status(self):
        """Broadcast a structured worker status for the dashboard Scan Details panel.

        Drives the live Queued Tasks / Active Workers / System Activity indicators
        over the existing WebSocket channel so the UI updates without polling /api/stats.
        """
        try:
            await self.manager.broadcast(fast_dumps({
                "type": "status",
                "state": "running" if self.current_task_name else "idle",
                "current_task": self.current_task_name,
                "running": 1 if self.current_task_name else 0,
                "pending": self.task_queue.qsize(),
            }))
        except Exception:
            pass

    async def process_background_tasks(self):
        """Process background tasks from the queue."""
        self.background_tasks_running = True
        
        while True:
            try:
                # Check if cancel was requested before picking up a new task
                if self._cancel_requested:
                    await self._safe_broadcast({"type": "log", "message": "[AGENT] Cancel acknowledged — no new tasks will run."})
                    self._cancel_requested = False
                
                task = await self.task_queue.get()
                action = task.get("action")
                payload = task.get("payload", {})

                # If cancel was requested while waiting in queue, skip this task
                if self._cancel_requested:
                    self._cancel_requested = False
                    self.task_queue.task_done()
                    await self._broadcast_status()
                    continue

                await self._safe_broadcast({"type": "log", "message": f"[AGENT] Starting: {action}"})

                self.current_task_name = action
                await self._record_progress(
                    job_id=uuid.uuid4().hex,
                    action=action, state="running", completed=0, total=0,
                    videos_examined=0, failures=[], started_at=datetime.now(timezone.utc).isoformat(),
                    message=f"Starting {action}",
                )
                await self._broadcast_status()

                async def _run_handler():
                    """Run the selected handler and post-process scan timing."""
                    if action == "full_cluster_scan":
                        await self.full_cluster_scan(payload)
                    elif action == "diagnose_failures":
                        await self.diagnose_failures(payload)
                    elif action == "apply_rules":
                        await self.apply_rules(payload)
                    elif action == "sync_playlists":
                        await self.sync_playlists(payload)
                    elif action == "scan_duplicates":
                        result = await self.scan_duplicates(payload)
                        await self.manager.broadcast(fast_dumps({"type": "result", "data": result}))
                    elif action == "scan_misplaced":
                        result = await self.scan_misplaced(payload)
                        await self.manager.broadcast(fast_dumps({"type": "result", "data": result}))

                    # Update last_scan_time for any scan-type action
                    if action.startswith("scan_") or action == "full_cluster_scan":
                        try:
                            config = self.config_manager.config
                            config.last_scan_time = datetime.now(timezone.utc).isoformat()
                            await self.config_manager.save(config)
                        except Exception:
                            pass

                # Run the handler as a tracked task so cancel_current_task()
                # can hard-cancel an in-flight action without killing this
                # consumer loop. Catching CancelledError here lets the loop
                # continue to the next queued task.
                self._current_task = asyncio.create_task(_run_handler())
                try:
                    if action in READ_JOB_ACTIONS:
                        try:
                            await asyncio.wait_for(self._current_task, timeout=READ_JOB_TIMEOUT_SECONDS)
                        except TimeoutError as exc:
                            if not self._current_task.cancelled():
                                raise  # Preserve an error raised by the handler itself.
                            # A cancelled to_thread await cannot stop its socket.
                            # New jobs must not reuse that request's Google client.
                            if self.youtube_service is not None:
                                self.youtube_service._client = None
                            raise TimeoutError(
                                f"{action} timed out after {READ_JOB_TIMEOUT_SECONDS:g} seconds; "
                                "the queue can continue. Retry the scan to resume cached progress."
                            ) from exc
                    else:
                        await self._current_task
                except asyncio.CancelledError:
                    await self._safe_broadcast({"type": "log", "message": f"[AGENT] Cancelled: {action}"})
                    await self._record_progress(state="cancelled", message=f"Cancelled {action}")
                    self.task_queue.task_done()
                    self.current_task_name = None
                    self._current_task = None
                    self._cancel_requested = False
                    await self._broadcast_status()
                    continue
                finally:
                    self._current_task = None

                # Distinguish cooperative cancel (handler checked _cancel_requested
                # and returned early) from normal completion.
                if self._cancel_requested:
                    await self._safe_broadcast({"type": "log", "message": f"[AGENT] Cancelled: {action}"})
                    self._cancel_requested = False
                    await self._record_progress(state="cancelled", message=f"Cancelled {action}")
                else:
                    await self._safe_broadcast({"type": "log", "message": f"[AGENT] Completed: {action}"})
                    await self._record_progress(state="completed", message=f"Completed {action}")
                self.task_queue.task_done()
                self.current_task_name = None
                await self._broadcast_status()
            except asyncio.CancelledError:
                log.info("[WORKER] Background task processor cancelled — shutting down")
                self.current_task_name = None
                raise
            except Exception as e:
                log.error(f"Background task error: {e}")
                await self._safe_broadcast({"type": "log", "message": f"[ERROR] {str(e)}"})
                self.current_task_name = None
                await self._record_progress(state="failed", message=str(e))
                self.task_queue.task_done()
                await self._broadcast_status()

    async def full_cluster_scan(self, payload):
        """Perform a full cluster scan."""
        await self._safe_broadcast({"type": "log", "message": "[SCAN] Initiating Full Playlist Sync..."})
        
        client = self.youtube_service.get_client(require_oauth=True) if self.youtube_service else None
        if not client:
            await self._safe_broadcast({"type": "log", "message": "[ERROR] No YouTube OAuth client available. Connect YouTube in Settings first."})
            return
        
        try:
            # Fetch user's playlists
            await self._safe_broadcast({"type": "log", "message": "[SCAN] Fetching playlist data from YouTube API..."})
            playlists = []
            playlist_page_token = None
            while True:
                try:
                    playlists_resp = await _retry_with_backoff(
                        lambda pt=playlist_page_token: asyncio.to_thread(client.list_mine_playlists, max_results=50, page_token=pt),
                        max_retries=3,
                        base_delay=1.0,
                        label="list_mine_playlists",
                    )
                except Exception as page_err:
                    log.warning(f"[WORKER] Failed to fetch playlists after retries: {page_err}")
                    break
                items = playlists_resp.get("items", [])
                playlists.extend(items)
                playlist_page_token = playlists_resp.get("nextPageToken")
                if not playlist_page_token:
                    break
            await self._safe_broadcast({"type": "log", "message": f"[SCAN] Found {len(playlists)} playlists"})
            
            # Real duplicate and misplaced detection
            video_to_playlists = {} # video_id -> list of (playlist_id, playlist_title)
            video_titles = {} # video_id -> video_title
            all_video_records = [] # full per-copy records for fingerprint dedup
            misplaced_videos = []
            
            # Load mappings from config
            config = self.config_manager.config
            mappings = config.channel_mappings if hasattr(config, 'channel_mappings') else {}
            playlist_titles = {pl.get("id"): pl.get("snippet", {}).get("title", pl.get("id")) for pl in playlists}
            channel_name_rules, category_to_id = _load_staging_sort_rules(playlist_titles)
            
            total_videos = 0
            await self._record_progress(total=len(playlists), completed=0, videos_examined=0, failures=[])
            for playlist_index, pl in enumerate(playlists, start=1):
                if self._cancel_requested:
                    log.info("[WORKER] Cancel requested during scan — stopping early")
                    await self._safe_broadcast({"type": "log", "message": "[WORKER] Scan cancelled by user"})
                    return
                pl_id = pl.get("id")
                pl_title = pl.get("snippet", {}).get("title", pl_id)
                try:
                    # Paginate past YouTube's 50-per-page cap so long playlists
                    # are fully collected rather than silently truncated.
                    video_page_token = None
                    all_items = []
                    while True:
                        page_resp = await _retry_with_backoff(
                            lambda pt=video_page_token: asyncio.to_thread(
                                client.list_videos, pl_id, max_results=50, page_token=pt
                            ),
                            max_retries=3,
                            base_delay=1.0,
                            label=f"list_videos({pl_id})",
                        )
                        all_items.extend(page_resp.get("items", []))
                        next_token = page_resp.get("nextPageToken")
                        if not next_token:
                            break
                        video_page_token = next_token
                    items_resp = {"items": all_items}
                except Exception as video_err:
                    log.warning(f"[WORKER] Failed to fetch videos for playlist {pl_id}: {video_err}")
                    await self._safe_broadcast({"type": "log", "message": f"[WORKER] Skipping playlist {pl_id}: {video_err}"})
                    failures = list(self._progress.get("failures") or [])
                    failures.append({"playlist_id": pl_id, "reason": str(video_err)[:240]})
                    await self._record_progress(completed=playlist_index, failures=failures)
                    continue
                items = items_resp.get("items", [])
                total_videos += len(items)
                
                for item in items:
                    if self._cancel_requested:
                        log.info("[WORKER] Cancel requested during video scan — stopping early")
                        await self._safe_broadcast({"type": "log", "message": "[WORKER] Scan cancelled during video processing"})
                        return
                    video_id = item.get("contentDetails", {}).get("videoId")
                    video_title = item.get("snippet", {}).get("title", "Untitled")
                    if video_id:
                        video_titles[video_id] = video_title
                        video_to_playlists.setdefault(video_id, []).append((pl_id, pl_title))
                        # Keep a full per-copy record for fingerprint dedup so
                        # re-uploads (fresh IDs) are caught, not just same-ID
                        # copies. thumbnail is free (no extra API cost).
                        snip = item.get("snippet", {}) or {}
                        cnt = item.get("contentDetails", {}) or {}
                        dur_str = cnt.get("duration", "PT0S")
                        dur_secs = self.youtube_service._parse_duration(dur_str) if (self.youtube_service and hasattr(self.youtube_service, '_parse_duration')) else 0
                        all_video_records.append({
                            "id": item.get("id", ""),
                            "playlist_item_id": item.get("id", ""),
                            "video_id": video_id,
                            "title": video_title,
                            "description": snip.get("description", "")[:200],
                            "channel_id": snip.get("videoOwnerChannelId") or snip.get("channelId", ""),
                            "channel_title": snip.get("videoOwnerChannelTitle") or snip.get("channelTitle", "Unknown Channel"),
                            "playlist_id": pl_id,
                            "playlist_title": pl_title,
                            "duration_seconds": dur_secs,
                            "thumbnail": _best_thumbnail_local(snip.get("thumbnails")),
                        })
                        
                        from services.playlist_protection import (
                            is_playlist_opted_in,
                            is_video_protected_in_current_playlist,
                            is_staging_playlist,
                            is_sort_staging_playlist,
                        )

                        # Misplaced video check — only run for playlists eligible for channel mapping (staging or user opt-in)
                        opt_in_playlists = getattr(config, 'mapped_playlists', []) or []
                        is_playlist_mapped = is_playlist_opted_in(pl_id, pl_title, opt_in_playlists)

                        owner_channel_id = item.get("snippet", {}).get("videoOwnerChannelId") or item.get("snippet", {}).get("channelId", "")
                        owner_channel_title = item.get("snippet", {}).get("videoOwnerChannelTitle") or item.get("snippet", {}).get("channelTitle", "")
                        if is_playlist_mapped:
                            mapped_playlist_id, match_reason, match_type = _resolve_misplaced_target(
                                video_title=video_title,
                                channel_id=owner_channel_id,
                                channel_title=owner_channel_title,
                                current_playlist_id=pl_id,
                                current_playlist_title=pl_title,
                                channel_id_mappings=mappings,
                                playlist_titles=playlist_titles,
                                channel_name_rules=channel_name_rules,
                                category_to_id=category_to_id,
                            )
                            is_staging_source = is_sort_staging_playlist(pl_id, pl_title)
                            mapped_pl_title = playlist_titles.get(mapped_playlist_id, mapped_playlist_id) if mapped_playlist_id else ""
                            needs_manual_review = is_staging_source and not mapped_playlist_id
                            # Every item in 1~Sort is a staging item. Rules can suggest
                            # a destination, but an unmatched item still belongs in
                            # the maintenance queue for the user to place manually.
                            if mapped_playlist_id or is_staging_source:
                                protected = bool(mapped_playlist_id) and is_video_protected_in_current_playlist(
                                    video_title, pl_id, pl_title, mapped_playlist_id, mapped_pl_title, config
                                )
                                if not protected:
                                    misplaced_videos.append({
                                        "video_id": video_id,
                                        "video_title": video_title,
                                        "channel_id": owner_channel_id,
                                        "channel_title": owner_channel_title,
                                        "playlist_item_id": item.get("id", ""),
                                        "current_playlist_id": pl_id,
                                        "current_playlist_title": pl_title,
                                        "mapped_playlist_id": mapped_playlist_id,
                                        "mapped_playlist_title": mapped_pl_title,
                                        "match_reason": match_reason or ("1~Sort is a staging playlist; choose a destination to finish sorting." if needs_manual_review else "Sorting rule matched"),
                                        "match_type": match_type or ("staging_review" if needs_manual_review else "rule"),
                                        "confidence": (1.0 if match_type in ("channel_id", "exact_channel") else 0.8) if mapped_playlist_id else None,
                                        "protection_reason": "No keep-in-place protection matched",
                                    })
                
                await self._safe_broadcast({"type": "log", "message": f"[SCAN] {pl_title}: {len(items)} videos"})
                await self._record_progress(
                    completed=playlist_index,
                    videos_examined=total_videos,
                    current_item=pl_title,
                    message=f"Scanned {playlist_index} of {len(playlists)} playlists",
                )
                await asyncio.sleep(0.5)
            
            await self._safe_broadcast({"type": "log", "message": f"[SCAN] Analyzing {total_videos} videos across {len(playlists)} playlists..."})
            # await asyncio.sleep(1) # Removed
            
            # Filter duplicates — fingerprint-based so re-uploads (fresh video
            # IDs) and multi-playlist copies all collapse into one group,
            # regardless of how many playlists a clip spans.
            from services.duplicate_detector import compute_duplicate_groups
            duplicate_groups = compute_duplicate_groups(all_video_records)
            duplicated_videos = []
            for g in duplicate_groups:
                duplicated_videos.append({
                    "video_id": g["canonical_video_id"],
                    "video_title": g["video_title"],
                    "channel_title": g["channel_title"],
                    "thumbnail": next((c["thumbnail"] for c in g["copies"] if c["thumbnail"]), ""),
                    "variant_ids": g["variant_ids"],
                    "exact_duplicate": g["exact_duplicate"],
                    "copy_count": g["copy_count"],
                    "playlists": g["playlists"],
                    "copies": g.get("copies", []),
                })
                    
            maintenance_file = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) / "maintenance.json"
            not_misplaced = []
            if maintenance_file.exists():
                try:
                    prior = json.loads(await asyncio.to_thread(maintenance_file.read_text))
                    not_misplaced = prior.get("not_misplaced") or []
                except Exception:
                    pass

            from services.playlist_protection import is_sort_staging_playlist
            exc_set = {
                (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id")))
                for e in not_misplaced if e and not is_sort_staging_playlist(
                    e.get("playlist_id") or e.get("current_playlist_id"),
                    e.get("current_playlist_title") or playlist_titles.get(e.get("playlist_id") or e.get("current_playlist_id"), ""),
                )
            }
            if exc_set:
                misplaced_videos = [v for v in misplaced_videos if (str(v.get("video_id")), str(v.get("current_playlist_id"))) not in exc_set]

            # Save maintenance analysis
            maintenance_data = {
                # Legacy moves represented the same findings a second time.
                "move_from_x_to_y": [],
                "duplicated_videos": duplicated_videos,
                "misplaced_videos": misplaced_videos,
                "not_misplaced": not_misplaced,
                "info": f"Analysis complete on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}. Found {len(duplicated_videos)} duplicates and {len(misplaced_videos)} misplaced videos."
            }
            try:
                await asyncio.to_thread(maintenance_file.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(maintenance_file.write_text, fast_dumps(maintenance_data, indent=2))
            except Exception as e:
                log.error(f"Failed to save maintenance data: {e}")
            
            # Real scan statistics (no fake clustering)
            await self._safe_broadcast({"type": "log", "message": "[SCAN] Building scan statistics..."})
            # await asyncio.sleep(0.5) # Removed

            # Calculate real metrics from fetched data
            avg_videos_per_playlist = total_videos / len(playlists) if playlists else 0
            await self._safe_broadcast({
                "type": "log",
                "message": f"[SCAN] Analysis complete • {total_videos} videos across {len(playlists)} playlists • {avg_videos_per_playlist:.1f} avg videos/playlist"
            })
            # await asyncio.sleep(0.5) # Removed
            
            await self._safe_broadcast({"type": "log", "message": "[LEARN] Processing statistics..."})
            # await asyncio.sleep(1) # Removed
            
            # Populate the persistent cache directly from scan data (zero extra API calls)
            if self.youtube_service:
                await self._safe_broadcast({"type": "log", "message": "[CACHE] Updating local data cache directly from scan..."})
                try:
                    res = self.youtube_service.save_scan_data_to_cache(playlists, all_video_records)
                    if inspect.isawaitable(res):
                        await res
                    await self._safe_broadcast({"type": "log", "message": "[CACHE] Local cache updated. All reads will use cached data."})
                except Exception as cache_err:
                    log.warning(f"Failed to update cache after scan: {cache_err}")
            
            await self._safe_broadcast({"type": "log", "message": f"[SCAN] Complete • {total_videos} videos analyzed • Cache updated • Next auto-scan: 1 hour"})
            
        except Exception as e:
            error_details = f"{type(e).__name__}: {str(e)}"
            if hasattr(e, '__cause__') and e.__cause__:
                error_details += f" | Cause: {type(e.__cause__).__name__}: {str(e.__cause__)}"
            if hasattr(e, '__context__') and e.__context__:
                error_details += f" | Context: {type(e.__context__).__name__}: {str(e.__context__)}"
            try:
                error_details += f" | Traceback: {traceback.format_exc()}"
            except Exception as t_err:
                log.error(f"Error formatting traceback: {t_err}")
            await self._safe_broadcast({"type": "log", "message": f"[ERROR] Scan failed: {error_details}"})

    async def diagnose_failures(self, payload):
        """Diagnose system health."""
        await self._safe_broadcast({"type": "log", "message": "[DIAG] Diagnosing system health..."})
        
        # Check what's actually configured. Every real worker action
        # (sync/move/scan) requires OAuth, so diagnose with require_oauth=True
        # to report whether actions will actually work — not just whether a
        # read-only API-key client exists.
        oauth_client = self.youtube_service.get_client(require_oauth=True) if self.youtube_service else None
        apikey_client = self.youtube_service.get_client(require_oauth=False) if self.youtube_service else None
        config = self.config_manager.config

        try:
            # OAuth status — the actionable one (required for all sync/move/scan actions)
            if oauth_client:
                await self._safe_broadcast({"type": "log", "message": "[DIAG] YouTube OAuth: Connected — actions (sync/move/scan) are available"})
            else:
                has_tokens = bool(config.oauth.access_token and config.oauth.refresh_token)
                if has_tokens:
                    await self._safe_broadcast({"type": "log", "message": "[DIAG] YouTube OAuth: Tokens present but client could not be built — actions will fail. Check OAuth config."})
                else:
                    await self._safe_broadcast({"type": "log", "message": "[DIAG] YouTube OAuth: NOT connected — actions (sync/move/scan) will fail. Connect YouTube in Settings."})

            # Read-only API-key status (informational)
            if apikey_client and not oauth_client:
                await self._safe_broadcast({"type": "log", "message": "[DIAG] YouTube API key: configured (read-only); OAuth still required for actions"})
            elif not apikey_client:
                await self._safe_broadcast({"type": "log", "message": "[DIAG] YouTube API: Not configured (no API key or OAuth)"})
            
            # Test subscriptions API
            await self._safe_broadcast({"type": "log", "message": "[DIAG] Testing subscriptions API..."})
            try:
                if oauth_client:
                    sub_resp = await asyncio.to_thread(oauth_client.list_mine_subscriptions, max_results=3)
                    sub_items = sub_resp.get("items", [])
                    sub_error = sub_resp.get("error")
                    if sub_error:
                        await self._safe_broadcast({"type": "log", "message": f"[DIAG] Subscriptions API error: {sub_error}"})
                    else:
                        await self._safe_broadcast({"type": "log", "message": f"[DIAG] Subscriptions API test: {len(sub_items)} items (good — API is working)"})
            except Exception as e:
                await self._safe_broadcast({"type": "log", "message": f"[DIAG] Subscriptions API test failed: {e}"})

            # Check config
            await self._safe_broadcast({"type": "log", "message": f"[DIAG] Channel mappings: {len(config.channel_mappings)}"})
            await self._safe_broadcast({"type": "log", "message": f"[DIAG] Rules configured: {'Yes' if config.rules else 'No'}"})
            await self._safe_broadcast({"type": "log", "message": "[DIAG] Complete"})
            
        except Exception as e:
            await self._safe_broadcast({"type": "log", "message": f"[DIAG ERROR] {str(e)}"})

    # Note: regenerate_queue, surface_diagnostics, and apply_maintenance
    # stub methods were removed as part of cleanup of obsolete surfaces.

    async def apply_rules(self, payload):
        """Persist the rules editor content to config and save it.

        Previously a dead stub that broadcast fake "N rules saved" without
        persisting anything. Now it actually writes payload["rules"] into
        config.rules and persists via config_manager.save so the Save Rules
        button in settings.html has a real backend.
        """
        await self._safe_broadcast({"type": "log", "message": "[RULES] Applying rules from editor..."})
        config = self.config_manager.config
        rules_text = (payload or {}).get("rules")
        if rules_text is None:
            rules_text = (payload or {}).get("content")
        config.rules = rules_text if rules_text is not None else config.rules
        await self.config_manager.save(config)
        rules_count = len(config.rules) if config.rules else 0
        await self._safe_broadcast({"type": "log", "message": f"[RULES] {rules_count} chars of rules saved successfully"})
        await self._safe_broadcast({"type": "log", "message": "[RULES] Complete"})

    async def sync_playlists(self, payload):
        """Sync all playlists and videos, then cache everything."""
        await self._safe_broadcast({"type": "log", "message": "[SYNC] Starting full playlist sync from YouTube..."})
        await asyncio.sleep(0.5)
        
        if not self.youtube_service:
            await self._safe_broadcast({"type": "log", "message": "[ERROR] YouTube service not initialized."})
            return
        
        try:
            # Use fetch_all_data which populates the persistent cache
            await self._safe_broadcast({"type": "log", "message": "[SYNC] Fetching playlists, videos, and subscriptions..."})
            result = await self.youtube_service.fetch_all_data(force_refresh=True)
            
            if "error" in result:
                await self._safe_broadcast({"type": "log", "message": f"[ERROR] Sync failed: {result['error']}"})
                return
            
            total_playlists = result.get("stats", {}).get("total_playlists", 0)
            total_videos = result.get("stats", {}).get("total_videos", 0)
            total_subs = result.get("stats", {}).get("total_subscriptions", 0)
            sub_error = result.get("subscriptions_error")
            pl_error = result.get("playlists_error")
            video_failures = result.get("video_fetch_failures") or []
            if video_failures:
                await self._record_progress(failures=video_failures)
                await self._safe_broadcast({"type": "log", "message": (
                    f"[SYNC] Partial sync: {total_videos} videos available across {total_playlists} playlists; "
                    f"{len(video_failures)} playlist(s) could not be read completely."
                )})
                for failure in video_failures:
                    await self._safe_broadcast({"type": "log", "message": f"[WARNING] {failure.get('playlist_title') or failure.get('playlist_id')}: {failure.get('reason')}"})
                return

            if sub_error or pl_error:
                if pl_error:
                    await self._safe_broadcast({"type": "log", "message": f"[ERROR] Playlists: {pl_error}"})
                if sub_error:
                    await self._safe_broadcast({"type": "log", "message": f"[ERROR] Subscriptions: {sub_error}"})
                # 403 => token expired / missing scope. But a 200 with 0 items
                # (no error) is the subtler failure: the OAuth token is valid but
                # the authorized account currently exposes no playlists/
                # subscriptions — almost always (a) re-authorized against a
                # DIFFERENT Google account, or (b) the app lacks the YouTube
                # scope. Surface that clearly so the operator isn't left with a
                # cryptic empty result.
                if ("403" in (sub_error or "") or "403" in (pl_error or "")):
                    await self._safe_broadcast({"type": "log", "message": "[HELP] YouTube returned 403 — your OAuth token may be expired or missing the YouTube scope."})
                    await self._safe_broadcast({"type": "log", "message": "[HELP] Go to Settings → scroll to YouTube section → click 'Re-authorize YouTube' to get a fresh token."})
                elif ("0 playlists" in (pl_error or "") or "0 subscriptions" in (sub_error or "")):
                    await self._safe_broadcast({"type": "log", "message": "[HELP] YouTube returned 0 playlists/subscriptions with NO error (HTTP 200). This usually means the OAuth token is valid but authorized for a DIFFERENT Google account than the one holding your playlists, or the app is missing the YouTube read scope."})
                    await self._safe_broadcast({"type": "log", "message": "[HELP] In Settings → YouTube, click 'Re-authorize YouTube' and sign in with the SAME account that owns your playlists, granting the YouTube scope. Then run Sync again."})
                msg = f"[SYNC] Sync failed — YouTube API returned errors"
            else:
                msg = f"[SYNC] Successfully synchronized {total_playlists} playlists, {total_videos} videos, {total_subs} subscriptions. Cache updated."
            await self._safe_broadcast({"type": "log", "message": msg})
            if not sub_error and not pl_error:
                await asyncio.sleep(0.5)
                await self._safe_broadcast({"type": "log", "message": "[SYNC] Complete • All data cached locally. No further API calls needed for reads."})
            
        except Exception as e:
            error_msg = f"{type(e).__name__}: {str(e)}"
            await self._safe_broadcast({"type": "log", "message": f"[ERROR] Sync failed: {error_msg}"})

    async def _persist_maintenance(self, *, duplicated_videos=None, misplaced_videos=None):
        """Merge a fresh scan result into maintenance.json so the Scan Details
        card (/api/youtube/duplicates + /api/youtube/misplaced) reflects the
        most recent scan rather than a stale cluster-scan snapshot.

        Only the provided field(s) are overwritten; the other metric is kept
        from the existing file (so a duplicates-only scan doesn't wipe the
        misplaced list). Pass duplicated_videos/misplaced_videos only for a
        FULL (no playlist_id) scan — a per-playlist scan must not clobber the
        whole-library view the card displays.
        """
        if duplicated_videos is None and misplaced_videos is None:
            return
        _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
        maintenance_file = _data_dir / "maintenance.json"
        existing = {}
        try:
            if maintenance_file.exists():
                existing = json.loads(await asyncio.to_thread(maintenance_file.read_text))
        except Exception:
            existing = {}
        if duplicated_videos is not None:
            existing["duplicated_videos"] = duplicated_videos
        if misplaced_videos is not None:
            existing["misplaced_videos"] = misplaced_videos
            # A full misplaced scan supersedes all older category-move aliases.
            # The queue combines these lists, so retaining aliases inflates counts
            # and can resurrect suggestions that the new scan no longer found.
            existing["move_from_x_to_y"] = []
        existing.setdefault("move_from_x_to_y", [])
        existing["info"] = (
            f"Live scan updated on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}. "
            f"Found {len(existing.get('duplicated_videos', []))} duplicates and "
            f"{len(existing.get('misplaced_videos', []))} misplaced videos."
        )
        try:
            await asyncio.to_thread(maintenance_file.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(maintenance_file.write_text, fast_dumps(existing, indent=2))
        except Exception as e:
            log.error(f"Failed to persist live scan result: {e}")

    async def _safe_broadcast(self, msg_dict):
        """Broadcast helper that safely handles missing or failing manager and logs message to system logger."""
        if isinstance(msg_dict, dict) and msg_dict.get("message"):
            message = str(msg_dict["message"])
            level = str(msg_dict.get("level", "")).upper()
            if level in {"ERROR", "CRITICAL"} or message.startswith("[ERROR]"):
                log.error(message)
            elif level in {"WARN", "WARNING"}:
                log.warning(message)
            else:
                log.info(message)
        if not self.manager or not hasattr(self.manager, "broadcast"):
            return
        try:
            res = self.manager.broadcast(fast_dumps(msg_dict))
            if inspect.isawaitable(res):
                await res
        except Exception as e:
            log.warning(f"Failed to broadcast log: {e}")

    async def scan_duplicates(self, payload):
        """Scan playlist for duplicate videos."""
        playlist_id = payload.get("playlist_id") if payload else None
        location = f" in playlist {playlist_id}" if playlist_id else ""
        await self._safe_broadcast({"type": "log", "message": f"[SCAN] Scanning for duplicates{location}..."})
        duplicates = 0
        if self.youtube_service:
            videos_data = await self.youtube_service.get_videos(playlist_id=playlist_id)
            videos = videos_data.get("videos", [])
            await self._record_progress(
                total=1, completed=0, videos_examined=len(videos), failures=[],
                current_item="Analyzing duplicate groups", message=f"Checking {len(videos)} videos for duplicates",
            )
            if not videos:
                await self._safe_broadcast({"type": "log", "message": "[SCAN] Notice: 0 videos found in library cache. Click Full Playlist Sync to fetch library data."})
            else:
                await self._safe_broadcast({"type": "log", "message": f"[SCAN] Analyzing {len(videos)} videos across library..."})
            from services.duplicate_detector import compute_duplicate_groups
            groups = compute_duplicate_groups(videos)
            duplicates = sum(g["copy_count"] - 1 for g in groups)
            await self._safe_broadcast({"type": "log", "message": f"[SCAN] Found {duplicates} duplicate video copies across {len(groups)} groups"})
            # Persist FULL-scan results so the Scan Details card reflects the
            # latest scan (not a stale cluster-scan snapshot). A per-playlist
            # scan must not overwrite the whole-library view.
            if not playlist_id:
                await self._persist_maintenance(
                    duplicated_videos=[
                        {
                            "video_id": g["canonical_video_id"],
                            "video_title": g["video_title"],
                            "channel_title": g["channel_title"],
                            "thumbnail": next((c.get("thumbnail", "") for c in g["copies"] if c.get("thumbnail")), ""),
                            "variant_ids": g["variant_ids"],
                            "exact_duplicate": g["exact_duplicate"],
                            "copy_count": g["copy_count"],
                            "playlists": g["playlists"],
                        }
                        for g in groups
                    ]
                )
            await self._record_progress(
                completed=1, total=1, videos_examined=len(videos), current_item="Complete",
                message=f"Duplicate scan complete: {duplicates} copies in {len(groups)} groups",
            )
            return {"duplicates": duplicates, "groups": groups}

    async def scan_misplaced(self, payload):
        """Scan playlist for misplaced videos based on rules."""
        playlist_id = payload.get("playlist_id") if payload else None
        location = f" in playlist {playlist_id}" if playlist_id else ""
        await self._safe_broadcast({"type": "log", "message": f"[SCAN] Scanning for misplaced videos{location}..."})
        count = 0
        misplaced_videos = []
        videos = []
        if self.youtube_service and hasattr(self.youtube_service, 'config') and hasattr(self.youtube_service.config, 'channel_mappings'):
            from services.playlist_protection import (
                is_playlist_opted_in,
                is_video_protected_in_current_playlist,
                is_staging_playlist,
                is_sort_staging_playlist,
            )
            config = self.youtube_service.config
            opt_in_playlists = getattr(config, 'mapped_playlists', []) or []
            
            playlist_titles = {}
            try:
                pls_data = await self.youtube_service.list_playlists()
                for p in (pls_data.get("playlists") or []):
                    if p.get("id"):
                        playlist_titles[p.get("id")] = p.get("title", p.get("id"))
            except Exception:
                pass
            channel_name_rules, category_to_id = _load_staging_sort_rules(playlist_titles)
            channel_id_mappings = self.youtube_service.config.channel_mappings or {}

            videos_data = await self.youtube_service.get_videos(playlist_id=playlist_id)
            videos = videos_data.get("videos", [])
            await self._record_progress(
                total=len(videos), completed=0, videos_examined=0, failures=[],
                current_item="Starting misplaced scan", message=f"Checking {len(videos)} videos against sorting rules",
            )
            seen = set()
            for video_index, v in enumerate(videos, start=1):
                if video_index % 50 == 0 or video_index == len(videos):
                    await self._record_progress(
                        completed=video_index, total=len(videos), videos_examined=video_index,
                        current_item=v.get("title") or v.get("video_id") or "Video",
                        message=f"Checked {video_index} of {len(videos)} videos",
                    )
                if playlist_id and v.get("playlist_id") != playlist_id:
                    continue
                channel_id = v.get("channel_id")
                playlist_id_v = v.get("playlist_id")
                pl_title_v = v.get("playlist_title") or playlist_titles.get(playlist_id_v, playlist_id_v)
                v_title = v.get("title", "")

                # Only evaluate playlists eligible for channel mapping moves (staging or user opt-in)
                if not is_playlist_opted_in(playlist_id_v, pl_title_v, opt_in_playlists):
                    continue

                if playlist_id_v:
                    target_pl, match_reason, match_type = _resolve_misplaced_target(
                        video_title=v_title,
                        channel_id=channel_id or "",
                        channel_title=v.get("channel_title") or v.get("channel") or "",
                        current_playlist_id=playlist_id_v,
                        current_playlist_title=pl_title_v,
                        channel_id_mappings=channel_id_mappings,
                        playlist_titles=playlist_titles,
                        channel_name_rules=channel_name_rules,
                        category_to_id=category_to_id,
                    )
                    is_staging_source = is_sort_staging_playlist(playlist_id_v, pl_title_v)
                    if not target_pl and not is_staging_source:
                        continue
                    target_title = playlist_titles.get(target_pl, target_pl) if target_pl else ""
                    if target_pl and is_video_protected_in_current_playlist(
                        v_title, playlist_id_v, pl_title_v, target_pl, target_title, config
                    ):
                        continue

                    item_key = (str(v.get("video_id") or ""), str(playlist_id_v), str(target_pl))
                    if item_key in seen:
                        continue
                    seen.add(item_key)
                    count += 1
                    misplaced_videos.append({
                        "video_id": v.get("video_id"),
                        "video_title": v_title,
                        "channel_id": channel_id or "",
                        "channel_title": v.get("channel_title") or v.get("channel") or "",
                        "playlist_item_id": v.get("playlist_item_id") or v.get("id") or "",
                        "current_playlist_id": playlist_id_v,
                        "current_playlist_title": pl_title_v,
                        "mapped_playlist_id": target_pl,
                        "mapped_playlist_title": target_title,
                        "match_reason": match_reason or "1~Sort is a staging playlist; choose a destination to finish sorting.",
                        "match_type": match_type or "staging_review",
                        "confidence": (1.0 if match_type in ("channel_id", "exact_channel") else 0.8) if target_pl else None,
                        "protection_reason": "No keep-in-place protection matched",
                    })
        await self._safe_broadcast({"type": "log", "message": f"[SCAN] Found {count} misplaced videos"})
        if not misplaced_videos and not videos:
            await self._record_progress(
                completed=0, total=0, videos_examined=0, current_item="Complete",
                message="Misplaced scan complete: no matching videos found",
            )
        # Persist FULL-scan results so the Scan Details card reflects the latest
        # scan (not a stale cluster-scan snapshot). Per-playlist scan skipped.
        if not playlist_id:
            await self._persist_maintenance(misplaced_videos=misplaced_videos)
        return {"misplaced": count}
