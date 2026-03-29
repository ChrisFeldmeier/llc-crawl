#!/usr/bin/env python3
"""
Florida Sunbiz crawler using Botasaurus (humane Chrome) for local Cloudflare handling.

- Default: no proxy, visible browser (headless is often blocked; see Botasaurus docs).
- Uses ``google_get(..., bypass_cloudflare=True)`` on the first search load (Google referer +
  CF bypass), then ``get(..., bypass_cloudflare=True)`` for detail/events pages.

Docs: https://github.com/omkarcloud/botasaurus
Context on CF layers: https://www.browserless.io/blog/how-to-bypass-cloudflare-scraping

Register: https://search.sunbiz.org (Florida Division of Corporations only).

Resume: Mit ``--resume`` werden vorhandene ``{out_stem}_live.jsonl`` / ``{out_stem}_live.csv``
und Sidecars eingelesen; bereits verarbeitete ``aggregate_id``s werden übersprungen
(gleiche Reihenfolge wie die Suchliste — kein manuelles „Next On List“ nötig).
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from botasaurus.browser import Driver, browser

logger = logging.getLogger(__name__)

from sunbiz_parse import (
    active_entity_consistent,
    build_annual_report_rows,
    build_event_history_url,
    build_event_rows,
    build_personnel_rows,
    find_next_list_url,
    flatten_record,
    parse_detail_page,
    parse_event_history,
    parse_search_results,
    write_sidecar_csv_bundle,
)

DEFAULT_START = (
    "https://search.sunbiz.org/Inquiry/CorporationSearch/"
    "SearchResults/EntityName/LLC/Page1"
)
_PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_PROFILE_NAME = "sunbiz"

NAV_TIMEOUT_FIRST = 180
NAV_TIMEOUT = 120


def _aggregate_id_from_detail_url(detail_url: str) -> str:
    q = parse_qs(urlparse(detail_url).query)
    return (q.get("aggregateId") or [""])[0].strip()


def _try_load_resume(
    out_path: Path,
) -> tuple[set[str], list[dict[str, Any]], list[dict], list[dict], list[dict]] | None:
    """
    Liest einen vorherigen inkrementellen Lauf ein (nur wenn Dateien existieren).
    Rückgabe: (completed_aggregate_ids, all_flat, officers, events, annual) oder None.
    """
    import pandas as pd

    out_path = out_path.expanduser()
    parent = out_path.parent
    stem = out_path.stem
    jsonl_path = parent / f"{stem}_live.jsonl"
    csv_wide = parent / f"{stem}_live.csv"

    all_flat: list[dict[str, Any]] = []
    if jsonl_path.exists() and jsonl_path.stat().st_size > 0:
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    all_flat.append(json.loads(line))
                except json.JSONDecodeError:
                    logger.warning("Resume: defekte JSONL-Zeile übersprungen")
        if not all_flat:
            return None
    elif csv_wide.exists() and csv_wide.stat().st_size > 0:
        df = pd.read_csv(csv_wide).fillna("")
        all_flat = df.to_dict("records")
        if not all_flat:
            return None
    else:
        return None

    completed_ids: set[str] = set()
    for row in all_flat:
        aid = (row.get("aggregate_id") or "").strip()
        if aid:
            completed_ids.add(aid)

    def _sidecar(tag: str) -> list[dict]:
        p = parent / f"{stem}_{tag}_live.csv"
        if not p.exists() or p.stat().st_size == 0:
            return []
        return pd.read_csv(p).fillna("").to_dict("records")

    officers = _sidecar("officers")
    events = _sidecar("events")
    annual = _sidecar("annual_reports")

    return completed_ids, all_flat, officers, events, annual


def _resume_live_files_exist(out_path: Path) -> bool:
    out_path = out_path.expanduser()
    stem = out_path.stem
    parent = out_path.parent
    for name in (f"{stem}_live.jsonl", f"{stem}_live.csv"):
        p = parent / name
        if p.exists() and p.stat().st_size > 0:
            return True
    return False


def _json_dumps_row(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(_json_dumps_row(row) + "\n")


def _rewrite_live_tabular(
    all_flat: list[dict[str, Any]],
    all_officers: list[dict[str, Any]],
    all_events: list[dict[str, Any]],
    all_annual: list[dict[str, Any]],
    out_path: Path,
) -> None:
    """Breite + schlanke LLC + Officers/Events/Annual-Reports (Crash-sicher)."""
    import pandas as pd

    out_path = out_path.expanduser()
    parent = out_path.parent
    stem = out_path.stem
    csv_wide = parent / f"{stem}_live.csv"
    xlsx_path = parent / f"{stem}_live.xlsx"

    df = pd.DataFrame(all_flat)
    df.to_csv(csv_wide, index=False)
    write_sidecar_csv_bundle(
        parent, stem, all_flat, all_officers, all_events, all_annual, live=True
    )

    try:
        df.to_excel(xlsx_path, index=False)
    except Exception as e:
        logger.warning("Konnte live.xlsx nicht schreiben (openpyxl?): %s", e)


def _is_active_status(s: str) -> bool:
    return re.sub(r"\s+", "", s).upper() == "ACTIVE"


def _wait_ready(driver: Driver, max_wait_s: int = 60) -> None:
    w = min(max_wait_s, 120)
    for sel in ("table", "body"):
        try:
            driver.wait_for_element(sel, wait=w)
            return
        except Exception:
            continue
    time.sleep(3)


def _maybe_stuck_cf(driver: Driver) -> bool:
    t = (driver.title or "").lower()
    if "just a moment" in t:
        return True
    snippet = (driver.page_html or "")[:900].lower()
    return "checking your browser" in snippet or (
        "challenge" in snippet and "cf-" in snippet
    )


def _goto(
    driver: Driver,
    url: str,
    *,
    use_google_referer: bool,
    timeout: int = NAV_TIMEOUT,
    phase: str = "",
) -> None:
    label = phase or ("Suche (Google-Referer)" if use_google_referer else "Navigation")
    logger.info("Lade [%s]: %s", label, url)
    if use_google_referer:
        driver.google_get(url, bypass_cloudflare=True, timeout=timeout)
    else:
        driver.get(url, bypass_cloudflare=True, timeout=timeout)
    if _maybe_stuck_cf(driver):
        logger.info("Cloudflare erkannt — bypass …")
        driver.detect_and_bypass_cloudflare()
        _wait_ready(driver, 90)
    logger.info("Fertig [%s] → Titel: %s", label, (driver.title or "")[:120])


def fetch_all_events(
    driver: Driver,
    first_url: str | None,
    detail_fallback: dict,
    *,
    max_pages: int = 200,
    entity_label: str = "",
) -> list[dict]:
    if first_url:
        url = first_url
    else:
        q = urlparse(detail_fallback["detail_url"]).query
        pq = parse_qs(q)
        doc = (detail_fallback.get("filing_kv") or {}).get("Document Number", "")
        agg = detail_fallback.get("aggregate_id") or (pq.get("aggregateId") or [""])[0]
        st = (pq.get("searchTerm") or ["LLC"])[0]
        sno = (pq.get("searchNameOrder") or [""])[0]
        lno = (pq.get("listNameOrder") or [""])[0]
        if not agg or not doc:
            return []
        url = build_event_history_url(agg, doc, st, sno, lno, 0)

    all_rows: list[dict] = []
    seen_urls: set[str] = set()
    cap = max(1, min(max_pages, 200))
    pages = 0
    while url and url not in seen_urls and pages < cap:
        pages += 1
        seen_urls.add(url)
        logger.info(
            "Event-Historie %s — Seite %s/%s | %s",
            f"({entity_label})" if entity_label else "",
            pages,
            cap,
            url,
        )
        _goto(
            driver,
            url,
            use_google_referer=False,
            timeout=NAV_TIMEOUT,
            phase=f"Event-Historie {pages}/{cap}",
        )
        _wait_ready(driver, 90)
        html = driver.page_html
        rows, next_u = parse_event_history(html, driver.current_url)
        logger.info(
            "Event-Historie: %s Zeilen auf dieser Seite (gesamt bisher %s)",
            len(rows),
            len(all_rows) + len(rows),
        )
        all_rows.extend(rows)
        if next_u and next_u not in seen_urls:
            url = next_u
        else:
            break
    return all_rows


def _crawl_body(driver: Driver, cfg: dict[str, Any]) -> list[dict]:
    start_url = cfg["start_url"]
    max_entities = cfg["max_entities"]
    delay_s = cfg["delay_s"]
    incremental = bool(cfg.get("incremental", True))
    out_path: Path = cfg["out_path"]
    _mep = cfg.get("max_event_pages")
    if _mep is None:
        max_event_pages = 50
    else:
        max_event_pages = int(_mep)
    if max_event_pages <= 0:
        max_event_pages = 200

    # Testläufe: ohne Extraktion nicht endlos paginieren
    _msp = cfg.get("max_search_pages")
    effective_max_search: int | None
    if _msp is None and max_entities is not None:
        effective_max_search = int(cfg.get("max_search_pages_safety") or 40)
    else:
        effective_max_search = int(_msp) if _msp is not None else None

    out_path = Path(out_path).expanduser()
    jsonl_path = out_path.parent / f"{out_path.stem}_live.jsonl"
    stem = out_path.stem
    parent = out_path.parent

    resume_requested = bool(cfg.get("resume"))
    all_flat: list[dict] = []
    all_officers: list[dict[str, Any]] = []
    all_events: list[dict[str, Any]] = []
    all_annual: list[dict[str, Any]] = []
    completed_ids: set[str] = set()
    resume_loaded = False

    if resume_requested:
        loaded = _try_load_resume(out_path)
        if loaded:
            completed_ids, all_flat, all_officers, all_events, all_annual = loaded
            resume_loaded = True
            logger.info(
                "Resume: %s Entities aus Zwischenstand (%s aggregate_id im Set), "
                "überspringe bereits verarbeitete Treffer.",
                len(all_flat),
                len(completed_ids),
            )
            if max_entities is not None and len(all_flat) >= max_entities:
                logger.warning(
                    "Resume: schon %s Entities ≥ --max-entities %s — nichts zu tun.",
                    len(all_flat),
                    max_entities,
                )
                return {
                    "all_flat": all_flat,
                    "all_officers": all_officers,
                    "all_events": all_events,
                    "all_annual": all_annual,
                }
        else:
            logger.info("Resume: keine lesbaren *_live-Zeilen — voller Lauf.")

    if incremental:
        clear_live = True
        if resume_loaded:
            clear_live = False
        elif resume_requested and _resume_live_files_exist(out_path):
            clear_live = False
            logger.warning(
                "Resume: *_live-Dateien vorhanden, aber nicht ladbar — alte Dateien "
                "nicht gelöscht (bitte JSONL prüfen oder entfernen)."
            )
        if clear_live:
            jsonl_path.unlink(missing_ok=True)
            for suffix in (
                "_live.csv",
                "_live.xlsx",
                "_llc_live.csv",
                "_officers_live.csv",
                "_events_live.csv",
                "_annual_reports_live.csv",
            ):
                (parent / f"{stem}{suffix}").unlink(missing_ok=True)
            logger.info(
                "Inkrementell: neue Lauf-Dateien — %s, %s_live*.csv / _live.xlsx",
                jsonl_path.name,
                stem,
            )
        elif resume_loaded:
            logger.info(
                "Inkrementell: mache mit bestehenden %s / %s_live*.csv weiter.",
                jsonl_path.name,
                stem,
            )

    search_url = start_url
    page_num = 0
    entity_count = len(all_flat)
    first_search = True

    while search_url:
        page_num += 1
        _limit = effective_max_search
        if _limit is not None and page_num > _limit:
            logger.warning(
                "Abbruch: Suchlisten-Limit (%s Seiten) — erhöhen mit --max-search-pages",
                _limit,
            )
            break

        _goto(
            driver,
            search_url,
            use_google_referer=first_search,
            timeout=NAV_TIMEOUT_FIRST if first_search else NAV_TIMEOUT,
            phase=f"Suchliste Seite {page_num}",
        )
        first_search = False
        _wait_ready(driver, 120)

        if _maybe_stuck_cf(driver):
            sys.stderr.write(
                "[sunbiz-bota] Cloudflare noch aktiv — ggf. Fenster sichtbar lassen "
                "oder erneut starten.\n"
            )
            return {
                "all_flat": all_flat,
                "all_officers": all_officers,
                "all_events": all_events,
                "all_annual": all_annual,
            }

        search_page_url = driver.current_url
        search_html = driver.page_html
        rows = parse_search_results(search_html, search_page_url)
        active_rows = [r for r in rows if _is_active_status(r.get("list_status", ""))]
        logger.info(
            "Suchliste Seite %s: %s Treffer, %s ACTIVE — URL %s",
            page_num,
            len(rows),
            len(active_rows),
            search_page_url,
        )

        for r in active_rows:
            if max_entities is not None and entity_count >= max_entities:
                search_url = ""
                break
            detail_url = r["detail_url"]
            aid = _aggregate_id_from_detail_url(detail_url)
            if aid and aid in completed_ids:
                logger.info(
                    "Resume: überspringe bereits verarbeitet — %s",
                    (r.get("corporate_name") or aid)[:88],
                )
                continue
            ent_name = (r.get("corporate_name") or detail_url)[:80]
            _goto(
                driver,
                detail_url,
                use_google_referer=False,
                timeout=NAV_TIMEOUT,
                phase=f"Detail „{ent_name}“",
            )
            _wait_ready(driver, 90)
            detail = parse_detail_page(driver.page_html, driver.current_url)
            keep, reason = active_entity_consistent(r, detail)
            if not keep:
                logger.info("Überspringe (%s): %s", reason, detail_url)
                time.sleep(delay_s)
                continue
            logger.info("Behalte Entity: %s", reason)

            events = fetch_all_events(
                driver,
                detail.get("events_first_url"),
                detail,
                max_pages=max_event_pages,
                entity_label=ent_name,
            )
            flat = flatten_record(r, detail, events)
            all_flat.append(flat)
            _aid_done = (flat.get("aggregate_id") or "").strip()
            if _aid_done:
                completed_ids.add(_aid_done)
            all_officers.extend(build_personnel_rows(r, detail))
            all_events.extend(build_event_rows(r, detail, events))
            all_annual.extend(build_annual_report_rows(r, detail))
            entity_count += 1

            _n_per = len(detail.get("officers") or []) + len(
                detail.get("authorized_persons") or []
            )
            logger.info(
                "— Extrahiert LLC #%s | Events: %s | Officers+Auth: %s | Annual-PDFs: %s | Spalten: %s",
                entity_count,
                len(events),
                _n_per,
                len(detail.get("annual_report_links") or []),
                len(flat),
            )
            _row_json = _json_dumps_row(flat)
            if len(_row_json) > 12000:
                logger.info(
                    "Daten (JSON, Anfang): %s … [%s Zeichen gesamt]",
                    _row_json[:12000],
                    len(_row_json),
                )
            else:
                logger.info("Daten (JSON): %s", _row_json)
            if incremental:
                _append_jsonl(jsonl_path, flat)
                _rewrite_live_tabular(
                    all_flat, all_officers, all_events, all_annual, out_path
                )
                logger.info(
                    "Zwischenstand gesichert: %s + %s_live*.csv",
                    jsonl_path,
                    out_path.stem,
                )

            time.sleep(delay_s)
            if max_entities is not None and entity_count >= max_entities:
                search_url = ""
                break

        if max_entities is not None and entity_count >= max_entities:
            break

        nxt = find_next_list_url(search_html, search_page_url)
        if nxt:
            logger.info("Nächste Suchliste: %s", nxt)
        else:
            logger.info("Kein „Next List“ — Ende der Suchpagination.")
        search_url = nxt or ""
        time.sleep(delay_s)

    logger.info("Crawl beendet — %s LLC-Zeilen gesammelt.", len(all_flat))
    return {
        "all_flat": all_flat,
        "all_officers": all_officers,
        "all_events": all_events,
        "all_annual": all_annual,
    }


def _write_excel(
    rows: list[dict],
    out_path: Path,
    *,
    officers: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
    annual: list[dict[str, Any]] | None = None,
) -> None:
    import pandas as pd

    df = pd.DataFrame(rows)
    out_path = out_path.expanduser()
    parent = out_path.parent
    stem = out_path.stem
    if out_path.suffix.lower() in (".xlsx", ".xls"):
        df.to_excel(out_path, index=False)
    else:
        df.to_csv(out_path, index=False)

    write_sidecar_csv_bundle(
        parent, stem, rows, officers or [], events or [], annual or [], live=False
    )

    logger.info(
        "Finale Dateien: %s (wide %s) + %s_llc/_officers/_events/_annual_reports.csv",
        out_path,
        len(df),
        stem,
    )
    print(
        f"Wrote {len(df)} wide rows to {out_path}; "
        f"sidecars: {stem}_llc.csv, {stem}_officers.csv, {stem}_events.csv, {stem}_annual_reports.csv"
    )


def run_botasaurus_crawl(
    *,
    start_url: str,
    out_path: Path,
    headless: bool,
    max_search_pages: int | None,
    max_entities: int | None,
    max_event_pages: int,
    delay_s: float,
    profile_name: str,
    proxy: str | None,
    incremental: bool,
    resume: bool,
) -> int:
    proxy_kw: dict[str, Any] = {}
    if proxy:
        proxy_kw["proxy"] = proxy

    @browser(
        reuse_driver=True,
        output=None,
        raise_exception=True,
        close_on_crash=True,
        profile=profile_name,
        tiny_profile=True,
        headless=headless,
        wait_for_complete_page_load=False,
        **proxy_kw,
    )
    def _task(driver: Driver, data: dict[str, Any]) -> dict[str, Any]:
        return _crawl_body(driver, data)

    result = _task(
        {
            "start_url": start_url,
            "max_search_pages": max_search_pages,
            "max_entities": max_entities,
            "max_event_pages": max_event_pages,
            "delay_s": delay_s,
            "out_path": out_path,
            "incremental": incremental,
            "resume": resume,
            "max_search_pages_safety": 40,
        }
    )
    rows = result.get("all_flat") or []
    if not rows:
        sys.stderr.write(
            "No ACTIVE entities collected. Check filters, Cloudflare, or site availability.\n"
        )
        return 1
    _write_excel(
        rows,
        out_path,
        officers=result.get("all_officers") or [],
        events=result.get("all_events") or [],
        annual=result.get("all_annual") or [],
    )
    return 0


def run_setup_session(
    start_url: str,
    profile_name: str,
    headless: bool,
    proxy: str | None,
) -> int:
    proxy_kw: dict[str, Any] = {}
    if proxy:
        proxy_kw["proxy"] = proxy

    @browser(
        output=None,
        profile=profile_name,
        tiny_profile=True,
        headless=headless,
        **proxy_kw,
    )
    def _setup(driver: Driver, data: dict[str, str]) -> int:
        driver.google_get(data["url"], bypass_cloudflare=True, timeout=NAV_TIMEOUT_FIRST)
        _wait_ready(driver, 120)
        print(
            "\nBrowser offen. Bitte ggf. Cloudflare / „Verifying you are human“ abschließen, "
            "bis die Sunbiz-Suchliste sichtbar ist.\n"
            "Dann Enter drücken, um zu beenden (Cookies bleiben im Botasaurus-Profil).\n",
            flush=True,
        )
        driver.prompt("Enter zum Beenden … ")
        return 0

    return _setup({"url": start_url})


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Florida Sunbiz LLC crawler via Botasaurus (ACTIVE only, CF-friendly)."
    )
    ap.add_argument(
        "--setup-cloudflare",
        action="store_true",
        help="Nur Browser: Sunbiz laden, Challenge lösen, Enter = Ende (Profil bleibt).",
    )
    ap.add_argument(
        "--profile",
        default=DEFAULT_PROFILE_NAME,
        metavar="NAME",
        help=f"Botasaurus tiny_profile name (default: {DEFAULT_PROFILE_NAME}).",
    )
    ap.add_argument("--start-url", default=DEFAULT_START, help="Search results URL.")
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("sunbiz_llc_active.xlsx"),
        help="Hauptausgabe .xlsx/.csv; Dateiname ohne Endung = Präfix für alle Sidecars "
        "und *_live* (z. B. sunbiz_llc_active_llc_live.csv). Immer denselben Pfad "
        "für wiederholte Läufe und --resume nutzen — nicht pro Test eine neue Zahl im Namen.",
    )
    ap.add_argument(
        "--headless",
        action="store_true",
        help="Headless Chrome (höheres CF-Risiko; Standard ist sichtbares Fenster).",
    )
    ap.add_argument("--max-search-pages", type=int, default=None)
    ap.add_argument("--max-entities", type=int, default=None)
    ap.add_argument(
        "--max-event-pages",
        type=int,
        default=50,
        metavar="N",
        help="Max. Seiten Event-Historie pro Entity (Default: 50; 0 = bis 200). "
        "War früher fest 200 — deshalb wirkte --max-entities 1 endlos.",
    )
    ap.add_argument("--delay", type=float, default=0.8)
    ap.add_argument(
        "--proxy",
        default=None,
        metavar="URL",
        help="Optional HTTP proxy for Botasaurus, e.g. http://user:pass@host:port "
        "(SOCKS nicht unterstützt in diesem Skript).",
    )
    ap.add_argument(
        "--no-incremental",
        action="store_true",
        help="Kein Zwischenstand nach jeder LLC (_live.jsonl/csv/xlsx).",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="Bestehende *_live.jsonl oder *_live.csv (gleiches --out) einlesen; "
        "bereits verarbeitete aggregate_id überspringen und anhängen. "
        "Ohne lesbare Daten: normaler Lauf (bei defekter JSONL werden _live-Dateien nicht gelöscht).",
    )
    ap.add_argument(
        "--log-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="Zusätzlich Log in Datei appenden.",
    )
    args = ap.parse_args()

    headless = bool(args.headless)

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [sunbiz-bota] %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )

    if args.setup_cloudflare:
        raise SystemExit(
            run_setup_session(args.start_url, args.profile, headless, args.proxy)
        )
    raise SystemExit(
        run_botasaurus_crawl(
            start_url=args.start_url,
            out_path=args.out,
            headless=headless,
            max_search_pages=args.max_search_pages,
            max_entities=args.max_entities,
            max_event_pages=args.max_event_pages,
            delay_s=args.delay,
            profile_name=args.profile,
            proxy=args.proxy,
            incremental=not args.no_incremental,
            resume=bool(args.resume),
        )
    )


if __name__ == "__main__":
    main()
