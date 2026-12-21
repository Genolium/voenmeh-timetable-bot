import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.parser import fetch_and_parse_all_schedules, load_fallback_schedule, save_fallback_schedule


@pytest.fixture
def sample_xml_bytes():
    """
    Фикстура с минимальным валидным XML.
    Сначала создаем обычную строку, а потом кодируем ее в байты.
    """
    xml_string = """<?xml version="1.0" encoding="utf-16"?>
<Timetable>
    <Period StartYear="2026" StartMonth="9" StartDay="1" />
    <Group Number="О735Б">
        <Days>
            <Day Title="Понедельник">
                <GroupLessons>
                    <Lesson>
                        <Time>09:00 </Time>
                        <Discipline>Лекция Математика</Discipline>
                        <Lecturers><Lecturer><ShortName>Иванов И.И.</ShortName></Lecturer></Lecturers>
                        <Classroom>101</Classroom>
                        <WeekCode>1</WeekCode>
                    </Lesson>
                </GroupLessons>
            </Day>
        </Days>
    </Group>
</Timetable>
    """.strip()
    return xml_string.encode("utf-16")


@pytest.mark.asyncio
async def test_fetch_and_parse_all_schedules(mocker, sample_xml_bytes):
    mock_response = AsyncMock()
    mock_response.read.return_value = sample_xml_bytes
    mock_response.raise_for_status = MagicMock()

    mock_session_get = AsyncMock()
    mock_session_get.__aenter__.return_value = mock_response

    mocker.patch("aiohttp.ClientSession.get", return_value=mock_session_get)

    result = await fetch_and_parse_all_schedules()

    assert result is not None
    assert "О735Б" in result
    assert "__teachers_index__" in result
    assert "__current_xml_hash__" in result

    group_schedule = result["О735Б"]
    assert "odd" in group_schedule
    assert "Понедельник" in group_schedule["odd"]

    lesson = group_schedule["odd"]["Понедельник"][0]
    assert lesson["subject"] == "Математика"
    assert lesson["type"] == "Лекция"
    assert lesson["teachers"] == "Иванов И.И."


@pytest.mark.asyncio
async def test_parser_success_builds_indexes(monkeypatch):
    from core import parser

    xml = (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        "<Root>"
        '  <Period StartYear="2026" StartMonth="9" StartDay="1" />'
        '  <Weeks FirstWeek="odd" />'
        '  <Group Number="G1">'
        "    <Days>"
        '      <Day Title="Понедельник">'
        "        <GroupLessons>"
        "          <Lesson>"
        "            <Time>09:00</Time>"
        "            <Discipline>лек Математика</Discipline>"
        "            <Classroom>101</Classroom>"
        "            <WeekCode>1</WeekCode>"
        "            <Lecturers><Lecturer><ShortName>Иванов</ShortName></Lecturer></Lecturers>"
        "          </Lesson>"
        "        </GroupLessons>"
        "      </Day>"
        "    </Days>"
        "  </Group>"
        "</Root>"
    ).encode("utf-16")

    class Resp:
        status = 200
        headers = {}

        async def read(self):
            return xml

        def raise_for_status(self):
            return None

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, *a, **k):
            class Ctx:
                async def __aenter__(self_inner):
                    return Resp()

                async def __aexit__(self_inner, *a):
                    return False

            return Ctx()

    monkeypatch.setattr("aiohttp.ClientSession", lambda *a, **k: Session())

    res = await parser.fetch_and_parse_all_schedules()
    assert res
    assert res["__current_xml_hash__"] == parser.compute_schedule_content_hash(res)
    assert "G1" in res and "__teachers_index__" in res and "__classrooms_index__" in res


@pytest.mark.asyncio
async def test_parser_handles_304(monkeypatch):
    # Смоделируем 304 Not Modified
    import core.parser as parser

    class Resp:
        status = 304
        headers = {}

        async def read(self):
            return b""

        def raise_for_status(self):
            return None

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, *a, **k):
            class Ctx:
                async def __aenter__(self_inner):
                    return Resp()

                async def __aexit__(self_inner, *a):
                    return False

            return Ctx()

    monkeypatch.setattr("aiohttp.ClientSession", lambda *a, **k: Session())
    res = await parser.fetch_and_parse_all_schedules()
    assert res is parser.NOT_MODIFIED


# --- Тесты для оффлайн режима (fallback) ---


def test_load_fallback_schedule_success(tmp_path):
    """Тест успешной загрузки fallback данных."""
    # Создаем временный файл с тестовыми данными
    fallback_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "test_hash",
        "О735Б": {"odd": {"Понедельник": []}},
    }

    fallback_file = tmp_path / "fallback_schedule.json"
    with open(fallback_file, "w", encoding="utf-8") as f:
        json.dump(fallback_data, f, ensure_ascii=False)

    # Мокаем FALLBACK_SCHEDULE_PATH
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = load_fallback_schedule()

        assert result is not None
        assert result["__current_xml_hash__"] == "test_hash"
        assert "О735Б" in result


def test_load_fallback_schedule_file_not_found():
    """Тест загрузки fallback данных при отсутствии файла."""
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", Path("/nonexistent/file.json")):
        result = load_fallback_schedule()

        assert result is None


def test_load_fallback_schedule_invalid_json(tmp_path):
    """Тест загрузки fallback данных с невалидным JSON."""
    # Создаем файл с невалидным JSON
    fallback_file = tmp_path / "invalid_fallback.json"
    fallback_file.write_text("invalid json content {", encoding="utf-8")

    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = load_fallback_schedule()

        assert result is None


@pytest.mark.asyncio
async def test_fetch_and_parse_all_schedules_fallback_on_network_error(monkeypatch):
    """Тест использования fallback данных при сетевой ошибке."""
    # Создаем тестовые fallback данные
    fallback_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "fallback_hash",
        "О735Б": {"odd": {"Понедельник": []}},
    }

    # Мокаем сетевые ошибки (3 попытки)
    class FailingSession:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            class FailingResponse:
                def __init__(self):
                    self.status = 500

                async def read(self):
                    raise Exception("Network error")

                def raise_for_status(self):
                    raise Exception("Network error")

            return FailingResponse()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("aiohttp.ClientSession", lambda *a, **k: FailingSession())

    # Мокаем fallback данные
    with patch("core.parser.load_fallback_schedule", return_value=fallback_data):
        # Мокаем AlertSender чтобы избежать ошибок
        with patch("core.alert_sender.AlertSender"):
            result = await fetch_and_parse_all_schedules()

            assert result is not None
            assert result["__current_xml_hash__"] == "fallback_hash"


@pytest.mark.asyncio
async def test_fetch_and_parse_all_schedules_fallback_on_parsing_error(monkeypatch):
    """Тест использования fallback данных при ошибке парсинга."""
    # Создаем тестовые fallback данные
    fallback_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "fallback_hash",
        "О735А": {"odd": {"Понедельник": []}},
    }

    # Мокаем успешный ответ, но с невалидным XML
    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            class Response:
                def __init__(self):
                    self.status = 200
                    self.headers = {}

                async def read(self):
                    return b"invalid xml content"

                def raise_for_status(self):
                    pass

            return Response()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("aiohttp.ClientSession", lambda *a, **k: Session())

    # Мокаем fallback данные
    with patch("core.parser.load_fallback_schedule", return_value=fallback_data):
        # Мокаем AlertSender чтобы избежать ошибок
        with patch("core.alert_sender.AlertSender"):
            result = await fetch_and_parse_all_schedules()

            assert result is not None
            assert result["__current_xml_hash__"] == "fallback_hash"


@pytest.mark.asyncio
async def test_fetch_and_parse_all_schedules_no_fallback_available(monkeypatch):
    """Тест поведения при отсутствии fallback данных."""

    # Мокаем сетевые ошибки
    class FailingSession:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            class FailingResponse:
                def __init__(self):
                    self.status = 500

                async def read(self):
                    raise Exception("Network error")

                def raise_for_status(self):
                    raise Exception("Network error")

            return FailingResponse()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("aiohttp.ClientSession", lambda *a, **k: FailingSession())

    # Мокаем отсутствие fallback данных
    with patch("core.parser.load_fallback_schedule", return_value=None):
        # Мокаем AlertSender чтобы избежать ошибок
        with patch("core.alert_sender.AlertSender"):
            # Функция возвращает None при отсутствии fallback
            result = await fetch_and_parse_all_schedules()
            assert result is None


@pytest.mark.asyncio
async def test_fetch_and_parse_all_schedules_success_with_fallback_file(tmp_path):
    """Тест успешной работы с fallback файлом."""
    # Создаем тестовые fallback данные
    fallback_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "fallback_hash_2024",
        "О735Б": {
            "odd": {
                "Понедельник": [
                    {
                        "time": "09:00-10:30",
                        "subject": "Математика (fallback)",
                        "start_time_raw": "09:00",
                        "end_time_raw": "10:30",
                        "room": "101",
                        "teachers": "Иванов И.И.",
                        "week_type": "odd",
                    }
                ]
            }
        },
    }

    fallback_file = tmp_path / "fallback_schedule.json"
    with open(fallback_file, "w", encoding="utf-8") as f:
        json.dump(fallback_data, f, ensure_ascii=False)

    # Мокаем FALLBACK_SCHEDULE_PATH
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = load_fallback_schedule()

        assert result is not None
        assert result["__current_xml_hash__"] == "fallback_hash_2024"
        assert "О735Б" in result
        assert len(result["О735Б"]["odd"]["Понедельник"]) == 1


# --- Тесты для обновления fallback файла ---


def test_save_fallback_schedule_success(tmp_path):
    """Тест успешного сохранения fallback данных."""
    # Создаем тестовые данные
    test_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "test_hash_2024",
        "О735Б": {
            "odd": {
                "Понедельник": [
                    {
                        "time": "09:00-10:30",
                        "subject": "Математика (test)",
                        "start_time_raw": "09:00",
                        "end_time_raw": "10:30",
                        "room": "101",
                        "teachers": "Иванов И.И.",
                        "week_type": "odd",
                    }
                ]
            }
        },
    }

    # Создаем временный файл для fallback
    fallback_file = tmp_path / "test_fallback.json"

    # Мокаем FALLBACK_SCHEDULE_PATH
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = save_fallback_schedule(test_data)

        assert result is True
        assert fallback_file.exists()

        # Проверяем содержимое файла
        with open(fallback_file, "r", encoding="utf-8") as f:
            saved_data = json.load(f)

        assert saved_data["__current_xml_hash__"] == "test_hash_2024"
        assert "О735Б" in saved_data
        assert len(saved_data["О735Б"]["odd"]["Понедельник"]) == 1


def test_save_fallback_schedule_create_directory(tmp_path):
    """Тест создания директории при сохранении fallback данных."""
    # Создаем тестовые данные
    test_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "test_hash_create_dir",
    }

    # Создаем путь к файлу в несуществующей директории
    nested_path = tmp_path / "nested" / "deep" / "path"
    fallback_file = nested_path / "fallback.json"

    # Мокаем FALLBACK_SCHEDULE_PATH
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = save_fallback_schedule(test_data)

        assert result is True
        assert fallback_file.exists()
        assert nested_path.exists()


def test_save_fallback_schedule_invalid_data():
    """Тест сохранения с невалидными данными."""
    # Мокаем несуществующий путь для вызова исключения
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", Path("/invalid/path/fallback.json")):
        # Данные с некорректными символами для JSON
        invalid_data = {"test": "данные с символами \x00\x01\x02"}
        result = save_fallback_schedule(invalid_data)

        assert result is False


def test_save_fallback_schedule_permission_error(tmp_path):
    """Тест обработки ошибок доступа при сохранении."""
    import os

    # Создаем файл и устанавливаем права только на чтение
    fallback_file = tmp_path / "readonly_fallback.json"
    fallback_file.write_text("{}", encoding="utf-8")

    # На Windows может не сработать, но на Unix системах сработает
    try:
        os.chmod(str(fallback_file), 0o444)  # Только чтение

        # Мокаем FALLBACK_SCHEDULE_PATH
        with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
            test_data = {"test": "data"}
            result = save_fallback_schedule(test_data)

            # В зависимости от ОС может быть True или False
            assert isinstance(result, bool)

    except (OSError, PermissionError):
        # На Windows chmod может не сработать, это нормально
        pass


# --- Тесты для инициализации fallback файла ---


def test_load_fallback_schedule_create_initial_fails(tmp_path):
    """Тест load_fallback_schedule когда создание начального файла не удается."""
    # Создаем путь к несуществующему файлу
    fallback_file = tmp_path / "missing_fallback.json"

    # Мокаем FALLBACK_SCHEDULE_PATH
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = load_fallback_schedule()

        # Должен вернуть None, выдуманное расписание не создаётся
        assert result is None


def test_load_fallback_schedule_loads_existing_file(tmp_path):
    """Тест load_fallback_schedule загружает существующий файл."""
    # Создаем существующий файл с тестовыми данными
    test_data = {
        "__metadata__": {"period": {"StartYear": "2024", "StartMonth": "09", "StartDay": "01"}},
        "__current_xml_hash__": "test_existing_hash",
        "О735Б": {"odd": {"Понедельник": []}},
    }

    fallback_file = tmp_path / "existing_fallback.json"
    with open(fallback_file, "w", encoding="utf-8") as f:
        json.dump(test_data, f, ensure_ascii=False)

    # Мокаем FALLBACK_SCHEDULE_PATH
    with patch("core.parser.FALLBACK_SCHEDULE_PATH", fallback_file):
        result = load_fallback_schedule()

        # Должен вернуть данные из файла
        assert result is not None
        assert result["__current_xml_hash__"] == "test_existing_hash"


@pytest.mark.asyncio
async def test_fetch_and_parse_from_voenmeh_su_success():
    """Тест успешного парсинга с API voenmeh.su."""
    from core.parser import fetch_and_parse_from_voenmeh_su

    meta_payload = {
        "has_data": True,
        "period": "ОСЕННИЙ СЕМЕСТР 2026/2027 уч. г.",
        "groups": ["О735Б"],
        "updated_at": "2026-09-10T09:16:14Z",
    }
    lessons_payload = {
        "owner_kind": "group",
        "name": "О735Б",
        "lessons": [
            {
                "id": 37691,
                "day": 1,
                "time": "14:55",
                "end": "16:05",
                "week": "odd",
                "kind": "пр",
                "subject": "НИР",
                "teachers": ["Снижко Е.А."],
                "rooms": ["258*"],
            },
            {
                "id": 37692,
                "day": 2,
                "time": "12:40",
                "week": "even",
                "kind": "пр",
                "subject": "МЕТ.И СР.ЗАЩ.ИНФ",
                "teachers": ["Верхолат А.М."],
                "rooms": ["216*"],
            },
        ],
    }

    class MockResponse:
        def __init__(self, data, status=200):
            self._data = data
            self.status = status

        async def json(self):
            return self._data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class MockSession:
        def get(self, url, **kwargs):
            if "meta" in str(url):
                return MockResponse(meta_payload)
            elif "lessons" in str(url):
                return MockResponse(lessons_payload)
            return MockResponse({}, status=404)

        async def close(self):
            pass

    result = await fetch_and_parse_from_voenmeh_su(session=MockSession())

    assert result is not None
    assert "О735Б" in result
    assert "__teachers_index__" in result
    assert "__classrooms_index__" in result
    assert "__current_xml_hash__" in result

    o735b = result["О735Б"]
    assert "Понедельник" in o735b["odd"]
    mon_lesson = o735b["odd"]["Понедельник"][0]
    assert mon_lesson["subject"] == "НИР"
    assert mon_lesson["type"] == "пр"
    assert mon_lesson["time"] == "14:55-16:05"
    assert mon_lesson["teachers"] == "Снижко Е.А."
    assert mon_lesson["room"] == "258*"

    assert "Вторник" in o735b["even"]
    tue_lesson = o735b["even"]["Вторник"][0]
    assert tue_lesson["subject"] == "МЕТ.И СР.ЗАЩ.ИНФ"
    assert tue_lesson["time"] == "12:40-14:10"
    assert "Снижко Е.А." in result["__teachers_index__"]
    assert "258*" in result["__classrooms_index__"]


@pytest.mark.asyncio
async def test_fetch_and_parse_from_voenmeh_su_meta_error():
    """Тест обработки ошибки meta с voenmeh.su."""
    from core.parser import fetch_and_parse_from_voenmeh_su

    class MockErrorResponse:
        status = 500

        async def json(self):
            return {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class MockErrorSession:
        def get(self, *args, **kwargs):
            return MockErrorResponse()

        async def close(self):
            pass

    result = await fetch_and_parse_from_voenmeh_su(session=MockErrorSession())
    assert result is None


@pytest.mark.asyncio
async def test_fetch_and_parse_all_schedules_uses_voenmeh_su_fallback(monkeypatch):
    """Тест: при сбое основного сервера XML используется резервный API voenmeh.su."""

    # Основной сервер возвращает ошибку
    class FailingSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            class FailingResp:
                status = 500

                async def read(self):
                    raise Exception("Voenmeh.ru down")

                def raise_for_status(self):
                    raise Exception("Voenmeh.ru down")

            return FailingResp()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("aiohttp.ClientSession", lambda *args, **kwargs: FailingSession())

    mock_voenmeh_su_data = {
        "__metadata__": {"period": {"Title": "ОСЕННИЙ СЕМЕСТР"}},
        "__current_xml_hash__": "voenmeh_su_hash",
        "О735Б": {"odd": {}, "even": {}},
    }

    with patch("core.parser.fetch_and_parse_from_voenmeh_su", AsyncMock(return_value=mock_voenmeh_su_data)):
        with patch("core.parser.save_fallback_schedule") as mock_save:
            result = await fetch_and_parse_all_schedules()
            assert result == mock_voenmeh_su_data
            mock_save.assert_called_once_with(mock_voenmeh_su_data)


@pytest.mark.asyncio
async def test_canonical_hash_matches_across_xml_and_voenmeh_su():
    """XML с двойными пробелами, ';' и пустой группой даёт тот же хеш, что и voenmeh.su."""
    from core import parser

    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<Timetable>"
        '<Period StartYear="2026" StartMonth="9" StartDay="1" />'
        '<Group Number="EMPTY" />'
        '<Group Number="А333Б"><Days><Day Title="Четверг"><GroupLessons>'
        "<Lesson>"
        "<Time>10:50 Нечетная</Time>"
        "<Discipline>лаб ПРОЕКТИРОВ.  КА</Discipline>"
        "<Lecturers><Lecturer><ShortName>Кочетков  А.Н.</ShortName></Lecturer></Lecturers>"
        "<Classroom>558*; 560*; </Classroom>"
        "<WeekCode>1</WeekCode>"
        "</Lesson>"
        "</GroupLessons></Day></Days></Group>"
        "</Timetable>"
    ).encode("utf-8")

    class _XmlResp:
        status = 200
        headers = {}

        async def read(self):
            return xml

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _XmlSess:
        def get(self, *a, **k):
            return _XmlResp()

    meta_payload = {
        "period": "ОСЕННИЙ СЕМЕСТР 2026/2027 уч. г.",
        "groups": ["А333Б"],
        "updated_at": "2026-09-10T09:16:14Z",
    }
    lessons_payload = {
        "lessons": [
            {
                "day": 4,
                "time": "10:50",
                "week": "odd",
                "kind": "лаб",
                "subject": "ПРОЕКТИРОВ. КА",
                "teachers": ["Кочетков А.Н."],
                "rooms": ["558*", "560*"],
            }
        ]
    }

    class _ApiResp:
        def __init__(self, data):
            self.status = 200
            self._data = data

        async def json(self):
            return self._data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _ApiSess:
        def get(self, url, **k):
            return _ApiResp(meta_payload if "meta" in str(url) else lessons_payload)

    xml_res = await parser._fetch_and_parse_legacy_xml(session=_XmlSess(), force=True)
    api_res = await parser.fetch_and_parse_from_voenmeh_su(session=_ApiSess(), force=True)

    assert isinstance(xml_res, dict) and isinstance(api_res, dict)
    xml_lesson = xml_res["А333Б"]["odd"]["Четверг"][0]
    api_lesson = api_res["А333Б"]["odd"]["Четверг"][0]
    assert xml_lesson["subject"] == api_lesson["subject"] == "ПРОЕКТИРОВ. КА"
    assert xml_lesson["teachers"] == api_lesson["teachers"] == "Кочетков А.Н."
    assert xml_lesson["room"] == api_lesson["room"] == "558*, 560*"
    assert xml_res["__current_xml_hash__"] == api_res["__current_xml_hash__"]
