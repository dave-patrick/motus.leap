"""YouTube service for motus.leap - Optimized with Aggressive Caching."""

import json
import hashlib
import logging
import os
import ssl

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore
from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta, timezone
import asyncio
from functools import wraps

from services.youtube_client import YouTubeClient
from models.config import TubeManagerConfig
from core.lru_cache import LRUAsyncCache
import time

log = logging.getLogger(__name__)

_mem_cache: dict[str, tuple[float, Any]] = {}

def _extract_quota_reason(resp) -> Optional[str]:
    """Return the YouTube API error reason from an httpx error response.

    Parses ``resp.json()["error"]["errors"][0]["reason"]`` and returns the
    reason string (e.g. ``"quotaExceeded"``) or ``None`` if it cannot be
    determined. ``resp`` is the httpx response object attached to an
    ``httpx.HTTPStatusError`` (``e.response``).
    """
    try:
        body = resp.json()
    except Exception:
        return None
    errors = (
        body.get("error", {}) if isinstance(body, dict) else {}
    ).get("errors", [])
    if errors and isinstance(errors, list):
        return errors[0].get("reason")
    return None


class _ReentrantAsyncLock:
    """Asyncio reentrant lock (defensive safety guarantee).

    asyncio.Lock() is NOT reentrant. The heavy data-fetch paths are wrapped in
    _data_lock for single-flight serialization; a reentrant lock guarantees that
    if any internal call path ever re-enters while the lock is held (e.g. a
    future refactor of get_basic_stats -> list_*), it will not self-deadlock.
    As of this writing, list_* do not acquire _data_lock, so this is a safety
    guarantee rather than a fix for an active deadlock — but it still provides
    correct single-flight serialization across distinct tasks.
    """

    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner = None
        self._depth = 0

    def __repr__(self):
        return f"_ReentrantAsyncLock(owner={self._owner}, depth={self._depth})"

    async def acquire(self):
        me = asyncio.current_task()
        if self._owner is me:
            self._depth += 1
            return True
        await self._lock.acquire()
        self._owner = me
        self._depth = 1
        return True

    def release(self):
        me = asyncio.current_task()
        if self._owner is not me:
            raise RuntimeError("release() called by non-owner task")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()
        return False


def is_stale(path: Path, max_age_days: int = 30) -> bool:
    """Return True if the file at ``path`` is missing or older than ``max_age_days``.

    Used to enforce the 30-day retention cap on cached YouTube statistics/content
    (YouTube API Services Developer Policy III.E.4a-g). Files that do not exist are
    considered stale so callers fall through to a fresh fetch.
    """
    try:
        file_stat = path.stat()
    except (OSError, FileNotFoundError):
        return True
    file_mtime = datetime.fromtimestamp(file_stat.st_mtime)
    return file_mtime < (datetime.now() - timedelta(days=max_age_days))


_thumb_cache = {}

def _best_thumbnail(thumbs: Optional[dict]) -> str:
    """Prefer the highest-resolution YouTube thumbnail available."""
    if not thumbs:
        return ""
    
    t_id = str(thumbs)
    if t_id in _thumb_cache:
        return _thumb_cache[t_id]
        
    res = ""
    for key in ("maxres", "standard", "high", "medium", "default"):
        t = thumbs.get(key)
        if t and "url" in t:
            res = t["url"]
            break
            
    if len(_thumb_cache) > 256:
        _thumb_cache.clear()
    _thumb_cache[t_id] = res
    return res

def cache_result(key_prefix: str, ttl: Optional[timedelta] = None):
    def decorator(func):
        @wraps(func)
        async def wrapper(instance: "YouTubeService", *args, **kwargs):
            force_refresh = kwargs.get('force_refresh', False)
            cache_key = None

            if not force_refresh:
                key_material = f"{repr(args)}:{repr(kwargs)}"
                cache_key = f"{key_prefix}_{instance._get_user_id()}_{hashlib.sha256(key_material.encode()).hexdigest()}"
                cached_data = await instance._cache.get(cache_key)
                if cached_data:
                    log.debug(f"Cache hit for {key_prefix}")
                    return cached_data

            log.debug(f"Cache miss or force_refresh for {key_prefix}, fetching...")
            result = await func(instance, *args, **kwargs)
            
            if cache_key is None:
                key_material = f"{repr(args)}:{repr(kwargs)}"
                cache_key = f"{key_prefix}_{instance._get_user_id()}_{hashlib.sha256(key_material.encode()).hexdigest()}"
            
            await instance._cache.set(cache_key, result, ttl=ttl)
            
            # Map playlist cache keys for O(1) invalidation
            pl_id = kwargs.get('playlist_id') or (args[0] if args else None)
            if pl_id and isinstance(pl_id, str):
                instance._playlist_keys.setdefault(pl_id, set()).add(cache_key)
            elif key_prefix == "playlist_videos":
                # Whole-library video reads depend on every playlist mutation.
                instance._playlist_keys.setdefault("", set()).add(cache_key)
                
            return result
        return wrapper
    return decorator

class PartialFetchError(RuntimeError):
    def __init__(self, error, partial_items):
        super().__init__(str(error))
        self.partial_items = list(partial_items)


class YouTubeService:
    """Service for YouTube API operations with aggressive caching for quota optimization."""

    def __init__(self, config: TubeManagerConfig):
        """Initialize the YouTube service.

        Args:
            config: Application configuration
        """
        self.config = config
        self._client: Optional[YouTubeClient] = None
        
        # LRU cache to avoid redundant API calls with eviction policy
        self._cache = LRUAsyncCache(max_size=100, ttl=timedelta(hours=6))
        self._enrich_lock = asyncio.Lock()  # Prevent concurrent enrichment from crashing (heap corruption)
        self._playlist_keys: dict[str, set[str]] = {}
        self._api_lock = asyncio.Lock()  # Serialize API calls so non-thread-safe httplib2 sockets never corrupt OpenSSL
        # Reentrant single-flight lock (defensive). asyncio.Lock is NOT
        # reentrant; a reentrant lock guarantees that if any internal call path
        # ever re-enters while _data_lock is held (e.g. future refactor of
        # get_basic_stats -> list_*) it will not self-deadlock. As of this
        # writing, list_* do NOT acquire _data_lock, so this is a safety
        # guarantee rather than a fix for an active deadlock — but it still
        # provides correct single-flight serialization across distinct tasks.
        self._data_lock = _ReentrantAsyncLock()    # Single-flight: serialize ALL heavy data fetches to prevent heap corruption

        # User-specific storage path — configurable via TUBE_MANAGER_DATA_DIR (defaults to /app/data on Render, tmp in tests)
        _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
        self._user_data_dir = _data_dir / "users" / self._get_user_id()
        self._user_data_dir.mkdir(parents=True, exist_ok=True)

    def _get_user_id(self) -> str:
        """Get unique user ID for data storage.

        Keyed on the STABLE OAuth client_id (never on the rotating access
        token). The access_token string changes on every refresh/re-auth, so
        hashing it would move the cache dir (users/<hash>) and orphan every
        prior cache — a likely contributor to "the sync didn't seem to save"
        across re-auths. Single-user instance, so client_id is a safe, constant
        key.
        """
        oauth = getattr(self.config, 'oauth', None)
        cid = getattr(oauth, 'client_id', "") if oauth else ""
        cid = (cid or "").strip()
        if cid:
            return hashlib.sha256(cid.encode()).hexdigest()[:16]
        return "default"

    def get_client(self, require_oauth: bool = False) -> Optional[YouTubeClient]:
        """Get a YouTube API client.

        Args:
            require_oauth: If True, only return client if OAuth is configured

        Returns:
            YouTubeClient instance or None if not available
        """
        if self._client is None:
            def _secret_val(val):
                if hasattr(val, 'get_secret_value'):
                    return val.get_secret_value()
                return str(val) if val else None

            self._client = YouTubeClient(
                api_key=_secret_val(self.config.youtube_api_key),
                oauth_access_token=self.config.oauth.access_token,
                oauth_refresh_token=self.config.oauth.refresh_token,
                oauth_client_id=self.config.oauth.client_id,
                oauth_client_secret=_secret_val(self.config.oauth.client_secret),
                token_expiry=self.config.oauth.token_expiry,
            )

        if require_oauth:
            # Check if OAuth is actually configured
            if not self.config.oauth.access_token or not self.config.oauth.refresh_token:
                log.error("YouTube client is None – check OAuth token configuration")
                return None

        return self._client

    async def _save_to_disk(self, key: str, data: Any) -> None:
        """Save data to persistent disk storage asynchronously."""
        full_key = str(self._user_data_dir.resolve() / f"{key}.json")
        _mem_cache.pop(full_key, None)
        try:
            cache_file = self._user_data_dir / f"{key}.json"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(lambda: cache_file.write_text(json.dumps(data)))
            log.debug(f"Saved to disk: {key}")
        except Exception as e:
            log.warning(f"Failed to save {key} to disk: {e}")

    async def _load_from_disk(self, key: str, max_age_days: Optional[int] = None) -> Optional[Any]:
        """Load data from persistent disk storage asynchronously.

        Args:
            key: Cache key (file is ``{key}.json`` under the user data dir).
            max_age_days: If set, files older than this many days are treated as
                absent (return None) so callers never serve data that has been
                retained longer than the allowed window. Enforces the YouTube API
                Services Developer Policy III.E.4a-g (30-day data-retention cap).
        """
        full_key = str(self._user_data_dir.resolve() / f"{key}.json")
        if full_key in _mem_cache:
            ts, val = _mem_cache[full_key]
            if time.time() - ts < 300 and (max_age_days is None or not is_stale(self._user_data_dir / f"{key}.json", max_age_days)):
                return val
            else:
                _mem_cache.pop(full_key, None)

        try:
            cache_file = self._user_data_dir / f"{key}.json"
            if await asyncio.to_thread(cache_file.exists):
                if max_age_days is not None and is_stale(cache_file, max_age_days):
                    log.info(f"Disk cache {key} older than {max_age_days}d — treating as stale miss")
                    return None
                data = await asyncio.to_thread(lambda: json.loads(cache_file.read_text()))
                if len(_mem_cache) >= 128:
                    _mem_cache.pop(next(iter(_mem_cache)))
                _mem_cache[full_key] = (time.time(), data)
                return data
        except Exception as e:
            log.warning(f"Failed to load {key} from disk: {e}")
        return None

    async def disk_cache_cleanup(self, max_age_days: int = 7) -> int:
        """Remove stale JSON files from the disk cache directory.

        Args:
            max_age_days: Maximum age in days before a cache file is considered stale.

        Returns:
            Number of files removed.
        """
        removed = 0
        cutoff = datetime.now() - timedelta(days=max_age_days)
        try:
            if not await asyncio.to_thread(self._user_data_dir.exists):
                return 0
            # Wrap sync glob() in asyncio.to_thread() to avoid blocking event loop (M6)
            json_files = await asyncio.to_thread(lambda: list(self._user_data_dir.glob("*.json")))
            for file_path in json_files:
                try:
                    file_stat = await asyncio.to_thread(file_path.stat)
                    file_mtime = datetime.fromtimestamp(file_stat.st_mtime)
                    if file_mtime < cutoff:
                        await asyncio.to_thread(file_path.unlink)
                        removed += 1
                        log.debug(f"Removed stale cache file: {file_path.name}")
                except Exception as e:
                    log.warning(f"Failed to remove cache file {file_path}: {e}")
            if removed:
                log.info(f"Disk cache cleanup: removed {removed} stale files (older than {max_age_days} days)")
        except Exception as e:
            log.warning(f"Disk cache cleanup failed: {e}")
        return removed

    async def _get_cached(self, key: str):
        """Get value from internal cache."""
        return await self._cache.get(key)

    async def _set_cached(self, key: str, value, ttl=None):
        """Set value in internal cache with optional TTL."""
        await self._cache.set(key, value, ttl=ttl)

    async def _cache_invalidate_playlist(self, playlist_id: str) -> None:
        """Remove cached data for a specific playlist from memory and disk, including global all_data."""
        # Invalidate memory cache entries matching this playlist
        async with self._cache._lock:
            keys_to_remove = set(self._playlist_keys.get(playlist_id, set()))
            keys_to_remove.update(self._playlist_keys.pop("", set()))
            keys_to_remove.add(f"playlist_videos_{playlist_id}")
            for key in list(keys_to_remove):
                await self._cache._evict(key)
            if playlist_id in self._playlist_keys:
                del self._playlist_keys[playlist_id]
            await self._cache._evict("all_data")

        # Invalidate disk cache files for this playlist and global all_data cache
        disk_keys = [f"playlist_videos_{playlist_id}", "all_data"]
        for key in disk_keys:
            _mem_cache.pop(str(self._user_data_dir.resolve() / f"{key}.json"), None)
            cache_file = self._user_data_dir / f"{key}.json"
            try:
                if await asyncio.to_thread(cache_file.exists):
                    await asyncio.to_thread(cache_file.unlink)
                    log.info(f"Invalidated disk cache for {key}")
            except Exception as e:
                log.warning(f"Failed to remove disk cache for {key}: {e}")

    def _playlist_item_to_dict(self, item: dict[str, Any]) -> dict[str, Any]:
        """Normalize a YouTube playlist API item for the UI."""
        snippet = item.get("snippet", {}) or {}
        content = item.get("contentDetails", {}) or {}
        return {
            "id": item.get("id"),
            "title": snippet.get("title", "Untitled"),
            "video_count": int(content.get("itemCount", 0) or 0),
            "channel": snippet.get("channelTitle", "Unknown"),
            "privacy": snippet.get("privacyStatus", "private"),
            "thumbnail": _best_thumbnail(snippet.get("thumbnails")),
            "description": snippet.get("description", ""),
        }

    def _parse_duration(self, duration_str: str) -> int:
        """Parse ISO 8601 duration string (e.g., PT1H30M15S) to total seconds."""
        import re
        match = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', duration_str)
        if not match:
            return 0
        
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = int(match.group(3) or 0)
        
        return hours * 3600 + minutes * 60 + seconds

    def _format_duration(self, seconds: int) -> str:
        """Format seconds to human-readable duration."""
        if seconds is None:
            return "0s"
        
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        
        parts = []
        if hours > 0:
            parts.append(f"{hours}h")
        if minutes > 0:
            parts.append(f"{minutes}m")
        if secs > 0 or not parts:
            parts.append(f"{secs}s")
        
        return " ".join(parts)

    def _video_item_to_dict(self, item: dict[str, Any], playlist_id: str, playlist_title: str) -> dict[str, Any]:
        """Normalize a playlist item API response for the UI."""
        snippet = item.get("snippet") or {}
        content = item.get("contentDetails") or {}
        duration_str = content.get("duration", "PT0S")
        duration_seconds = self._parse_duration(duration_str)
        
        channel_id = snippet.get("videoOwnerChannelId") or snippet.get("channelId", "")
        channel_title = snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle", "Unknown Channel")
        
        return {
            "id": item.get("id", ""),
            "playlist_item_id": item.get("id", ""),
            "video_id": content.get("videoId", ""),
            "title": snippet.get("title", "Unknown"),
            "description": snippet.get("description", "")[:200],
            "channel_id": channel_id,
            "channel_title": channel_title,
            "playlist_id": playlist_id,
            "playlist_title": playlist_title,
            "duration_seconds": duration_seconds,
            "duration_formatted": self._format_duration(duration_seconds),
            "thumbnail": _best_thumbnail(snippet.get("thumbnails")),
        }

    @cache_result("basic_stats", ttl=timedelta(minutes=10))
    async def get_basic_stats(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Return lightweight playlist/video counts without fetching video durations.

        DISK-FIRST (fixed 2026-07-15): previously this re-fetched list_mine_playlists +
        list_subscriptions from the live YouTube API on EVERY call. On the single-user
        instance the daily quota dies fast, and the live fetch then fell into the except
        branch and returned all-zero counts — so a successful scan's results appeared to
        "vanish" on the next page reload (which re-polls /api/stats via dashboard.js and
        ux-enhancements.js). The scan/playlist data is persisted to the Render disk
        (all_data.json / playlists.json), so we serve counts from that cache when present
        and only hit the API when force_refresh is set or no usable cache exists. This
        mirrors list_playlists()'s disk-first pattern.
        """
        # 1. Prefer the persisted all_data cache (carries playlists + videos + subs).
        if not force_refresh:
            cached = await self._load_from_disk("all_data", max_age_days=30)
            if cached and isinstance(cached, dict):
                playlists = cached.get("playlists", []) or []
                videos = cached.get("videos", []) or []
                subs = cached.get("subscriptions", []) or []
                # Check if we have meaningful data
                if playlists or videos or subs:
                    return {
                        "total_playlists": len(playlists),
                        "total_videos": len(videos),
                        "total_subscriptions": len(subs),
                        "cached": True,
                    }
            # 2. Fall back to the per-playlist payload cache.
            cached_pl = await self._load_from_disk("playlists", max_age_days=30)
            if cached_pl and isinstance(cached_pl, dict) and cached_pl.get("playlists"):
                pls = cached_pl["playlists"]
                total_subs = (cached_pl.get("stats") or {}).get("total_subscriptions")
                if total_subs is None:
                    cached_subs = await self._load_from_disk("subscriptions", max_age_days=30)
                    if cached_subs and isinstance(cached_subs, dict):
                        total_subs = cached_subs.get("total_subscriptions") or len(cached_subs.get("channels", []))
                return {
                    "total_playlists": len(pls),
                    "total_videos": sum(int((p.get("video_count", 0) or 0)) for p in pls),
                    "total_subscriptions": total_subs or 0,
                    "cached": True,
                }

        # 3. No usable cache (or forced) — fetch live. Under quota death this still
        #    returns zeros, but that only happens when there is genuinely no cached
        #    data to fall back on, not after a successful scan.
        async with self._data_lock:
            client = self.get_client(require_oauth=True)
            if not client:
                return {
                    "total_playlists": 0,
                    "total_videos": 0,
                    "total_subscriptions": 0,
                    "cached": False,
                }

            try:
                playlists = await self._fetch_all_paginated(
                    lambda max_results, page_token: client.list_mine_playlists(max_results=max_results, page_token=page_token),
                    max_results=50,
                    max_items=0,
                )
                total_videos = sum(int((pl.get("contentDetails", {}) or {}).get("itemCount", 0) or 0) for pl in playlists)
                subscriptions_data = await self.list_subscriptions(force_refresh=force_refresh)
                total_subscriptions = subscriptions_data.get("total_subscriptions", 0)
                stats = {
                    "total_playlists": len(playlists),
                    "total_videos": total_videos,
                    "total_subscriptions": total_subscriptions,
                    "cached": False,
                }
                return stats
            except Exception as e:
                log.warning(f"Failed to fetch lightweight stats: {e}")
                return {
                    "total_playlists": 0,
                    "total_videos": 0,
                    "total_subscriptions": 0,
                }

    @cache_result("playlists", ttl=timedelta(minutes=10))
    async def list_playlists(self, force_refresh: bool = False) -> Dict[str, Any]:
        """List user's playlists with lightweight change detection (renames/removals force a sync)."""
        disk_playlists_payload = await self._load_from_disk("playlists", max_age_days=30)

        # 1. Try persistent disk caches first for fast initial load
        if not force_refresh:
            for cache_key in ["playlists", "all_data", "playlists_report", "categorized_playlists"]:
                disk_payload = await self._load_from_disk(cache_key, max_age_days=30)
                if disk_payload:
                    if isinstance(disk_payload, dict) and disk_payload.get("playlists"):
                        pls = await self._sync_playlist_video_counts(disk_payload["playlists"])
                        log.info(f"list_playlists: returning from {cache_key}.json disk cache.")
                        return {**disk_payload, "playlists": pls, "cached": True}
                    elif isinstance(disk_payload, list) and len(disk_payload) > 0:
                        pls = await self._sync_playlist_video_counts(disk_payload)
                        log.info(f"list_playlists: returning from {cache_key}.json disk list cache.")
                        return {"playlists": pls, "cached": True}

        client = self.get_client(require_oauth=True)
        if not client:
            return {"playlists": [], "error": "YouTube not connected. OAuth required."}

        try:
            # Fetch current playlists from YouTube (lightweight, 1 API call with pagination if >50)
            playlist_items = await self._fetch_all_paginated(
                lambda max_results, page_token: client.list_mine_playlists(max_results=max_results, page_token=page_token),
                max_results=50,
                max_items=0,
            )
            current_playlists = sorted((self._playlist_item_to_dict(pl) for pl in playlist_items), key=lambda x: x["title"].lower())
            
            # Detect changes compared to disk cache:
            #   - structural change (addition/removal): needs a full sync to
            #     fetch video durations for new/changed playlists.
            #   - rename-only (same count + same IDs, titles differ): does NOT
            #     need a full re-sync — patch the titles in place. A rename
            #     previously triggered fetch_all_data(force_refresh=True), which
            #     re-fetched every subscription + up to 2000 video durations for
            #     a trivial title change (quota burn + multi-second latency).
            structural_change = False
            rename_only = False
            if disk_playlists_payload:
                dp_playlists = disk_playlists_payload.get("playlists", [])
                if not dp_playlists or len(dp_playlists) != len(current_playlists):
                    structural_change = True
                else:
                    cached_by_id = {p["id"]: p for p in dp_playlists}
                    titles_differ = False
                    for curr in current_playlists:
                        cid = curr["id"]
                        if cid not in cached_by_id:
                            structural_change = True
                            break
                        if cached_by_id[cid]["title"] != curr["title"]:
                            log.info(f"[SYNC DETECT] Playlist renamed: '{cached_by_id[cid]['title']}' -> '{curr['title']}'")
                            titles_differ = True
                    if not structural_change and titles_differ:
                        rename_only = True
            else:
                # No disk cache: treat as structural so we build a full cache.
                structural_change = True

            # A forced refresh always does a full sync.
            if force_refresh:
                structural_change = True

            # Rename-only: patch titles in the cached all_data and return
            # current_playlists without a quota-burning full re-sync.
            if rename_only and not structural_change:
                try:
                    all_data = await self._load_from_disk("all_data", max_age_days=30)
                    if all_data and "playlists" in all_data:
                        title_by_id = {p["id"]: p["title"] for p in current_playlists}
                        for pl in all_data.get("playlists", []):
                            if pl.get("id") in title_by_id:
                                pl["title"] = title_by_id[pl["id"]]
                        await self._save_to_disk("all_data", all_data)
                except Exception as patch_err:
                    log.warning(f"[SYNC DETECT] Rename patch of all_data failed (non-fatal): {patch_err}")
                stats = {
                    "total_playlists": len(current_playlists),
                    "total_videos": sum(pl["video_count"] for pl in current_playlists),
                }
                payload = {"playlists": current_playlists, "stats": stats}
                await self._save_to_disk("playlists", payload)
                return payload

            # Structural change (addition/removal) or forced: full fresh sync
            # to fetch video durations for new/changed playlists.
            if structural_change:
                log.info("[SYNC DETECT] Playlist change (removal or addition) detected! Performing full fresh sync...")
                sync_result = await self.fetch_all_data(force_refresh=True)
                if "error" in sync_result:
                    # Surface the upstream error instead of silently returning
                    # possibly-stale cached playlists.
                    log.warning(f"Full fresh sync failed: {sync_result.get('error')}")
                    return {"playlists": current_playlists, "stats": {
                        "total_playlists": len(current_playlists),
                        "total_videos": sum(pl["video_count"] for pl in current_playlists),
                    }, "error": sync_result.get("error")}
                playlists = sync_result.get("playlists", [])
                stats = {
                    "total_playlists": len(playlists),
                    "total_videos": sum(pl["video_count"] for pl in playlists),
                }
                payload = {"playlists": playlists, "stats": stats}
                await self._save_to_disk("playlists", payload)
                return payload

            # If no change detected or initial fetch, save current_playlists if no disk cache existed
            if not disk_playlists_payload:
                stats = {
                    "total_playlists": len(current_playlists),
                    "total_videos": sum(pl["video_count"] for pl in current_playlists),
                }
                payload = {"playlists": current_playlists, "stats": stats}
                await self._save_to_disk("playlists", payload)
                return payload

            # If no mismatch and disk cache existed, return the current_playlists as payload to be cached by decorator
            stats = {
                "total_playlists": len(current_playlists),
                "total_videos": sum(pl["video_count"] for pl in current_playlists),
            }
            return {"playlists": current_playlists, "stats": stats}

        except Exception as e:
            log.warning(f"Failed to check/list playlists: {e}")
            if disk_playlists_payload and disk_playlists_payload.get("playlists"): 
                return disk_playlists_payload
            return {"playlists": [], "error": str(e)}

    @cache_result("subscriptions", ttl=timedelta(minutes=10))
    async def _get_channel_stats(
        self, client: Any, channel_ids: list[str], force_refresh: bool = False
    ) -> dict[str, Any]:
        """Fetch channel statistics with disk caching to minimize API quota usage.

        QUOTA FIX: channel stats (subscriber/video/view counts) change very
        slowly, so we cache them for 7 days and NEVER force-refresh them even
        when the caller asks for a fresh playlist/video sync. A full sync with
        force_refresh=True must not re-fetch hundreds of channel stats — that
        was the single biggest read-cost item (hundreds of channels().list
        calls per sync). The playlist/video data can be fresh while channel
        stats ride the long-lived cache.
        """
        if not channel_ids:
            return {}

        cached_stats_file = await self._load_from_disk("channel_stats", max_age_days=7)
        cached_items = {}
        if cached_stats_file and isinstance(cached_stats_file, dict):
            cached_items = cached_stats_file.get("stats", {})

        # Always serve from the 7-day cache when possible, regardless of
        # force_refresh — only gap-fill channels we have never cached.
        missing_ids = [cid for cid in channel_ids if cid not in cached_items]
        target_ids = missing_ids

        if target_ids:
            async with self._enrich_lock:
                log.info(f"[FETCH] Enriching {len(target_ids)} (previously-uncached) channel stats via API...")
                try:
                    enriched = await asyncio.to_thread(client.list_channels_by_ids, target_ids, 50) or {}
                    for item in enriched.get("items", []):
                        cid = item.get("id", "")
                        if cid:
                            cached_items[cid] = item
                except Exception as e:
                    log.warning(f"Channel enrichment API call failed: {e}")

            await self._save_to_disk("channel_stats", {
                "cached_at": datetime.now(timezone.utc).isoformat(),
                "stats": cached_items
            })

        return cached_items

    async def list_subscriptions(self, force_refresh: bool = False) -> Dict[str, Any]:
        """List user's subscriptions with channel stats (cached)."""
        # 1. Check disk cache first if force_refresh is False
        if not force_refresh:
            disk_payload = await self._load_from_disk("subscriptions", max_age_days=30)
            if disk_payload and isinstance(disk_payload, dict) and disk_payload.get("channels"):
                log.info("list_subscriptions: returning from subscriptions.json disk cache.")
                return {**disk_payload, "cached": True}

            disk_all_data = await self._load_from_disk("all_data", max_age_days=30)
            if disk_all_data and isinstance(disk_all_data, dict) and disk_all_data.get("subscriptions"):
                subs = disk_all_data["subscriptions"]
                log.info("list_subscriptions: returning from all_data.json disk cache.")
                return {"channels": subs, "total_subscriptions": len(subs), "cached": True}

        client = self.get_client(require_oauth=True)
        if not client:
            # Fall back to disk cache if client unavailable
            disk_payload = await self._load_from_disk("subscriptions", max_age_days=30)
            if disk_payload and isinstance(disk_payload, dict) and disk_payload.get("channels"):
                return {**disk_payload, "cached": True}
            return {"channels": [], "error": "YouTube not connected. OAuth required."}
        
        try:
            all_subs = await self._fetch_all_paginated(
                lambda max_results, page_token: client.list_mine_subscriptions(max_results=max_results, page_token=page_token),
                max_results=50,
                max_items=0,
            )
            
            channel_ids = []
            seen_channels = set()
            for sub in all_subs:
                snippet = sub.get("snippet", {}) or {}
                resource = snippet.get("resourceId", {}) or {}
                cid = resource.get("channelId", "")
                if cid and cid not in seen_channels:
                    seen_channels.add(cid)
                    channel_ids.append(cid)
            
            channel_stats = await self._get_channel_stats(client, channel_ids, force_refresh=force_refresh)
            
            subscriptions = []
            for sub in all_subs:
                snippet = sub.get("snippet", {}) or {}
                resource = snippet.get("resourceId", {}) or {}
                cid = resource.get("channelId", "")
                if not cid:
                    continue
                sub_snip = snippet
                stats = channel_stats.get(cid, {})
                st_snip = stats.get("snippet", {}) or {}
                statistics = stats.get("statistics", {}) or {}
                title = (sub_snip.get("title") or st_snip.get("title") or "Unknown").strip()
                thumb = _best_thumbnail(sub_snip.get("thumbnails")) or _best_thumbnail(st_snip.get("thumbnails"))
                subscriptions.append({
                    "id": cid,
                    "subscription_id": sub.get("id", ""),
                    "title": title,
                    "thumbnail": thumb,
                    "description": (st_snip.get("description") or sub_snip.get("description", "")),
                    "subscribers": statistics.get("subscriberCount", "0"),
                    "video_count": int(statistics.get("videoCount", "0") or "0"),
                    "view_count": statistics.get("viewCount", "0"),
                    "channel_url": f"https://www.youtube.com/channel/{cid}",
                })
            
            subscriptions.sort(key=lambda x: x["title"].lower())
            res = {"channels": subscriptions, "total_subscriptions": len(subscriptions)}
            await self._save_to_disk("subscriptions", res)
            return res
        except Exception as e:
            log.warning(f"Failed to list subscriptions: {e}")
            disk_payload = await self._load_from_disk("subscriptions", max_age_days=30)
            if disk_payload and isinstance(disk_payload, dict) and disk_payload.get("channels"):
                return {**disk_payload, "cached": True, "error": str(e)}
            return {"channels": [], "error": str(e)}

    async def map_channels_from_playlist_contents(
        self, max_items_per_playlist: int = 0
    ) -> Dict[str, Any]:
        """Derive channel->playlist mappings from videos already IN each
        playlist. For every playlist, read its items and tally each video's
        owner channel. A channel is mapped to the playlist where it appears
        most often (majority vote).

        NAME RESOLUTION (channel_titles) is the priority and runs at ZERO
        YouTube API quota: it reads the DISK-CACHED combined all_data.json
        (videos carry channel_id + channel_title), which the earlier auto-map
        / background sync populated. We do NOT depend on list_playlists() for
        naming — list_playlists returns empty on Render under quota, so any
        dependency there would silently yield 0 names. A live fetch is only a
        fallback when all_data is missing.

        Returns {"votes": {channel_id: {playlist_id: count}},
                 "mapping": {channel_id: playlist_id},
                 "channel_titles": {channel_id: title},
                 "playlists_scanned": int, "videos_scanned": int,
                 "all_data_scanned": int}.
        """
        client = self.get_client(require_oauth=True)
        if not client:
            return {"error": "YouTube not connected. OAuth required."}

        # ---- NAME RESOLUTION: primary path is the disk cache (zero quota) ----
        all_data = None
        try:
            all_data = await self._load_from_disk("all_data", max_age_days=30)
        except Exception as e:  # noqa: BLE001
            log.warning(f"[map_from_playlists] all_data read failed: {e}")

        votes: Dict[str, Dict[str, int]] = {}
        titles: Dict[str, str] = {}
        all_data_scanned = 0
        videos_scanned = 0

        # Primary: harvest names + votes from the cached all_data videos.
        if all_data and all_data.get("videos"):
            for v in all_data["videos"]:
                cid = v.get("channel_id")
                title = v.get("channel_title")
                if not cid:
                    snip = v.get("snippet") or {}
                    cid = snip.get("videoOwnerChannelId") or snip.get("channelId")
                    title = snip.get("videoOwnerChannelTitle") or snip.get("channelTitle")
                if not cid:
                    continue
                pid = v.get("playlist_id")
                if pid:
                    pl_votes = votes.setdefault(cid, {})
                    pl_votes[pid] = pl_votes.get(pid, 0) + 1
                titles.setdefault(cid, title or cid)
                all_data_scanned += 1

        # ---- PLAYLIST ENUMERATION (best-effort; do NOT gate naming on it) ----
        pl_data = await self.list_playlists(force_refresh=False)
        playlists = pl_data.get("playlists") or []
        if not playlists:
            pl_data = await self.list_playlists(force_refresh=True)
            playlists = pl_data.get("playlists") or []

        # Per-playlist cache / live fallback to flesh out any playlists whose
        # videos were NOT in all_data (e.g. playlists fetched after the last
        # all_data build). Skipped entirely if list_playlists is empty.
        for pl in playlists:
            pid = pl.get("id")
            if not pid:
                continue
            # If all_data already contributed votes for this pid, skip re-scan.
            if any(pid in v_counts for v_counts in votes.values()):
                continue
            items = []
            try:
                vdata = await self.get_videos(pid, force_refresh=False)
                items = vdata.get("videos") or []
            except Exception as e:  # noqa: BLE001
                log.warning(f"[map_from_playlists] cache read {pid}: {e}")
                items = []
            if not items and client:
                try:
                    items = await self._fetch_all_paginated(
                        lambda mr, pt, _pid=pid: client.list_videos(_pid, page_token=pt, max_results=mr),
                        max_results=50,
                        max_items=max_items_per_playlist,
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning(f"[map_from_playlists] live {pid}: {e}")
                    continue
            for it in items:
                cid = it.get("channel_id")
                title = it.get("channel_title")
                if not cid:
                    snip = it.get("snippet") or {}
                    cid = snip.get("videoOwnerChannelId") or snip.get("channelId")
                    title = snip.get("videoOwnerChannelTitle") or snip.get("channelTitle")
                if not cid:
                    continue
                pl_votes = votes.setdefault(cid, {})
                pl_votes[pid] = pl_votes.get(pid, 0) + 1
                titles.setdefault(cid, title or cid)
                videos_scanned += 1

        mapping = {
            cid: max(pl_counts.items(), key=lambda kv: kv[1])[0]
            for cid, pl_counts in votes.items()
        }
        return {
            "votes": votes,
            "mapping": mapping,
            "channel_titles": titles,
            "playlists_scanned": len(playlists),
            "videos_scanned": videos_scanned,
            "all_data_scanned": all_data_scanned,
        }

    async def resolve_channel_handles(self, handles: List[str]) -> Dict[str, str]:
        """Resolve YouTube handles to channel IDs via the API-key client
        (channels.list forHandle, ~1 quota unit each, no OAuth needed).
        Handles may or may not include a leading '@'.
        Returns {handle_lower: channel_id} for those that resolved."""
        if not handles:
            return {}
        client = self.get_client(require_oauth=False)
        if not client:
            return {}

        def _lookup() -> Dict[str, str]:
            out: Dict[str, str] = {}
            for h in handles:
                handle = (h or "").strip().lstrip("@")
                if not handle:
                    continue
                try:
                    resp = client.channels().list(part="id,snippet", forHandle=handle).execute()
                    items = resp.get("items") or []
                    if items:
                        cid = items[0].get("id")
                        if cid:
                            out[handle.lower()] = cid
                except Exception as e:  # noqa: BLE001
                    log.warning(f"[resolve_channel_handles] {handle}: {e}")
            return out

        return await asyncio.to_thread(_lookup)


    async def _fetch_all_paginated(self, fetch_fn, max_results: int = 50, max_items: int = 0) -> List[Any]:
        """Fetch paginated results with caps and early exit.

        A ``max_items`` of 0 (or negative) means UNBOUNDED — paginate until
        YouTube returns no ``nextPageToken``. This is required when fetching the
        full video set for a large library (some playlists exceed 500 videos);
        a hard cap here silently truncates the synced cache and makes duplicate
        scans undercount. All other callers keep the safe default cap.
        """
        all_items = []
        page_token = None
        consecutive_errors = 0
        max_consecutive_errors = 3
        unbounded = max_items <= 0
        seen_page_tokens = set()

        while unbounded or len(all_items) < max_items:
            try:
                api_lock = getattr(self, "_api_lock", None)
                if api_lock is not None:
                    async with api_lock:
                        resp = await asyncio.to_thread(fetch_fn, max_results, page_token)
                else:
                    resp = await asyncio.to_thread(fetch_fn, max_results, page_token)
            except ssl.SSLError as e:
                consecutive_errors += 1
                log.warning(f"_fetch_all_paginated: SSL error ({consecutive_errors}/{max_consecutive_errors}): {e}")
                if consecutive_errors >= max_consecutive_errors:
                    log.error("_fetch_all_paginated: Too many consecutive SSL errors, stopping pagination")
                    break
                continue
            except (ConnectionError, OSError) as e:
                consecutive_errors += 1
                log.warning(f"_fetch_all_paginated: connection error ({consecutive_errors}/{max_consecutive_errors}): {e}")
                if consecutive_errors >= max_consecutive_errors:
                    log.error("_fetch_all_paginated: Too many consecutive connection errors, stopping pagination")
                    break
                continue
            except httpx.HTTPStatusError as e:
                # 403 quotaExceeded: daily quota spent. Stop cleanly and log
                # ONCE — retrying only burns more quota. Other 4xx (401/403
                # non-quota/404) won't succeed on retry either — raise to stop.
                if e.response.status_code == 403 and _extract_quota_reason(e.response) == "quotaExceeded":
                    log.warning(
                        "YouTube API daily quota EXCEEDED (quotaExceeded) — "
                        "skipping further fetches until reset"
                    )
                err_msg = f"_fetch_all_paginated: HTTP {e.response.status_code} on API call: {e}. Stopping pagination."
                log.warning(err_msg)
                if all_items:
                    raise PartialFetchError(e, all_items) from e
                raise
            except Exception as e:
                log.warning(f"_fetch_all_paginated: fetch_fn raised: {e}. Stopping pagination.")
                if all_items:
                    raise PartialFetchError(e, all_items) from e
                raise

            # Reset error counter on successful fetch
            consecutive_errors = 0

            if resp is None or "items" not in resp:
                log.warning(f"_fetch_all_paginated: fetch_fn returned None or missing 'items'. Response: {resp}. Stopping pagination.")
                break
            # Check for API-level errors. If the fetch function caught an
            # error and returned it, stop pagination.
            if isinstance(resp, dict) and resp.get("error"):
                log.warning(f"_fetch_all_paginated: fetch_fn returned error: {resp['error']}. Stopping pagination.")
                break
            items = resp.get("items", [])
            if not items:
                if resp.get("nextPageToken"):
                    log.warning("_fetch_all_paginated: empty page with continuation; retaining fetched items and stopping")
                break
            all_items.extend(items)

            # Yield control to event loop to prevent blocking on 512MB Render instances
            if len(all_items) % 50 == 0:
                await asyncio.sleep(0)

            page_token = resp.get("nextPageToken")
            if not page_token:
                break
            if page_token in seen_page_tokens:
                log.warning("_fetch_all_paginated: repeated continuation token; stopping pagination")
                break
            seen_page_tokens.add(page_token)

            # Early exit if approaching quota (only for bounded callers)
            if not unbounded and len(all_items) + max_results > max_items:
                log.warning(f"Approaching item cap {max_items}, stopping pagination")
                break

        if not unbounded and len(all_items) >= max_items:
            log.warning(f"_fetch_all_paginated: hit cap at {max_items} items — results may be truncated")
        return all_items if unbounded else all_items[:max_items]


    async def fetch_all_data(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Single-flight wrapper: concurrent callers share one in-flight fetch."""
        async with self._data_lock:
            return await self._fetch_all_data_locked(force_refresh=force_refresh)

    async def _fetch_all_data_locked(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Body of fetch_all_data — must be called while _data_lock is held."""
        if not force_refresh:
            # Check cache first without acquiring the lock
            cached = await self._cache.get("all_data")
            if cached is not None:
                return cached
            disk_data = await self._load_from_disk("all_data", max_age_days=30)
            if disk_data:
                await self._cache.set("all_data", disk_data, timedelta(minutes=10))
                return disk_data
        # No cache — run the actual fetch
        try:
            result = await self._fetch_all_data_impl(force_refresh=force_refresh)
        except httpx.HTTPStatusError as e:
            # 403 quotaExceeded: daily quota spent. Log ONCE and stop cleanly
            # WITHOUT retrying — re-raising/retrying only burns more quota.
            if e.response.status_code == 403 and _extract_quota_reason(e.response) == "quotaExceeded":
                log.warning(
                    "YouTube API daily quota EXCEEDED (quotaExceeded) — "
                    "skipping further fetches until reset"
                )
                return {"error": "YouTube API daily quota exceeded (quotaExceeded). Try again after the quota resets."}
            log.error(f"[FETCH] HTTP error in fetch_all_data: {e.response.status_code} {e}")
            try:
                detail = e.response.json().get("error", {}).get("message", str(e))
            except Exception:
                detail = str(e)
            return {"error": f"YouTube API error ({e.response.status_code}): {detail}"}
        except Exception as e:
            log.error(f"[FETCH] Unexpected error in fetch_all_data: {e}")
            return {"error": str(e)}
        # Cache the result for subsequent callers — BUT never overwrite a good
        # existing cache with an empty/quota-dead result. A 2nd sync that dies
        # on quota (playlists.list returns 403 -> empty playlists) must NOT
        # clobber the valid library the 1st sync persisted to disk. If the new
        # result has no videos/playlists AND we already hold a populated disk
        # cache, keep the old cache and surface the real error separately.
        if "error" not in result and (result.get("videos") or result.get("playlists") or result.get("subscriptions")):
            await self._cache.set("all_data", result, timedelta(minutes=10))
        else:
            prior = await self._load_from_disk("all_data", max_age_days=30)
            if prior and (prior.get("videos") or prior.get("playlists")):
                log.warning(
                    "[FETCH] New result is empty/errored (quota death?); "
                    "preserving prior populated disk cache instead of overwriting it."
                )
                # Make sure the in-memory cache still holds the good data too.
                await self._cache.set("all_data", prior, timedelta(minutes=10))
        return result

    async def _fetch_all_data_impl(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Actual fetch implementation. Caller is responsible for caching."""
        user_id = self._get_user_id()

        # 1. Try persistent disk cache if not in memory (decorator already handled memory)
        disk_data = await self._load_from_disk("all_data", max_age_days=30)
        if disk_data and not force_refresh:
            log.info("Using cached all_data from disk, caching in memory")
            return disk_data # Return disk data, decorator will cache it in memory

        client = self.get_client(require_oauth=True)
        if not client:
            return {"error": "YouTube not connected. OAuth required."}

        result = {
            "cached_at": datetime.now().isoformat(),
            "subscriptions": [],
            "playlists": [],
            "videos": [],
            "stats": {
                "total_playlists": 0,
                "total_videos": 0,
                "total_subscriptions": 0,
                "total_duration_seconds": 0,
            },
            "user_id": user_id,
        }

        try:
            # Step 1: Fetch all subscriptions (1 API call with pagination)
            log.info("[FETCH] Getting subscriptions...")

            # Inline subscription fetching to avoid circular calls
            # (previously delegated to self.list_subscriptions which called fetch_all_data back)
            subscriptions = []
            sub_fetch_error = None
            try:
                all_subs = await self._fetch_all_paginated(
                    lambda max_results, page_token: client.list_mine_subscriptions(max_results=max_results, page_token=page_token),
                    max_results=50,
                    max_items=0,
                )

                if not all_subs:
                    log.warning("[FETCH] Subscriptions returned 0 items (possible API error or auth scope issue)")
                    sub_fetch_error = "API returned 0 subscriptions"

                channel_ids = []
                seen_channels = set()
                for sub in all_subs:
                    snippet = sub.get("snippet", {}) or {}
                    resource = snippet.get("resourceId", {}) or {}
                    cid = resource.get("channelId", "")
                    if cid and cid not in seen_channels:
                        seen_channels.add(cid)
                        channel_ids.append(cid)

                channel_stats = await self._get_channel_stats(client, channel_ids, force_refresh=force_refresh)

                # PRIMARY (zero quota): title + avatar from the subscriptions.list
                # snippet, NOT channels.list (quota-blocked on Render).
                for sub in all_subs:
                    snippet = sub.get("snippet", {}) or {}
                    resource = snippet.get("resourceId", {}) or {}
                    cid = resource.get("channelId", "")
                    if not cid:
                        continue
                    # Title + avatar come straight from the subscriptions.list
                    # snippet, which always carries them. Channel stats only
                    # enrich description/subscribers/video+view counts.
                    sub_snip = snippet
                    stats = channel_stats.get(cid, {})
                    st_snip = stats.get("snippet", {}) or {}
                    statistics = stats.get("statistics", {}) or {}
                    title = (sub_snip.get("title") or st_snip.get("title") or "Unknown").strip()
                    thumb = _best_thumbnail(sub_snip.get("thumbnails")) or _best_thumbnail(st_snip.get("thumbnails"))

                    subscriptions.append({
                        "id": cid,
                        "title": title,
                        "thumbnail": thumb,
                        "description": (st_snip.get("description") or sub_snip.get("description", "")),
                        "subscribers": statistics.get("subscriberCount", "0"),
                        "video_count": int(statistics.get("videoCount", "0") or "0"),
                        "view_count": statistics.get("viewCount", "0"),
                        "channel_url": f"https://www.youtube.com/channel/{cid}",
                    })

                subscriptions.sort(key=lambda x: x["title"].lower())
            except Exception as e:
                err_msg = f"Failed to fetch subscriptions: {e}"
                log.warning(err_msg)
                result["subscriptions_error"] = err_msg
            if sub_fetch_error and not result.get("subscriptions_error"):
                result["subscriptions_error"] = sub_fetch_error

            result["subscriptions"] = subscriptions
            result["stats"]["total_subscriptions"] = len(subscriptions)
            
            # Step 2: Fetch all playlists (1 API call with pagination)
            log.info("[FETCH] Getting playlists...")
            playlist_error = None
            try:
                all_playlists = await self._fetch_all_paginated(
                    lambda max_results, page_token: client.list_mine_playlists(max_results=max_results, page_token=page_token),
                    max_results=50,
                    max_items=0,
                )
                if not all_playlists:
                    log.warning("[FETCH] Playlists returned 0 items")
                    playlist_error = "API returned 0 playlists"
                playlists = sorted((self._playlist_item_to_dict(pl) for pl in all_playlists), key=lambda x: x["title"].lower())
                total_videos = sum(pl["video_count"] for pl in playlists)
            except Exception as e:
                playlist_error = f"Failed to fetch playlists: {e}"
                log.warning(playlist_error)
                playlists = []
                total_videos = 0
            result["playlists"] = playlists
            result["stats"]["total_playlists"] = len(playlists)
            result["stats"]["total_videos"] = total_videos
            if playlist_error:
                result["playlists_error"] = playlist_error
            # _set_cached for basic_stats will be handled by its own decorator

            # Step 3: Fetch videos from playlists with duration (BATCH OPTIMIZED)
            log.info(f"[FETCH] Getting video durations for {total_videos} videos...")
            
            videos = []
            total_duration = 0
            
            # Cover every playlist; do not silently truncate a full-library scan.
            # Bound active work to protect the server even with a larger quota.
            try:
                concurrency = max(1, min(5, int(os.getenv("TUBE_MANAGER_FETCH_CONCURRENCY", "3"))))
            except ValueError:
                concurrency = 3
            semaphore = asyncio.Semaphore(concurrency)
            video_fetch_failures = []
            
            async def fetch_playlist_videos(playlist):
                pl_id = playlist["id"]
                async with semaphore:
                    # RESUMABLE: if this playlist is already cached on disk AND
                    # its video count is unchanged, serve the cache without a
                    # single API call. This makes a 2nd (even force_refresh)
                    # sync cheap — it only re-fetches playlists missing from disk
                    # or whose item count changed. Works regardless of
                    # force_refresh because we consult disk directly here.
                    # NOTE: `playlist` here is the NORMALIZED dict from
                    # _playlist_item_to_dict (carries `video_count`, not
                    # contentDetails.itemCount), so read video_count.
                    cache_key = f"playlist_videos_{pl_id}"
                    try:
                        current_count = int(playlist.get("video_count", 0) or 0)
                    except (TypeError, ValueError):
                        current_count = -1
                    cached = await self._load_from_disk(cache_key, max_age_days=30)
                    if cached is not None and current_count >= 0 and len(cached) == current_count:
                        log.info(f"[FETCH] Playlist {pl_id} unchanged ({current_count} vids) — using disk cache, skipping API")
                        return cached

                    try:
                        video_items = await self._fetch_all_paginated(
                            lambda max_results, page_token: client.list_videos(pl_id, max_results=max_results, page_token=page_token),
                            max_results=50,
                            # UNBOUNDED: fetch every video in the playlist. A cap
                            # here silently truncated large playlists (>500 videos)
                            # from the synced cache, making duplicate/misplaced
                            # scans undercount vs the full cluster scan.
                            max_items=0,
                        )
                        playlist_videos = []
                        for vid in video_items:
                            try:
                                video = self._video_item_to_dict(vid, pl_id, playlist["title"])
                                playlist_videos.append(video)
                            except (KeyError, ValueError, TypeError) as e:
                                log.warning(f"Skipping malformed video in playlist {pl_id}: {e}")
                                continue
                        if len(playlist_videos) != current_count:
                            video_fetch_failures.append({
                                "playlist_id": pl_id, "playlist_title": playlist["title"],
                                "reason": f"YouTube reported {current_count} items but returned {len(playlist_videos)} accessible videos",
                            })
                            if cached is not None and len(cached) > len(playlist_videos):
                                video_fetch_failures[-1]["reason"] += "; retaining the larger previous cache"
                                return cached
                        # PERSIST immediately — so a quota death after this
                        # playlist still leaves it on disk for the next run.
                        await self._save_to_disk(cache_key, playlist_videos)
                        return playlist_videos
                    except Exception as e:
                        log.warning(f"Failed to fetch videos for playlist {pl_id}: {e}. Keeping available progress.")
                        video_fetch_failures.append({"playlist_id": pl_id, "playlist_title": playlist["title"], "reason": str(e)})
                        if cached is not None:
                            return cached
                        partial = []
                        for row in getattr(e, "partial_items", []):
                            try:
                                partial.append(self._video_item_to_dict(row, pl_id, playlist["title"]))
                            except (KeyError, ValueError, TypeError):
                                continue
                        return partial
            
            # Create tasks for playlists with concurrency control (max 5 parallel playlist fetches)
            sem = asyncio.Semaphore(5)
            completed_playlists = 0
            total_target = len(playlists)

            async def sem_fetch_playlist_videos(pl):
                nonlocal completed_playlists
                async with sem:
                    res = await fetch_playlist_videos(pl)
                    completed_playlists += 1
                    if completed_playlists % 5 == 0 or completed_playlists == total_target:
                        log.info(f"[FETCH] Progress: {completed_playlists}/{total_target} playlists fetched")
                    return res

            playlist_tasks = [sem_fetch_playlist_videos(pl) for pl in playlists]
            try:
                playlist_results: list = await asyncio.gather(*playlist_tasks, return_exceptions=True)
            except Exception as e:
                # Quota death mid-loop (e.g. 403) — save PARTIAL progress so the
                # next run resumes instead of restarting from zero.
                log.warning(f"[FETCH] Playlist loop aborted ({e}); saving partial all_data from progress so far")
                videos = []
                prior = await self._load_from_disk("all_data", max_age_days=30)
                if prior and isinstance(prior.get("videos"), list):
                    videos.extend(prior["videos"])
                result["videos"] = videos
                result["stats"]["total_videos"] = len(videos)
                await self._save_to_disk("all_data", result)
                return result
            
            videos = []
            total_duration = 0
            for playlist_videos in playlist_results:
                if isinstance(playlist_videos, Exception):
                    continue
                for video in playlist_videos:
                    total_duration += video["duration_seconds"]
                    videos.append(video)
            
            result["videos"] = videos
            result["stats"]["expected_total_videos"] = total_videos
            result["stats"]["total_videos"] = len(videos)
            result["video_fetch_failures"] = video_fetch_failures
            result["stats"]["total_duration_seconds"] = total_duration
            result["stats"]["total_duration_formatted"] = self._format_duration(total_duration)
            
            # Save to persistent disk storage
            await self._save_to_disk("all_data", result)
            
            # The decorator will handle caching in memory
            
            log.info(f"[FETCH] Complete! {len(subscriptions)} subs, {len(playlists)} playlists, {len(videos)} videos with duration")
            
            return result

        except Exception as e:
            log.error(f"Failed to fetch all data: {e}")
            return {"error": str(e)}

    async def get_stats(self) -> Dict[str, Any]:
        """Get YouTube statistics without fetching every video duration."""
        return await self.get_basic_stats(force_refresh=False)

    @cache_result("playlist_videos", ttl=timedelta(minutes=5)) # Cache playlist videos for 5 minutes
    async def get_videos(self, playlist_id: str = "", force_refresh: bool = False) -> Dict[str, Any]:
        """Get videos with duration (cached)."""

        # 1. If no playlist_id is provided, use the global cache (fetch_all_data already cached)
        if not playlist_id:
            all_data = await self.fetch_all_data(force_refresh=force_refresh)
            if not force_refresh and not all_data.get("videos") and "error" not in all_data:
                log.info("[get_videos] Cached all_data has 0 videos — forcing live refresh from YouTube API...")
                all_data = await self.fetch_all_data(force_refresh=True)
            if "error" in all_data:
                disk_data = await self._load_from_disk("all_data", max_age_days=365)
                if disk_data and "videos" in disk_data and disk_data["videos"]:
                    return {"videos": disk_data["videos"], "cached": True, "warning": all_data["error"]}
                return {"videos": [], "error": all_data["error"]}
            return {"videos": all_data.get("videos", [])}
        
        # 2. Special handling for Watch Later ('WL') which YouTube Data API v3 does not allow fetching via API
        if playlist_id.upper() == "WL":
            try:
                from services.watch_later_service import load_watch_later_videos
                wl_videos = load_watch_later_videos()
                if wl_videos:
                    return {"videos": wl_videos, "cached": True, "is_watch_later": True}
            except Exception as e:
                log.warning(f"Failed to load Watch Later videos from snapshot: {e}")

        # 3. Check disk cache for this specific playlist first unless force_refresh is requested
        disk_cached = await self._load_from_disk(f"playlist_videos_{playlist_id}", max_age_days=365)
        if disk_cached is not None and not force_refresh:
            log.info(f"Using disk-cached videos for playlist {playlist_id}")
            return {"videos": disk_cached, "cached": True}

        # 3. Fallback check to global all_data cache if specific file is missing
        if disk_cached is None and not force_refresh:
            global_data = await self._load_from_disk("all_data", max_age_days=365)
            if global_data and "videos" in global_data:
                matching = [v for v in global_data["videos"] if v.get("playlist_id") == playlist_id]
                if matching:
                    log.info(f"Using global disk cache for playlist {playlist_id} ({len(matching)} videos)")
                    return {"videos": matching, "cached": True}

        client = self.get_client(require_oauth=True)
        if not client:
            if disk_cached is not None:
                return {"videos": disk_cached, "cached": True}
            global_data = await self._load_from_disk("all_data", max_age_days=365)
            if global_data and "videos" in global_data:
                matching = [v for v in global_data["videos"] if v.get("playlist_id") == playlist_id]
                if matching:
                    return {"videos": matching, "cached": True}
            return {"videos": [], "error": "OAuth client not available"}
            
        try:
            playlists_data = await self.list_playlists()
            playlist_title = "Unknown Playlist"
            for pl in playlists_data.get("playlists", []):
                if pl.get("id") == playlist_id:
                    playlist_title = pl.get("title", "Unknown Playlist")
                    break
                    
            video_items = await self._fetch_all_paginated(
                lambda max_results, page_token: client.list_videos(playlist_id, max_results=max_results, page_token=page_token),
                max_results=50,
                max_items=0,
            )
            videos = []
            for vid in video_items:
                video = self._video_item_to_dict(vid, playlist_id, playlist_title)
                videos.append(video)
                
            await self._save_to_disk(f"playlist_videos_{playlist_id}", videos)
            await self._update_cached_playlist_count(playlist_id, len(videos))
            return {"videos": videos}
        except Exception as e:
            log.error(f"Error fetching live videos for playlist {playlist_id}: {e}")
            
            # Robust disk cache fallback on live API error / quotaExceeded
            if disk_cached is not None:
                log.warning(f"Live fetch failed for playlist {playlist_id} ({e}); serving disk cache ({len(disk_cached)} videos)")
                return {"videos": disk_cached, "cached": True, "warning": "YouTube API quota exceeded or offline. Showing cached videos."}

            global_data = await self._load_from_disk("all_data", max_age_days=365)
            if global_data and "videos" in global_data:
                matching = [v for v in global_data["videos"] if v.get("playlist_id") == playlist_id]
                if matching:
                    log.warning(f"Live fetch failed for playlist {playlist_id} ({e}); serving global disk cache ({len(matching)} videos)")
                    return {"videos": matching, "cached": True, "warning": "YouTube API quota exceeded or offline. Showing cached videos."}

            return {"videos": [], "error": str(e)}

    async def save_scan_data_to_cache(
        self, raw_playlists: list[dict], video_records: list[dict]
    ) -> dict[str, Any]:
        """Persist data gathered during a full cluster scan directly into disk and memory caches.
        
        Eliminates the double-fetch (re-querying YouTube API for all playlists & videos)
        saving ~200+ API quota units per sync.
        """
        user_id = self._get_user_id()
        
        # Load or retrieve subscriptions (prefers disk cache, 0 API units if cached)
        subs_list = []
        try:
            subs_res = await self.list_subscriptions(force_refresh=False)
            if isinstance(subs_res, dict):
                subs_list = subs_res.get("channels", [])
        except Exception as e:
            log.warning(f"[CACHE] Failed to load subscriptions for scan cache: {e}")

        # Normalize playlists using standard schema
        normalized_playlists = []
        for pl in raw_playlists:
            if isinstance(pl, dict):
                if "video_count" in pl:
                    normalized_playlists.append(pl)
                else:
                    normalized_playlists.append(self._playlist_item_to_dict(pl))
        normalized_playlists.sort(key=lambda x: x.get("title", "").lower())

        total_videos = len(video_records)
        total_duration = sum(v.get("duration_seconds", 0) for v in video_records if isinstance(v, dict))

        all_data = {
            "cached_at": datetime.now(timezone.utc).isoformat(),
            "subscriptions": subs_list,
            "playlists": normalized_playlists,
            "videos": video_records,
            "stats": {
                "total_playlists": len(normalized_playlists),
                "total_videos": total_videos,
                "total_subscriptions": len(subs_list),
                "total_duration_seconds": total_duration,
            },
            "user_id": user_id,
        }

        # Save all_data to memory and disk
        await self._save_to_disk("all_data", all_data)
        await self._cache.set("all_data", all_data, timedelta(minutes=10))

        # Save per-playlist video lists so individual playlist requests hit disk cache
        videos_by_playlist: dict[str, list[dict]] = {}
        for v in video_records:
            pid = v.get("playlist_id")
            if pid:
                videos_by_playlist.setdefault(pid, []).append(v)

        for pid, v_list in videos_by_playlist.items():
            await self._save_to_disk(f"playlist_videos_{pid}", v_list)
            await self._cache.set(f"playlist_videos_{pid}", v_list, timedelta(hours=6))

        log.info(f"[CACHE] Direct scan cache updated: {len(normalized_playlists)} playlists, {total_videos} videos saved (zero extra API calls).")
        return all_data

    async def _sync_playlist_video_counts(self, playlists: list[dict]) -> list[dict]:
        """Ensure video_count in each playlist dict reflects accurate counts from individual playlist caches or all_data."""
        if not playlists:
            return playlists
        global_data = await self._load_from_disk("all_data", max_age_days=365)
        videos_by_pid = {}
        if global_data and isinstance(global_data, dict) and "videos" in global_data:
            for v in global_data["videos"]:
                pid = v.get("playlist_id")
                if pid:
                    videos_by_pid[pid] = videos_by_pid.get(pid, 0) + 1

        for pl in playlists:
            if not isinstance(pl, dict):
                continue
            pid = pl.get("id")
            if not pid:
                continue
            pl_cache = await self._load_from_disk(f"playlist_videos_{pid}", max_age_days=365)
            if isinstance(pl_cache, list):
                pl["video_count"] = len(pl_cache)
            elif pid in videos_by_pid:
                pl["video_count"] = videos_by_pid[pid]

        return playlists

    async def _update_cached_playlist_count(self, playlist_id: str, count: int) -> None:
        """Update video_count for playlist_id in cached playlists.json & all_data.json."""
        for key in ["playlists", "all_data", "playlists_report"]:
            data = await self._load_from_disk(key, max_age_days=365)
            if not data:
                continue
            updated = False
            pls = data.get("playlists", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for pl in pls:
                if isinstance(pl, dict) and pl.get("id") == playlist_id:
                    pl["video_count"] = count
                    updated = True
            if updated:
                await self._save_to_disk(key, data)
