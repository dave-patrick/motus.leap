"""Fresh queue scans replace legacy category-move aliases, not add to them."""
import json
from unittest.mock import Mock

import pytest

from services.background_worker import BackgroundWorker


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_count", [0, 1063])
async def test_misplaced_scan_replaces_legacy_moves(tmp_path, monkeypatch, fresh_count):
    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    path = tmp_path / "maintenance.json"
    duplicate = {"video_id": "duplicate"}
    exemption = {"video_id": "kept", "playlist_id": "category"}
    path.write_text(json.dumps({
        "move_from_x_to_y": [{"video_id": f"old{i}"} for i in range(692)],
        "misplaced_videos": [{"video_id": "previous"}],
        "duplicated_videos": [duplicate], "not_misplaced": [exemption],
    }))
    worker = BackgroundWorker(None, None, Mock(), None)
    fresh = [{"video_id": f"fresh{i}"} for i in range(fresh_count)]
    await worker._persist_maintenance(misplaced_videos=fresh)
    data = json.loads(path.read_text())
    assert len(data["misplaced_videos"]) + len(data["move_from_x_to_y"]) == fresh_count
    assert data["misplaced_videos"] == fresh
    assert data["duplicated_videos"] == [duplicate]
    assert data["not_misplaced"] == [exemption]


@pytest.mark.asyncio
async def test_duplicate_only_scan_preserves_pending_moves(tmp_path, monkeypatch):
    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    path = tmp_path / "maintenance.json"
    legacy = [{"video_id": "pending"}]
    path.write_text(json.dumps({"move_from_x_to_y": legacy, "misplaced_videos": []}))
    worker = BackgroundWorker(None, None, Mock(), None)
    await worker._persist_maintenance(duplicated_videos=[])
    assert json.loads(path.read_text())["move_from_x_to_y"] == legacy
