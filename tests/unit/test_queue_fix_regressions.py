"""Exercise real scan cache invalidation and bulk maintenance mutations."""
import json
from unittest.mock import AsyncMock, Mock

import pytest

from models.config import TubeManagerConfig
from services.youtube_service import YouTubeService


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{}, {"playlist_id": None}, {"playlist_id": ""}])
async def test_playlist_mutation_invalidates_whole_library_video_reads(tmp_path, monkeypatch, kwargs):
    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    service = YouTubeService(TubeManagerConfig())
    service.fetch_all_data = AsyncMock(side_effect=[
        {"videos": [{"video_id": "old"}]},
        {"videos": [{"video_id": "new"}]},
    ])
    assert (await service.get_videos(**kwargs))["videos"][0]["video_id"] == "old"
    await service._cache_invalidate_playlist("PL_source")
    assert (await service.get_videos(**kwargs))["videos"][0]["video_id"] == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("item_type", ["misplaced", "move"])
async def test_bulk_fix_moves_to_destination_with_scalar_item_id(tmp_path, monkeypatch, item_type):
    import app

    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    record = {"video_id": "video", "current_playlist_id": "PL_source",
              "mapped_playlist_id": "PL_target", "video_title": "Video"}
    key = "misplaced_videos" if item_type == "misplaced" else "move_from_x_to_y"
    (tmp_path / "maintenance.json").write_text(json.dumps({key: [record]}))
    monkeypatch.setattr(app, "_maintenance_items_by_type", lambda data, kind: data[key])
    monkeypatch.setattr(app, "background_worker", None)
    client = Mock()
    client.find_playlist_item_id.return_value = None
    client.list_videos.return_value = {"items": [
        {"id": "source_item", "snippet": {"resourceId": {"videoId": "video"}}}
    ]}
    events = []
    client.add_video_to_playlist.side_effect = lambda pid, vid: events.append(("add", pid, vid))
    client.remove_video_from_playlist_item.side_effect = lambda iid: events.append(("remove", iid))
    service = Mock()
    service.get_client.return_value = client
    service._cache_invalidate_playlist = AsyncMock()
    service._cache.get = AsyncMock(return_value=None)
    service.list_playlists = AsyncMock(return_value={"playlists": [{"id": "PL_target"}]})
    monkeypatch.setattr(app, "youtube_service", service)
    ledger = Mock()
    ledger.can_spend.return_value = True
    monkeypatch.setattr(app._quota_ledger, "ledger", lambda: ledger)
    result = await app.api_maintenance_action(app.MaintenanceActionIn(action="fix_all", type=item_type))
    assert result["succeeded"] == 1
    assert events == [("add", "PL_target", "video"), ("remove", "source_item")]
    assert json.loads((tmp_path / "maintenance.json").read_text())[key] == []


@pytest.mark.asyncio
async def test_failed_source_delete_keeps_queue_and_retry_reuses_target(tmp_path, monkeypatch):
    import app

    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    record = {"video_id": "video", "current_playlist_id": "PL_source",
              "mapped_playlist_id": "PL_target", "video_title": "Video"}
    mfile = tmp_path / "maintenance.json"
    mfile.write_text(json.dumps({"misplaced_videos": [record]}))
    client = Mock()
    client.find_playlist_item_id.side_effect = [None, "target_item"]
    client.remove_video_from_playlist_item.side_effect = [RuntimeError("network failure"), {}]
    service = Mock()
    service._cache_invalidate_playlist = AsyncMock()
    service._cache.get = AsyncMock(return_value=None)
    service.list_playlists = AsyncMock(return_value=[])
    monkeypatch.setattr(app, "youtube_service", service)
    ledger = Mock()
    ledger.can_spend.return_value = True
    monkeypatch.setattr(app._quota_ledger, "ledger", lambda: ledger)

    async def move():
        return await app._maintenance_apply_one(client, action="move", item_type="misplaced",
                                               record=record, playlist_item_id="source_item")

    assert (await move())["status"] == "error"
    assert json.loads(mfile.read_text())["misplaced_videos"] == [record]
    assert service._cache_invalidate_playlist.await_count == 2
    assert (await move())["status"] == "ok"
    client.add_video_to_playlist.assert_called_once_with("PL_target", "video")
    assert json.loads(mfile.read_text())["misplaced_videos"] == []
