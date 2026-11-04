from unittest.mock import AsyncMock, Mock

import pytest

from models.config import TubeManagerConfig


def test_bulk_staging_exemptions_match_the_visible_queue(monkeypatch):
    import app
    monkeypatch.setattr(app.config_manager, "_config", TubeManagerConfig(mapped_playlists=["category"]))
    staging = {"video_id": "stage", "video_title": "Video", "current_playlist_id": "inbox",
               "current_playlist_title": "1~Sort", "mapped_playlist_id": "target"}
    category = {"video_id": "settled", "video_title": "Video", "current_playlist_id": "category",
                "current_playlist_title": "Category", "mapped_playlist_id": "target"}
    data = {"misplaced_videos": [staging, category], "not_misplaced": [
        {"video_id": "stage", "playlist_id": "inbox"},
        {"video_id": "settled", "playlist_id": "category"},
    ]}
    assert app._maintenance_items_by_type(data, "misplaced") == [staging]


@pytest.mark.asyncio
async def test_fix_all_defers_missing_destinations_instead_of_reporting_failures(monkeypatch):
    import app
    ready = {"video_id": "ready", "current_playlist_id": "source", "mapped_playlist_id": "target"}
    review = {"video_id": "review", "current_playlist_id": "source", "mapped_playlist_id": None}
    unavailable = {"video_id": "unavailable", "current_playlist_id": "source", "mapped_playlist_id": "deleted"}
    monkeypatch.setattr(app, "_load_maintenance_data", lambda: {})
    monkeypatch.setattr(app, "_maintenance_items_by_type", lambda *args: [ready, review, unavailable])
    monkeypatch.setattr(app, "background_worker", None)
    client = Mock()
    client.list_videos.return_value = {"items": []}
    service = Mock()
    service.get_client.return_value = client
    service.list_playlists = AsyncMock(return_value={"playlists": [{"id": "target"}]})
    monkeypatch.setattr(app, "youtube_service", service)
    apply = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(app, "_maintenance_apply_one", apply)
    result = await app.api_maintenance_action(app.MaintenanceActionIn(action="fix_all", type="misplaced"))
    assert result["needs_destination"] == 2
    assert result["processed"] == result["succeeded"] == 1
    assert result["failed"] == 0
    apply.assert_awaited_once()
    assert apply.call_args.kwargs["video_id"] == "ready"
