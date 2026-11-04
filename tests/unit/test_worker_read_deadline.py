import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from services import background_worker


@pytest.mark.asyncio
async def test_stalled_scan_fails_and_next_queued_sync_can_start(tmp_path, monkeypatch):
    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(background_worker, "READ_JOB_TIMEOUT_SECONDS", 0.02, raising=False)
    queue = asyncio.Queue()
    service = Mock()
    old_client = service._client
    worker = background_worker.BackgroundWorker(service, Mock(broadcast=AsyncMock()), Mock(), queue)
    monkeypatch.setattr(type(worker), "youtube_service", property(lambda self: self._youtube_service))
    worker.config_manager.save = AsyncMock()
    progress = []
    async def record(**updates):
        progress.append(updates)
    worker._record_progress = record
    release = asyncio.Event()
    async def stalled(payload):
        await release.wait()
    worker.scan_duplicates = stalled
    worker.sync_playlists = AsyncMock()
    await queue.put({"action": "scan_duplicates"})
    await queue.put({"action": "sync_playlists"})
    consumer = asyncio.create_task(worker.process_background_tasks())
    try:
        await asyncio.wait_for(queue.join(), timeout=2)
        assert any(p.get("state") == "failed" and "timed out" in p.get("message", "") for p in progress)
        worker.sync_playlists.assert_awaited_once()
        assert service._client is None and old_client is not None
        assert worker.current_task_name is None
    finally:
        release.set()
        await asyncio.wait_for(queue.join(), timeout=2)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer


@pytest.mark.asyncio
async def test_mutation_job_does_not_use_read_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("TUBE_MANAGER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(background_worker, "READ_JOB_TIMEOUT_SECONDS", 0.01)
    queue = asyncio.Queue()
    worker = background_worker.BackgroundWorker(None, Mock(broadcast=AsyncMock()), Mock(), queue)
    worker._record_progress = AsyncMock()
    completed = []
    async def apply(payload):
        await asyncio.sleep(0.03)
        completed.append(True)
    worker.apply_rules = apply
    await queue.put({"action": "apply_rules"})
    consumer = asyncio.create_task(worker.process_background_tasks())
    try:
        await asyncio.wait_for(queue.join(), timeout=2)
        assert completed == [True]
    finally:
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
