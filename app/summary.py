"""Сводка топ-10 аэропортов РФ: авиакомпании, направления, недели и месяцы."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.flights import MOSCOW
from app.http_client import SourceError, get_json, get_text
from app.season import (
    aggregate,
    kzn_city_links,
    parse_fr24_departures,
    parse_kzn_html,
    parse_svo_items,
    parse_svx_html,
    patterns_from_board,
)
from app.sources.pulkovo import parse_rows as parse_pulkovo
from app.sources.vko import fetch as fetch_vko

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache" / "summary.json"
TTL_SECONDS = 6 * 60 * 60
BUILD_BUDGET = 20
SVO_CATALOG = "https://svo.su/season/"
SVO_LIST = "https://svo.su/season/list_v2/"
SVX_URL = "https://ar-svx.ru/schedule/"
KZN_INDEXES = (
    "https://new.kazan.aero/seasonal-schedule/",
    "https://new.kazan.aero/tt/seasonal-schedule/",
)

# Пассажиропоток за 2024 год, Росавиация. Нужен только как порядок аэропортов.
TOP10 = (
    ("SVO", "Шереметьево", 43_712_000),
    ("LED", "Пулково", 20_900_000),
    ("VKO", "Внуково", 16_095_000),
    ("DME", "Домодедово", 15_600_000),
    ("AER", "Сочи", 13_726_000),
    ("OVB", "Толмачёво", 9_299_000),
    ("SVX", "Кольцово", 8_047_000),
    ("KZN", "Казань", 5_369_000),
    ("MRV", "Минеральные Воды", 4_860_000),
    ("KGD", "Храброво", 4_814_000),
)

GAPS = {
    "DME": "Табло Домодедово показывает только ближайшие часы. Сезон с днями недели сайт не отдаёт.",
    "AER": "На сайте Сочи нет таблицы с днями недели и периодом.",
    "OVB": "Сайт Толмачёво закрывает расписание проверкой браузера.",
    "MRV": "Сайт Минеральных Вод закрывает расписание проверкой браузера.",
    "KGD": "Сайт Храброво закрывает расписание проверкой браузера.",
}

_LOCK = threading.Lock()
_BUILDING = False


def get_summary(refresh: bool = False) -> dict:
    cached = _read_cache()
    fresh = bool(cached) and _is_fresh(cached)
    if cached and fresh and not refresh:
        return cached["payload"]
    if cached and not refresh:
        _refresh_later()
        return cached["payload"]
    payload = build_summary()
    _write_cache(payload)
    return payload


def _is_fresh(cached: dict) -> bool:
    if time.time() - cached["saved_at"] >= TTL_SECONDS:
        return False
    airports = (cached.get("payload") or {}).get("airports") or []
    return not any(item.get("status") == "error" for item in airports)


def _refresh_later() -> None:
    global _BUILDING
    with _LOCK:
        if _BUILDING:
            return
        _BUILDING = True

    def run():
        global _BUILDING
        try:
            _write_cache(build_summary())
        finally:
            with _LOCK:
                _BUILDING = False

    threading.Thread(target=run, daemon=True).start()


def build_summary() -> dict:
    today = datetime.now(MOSCOW).date()
    jobs = (
        ("SVO", _fetch_svo),
        ("SVX", lambda: _fetch_svx(today)),
        ("KZN", _fetch_kzn),
        ("LED", _fetch_led),
        ("VKO", _fetch_vko_days),
        ("DME", lambda: _fetch_fr24("DME")),
        ("AER", lambda: _fetch_fr24("AER")),
        ("OVB", lambda: _fetch_fr24("OVB")),
        ("MRV", lambda: _fetch_fr24("MRV")),
        ("KGD", lambda: _fetch_fr24("KGD")),
    )
    collected = []
    reports = {}
    pool = ThreadPoolExecutor(max_workers=len(jobs))
    try:
        futures = {pool.submit(fetcher): code for code, fetcher in jobs}
        done, pending = wait(futures, timeout=BUILD_BUDGET)
        for future in done:
            code = futures[future]
            try:
                reports[code] = future.result()
            except Exception as error:
                reports[code] = _failed(error)
            collected.extend(reports[code]["patterns"])
        for future in pending:
            reports[futures[future]] = _failed(TimeoutError())
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    folded = aggregate(collected)
    airports = []
    for rank, (code, name, passengers) in enumerate(TOP10, start=1):
        report = reports.get(code)
        own = [row for row in folded["rows"] if row["airport"] == code]
        start, end = folded["bounds"].get(code, ("", ""))
        if report is None:
            status, source, url, note = "gap", "", "", GAPS.get(code, "Сезонная таблица не подключена.")
        else:
            status = report["status"]
            source = report["source"]
            url = report["source_url"]
            note = report["note"]
            if status == "ok" and not own:
                status = "error"
                note = note or "Расписание открылось, но вылетов в нём не нашлось."
        airports.append(
            {
                "code": code,
                "name": name,
                "rank": rank,
                "passengers": passengers,
                "status": status,
                "source": source,
                "source_url": url,
                "note": note,
                "flights": sum(row["flights"] for row in own),
                "airlines": len({row["airline_code"] or row["airline"] for row in own}),
                "cities": len({row["city_code"] or row["city"] for row in own}),
                "start": start,
                "end": end,
            }
        )
    return {
        "built_at": datetime.now(MOSCOW).isoformat(timespec="minutes"),
        "metric": "вылеты",
        "note": "",
        "airports": airports,
        "months": folded["months"],
        "weeks": folded["weeks"],
        "rows": folded["rows"],
    }


def _fetch_svo() -> dict:
    catalog = get_json(SVO_CATALOG)
    city_ids = []
    for region in catalog.get("data") or []:
        if not isinstance(region, dict):
            continue
        for city in region.get("cities") or []:
            if isinstance(city, dict) and city.get("id"):
                city_ids.append(str(city["id"]))
    items, failed = _load_svo_cities(city_ids, 6, 12)
    status = "partial" if failed else "ok"
    return {
        "patterns": parse_svo_items(items),
        "source": "Сезонное расписание Шереметьево",
        "source_url": "https://svo.su/ru/season-schedule",
        "note": "",
        "status": status,
    }


def _load_svo_cities(city_ids: list[str], workers: int, wait_seconds: float) -> tuple[list, list[str]]:
    items: list = []
    failed: list[str] = []
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(_svo_city, city_id): city_id for city_id in city_ids}
        done, pending = wait(futures, timeout=wait_seconds)
        for future in done:
            try:
                items.extend(future.result())
            except Exception:
                failed.append(futures[future])
        failed.extend(futures[future] for future in pending)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return items, failed


def _svo_city(city_id: str) -> list:
    items = []
    for page in range(1, 6):
        query = urllib.parse.urlencode(
            {"city": city_id, "direction": "departure", "perPage": 500, "page": page}
        )
        payload = get_json(f"{SVO_LIST}?{query}")
        if not isinstance(payload, dict):
            raise SourceError("Шереметьево вернуло неожиданный ответ сезона")
        batch = payload.get("items") or []
        items.extend(batch)
        total = int((payload.get("pagination") or {}).get("totalItems") or 0)
        if not batch or len(items) >= total:
            break
    return items


def _fetch_svx(today) -> dict:
    patterns = parse_svx_html(get_text(SVX_URL), today)
    return {
        "patterns": patterns,
        "source": "Сезонное расписание Кольцово",
        "source_url": SVX_URL,
        "note": "",
        "status": "ok",
    }


def _fetch_kzn() -> dict:
    index_url = ""
    links: list[tuple[str, str]] = []
    for candidate in KZN_INDEXES:
        html = get_text(candidate)
        found = kzn_city_links(html)
        if found:
            index_url = candidate
            links = found
            break
    if not links:
        raise SourceError("Казань не показала список городов сезона")
    patterns = []
    errors = 0
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        futures = [pool.submit(_kzn_city, index_url, name, href) for name, href in links]
        done, pending = wait(futures, timeout=12)
        for future in done:
            try:
                patterns.extend(future.result())
            except Exception:
                errors += 1
        errors += len(pending)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {
        "patterns": patterns,
        "source": "Сезонное расписание Казани",
        "source_url": index_url,
        "note": "",
        "status": "partial" if errors else "ok",
    }


def _kzn_city(index_url: str, name: str, href: str) -> list:
    page = get_text(urllib.parse.urljoin(index_url, href))
    return parse_kzn_html(page, name)


def _fetch_led() -> dict:
    payload = get_json("https://pulkovoairport.ru/api/?col=1000&type=departure")
    if not isinstance(payload, list):
        raise SourceError("Пулково вернуло неожиданный ответ")
    patterns = patterns_from_board("LED", parse_pulkovo(payload, "departure", None))
    return {
        "patterns": patterns,
        "source": "Официальное табло Пулково",
        "source_url": "https://pulkovoairport.ru/",
        "note": "",
        "status": "partial",
    }


def _fetch_vko_days() -> dict:
    today = datetime.now(MOSCOW).date()
    flights = []
    errors = 0
    for offset in range(3):
        try:
            board = fetch_vko("departure", today.fromordinal(today.toordinal() + offset))
            flights.extend(board.get("flights") or [])
        except Exception:
            errors += 1
    return {
        "patterns": patterns_from_board("VKO", flights),
        "source": "Официальное табло Внуково",
        "source_url": "https://www.vnukovo.ru/ru/for-passengers/reysi/online-tablo/",
        "note": "",
        "status": "partial" if errors else "ok",
    }


def _fetch_fr24(code: str) -> dict:
    today = datetime.now(MOSCOW).date()
    patterns = []
    for offset in range(2):
        day = today + timedelta(days=offset)
        stamp = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
        try:
            patterns.extend(_fr24_pages(code, stamp))
        except Exception:
            continue
    if not patterns:
        return {
            "patterns": [],
            "source": "Flightradar24",
            "source_url": f"https://www.flightradar24.com/data/airports/{code.lower()}",
            "note": "",
            "status": "gap",
        }
    return {
        "patterns": patterns,
        "source": "Flightradar24",
        "source_url": f"https://www.flightradar24.com/data/airports/{code.lower()}",
        "note": "",
        "status": "partial",
    }


def _fr24_pages(code: str, stamp: int) -> list:
    patterns = []
    for page in range(1, 6):
        url = (
            "https://api.flightradar24.com/common/v1/airport.json"
            f"?code={code}&plugin[]=schedule&plugin-setting[schedule][mode]=departures"
            f"&plugin-setting[schedule][timestamp]={stamp}&limit=100&page={page}"
        )
        payload = get_json(url)
        patterns.extend(parse_fr24_departures(payload, code))
        try:
            info = payload["result"]["response"]["airport"]["pluginData"]["schedule"]["departures"].get("page") or {}
            total = int(info.get("total") or 1)
        except (TypeError, KeyError, ValueError):
            total = 1
        if page >= total:
            break
    return patterns


def _failed(error: Exception) -> dict:
    return {"patterns": [], "source": "", "source_url": "", "note": "", "status": "error"}


def _read_cache() -> dict | None:
    try:
        payload = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or "payload" not in payload:
        return None
    return payload


def _write_cache(payload: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(
            json.dumps({"saved_at": time.time(), "payload": payload}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        return
