import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import tasks as tasks_mod
from bot.dialogs.admin_menu import on_exam_confirm_send
from core.manager import TimetableManager


@pytest.fixture(autouse=True)
def _reset_worker_cache():
    tasks_mod._reset_worker_timetable_cache()
    tasks_mod._worker_tm_lock = None
    tasks_mod._worker_tm_lock_loop = None
    yield
    tasks_mod._reset_worker_timetable_cache()
    tasks_mod._worker_tm_lock = None
    tasks_mod._worker_tm_lock_loop = None


class _FakeAsyncLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestTimetableManagerUpdateFallbackFlag:
    @pytest.mark.asyncio
    async def test_create_update_fallback_false_skips_file_write(self):
        payload = {"О735Б": {"odd": {"Понедельник": []}}}
        tmp = TimetableManager.__new__(TimetableManager)
        tmp._use_compression = True
        compressed = tmp._compress_data(payload)

        mock_redis = AsyncMock()
        mock_redis.lock = MagicMock(return_value=_FakeAsyncLock())
        mock_redis.get = AsyncMock(return_value=compressed)

        with patch("core.parser.save_fallback_schedule") as mock_save:
            tm = await TimetableManager.create(mock_redis, update_fallback=False)

        assert tm is not None
        assert "О735Б" in tm._schedules
        mock_save.assert_not_called()


class TestWorkerTimetableCache:
    @pytest.mark.asyncio
    async def test_none_not_cached_then_cached_and_ttl_expiry(self, monkeypatch):
        r = AsyncMock()
        tm1 = SimpleNamespace(_schedules={"О735Б": {}})
        tm2 = SimpleNamespace(_schedules={"О735Б": {}, "А161С": {}})
        create_mock = AsyncMock(side_effect=[None, tm1, tm2])

        monkeypatch.setattr(tasks_mod, "_WORKER_TM_TTL_SEC", 10.0)
        clock = {"now": 100.0}
        monkeypatch.setattr(tasks_mod.time, "monotonic", lambda: clock["now"])

        with patch("core.manager.TimetableManager.create", new=create_mock):
            assert await tasks_mod._get_worker_timetable_manager(r) is None
            got1 = await tasks_mod._get_worker_timetable_manager(r)
            got1_cached = await tasks_mod._get_worker_timetable_manager(r)
            clock["now"] = 115.0
            got2 = await tasks_mod._get_worker_timetable_manager(r)

        assert got1 is tm1
        assert got1_cached is tm1
        assert got2 is tm2
        assert create_mock.await_count == 3
        for call in create_mock.await_args_list:
            assert call.kwargs == {"update_fallback": False}

    @pytest.mark.asyncio
    async def test_single_flight_concurrent_hit_inner_cache(self):
        r = AsyncMock()
        tm_obj = SimpleNamespace(_schedules={"О735Б": {}})

        async def _slow_create(redis_client, *, update_fallback=True):
            assert update_fallback is False
            await asyncio.sleep(0)
            return tm_obj

        with patch("core.manager.TimetableManager.create", new=AsyncMock(side_effect=_slow_create)) as create_mock:
            res1, res2 = await asyncio.gather(
                tasks_mod._get_worker_timetable_manager(r),
                tasks_mod._get_worker_timetable_manager(r),
            )

        assert res1 is tm_obj
        assert res2 is tm_obj
        assert create_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_worker_tm_lock_reuse_and_loop_switch(self):
        lock1 = tasks_mod._get_worker_tm_lock()
        lock2 = tasks_mod._get_worker_tm_lock()
        assert lock1 is lock2

        tasks_mod._worker_tm_lock_loop = object()  # type: ignore[assignment]
        lock3 = tasks_mod._get_worker_tm_lock()
        assert lock3 is not lock1


class TestBroadcastDedup:
    @pytest.mark.asyncio
    async def test_claim_and_release_dedup_branches(self):
        r = AsyncMock()
        assert await tasks_mod._claim_broadcast_dedup(r, None, 10) is True
        assert await tasks_mod._claim_broadcast_dedup(r, "", 10) is True
        await tasks_mod._release_broadcast_dedup(r, None, 10)
        r.set.assert_not_awaited()
        r.delete.assert_not_awaited()

        r.set = AsyncMock(return_value=True)
        assert await tasks_mod._claim_broadcast_dedup(r, "wrapped:abc", 42) is True
        r.set.assert_awaited_once_with("broadcast:dedup:wrapped_abc:42", "1", nx=True, ex=86400)

        r.set = AsyncMock(return_value=None)
        assert await tasks_mod._claim_broadcast_dedup(r, "wrapped:abc", 42) is False

        r.set = AsyncMock(side_effect=RuntimeError("redis down"))
        assert await tasks_mod._claim_broadcast_dedup(r, "wrapped:abc", 42) is True

        r.delete = AsyncMock(return_value=1)
        await tasks_mod._release_broadcast_dedup(r, "wrapped:abc", 42)
        r.delete.assert_awaited_once_with("broadcast:dedup:wrapped_abc:42")

        r.delete = AsyncMock(side_effect=RuntimeError("del fail"))
        await tasks_mod._release_broadcast_dedup(r, "wrapped:abc", 42)

    @pytest.mark.asyncio
    async def test_send_wrapped_card_dedup_and_release_on_error(self):
        tm_mock = SimpleNamespace(_schedules={"О735Б": {"odd": {"Пн": []}}})

        # First send claims dedup key and succeeds without deleting it
        r_ok = AsyncMock()
        r_ok.set = AsyncMock(return_value=True)
        r_ok.get = AsyncMock(return_value=b"cached_fid")
        r_ok.delete = AsyncMock()
        r_ok.aclose = AsyncMock()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=r_ok),
            patch("core.manager.TimetableManager.create", new=AsyncMock(return_value=tm_mock)),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock(return_value=None)),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_deliver_exam_photo", new=AsyncMock(return_value=("ok", None))),
        ):
            await tasks_mod._send_wrapped_card(1, "О735Б", broadcast_id="wrapped:b1")
        r_ok.set.assert_awaited_once_with("broadcast:dedup:wrapped_b1:1", "1", nx=True, ex=86400)
        r_ok.delete.assert_not_awaited()

        # Duplicate send skips immediately without calling TimetableManager.create or deliver
        r_dup = AsyncMock()
        r_dup.set = AsyncMock(return_value=None)
        r_dup.aclose = AsyncMock()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=r_dup),
            patch("core.manager.TimetableManager.create", new=AsyncMock()) as mock_create,
            patch.object(tasks_mod, "_deliver_exam_photo", new=AsyncMock()) as mock_deliv,
        ):
            await tasks_mod._send_wrapped_card(1, "О735Б", broadcast_id="wrapped:b1")
        mock_create.assert_not_awaited()
        mock_deliv.assert_not_awaited()

        # Retryable failure releases dedup key and re-raises
        r_err = AsyncMock()
        r_err.set = AsyncMock(return_value=True)
        r_err.get = AsyncMock(return_value=None)
        r_err.delete = AsyncMock(return_value=1)
        r_err.aclose = AsyncMock()
        fake_img = SimpleNamespace()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=r_err),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock(return_value=None)),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_ensure_wrapped_card_file", new=AsyncMock(return_value=fake_img)),
            patch.object(tasks_mod, "FSInputFile", return_value=object()),
            patch.object(tasks_mod, "_deliver_exam_photo", new=AsyncMock(return_value=("bad_request", ValueError("retry")))),
        ):
            with pytest.raises(ValueError, match="retry"):
                await tasks_mod._send_wrapped_card(2, "О735Б", broadcast_id="wrapped:b1")
        r_err.delete.assert_awaited_once_with("broadcast:dedup:wrapped_b1:2")

        # Actor wrapper forwards broadcast_id
        with patch.object(tasks_mod, "run_async") as mock_run:
            tasks_mod.send_wrapped_card_task.fn(1, "О735Б", broadcast_id="wrapped:b2")
            coro = mock_run.call_args.args[0]
            assert coro.cr_frame.f_locals["broadcast_id"] == "wrapped:b2"
            coro.close()

    @pytest.mark.asyncio
    async def test_send_exam_card_dedup_and_release_on_error(self):
        exam_data = {
            "groups": {
                "О735Б": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "date_label": "19.01.2027",
                            "weekday": "Вторник",
                            "shift": "утро",
                            "subject": "ЗИ",
                            "teacher": "Князьков А.В.",
                            "room": "256*",
                        }
                    ]
                }
            }
        }

        # Duplicate send skips immediately
        r_dup = AsyncMock()
        r_dup.set = AsyncMock(return_value=None)
        r_dup.aclose = AsyncMock()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=r_dup),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock()) as mock_load,
        ):
            await tasks_mod._send_exam_card(1, "О735Б", broadcast_id="exams:e1")
        mock_load.assert_not_awaited()

        # First send claims dedup key and succeeds without deleting it
        r_ok = AsyncMock()
        r_ok.set = AsyncMock(return_value=True)
        r_ok.get = AsyncMock(side_effect=[json.dumps(exam_data), "cached_fid"])
        r_ok.delete = AsyncMock()
        r_ok.aclose = AsyncMock()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=r_ok),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_deliver_exam_photo", new=AsyncMock(return_value=("ok", None))),
        ):
            await tasks_mod._send_exam_card(1, "О735Б", broadcast_id="exams:e1")
        r_ok.set.assert_awaited_once_with("broadcast:dedup:exams_e1:1", "1", nx=True, ex=86400)
        r_ok.delete.assert_not_awaited()

        # Retryable error releases dedup key and re-raises
        r_err = AsyncMock()
        r_err.set = AsyncMock(return_value=True)
        r_err.get = AsyncMock(side_effect=[json.dumps(exam_data), None])
        r_err.delete = AsyncMock(return_value=1)
        r_err.aclose = AsyncMock()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=r_err),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_ensure_exam_card_file", new=AsyncMock(return_value=SimpleNamespace())),
            patch.object(tasks_mod, "FSInputFile", return_value=object()),
            patch.object(tasks_mod, "_deliver_exam_photo", new=AsyncMock(return_value=("bad_request", ValueError("retry")))),
        ):
            with pytest.raises(ValueError, match="retry"):
                await tasks_mod._send_exam_card(2, "О735Б", broadcast_id="exams:e1")
        r_err.delete.assert_awaited_once_with("broadcast:dedup:exams_e1:2")

        # Actor wrapper forwards broadcast_id
        with patch.object(tasks_mod, "run_async") as mock_run:
            tasks_mod.send_exam_card_task.fn(1, "О735Б", broadcast_id="exams:e2")
            coro = mock_run.call_args.args[0]
            assert coro.cr_frame.f_locals["broadcast_id"] == "exams:e2"
            coro.close()

    @pytest.mark.asyncio
    async def test_admin_exam_confirm_send_sets_consistent_broadcast_id(self):
        exam_data = {"groups": {"О735Б": {"exams": [{"date_iso": "2027-01-19", "subject": "ЗИ"}]}}}
        r_full = AsyncMock()
        r_full.get = AsyncMock(return_value=json.dumps(exam_data))
        udm = AsyncMock()
        udm.get_alive_students_with_group_theme_lang = AsyncMock(
            return_value=[(1, "О735Б", "winter", "ru"), (2, "О735Б", "dark", "ru")]
        )
        bot = AsyncMock()
        cb = AsyncMock(from_user=SimpleNamespace(id=999))
        mgr = MagicMock(
            middleware_data={"redis_client": r_full, "user_data_manager": udm, "bot": bot},
            switch_to=AsyncMock(),
        )
        with (
            patch("bot.dialogs.admin_menu.send_exam_card_task") as mock_task,
            patch("bot.dialogs.admin_menu.track_event") as mock_track,
        ):
            await on_exam_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)

        assert mock_task.send.call_count == 2
        bid = mock_task.send.call_args_list[0].kwargs["broadcast_id"]
        assert bid.startswith("exams:")
        assert all(c.kwargs["broadcast_id"] == bid for c in mock_task.send.call_args_list)
        assert mock_track.call_args.args[5]["broadcast_id"] == bid
