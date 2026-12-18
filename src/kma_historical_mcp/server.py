"""기상청 지상(종관, ASOS) 과거 일별 관측자료 조회 및 기간 통계 MCP 서버."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import urllib.parse
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

try:  # MCP Python SDK 2.x에서 FastMCP가 MCPServer로 이름이 바뀌었습니다.
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # SDK 1.x
    from mcp.server.fastmcp import FastMCP

from kma_historical_mcp.stations import (
    nearest_stations,
    parse_coordinates,
    resolve_station,
    search_stations_list,
)

# httpx는 INFO 레벨에서 요청 URL 전체(serviceKey 포함)를 로그로 남기므로 막아 둡니다.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

KST = ZoneInfo("Asia/Seoul")
ASOS_DAILY_ENDPOINT = "https://apis.data.go.kr/1360000/AsosDalyInfoService/getWthrDataList"
EARLIEST_DATE = date(1904, 1, 1)
PAGE_SIZE = 400
MAX_PAGES = 20
WINDOW_DAYS = 366  # API 1회 요청당 조회 기간 (PAGE_SIZE 한 페이지에 들어감)
MAX_DAILY_DAYS = 366  # get_historical_daily_weather 최대 기간 (응답 토큰 보호)
MAX_SUMMARY_DAYS = 31 * 366  # summarize_period_weather 최대 기간 (약 30년, 평년값 계산용)
MAX_MONTH_GROUPS = 120  # group_by="month" 최대 그룹 수 (응답 크기 보호)
MAX_CONCURRENT_REQUESTS = 4  # 기간을 나눠 동시에 보내는 요청 수
GROUP_BY_OPTIONS = ("none", "year", "month", "month_of_year")

mcp = FastMCP(
    "kma-historical-weather",
    instructions=(
        "한국 기상청(KMA) 종관기상관측(ASOS)의 과거 일별 관측자료를 조회하고 기간 통계를 계산합니다. "
        "자료는 1904년부터 어제(한국시간)까지이며, 지점마다 관측 시작 연도가 다릅니다. "
        "하루~수십 일의 일별 값이 필요하면 get_historical_daily_weather(최대 366일)를, "
        "기간 평균·합계·극값, 적산온도, 연도별·월별 비교나 월별 평년값이 필요하면 "
        "summarize_period_weather(최대 약 30년, group_by 옵션)를 사용하세요. "
        "농장·조사지점처럼 좌표만 알면 find_nearest_stations로 가까운 관측소를 찾거나 "
        "location에 '위도, 경도'를 그대로 넣으세요. 지역명이 인식되지 않으면 "
        "search_weather_stations로 지점을 찾으세요."
    ),
)


class KmaApiError(RuntimeError):
    """기상청 API 호출 실패. 메시지에는 인증키가 들어가지 않습니다."""


# ---------------------------------------------------------------------------
# 입력 검증
# ---------------------------------------------------------------------------


def _get_api_key() -> str:
    """환경변수의 인증키를 읽습니다. Encoding/Decoding 키 모두 Decoding 형태로 맞춥니다."""
    raw_key = os.environ.get("KMA_API_KEY", "").strip()
    if not raw_key:
        raise ValueError(
            "환경변수 'KMA_API_KEY'가 설정되지 않았습니다. 공공데이터포털(data.go.kr)에서 "
            "'기상청_지상(종관, ASOS) 일자료 조회서비스' 인증키를 발급받아 설정해주세요."
        )
    # httpx가 params를 다시 인코딩하므로, Encoding 키를 넣어도 이중 인코딩되지 않게 풀어 둡니다.
    return urllib.parse.unquote(raw_key)


def _today_kst() -> date:
    return datetime.now(KST).date()


def _parse_date(value: str, label: str) -> date:
    cleaned = value.strip().replace("-", "").replace(".", "").replace("/", "")
    try:
        return datetime.strptime(cleaned, "%Y%m%d").date()
    except ValueError:
        raise ValueError(
            f"{label} '{value}'의 형식이 잘못되었습니다. 'YYYY-MM-DD' 또는 'YYYYMMDD'로 입력하세요."
        ) from None


def _validate_range(start_date: str, end_date: str, max_days: int) -> tuple[date, date]:
    start = _parse_date(start_date, "시작일")
    end = _parse_date(end_date, "종료일")

    if start > end:
        raise ValueError(f"시작일({start})이 종료일({end})보다 늦습니다.")
    if start < EARLIEST_DATE:
        raise ValueError(f"ASOS 자료는 {EARLIEST_DATE} 이후만 있습니다.")

    yesterday = _today_kst() - timedelta(days=1)
    if end > yesterday:
        raise ValueError(
            f"과거 일자료는 어제({yesterday}, 한국시간)까지만 조회할 수 있습니다. "
            "오늘·미래 날씨는 예보 API를 사용해야 합니다."
        )

    n_days = (end - start).days + 1
    if n_days > max_days:
        raise ValueError(
            f"요청 기간이 {n_days}일입니다. 이 도구는 한 번에 최대 {max_days}일까지 조회합니다."
        )
    return start, end


def _split_windows(start: date, end: date, size: int = WINDOW_DAYS) -> Iterator[tuple[date, date]]:
    cursor = start
    while cursor <= end:
        window_end = min(cursor + timedelta(days=size - 1), end)
        yield cursor, window_end
        cursor = window_end + timedelta(days=1)


# ---------------------------------------------------------------------------
# API 호출
# ---------------------------------------------------------------------------


def _xml_error_message(text: str) -> str:
    """공공데이터포털이 200 OK와 함께 돌려주는 XML 오류에서 원인을 뽑습니다."""
    fields = {}
    for tag in ("returnAuthMsg", "returnReasonCode", "errMsg", "resultCode", "resultMsg"):
        match = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, re.DOTALL)
        if match:
            fields[tag] = match.group(1)

    auth_msg = fields.get("returnAuthMsg", "")
    hints = {
        "SERVICE_KEY_IS_NOT_REGISTERED_ERROR": "등록되지 않은 인증키입니다. 키 값과 활용신청 승인 여부를 확인하세요. 발급 직후라면 1~2시간 뒤 다시 시도하세요.",
        "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR": "일일 호출 한도를 초과했습니다.",
        "SERVICE_ACCESS_DENIED_ERROR": "이 API에 대한 접근 권한이 없습니다. 활용신청을 확인하세요.",
        "DEADLINE_HAS_EXPIRED_ERROR": "활용 기간이 만료되었습니다.",
    }
    if auth_msg in hints:
        return f"{hints[auth_msg]} ({auth_msg})"
    detail = " / ".join(f"{k}={v}" for k, v in fields.items()) or "알 수 없는 XML 응답"
    return f"기상청 API가 JSON 대신 XML 오류를 반환했습니다: {detail}"


def _extract_items(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    body = payload.get("response", {}).get("body") or {}
    items = body.get("items") or {}
    if not isinstance(items, dict):  # 자료가 없으면 빈 문자열이 오기도 합니다.
        items = {}
    item = items.get("item") or []
    if isinstance(item, dict):  # 1건이면 리스트가 아닌 객체로 옵니다.
        item = [item]
    try:
        total = int(body.get("totalCount") or 0)
    except (TypeError, ValueError):
        total = 0
    return list(item), total


async def _request_page(client: httpx.AsyncClient, params: dict[str, str]) -> dict[str, Any] | None:
    """한 페이지를 요청합니다. 자료 없음(NODATA)이면 None."""
    try:
        response = await client.get(ASOS_DAILY_ENDPOINT, params=params)
    except httpx.TimeoutException:
        raise KmaApiError(
            "기상청 API 응답 시간이 초과되었습니다. 잠시 후 다시 시도하세요."
        ) from None
    except httpx.HTTPError as exc:
        # 예외 메시지에 serviceKey가 포함된 URL이 들어가므로 원본을 노출하지 않습니다.
        raise KmaApiError(f"기상청 API에 연결하지 못했습니다 ({type(exc).__name__}).") from None

    if response.status_code != 200:
        raise KmaApiError(f"기상청 API가 HTTP {response.status_code}을 반환했습니다.")

    text = response.text.strip()
    if text.startswith("<"):
        if re.search(r"<resultCode>\s*03\s*</resultCode>", text):
            return None
        raise KmaApiError(_xml_error_message(text))

    try:
        payload = response.json()
    except ValueError:
        raise KmaApiError("기상청 API 응답을 JSON으로 해석하지 못했습니다.") from None

    header = payload.get("response", {}).get("header", {})
    code = str(header.get("resultCode", ""))
    if code == "03":  # NODATA_ERROR
        return None
    if code != "00":
        msg = header.get("resultMsg", "알 수 없는 오류")
        raise KmaApiError(f"기상청 API 오류 (코드 {code}): {msg}")
    return payload


async def _fetch_window(
    client: httpx.AsyncClient, api_key: str, stn_id: str, start: date, end: date
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        params = {
            "serviceKey": api_key,
            "pageNo": str(page),
            "numOfRows": str(PAGE_SIZE),
            "dataType": "JSON",
            "dataCd": "ASOS",
            "dateCd": "DAY",
            "startDt": start.strftime("%Y%m%d"),
            "endDt": end.strftime("%Y%m%d"),
            "stnIds": stn_id,
        }
        payload = await _request_page(client, params)
        if payload is None:
            break
        items, total = _extract_items(payload)
        collected.extend(items)
        if not items or len(collected) >= total:
            break
    return collected


async def _fetch_records(
    location: str, start_date: str, end_date: str | None, max_days: int
) -> tuple[dict[str, Any], date, date, list[dict[str, Any]]]:
    """지점 확인 → 날짜 검증 → (기간을 나눠 동시에) API 호출 → 날짜순 레코드."""
    api_key = _get_api_key()
    station = _resolve_location(location)
    stn_id = station["station_id"]
    start, end = _validate_range(start_date, end_date or start_date, max_days)

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async def fetch(client: httpx.AsyncClient, w_start: date, w_end: date) -> list[dict[str, Any]]:
        async with semaphore:
            return await _fetch_window(client, api_key, stn_id, w_start, w_end)

    async with httpx.AsyncClient(timeout=20.0) as client:
        chunks = await asyncio.gather(
            *(fetch(client, ws, we) for ws, we in _split_windows(start, end))
        )

    by_date: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        for item in chunk:
            record = _format_daily_record(item)
            if record.get("date"):
                by_date[record["date"]] = record
            if station["station_name"].startswith("지점 ") and item.get("stnNm"):
                station["station_name"] = str(item["stnNm"])
    records = [by_date[k] for k in sorted(by_date)]
    return station, start, end, records


def _resolve_location(location: str) -> dict[str, Any]:
    """지역명·지점번호·'위도,경도'를 지점으로 바꿉니다."""
    coords = parse_coordinates(location)
    if coords:
        nearest = nearest_stations(*coords, count=1)[0]
        return {
            "station_id": nearest["station_id"],
            "station_name": nearest["station_name"],
            "matched_from_coordinates": {
                "input": list(coords),
                "distance_km": nearest["distance_km"],
            },
        }
    station = resolve_station(location)
    if not station:
        raise ValueError(
            f"'{location}'에 해당하는 관측소를 찾지 못했습니다. search_weather_stations로 지점을 "
            "찾거나, 위경도를 알면 find_nearest_stations 또는 '33.45, 126.56' 형태로 입력하세요."
        )
    return {"station_id": station[0], "station_name": station[1]}


# ---------------------------------------------------------------------------
# 레코드 정리
# ---------------------------------------------------------------------------


def _to_float(val: Any) -> float | None:
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


# ASOS 원본 필드 → 출력 이름. 원본 60여 개 필드 중 분석에 쓰이는 것만 남깁니다.
_FIELD_MAP = {
    "avgTa": "avg_temp_c",
    "minTa": "min_temp_c",
    "maxTa": "max_temp_c",
    "sumRn": "rainfall_mm",
    "hr1MaxRn": "max_hourly_rainfall_mm",
    "avgRhm": "avg_humidity_pct",
    "avgWs": "avg_wind_speed_ms",
    "maxWs": "max_wind_speed_ms",
    "sumSsHr": "sunshine_hours",
    "sumGsr": "solar_radiation_mj_m2",
    "ddMes": "max_snow_depth_cm",
    "ddMefs": "max_new_snow_cm",
}


def _format_daily_record(item: dict[str, Any]) -> dict[str, Any]:
    """값이 없는 필드는 키째 빼서 토큰을 줄입니다. 강수량 키가 없으면 강수 없음(또는 결측)입니다."""
    record: dict[str, Any] = {"date": item.get("tm")}
    for src, dst in _FIELD_MAP.items():
        value = _to_float(item.get(src))
        if value is not None:
            record[dst] = value
    phenomena = (item.get("iscs") or "").strip()
    if phenomena:
        record["weather_phenomena"] = phenomena
    return record


# ---------------------------------------------------------------------------
# 통계
# ---------------------------------------------------------------------------


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _values(records: list[dict[str, Any]], key: str) -> list[float]:
    return [r[key] for r in records if key in r]


def _degree_days(records: list[dict[str, Any]], base_temp_c: float) -> tuple[float, int]:
    """단순 평균법: max(0, (Tmax+Tmin)/2 - base). 최고·최저가 없으면 평균기온을 씁니다."""
    total, days = 0.0, 0
    for r in records:
        if "max_temp_c" in r and "min_temp_c" in r:
            t = (r["max_temp_c"] + r["min_temp_c"]) / 2
        elif "avg_temp_c" in r:
            t = r["avg_temp_c"]
        else:
            continue
        total += max(0.0, t - base_temp_c)
        days += 1
    return total, days


def _extremes(records: list[dict[str, Any]]) -> dict[str, Any]:
    with_min = [r for r in records if "min_temp_c" in r]
    with_max = [r for r in records if "max_temp_c" in r]
    rainy = [r for r in records if r.get("rainfall_mm", 0) > 0]
    lowest = min(with_min, key=lambda r: r["min_temp_c"]) if with_min else None
    highest = max(with_max, key=lambda r: r["max_temp_c"]) if with_max else None
    wettest = max(rainy, key=lambda r: r["rainfall_mm"]) if rainy else None
    return {
        "highest_temp_c": highest["max_temp_c"] if highest else None,
        "highest_temp_date": highest["date"] if highest else None,
        "lowest_temp_c": lowest["min_temp_c"] if lowest else None,
        "lowest_temp_date": lowest["date"] if lowest else None,
        "max_daily_rainfall_mm": wettest["rainfall_mm"] if wettest else 0.0,
        "max_daily_rainfall_date": wettest["date"] if wettest else None,
    }


def _full_summary(records: list[dict[str, Any]], base_temp_c: float | None) -> dict[str, Any]:
    avg_t, min_t, max_t = (_values(records, k) for k in ("avg_temp_c", "min_temp_c", "max_temp_c"))
    rainy = [r for r in records if r.get("rainfall_mm", 0) > 0]
    sunshine = _values(records, "sunshine_hours")
    radiation = _values(records, "solar_radiation_mj_m2")
    ext = _extremes(records)

    summary: dict[str, Any] = {
        "temperature": {
            "mean_avg_temp_c": _round(_mean(avg_t)),
            "mean_max_temp_c": _round(_mean(max_t)),
            "mean_min_temp_c": _round(_mean(min_t)),
            "highest_temp_c": ext["highest_temp_c"],
            "highest_temp_date": ext["highest_temp_date"],
            "lowest_temp_c": ext["lowest_temp_c"],
            "lowest_temp_date": ext["lowest_temp_date"],
            "heatwave_days_max_ge_33c": sum(1 for v in max_t if v >= 33.0),
            "tropical_night_days_min_ge_25c_approx": sum(1 for v in min_t if v >= 25.0),
            "below_zero_days_min_lt_0c": sum(1 for v in min_t if v < 0.0),
            "ice_days_max_lt_0c": sum(1 for v in max_t if v < 0.0),
            "days_missing_avg_temp": len(records) - len(avg_t),
        },
        "precipitation": {
            "total_rainfall_mm": round(sum(r["rainfall_mm"] for r in rainy), 1),
            "rainy_days_ge_0_1mm": len(rainy),
            "max_daily_rainfall_mm": ext["max_daily_rainfall_mm"],
            "max_daily_rainfall_date": ext["max_daily_rainfall_date"],
            "snow_cover_days": sum(1 for r in records if r.get("max_snow_depth_cm", 0) > 0),
        },
        "humidity": {"mean_humidity_pct": _round(_mean(_values(records, "avg_humidity_pct")))},
        "sunshine": {
            "total_sunshine_hours": _round(sum(sunshine)) if sunshine else None,
            "total_solar_radiation_mj_m2": _round(sum(radiation)) if radiation else None,
        },
    }
    if base_temp_c is not None:
        total, days = _degree_days(records, base_temp_c)
        summary["degree_days"] = {
            "base_temp_c": base_temp_c,
            "method": "simple average: max(0, (Tmax+Tmin)/2 - base)",
            "total_degree_days": round(total, 1),
            "days_used": days,
        }
    return summary


def _compact_stats(records: list[dict[str, Any]], base_temp_c: float | None) -> dict[str, Any]:
    """그룹별 통계 한 줄. 그룹이 많아도 응답이 너무 커지지 않도록 핵심 값만 담습니다."""
    min_t, max_t = _values(records, "min_temp_c"), _values(records, "max_temp_c")
    sunshine = _values(records, "sunshine_hours")
    rainy = [r["rainfall_mm"] for r in records if r.get("rainfall_mm", 0) > 0]
    stats: dict[str, Any] = {
        "observation_days": len(records),
        "mean_avg_temp_c": _round(_mean(_values(records, "avg_temp_c"))),
        "mean_max_temp_c": _round(_mean(max_t)),
        "mean_min_temp_c": _round(_mean(min_t)),
        **_extremes(records),
        "total_rainfall_mm": round(sum(rainy), 1),
        "rainy_days": len(rainy),
        "heatwave_days": sum(1 for v in max_t if v >= 33.0),
        "tropical_nights_approx": sum(1 for v in min_t if v >= 25.0),
        "below_zero_days": sum(1 for v in min_t if v < 0.0),
        "total_sunshine_hours": _round(sum(sunshine)) if sunshine else None,
    }
    if base_temp_c is not None:
        stats["degree_days"] = round(_degree_days(records, base_temp_c)[0], 1)
    return stats


# 월별 평년(month_of_year)에서 연도 평균을 내는 항목
_AVERAGED_FIELDS = (
    "mean_avg_temp_c",
    "mean_max_temp_c",
    "mean_min_temp_c",
    "total_rainfall_mm",
    "rainy_days",
    "heatwave_days",
    "tropical_nights_approx",
    "below_zero_days",
    "total_sunshine_hours",
    "degree_days",
)


def _group_records(records: list[dict[str, Any]], key_len: int) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        groups.setdefault(r["date"][:key_len], []).append(r)
    return groups


def _grouped_stats(
    records: list[dict[str, Any]], group_by: str, base_temp_c: float | None
) -> list[dict[str, Any]]:
    if group_by in ("year", "month"):
        groups = _group_records(records, 4 if group_by == "year" else 7)
        return [{"group": k, **_compact_stats(v, base_temp_c)} for k, v in sorted(groups.items())]

    # month_of_year: 각 (연, 월)을 먼저 집계한 뒤 같은 달끼리 연도 평균을 냅니다.
    per_year_month = {
        k: _compact_stats(v, base_temp_c) for k, v in _group_records(records, 7).items()
    }
    by_month: dict[str, list[dict[str, Any]]] = {}
    for ym, stats in sorted(per_year_month.items()):
        by_month.setdefault(ym[5:7], []).append(stats)

    result = []
    for month, items in sorted(by_month.items()):
        row: dict[str, Any] = {"group": month, "years": len(items)}
        for field in _AVERAGED_FIELDS:
            vals = [i[field] for i in items if i.get(field) is not None]
            row[field] = _round(_mean(vals))
        highs = [i for i in items if i["highest_temp_c"] is not None]
        lows = [i for i in items if i["lowest_temp_c"] is not None]
        wets = [i for i in items if i["max_daily_rainfall_date"]]
        if highs:
            top = max(highs, key=lambda i: i["highest_temp_c"])
            row["record_high_c"], row["record_high_date"] = (
                top["highest_temp_c"],
                top["highest_temp_date"],
            )
        if lows:
            bottom = min(lows, key=lambda i: i["lowest_temp_c"])
            row["record_low_c"], row["record_low_date"] = (
                bottom["lowest_temp_c"],
                bottom["lowest_temp_date"],
            )
        if wets:
            wet = max(wets, key=lambda i: i["max_daily_rainfall_mm"])
            row["record_daily_rainfall_mm"], row["record_daily_rainfall_date"] = (
                wet["max_daily_rainfall_mm"],
                wet["max_daily_rainfall_date"],
            )
        result.append(row)
    return result


# ---------------------------------------------------------------------------
# MCP 도구
# ---------------------------------------------------------------------------


@mcp.tool()
async def search_weather_stations(keyword: str = "") -> list[dict[str, str]]:
    """기상청 종관기상관측(ASOS) 지점명과 지점번호(station_id)를 검색합니다.

    Args:
        keyword: 지점명, 지점번호, 시도(예: '제주', '경북', '경상북도') 또는 권역(예: '경상', '수도권').
            빈 문자열이면 전체 목록을 반환합니다.
    """
    return search_stations_list(keyword)


@mcp.tool()
async def find_nearest_stations(
    latitude: float, longitude: float, count: int = 3
) -> list[dict[str, Any]]:
    """위경도(WGS84, 십진수 도)에서 가까운 ASOS 관측소를 거리순으로 찾습니다.

    농장·트랩·조사지점의 좌표에 기상자료를 붙일 때 씁니다. 거리는 직선거리(km)이며
    고도나 산맥·해안 같은 지형 차이는 반영하지 않으므로, 두 지점의 거리가 비슷하면
    환경이 더 비슷한 쪽을 고르세요.

    Args:
        latitude: 위도 (예: 33.45)
        longitude: 경도 (예: 126.56)
        count: 반환할 관측소 수 (1~20, 기본 3)
    """
    return nearest_stations(latitude, longitude, count)


@mcp.tool()
async def get_historical_daily_weather(
    location: str,
    start_date: str,
    end_date: str | None = None,
) -> dict[str, Any]:
    """특정 지점의 과거 일별 관측값(기온, 강수량, 습도, 풍속, 일조, 일사, 적설 등)을 날짜별로 반환합니다.

    레코드에 rainfall_mm 키가 없으면 그날은 강수가 없었거나 결측입니다.
    한 달 이상의 평균·합계가 필요하면 summarize_period_weather를 쓰는 편이 정확하고 짧습니다.

    Args:
        location: 지역명, 기상청 지점번호, 또는 '위도, 경도' (예: '서울', '제주시', '184',
            '33.45, 126.56'). 좌표를 주면 가장 가까운 관측소를 씁니다.
        start_date: 조회 시작일 (YYYY-MM-DD 또는 YYYYMMDD)
        end_date: 조회 종료일 (생략하면 start_date 하루). 최대 366일, 어제(한국시간)까지.
    """
    station, start, end, records = await _fetch_records(
        location, start_date, end_date, MAX_DAILY_DAYS
    )
    result: dict[str, Any] = {
        **station,
        "period": f"{start} ~ {end}",
        "count": len(records),
        "records": records,
    }
    if not records:
        result["note"] = "해당 기간의 관측자료가 없습니다. 지점의 관측 시작·종료 연도를 확인하세요."
    return result


@mcp.tool()
async def summarize_period_weather(
    location: str,
    start_date: str,
    end_date: str,
    base_temp_c: float | None = None,
    group_by: str = "none",
) -> dict[str, Any]:
    """기간 내 일별 자료를 서버에서 집계해 요약 통계만 반환합니다 (최대 약 30년).

    전체 기간 통계: 평균기온, 최고·최저기온과 발생일, 폭염일수(일최고 33°C 이상),
    열대야 근사일수(일최저 25°C 이상), 영하일수, 결빙일수, 누적 강수량, 강수일수(0.1mm 이상),
    적설일수, 누적 일조·일사량. base_temp_c를 주면 적산온도(degree-days)도 계산합니다.

    group_by로 기간을 나눠 그룹별 통계를 함께 받을 수 있습니다:
    - "year": 연도별 (예: 2015~2024년 연 강수량·폭염일수 비교, 추세)
    - "month": 연-월별 (최대 120개월)
    - "month_of_year": 1~12월별 여러 해 평균 (예: 1991~2020년으로 월별 평년값을 만들고
      특정 해와 비교). 합계·일수 항목은 연평균값이고, record_* 항목은 기간 중 극값입니다.

    Args:
        location: 지역명, 기상청 지점번호, 또는 '위도, 경도' (예: '서울', '184', '33.45, 126.56')
        start_date: 분석 시작일 (YYYY-MM-DD 또는 YYYYMMDD)
        end_date: 분석 종료일 (YYYY-MM-DD 또는 YYYYMMDD). 어제(한국시간)까지.
        base_temp_c: 적산온도 기준온도(°C, 예: 발육영점온도 10). 생략하면 계산하지 않습니다.
        group_by: "none"(기본), "year", "month", "month_of_year"
    """
    group_by = (group_by or "none").strip().lower()
    if group_by not in GROUP_BY_OPTIONS:
        raise ValueError(
            f"group_by는 {', '.join(GROUP_BY_OPTIONS)} 중 하나여야 합니다 (입력값: '{group_by}')."
        )
    if group_by == "month":
        s, e = _parse_date(start_date, "시작일"), _parse_date(end_date, "종료일")
        months = (e.year - s.year) * 12 + e.month - s.month + 1
        if months > MAX_MONTH_GROUPS:
            raise ValueError(
                f"group_by='month'는 최대 {MAX_MONTH_GROUPS}개월까지입니다 (요청 {months}개월). "
                "여러 해의 월별 평균이 필요하면 group_by='month_of_year'를 쓰세요."
            )

    station, start, end, records = await _fetch_records(
        location, start_date, end_date, MAX_SUMMARY_DAYS
    )
    requested_days = (end - start).days + 1
    result: dict[str, Any] = {
        **station,
        "period": f"{start} ~ {end}",
        "requested_days": requested_days,
        "observation_days": len(records),
    }
    if not records:
        result["note"] = "해당 기간의 관측자료가 없습니다. 지점의 관측 시작·종료 연도를 확인하세요."
        return result

    result["missing_days"] = requested_days - len(records)
    result.update(_full_summary(records, base_temp_c))
    if group_by != "none":
        result["group_by"] = group_by
        result["groups"] = _grouped_stats(records, group_by, base_temp_c)

    notes = [
        "열대야는 기상청 정의(18:01~익일 09:00 최저기온 25°C 이상)가 아니라 일최저기온으로 근사한 값입니다.",
        "강수일수는 일강수량 0.1mm 이상인 날입니다. 결측일은 통계에서 빠집니다.",
    ]
    if group_by == "month_of_year":
        notes.append("month_of_year의 합계·일수 항목은 해당 월의 연평균값입니다.")
    result["notes"] = notes
    return result


def main() -> None:
    """MCP 서버 실행 진입점 (stdio)."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
