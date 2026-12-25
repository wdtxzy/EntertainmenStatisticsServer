from datetime import datetime

import pytest

from activity_service import tv_sources

NOW = datetime(2026, 12, 23, 12)


@pytest.mark.parametrize(
    ("item", "completed", "state"),
    [
        ({"episodes_info": "已完结", "is_released": True}, True, "completed"),
        ({"episodes_info": "８集全", "episodes_count": 8}, True, "completed"),
        ({"episodes_info": "更新至8集", "episodes_count": 8}, True, "completed"),
        ({"episodes_info": "更新至7集", "episodes_count": 8}, False, "pending"),
        ({"episodes_info": "", "episodes_count": 8, "is_released": True}, False, "unknown"),
        ({"episodes_info": "已完结", "is_released": False}, False, "pending"),
    ],
)
def test_explicit_completion(item, completed, state):
    result = tv_sources.explicit_completion(item)
    assert result.completed is completed
    assert result.state == state


def test_tvmaze_once_release_is_complete():
    show = {
        "id": 94618,
        "status": "Running",
        "ended": None,
        "_embedded": {
            "episodes": [
                {"season": 1, "number": number, "airdate": "2026-12-17", "type": "regular"}
                for number in range(1, 9)
            ]
        },
    }
    result = tv_sources._tvmaze_result(
        {"title": "国民Quiz", "episodes_count": 8, "episodes_info": ""}, show, NOW
    )
    assert result.completed is True
    assert result.episodes_count == 8
    assert result.last_episode_airdate == "2026-12-17"


def test_tvmaze_weekly_future_episode_is_pending():
    show = {
        "id": 34685,
        "status": "Running",
        "ended": None,
        "_embedded": {
            "episodes": [
                {"season": 4, "number": number, "airdate": date, "type": "regular"}
                for number, date in ((7, "2026-12-13"), (8, "2026-12-20"), (9, "2026-12-27"))
            ]
        },
    }
    result = tv_sources._tvmaze_result(
        {"title": "The Gilded Age 第四季", "episodes_count": 8, "episodes_info": ""}, show, NOW
    )
    assert result.completed is False
    assert result.state == "pending"
    assert result.last_episode_airdate == "2026-12-20"


def test_tvmaze_ended_show_is_complete():
    show = {
        "id": 94799,
        "status": "Ended",
        "ended": "2026-12-18",
        "_embedded": {
            "episodes": [
                {"season": 1, "number": number, "airdate": "2026-12-18", "type": "regular"}
                for number in range(1, 11)
            ]
        },
    }
    result = tv_sources._tvmaze_result(
        {"title": "LOST10", "episodes_count": 10, "episodes_info": ""}, show, NOW
    )
    assert result.completed is True


def test_tvmaze_future_season_does_not_hide_completed_target_season():
    show = {
        "id": 64950,
        "status": "To Be Determined",
        "ended": None,
        "_embedded": {
            "episodes": [
                {"season": 1, "number": number, "airdate": "2026-11-10", "type": "regular"}
                for number in range(1, 9)
            ]
        },
    }
    result = tv_sources._tvmaze_result(
        {"title": "Vision Quest 第一季", "episodes_count": 8, "episodes_info": ""}, show, NOW
    )
    assert result.completed is True


def test_fetch_tvmaze_uses_alias_and_validates_candidate(monkeypatch):
    calls = []

    def fake_request(url, provider, *, data=None):
        calls.append(url)
        if "/search/" in url:
            return [{"show": {"id": 64950, "name": "VisionQuest", "premiered": "2026-10-13"}}]
        return {
            "id": 64950,
            "status": "To Be Determined",
            "ended": None,
            "_embedded": {
                "episodes": [
                    {"season": 1, "number": n, "airdate": "2026-11-10", "type": "regular"}
                    for n in range(1, 9)
                ]
            },
        }

    monkeypatch.setattr(tv_sources, "request_json", fake_request)
    result = tv_sources.fetch_tvmaze_completion(
        {
            "title": "幻视任务",
            "aka": ["Vision Quest"],
            "year": "2026",
            "episodes_count": 8,
            "episodes_info": "",
        },
        NOW,
    )
    assert result.completed is True
    assert result.external_show_id == "64950"
    assert len(calls) == 2


def test_fetch_tvmaze_without_match_stays_unknown(monkeypatch):
    monkeypatch.setattr(tv_sources, "request_json", lambda *_args, **_kwargs: [])
    result = tv_sources.fetch_tvmaze_completion(
        {"title": "不存在的剧", "episodes_count": 8, "episodes_info": ""}, NOW
    )
    assert result.completed is False
    assert result.state == "unknown"


def test_tvmaze_provider_error_is_not_converted_to_completion(monkeypatch):
    def failed(*_args, **_kwargs):
        raise tv_sources.ProviderError("TVMaze", 429)

    monkeypatch.setattr(tv_sources, "request_json", failed)
    with pytest.raises(tv_sources.ProviderError):
        tv_sources.fetch_tvmaze_completion({"title": "x"}, NOW)


@pytest.mark.parametrize(
    "count,order,dates,expected",
    [
        (None, None, ["2026-01-01"] * 5, False),
        (None, 8, ["2026-01-01"] * 5, False),
        (8, None, ["2026-01-01"] * 5 + ["", None, "TBA"], False),
        (5, 8, ["2026-01-01"] * 5, False),
        (None, 5, ["2026-01-01"] * 5, True),
    ],
)
def test_tvmaze_requires_a_trusted_total_and_all_dates(count, order, dates, expected):
    show = {
        "_embedded": {
            "seasons": [{"number": 2, "episodeOrder": order}],
            "episodes": [
                {"season": 2, "number": n, "airdate": day}
                for n, day in enumerate(dates, 1)
            ],
        }
    }
    result = tv_sources._tvmaze_result(
        {"episodes_count": count, "episodes_info": "更新至5集"}, show, NOW
    )
    assert result.completed is expected
