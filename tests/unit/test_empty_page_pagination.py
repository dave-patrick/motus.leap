import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from services.youtube_service import YouTubeService
from services.youtube_client import YouTubeClient
from services.background_worker import BackgroundWorker
from tests.unit.test_resumable_cache import _make_service, _fake_client


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_tail", [True, False])
async def test_pagination_stops_on_empty_or_repeated_continuation(empty_tail):
    service = YouTubeService.__new__(YouTubeService)
    service._api_lock = asyncio.Lock()
    fetch = Mock(side_effect=[
        {"items": [{"id": "first"}], "nextPageToken": "next"},
        {"items": [] if empty_tail else [{"id": "second"}], "nextPageToken": "next"},
        RuntimeError("followed a non-progressing continuation"),
    ])
    rows = await service._fetch_all_paginated(fetch, max_items=0)
    assert len(rows) == (1 if empty_tail else 2)
    assert fetch.call_count == 2


def test_item_lookup_stops_after_empty_continuation(monkeypatch):
    client = YouTubeClient()
    api = Mock()
    api.playlistItems.return_value.list.return_value.execute.side_effect = [
        {"items": [{"id": "other", "snippet": {"resourceId": {"videoId": "other"}}}], "nextPageToken": "next"},
        {"items": [], "nextPageToken": "still-more"},
        RuntimeError("followed an empty continuation"),
    ]
    monkeypatch.setattr(client, "_get_client", lambda **kwargs: api)
    assert client.find_playlist_item_id("playlist", "absent") is None


@pytest.mark.asyncio
async def test_actual_video_count_and_partial_playlist_failure_are_reported(tmp_path, monkeypatch):
    service = _make_service(tmp_path, monkeypatch)
    playlists = [{"id": "good", "title": "Good", "contentDetails": {"itemCount": 2}},
                 {"id": "bad", "title": "Bad", "contentDetails": {"itemCount": 5}}]
    rows = [{"id": "item", "snippet": {"title": "One"}, "contentDetails": {"videoId": "one", "duration": "PT1M"}}]
    client = _fake_client(playlists=playlists)
    client.list_videos.side_effect = lambda pid, **kwargs: {"items": rows} if pid == "good" else (_ for _ in ()).throw(RuntimeError("playlistNotFound"))
    service.get_client = lambda **kwargs: client
    result = await service._fetch_all_data_impl(force_refresh=True)
    assert result["stats"]["total_videos"] == len(result["videos"]) == 1
    assert result["stats"]["expected_total_videos"] == 7
    assert {f["playlist_id"] for f in result["video_fetch_failures"]} == {"good", "bad"}


@pytest.mark.asyncio
async def test_sync_does_not_announce_success_for_partial_video_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    service = Mock()
    service.fetch_all_data = AsyncMock(return_value={
        "stats": {"total_playlists": 67, "total_videos": 9276, "total_subscriptions": 477},
        "video_fetch_failures": [{"playlist_id": "bad", "reason": "playlistNotFound"}],
    })
    worker = BackgroundWorker(service, None, Mock(), None)
    monkeypatch.setattr(type(worker), "youtube_service", property(lambda self: self._youtube_service))
    worker._safe_broadcast = AsyncMock()
    await worker.sync_playlists({})
    messages = [call.args[0].get("message", "") for call in worker._safe_broadcast.call_args_list]
    assert not any("Successfully synchronized" in m for m in messages)
    assert any("partial" in m.lower() and "9276" in m for m in messages)


@pytest.mark.asyncio
async def test_unavailable_destination_leaves_source_and_queue_unchanged(monkeypatch):
    import app
    client = Mock()
    client.find_playlist_item_id.side_effect = RuntimeError("playlistNotFound 404")
    drop = Mock()
    monkeypatch.setattr(app, "_maintenance_drop_record", drop)
    result = await app._maintenance_apply_one(client, action="move", item_type="misplaced",
        record={"video_id": "video", "current_playlist_id": "source", "mapped_playlist_id": "missing"},
        playlist_item_id="source_item")
    assert result["status"] == "error"
    assert "existing destination" in result["error"]
    client.add_video_to_playlist.assert_not_called()
    client.remove_video_from_playlist_item.assert_not_called()
    drop.assert_not_called()


@pytest.mark.asyncio
async def test_incomplete_page_does_not_replace_larger_existing_playlist_cache(tmp_path, monkeypatch):
    service = _make_service(tmp_path, monkeypatch)
    old = [{"video_id": "old1", "duration_seconds": 0}, {"video_id": "old2", "duration_seconds": 0}]
    await service._save_to_disk("playlist_videos_list", old)
    client = _fake_client(playlists=[{"id": "list", "title": "List", "contentDetails": {"itemCount": 3}}])
    client.list_videos.side_effect = [
        {"items": [{"id": "item", "snippet": {"title": "One"}, "contentDetails": {"videoId": "one"}}], "nextPageToken": "more"},
        {"items": [], "nextPageToken": "still-more"},
    ]
    service.get_client = lambda **kwargs: client
    result = await service._fetch_all_data_impl(force_refresh=True)
    assert result["videos"] == old
    assert await service._load_from_disk("playlist_videos_list") == old
    assert result["video_fetch_failures"]


@pytest.mark.asyncio
async def test_later_page_error_keeps_previously_fetched_rows(tmp_path, monkeypatch):
    service = _make_service(tmp_path, monkeypatch)
    client = _fake_client(playlists=[{"id": "list", "title": "List", "contentDetails": {"itemCount": 2}}])
    client.list_videos.side_effect = [
        {"items": [{"id": "item", "snippet": {"title": "One"}, "contentDetails": {"videoId": "one"}}], "nextPageToken": "more"},
        RuntimeError("playlistNotFound"),
    ]
    service.get_client = lambda **kwargs: client
    result = await service._fetch_all_data_impl(force_refresh=True)
    assert [row["video_id"] for row in result["videos"]] == ["one"]
    assert result["video_fetch_failures"][0]["playlist_id"] == "list"
