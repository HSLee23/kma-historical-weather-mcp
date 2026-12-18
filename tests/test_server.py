"""기상청 과거 일별 관측자료 MCP 서버 단위 테스트 (네트워크 없이 respx로 모킹)."""

from datetime import date, timedelta

import httpx
import pytest
import respx

from kma_historical_mcp import server
from kma_historical_mcp.server import (
    ASOS_DAILY_ENDPOINT,
    KmaApiError,
    _split_windows,
    get_historical_daily_weather,
    search_weather_stations,
    summarize_period_weather,
)
from kma_historical_mcp.stations import (
    COORDINATES,
    STATIONS,
    nearest_stations,
    parse_coordinates,
    resolve_station,
)

DUMMY_KEY = "test_dummy_api_key_12345"


@pytest.fixture(autouse=True)
def mock_env_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KMA_API_KEY", DUMMY_KEY)


def _item(tm: str, **overrides: str) -> dict:
    base = {
        "stnId": "108",
        "stnNm": "서울",
        "tm": tm,
        "avgTa": "29.5",
        "minTa": "26.1",
        "maxTa": "34.2",
        "sumRn": "",
        "avgRhm": "72.0",
        "avgWs": "2.1",
        "maxWs": "4.5",
        "sumSsHr": "9.8",
        "sumGsr": "20.5",
        "ddMes": "",
        "iscs": "",
    }
    base.update(overrides)
    return base


def _payload(items, total: int | None = None, code: str = "00") -> dict:
    return {
        "response": {
            "header": {"resultCode": code, "resultMsg": "NORMAL_SERVICE"},
            "body": {
                "dataType": "JSON",
                "items": {"item": items},
                "pageNo": 1,
                "numOfRows": 400,
                "totalCount": total
                if total is not None
                else (len(items) if isinstance(items, list) else 1),
            },
        }
    }


SAMPLE = _payload(
    [
        _item("2024-08-01"),
        _item(
            "2024-08-02",
            avgTa="27.0",
            minTa="24.5",
            maxTa="30.1",
            sumRn="25.4",
            avgRhm="85.5",
            sumSsHr="2.1",
            iscs="{비}0910-1430.",
        ),
    ]
)


def route():
    return respx.get(url__startswith=ASOS_DAILY_ENDPOINT)


# --- 지점 변환 ------------------------------------------------------------


def test_resolve_station() -> None:
    assert resolve_station("서울") == ("108", "서울")
    assert resolve_station("서울특별시") == ("108", "서울")
    assert resolve_station("제주시") == ("184", "제주")
    assert resolve_station("제주특별자치도") == ("184", "제주")
    assert resolve_station("서귀포시") == ("189", "서귀포")
    assert resolve_station("경기도 수원시") == ("119", "수원")
    assert resolve_station("경주") == ("283", "경주시")
    assert resolve_station("159") == ("159", "부산")
    assert resolve_station("0108") == ("108", "서울")
    assert resolve_station("울릉도") == ("115", "울릉도")
    assert resolve_station("존재하지않는도시") is None
    assert resolve_station("주") is None  # 한 글자 부분일치로 엉뚱한 지점을 고르지 않음


async def test_search_weather_stations() -> None:
    names = [r["station_name"] for r in await search_weather_stations("제주")]
    assert {"제주", "고산", "성산", "서귀포"} <= set(names)
    gyeongsang = await search_weather_stations("경상")
    assert any(r["station_name"] == "부산" for r in gyeongsang)
    assert await search_weather_stations("경상북도") == await search_weather_stations("경북")
    assert len(await search_weather_stations("")) > 90


# --- 일별 조회 ------------------------------------------------------------


@respx.mock
async def test_get_historical_daily_weather() -> None:
    route().mock(return_value=httpx.Response(200, json=SAMPLE))
    result = await get_historical_daily_weather("서울", "2024-08-01", "2024-08-02")

    assert result["station_id"] == "108"
    assert result["count"] == 2
    day1, day2 = result["records"]
    assert day1["max_temp_c"] == 34.2
    assert "rainfall_mm" not in day1
    assert "station_name" not in day1
    assert day2["rainfall_mm"] == 25.4
    assert day2["weather_phenomena"] == "{비}0910-1430."

    sent = respx.calls.last.request.url.params
    assert sent["stnIds"] == "108"
    assert sent["startDt"] == "20240801"
    assert sent["serviceKey"] == DUMMY_KEY


@respx.mock
async def test_single_item_returned_as_dict() -> None:
    route().mock(return_value=httpx.Response(200, json=_payload(_item("2024-08-01"))))
    result = await get_historical_daily_weather("서울", "2024-08-01")
    assert result["count"] == 1


@respx.mock
async def test_nodata_returns_empty() -> None:
    body = {"response": {"header": {"resultCode": "03", "resultMsg": "NO_DATA"}, "body": {}}}
    route().mock(return_value=httpx.Response(200, json=body))
    result = await get_historical_daily_weather("서울", "2024-08-01")
    assert result["count"] == 0
    assert "note" in result


@respx.mock
async def test_pagination() -> None:
    page1 = _payload([_item("2024-08-01")], total=2)
    page2 = _payload([_item("2024-08-02")], total=2)
    route().mock(side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)])
    result = await get_historical_daily_weather("서울", "2024-08-01", "2024-08-02")
    assert result["count"] == 2
    assert respx.calls.call_count == 2


@respx.mock
async def test_xml_auth_error_has_hint_and_hides_key() -> None:
    xml = (
        "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
        "<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
        "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
    )
    route().mock(return_value=httpx.Response(200, text=xml, headers={"content-type": "text/xml"}))
    with pytest.raises(KmaApiError) as exc_info:
        await get_historical_daily_weather("서울", "2024-08-01")
    assert "등록되지 않은 인증키" in str(exc_info.value)
    assert DUMMY_KEY not in str(exc_info.value)


@respx.mock
async def test_network_error_hides_key() -> None:
    route().mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(KmaApiError) as exc_info:
        await get_historical_daily_weather("서울", "2024-08-01")
    assert DUMMY_KEY not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


# --- 기간 통계 ------------------------------------------------------------


@respx.mock
async def test_summarize_period_weather() -> None:
    route().mock(return_value=httpx.Response(200, json=SAMPLE))
    s = await summarize_period_weather("서울", "2024-08-01", "2024-08-02", base_temp_c=10)

    assert s["observation_days"] == 2
    assert s["missing_days"] == 0
    t = s["temperature"]
    assert t["mean_avg_temp_c"] == 28.2
    assert t["highest_temp_c"] == 34.2
    assert t["highest_temp_date"] == "2024-08-01"
    assert t["lowest_temp_c"] == 24.5
    assert t["heatwave_days_max_ge_33c"] == 1
    assert t["tropical_night_days_min_ge_25c_approx"] == 1
    p = s["precipitation"]
    assert p["total_rainfall_mm"] == 25.4
    assert p["rainy_days_ge_0_1mm"] == 1
    assert p["max_daily_rainfall_date"] == "2024-08-02"
    assert s["sunshine"]["total_sunshine_hours"] == 11.9
    # (34.2+26.1)/2-10 = 20.15, (30.1+24.5)/2-10 = 17.3
    assert s["degree_days"]["total_degree_days"] == 37.5


@respx.mock
async def test_summarize_multi_year_splits_requests() -> None:
    route().mock(return_value=httpx.Response(200, json=SAMPLE))
    await summarize_period_weather("서울", "2020-01-01", "2022-12-31")
    assert respx.calls.call_count == 3  # 1096일 → 366일 창 3개
    windows = [
        (c.request.url.params["startDt"], c.request.url.params["endDt"]) for c in respx.calls
    ]
    assert windows[0][0] == "20200101"
    assert windows[-1][1] == "20221231"


def test_split_windows_cover_range_without_gaps() -> None:
    start, end = date(2020, 1, 1), date(2023, 1, 1)
    windows = list(_split_windows(start, end))
    assert windows[0][0] == start and windows[-1][1] == end
    for (_, a_end), (b_start, _) in zip(windows, windows[1:], strict=False):
        assert b_start == a_end + timedelta(days=1)


# --- 입력 검증 ------------------------------------------------------------


async def test_future_date_validation_uses_kst(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_today_kst", lambda: date(2025, 1, 10))
    with pytest.raises(ValueError, match="어제"):
        await get_historical_daily_weather("서울", "2025-01-10")


async def test_daily_range_limit() -> None:
    with pytest.raises(ValueError, match="최대 366일"):
        await get_historical_daily_weather("서울", "2023-01-01", "2024-01-02")


async def test_bad_date_format() -> None:
    with pytest.raises(ValueError, match="형식"):
        await get_historical_daily_weather("서울", "2024/13/40")


async def test_unknown_station() -> None:
    with pytest.raises(ValueError, match="search_weather_stations"):
        await get_historical_daily_weather("존재하지않는도시", "2024-08-01")


async def test_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KMA_API_KEY", raising=False)
    with pytest.raises(ValueError, match="KMA_API_KEY"):
        await get_historical_daily_weather("서울", "2024-08-01")


async def test_tools_registered() -> None:
    listed = await server.mcp.list_tools()
    tools = getattr(listed, "tools", listed)  # SDK 2.x는 결과 객체, 1.x는 리스트
    names = {t.name for t in tools}
    assert names == {
        "search_weather_stations",
        "find_nearest_stations",
        "get_historical_daily_weather",
        "summarize_period_weather",
    }


# --- 좌표 → 가까운 관측소 ---------------------------------------------------


def test_coordinates_table_consistent() -> None:
    assert set(COORDINATES) <= set(STATIONS)
    assert len(COORDINATES) >= 90
    for lat, lon in COORDINATES.values():
        assert 32 < lat < 39 and 124 < lon < 132


def test_nearest_stations() -> None:
    # 서울 관측소(송월동) 바로 옆 좌표
    first = nearest_stations(37.571, 126.966, count=3)[0]
    assert first["station_id"] == "108"
    assert first["distance_km"] < 1
    # 서귀포 남원 부근
    assert nearest_stations(33.28, 126.70)[0]["station_name"] == "서귀포"
    assert len(nearest_stations(36.0, 128.0, count=50)) == 20  # 상한


def test_nearest_stations_rejects_swapped_or_foreign() -> None:
    with pytest.raises(ValueError, match="한반도"):
        nearest_stations(126.5, 33.4)  # 위도·경도 뒤바뀜
    with pytest.raises(ValueError, match="한반도"):
        nearest_stations(35.68, 139.69)  # 도쿄


def test_parse_coordinates() -> None:
    assert parse_coordinates("33.45, 126.56") == (33.45, 126.56)
    assert parse_coordinates("33.45 126.56") == (33.45, 126.56)
    assert parse_coordinates("N33.45 E126.56") == (33.45, 126.56)
    assert parse_coordinates("126.56, 33.45") is None
    assert parse_coordinates("108") is None
    assert parse_coordinates("서울") is None


async def test_find_nearest_stations_tool() -> None:
    result = await server.find_nearest_stations(33.51, 126.53, count=2)
    assert result[0]["station_id"] == "184"
    assert len(result) == 2


@respx.mock
async def test_location_as_coordinates() -> None:
    route().mock(return_value=httpx.Response(200, json=SAMPLE))
    result = await get_historical_daily_weather("37.571, 126.966", "2024-08-01", "2024-08-02")
    assert result["station_id"] == "108"
    assert result["matched_from_coordinates"]["distance_km"] < 1
    assert respx.calls.last.request.url.params["stnIds"] == "108"


# --- group_by -------------------------------------------------------------


def _multi_year_payload() -> dict:
    items = [
        _item("2022-07-15", maxTa="34.0", minTa="25.5", sumRn="10.0"),
        _item("2022-08-15", maxTa="31.0", minTa="24.0", sumRn=""),
        _item("2023-07-15", maxTa="30.0", minTa="22.0", sumRn="40.0"),
        _item("2023-08-15", maxTa="35.5", minTa="26.0", sumRn="5.0"),
    ]
    return _payload(items)


@respx.mock
async def test_group_by_year() -> None:
    route().mock(return_value=httpx.Response(200, json=_multi_year_payload()))
    s = await summarize_period_weather("서울", "2022-07-01", "2023-08-31", group_by="year")
    groups = {g["group"]: g for g in s["groups"]}
    assert set(groups) == {"2022", "2023"}
    assert groups["2022"]["total_rainfall_mm"] == 10.0
    assert groups["2023"]["total_rainfall_mm"] == 45.0
    assert groups["2022"]["heatwave_days"] == 1
    assert groups["2023"]["highest_temp_c"] == 35.5
    assert s["precipitation"]["total_rainfall_mm"] == 55.0  # 전체 통계도 함께


@respx.mock
async def test_group_by_month_of_year_averages_years() -> None:
    route().mock(return_value=httpx.Response(200, json=_multi_year_payload()))
    s = await summarize_period_weather(
        "서울", "2022-07-01", "2023-08-31", base_temp_c=10, group_by="month_of_year"
    )
    july, august = s["groups"]
    assert july["group"] == "07" and july["years"] == 2
    assert july["total_rainfall_mm"] == 25.0  # (10 + 40) / 2
    assert july["record_high_c"] == 34.0 and july["record_high_date"] == "2022-07-15"
    assert august["record_high_c"] == 35.5
    assert "degree_days" in july
    assert any("연평균" in n for n in s["notes"])


@respx.mock
async def test_group_by_month() -> None:
    route().mock(return_value=httpx.Response(200, json=_multi_year_payload()))
    s = await summarize_period_weather("서울", "2022-07-01", "2023-08-31", group_by="month")
    assert [g["group"] for g in s["groups"]] == ["2022-07", "2022-08", "2023-07", "2023-08"]


async def test_group_by_month_limit() -> None:
    with pytest.raises(ValueError, match="month_of_year"):
        await summarize_period_weather("서울", "2000-01-01", "2015-12-31", group_by="month")


async def test_group_by_invalid() -> None:
    with pytest.raises(ValueError, match="group_by"):
        await summarize_period_weather("서울", "2023-01-01", "2023-12-31", group_by="week")


@respx.mock
async def test_thirty_year_normals_allowed() -> None:
    route().mock(return_value=httpx.Response(200, json=SAMPLE))
    s = await summarize_period_weather("서울", "1991-01-01", "2020-12-31", group_by="month_of_year")
    assert s["requested_days"] == 10958
    assert respx.calls.call_count == 30  # 366일씩 30개 구간


async def test_summary_range_limit() -> None:
    with pytest.raises(ValueError, match="최대"):
        await summarize_period_weather("서울", "1980-01-01", "2020-12-31")
