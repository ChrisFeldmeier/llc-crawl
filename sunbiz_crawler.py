#!/usr/bin/env python3
"""
Florida Sunbiz crawler: search results for entity name 'LLC', ACTIVE entities only,
detail page + Events history, paginated with 'Next List'.

Uses a persistent Chromium profile (default: ./.sunbiz_chromium_profile) so cookies
survive runs. First time: run with --setup-cloudflare, complete verification, press Enter.

Proxy: `.env` mit `SUNBIZ_PROXY` (z. B. `socks5h://user:pass@host:port`).
SOCKS5 mit Auth: lokaler HTTP-Bridge (`socks_http_bridge.py`) + PySocks zum Gate (echter SOCKS5-Pfad).

Register: https://search.sunbiz.org (Florida Division of Corporations), not a federal US-wide registry.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

from socks_http_bridge import playwright_proxy_from_socks5
from sunbiz_parse import (
    active_entity_consistent,
    build_annual_report_rows,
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

# Persistent Chromium user-data-dir (cookies, local storage for Cloudflare / Sunbiz).
DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / ".sunbiz_chromium_profile"

# Proxy: .env (loaded in main) or env SUNBIZ_PROXY — http://user:pass@host:port or host:port:user:pass
ENV_PROXY = "SUNBIZ_PROXY"
_PROJECT_ROOT = Path(__file__).resolve().parent

_PREFLIGHT_URL = "https://api.ipify.org?format=json"


def preflight_proxy_check(proxy_raw: str, timeout: float = 8.0) -> None:
    """
    Schnelltest vor Playwright: Proxy muss eine HTTPS-Anfrage schaffen (meist < timeout Sekunden).
    Bei öffentlichen SOCKS oft TLS-Probleme → ein zweiter Versuch mit verify=False.
    """
    import urllib3
    import requests

    raw = proxy_raw.strip()
    proxies = {"http": raw, "https": raw}
    sys.stderr.write(f"[sunbiz] Preflight: teste Proxy → {_PREFLIGHT_URL} (Timeout {timeout}s) …\n")

    def _one(verify: bool) -> requests.Response:
        return requests.get(
            _PREFLIGHT_URL,
            proxies=proxies,
            timeout=timeout,
            verify=verify,
        )

    try:
        r = _one(True)
        r.raise_for_status()
    except requests.exceptions.SSLError:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        r = _one(False)
        r.raise_for_status()
        sys.stderr.write("[sunbiz] Preflight: TLS mit verify=False (typisch bei öffentlichen Proxies).\n")
    except requests.RequestException as e:
        sys.stderr.write(
            f"[sunbiz] Preflight FEHLGESCHLAGEN — Proxy antwortet nicht oder blockiert: {e!r}\n"
            "Andere SUNBIZ_PROXY-Zeile in .env wählen oder --skip-preflight (nicht empfohlen).\n"
        )
        raise SystemExit(3)

    sys.stderr.write(f"[sunbiz] Preflight OK: {r.text.strip()[:200]}\n")


def parse_proxy_config(proxy_str: str | None) -> dict[str, Any] | None:
    """
    Playwright proxy dict, or None.
    Accepts:
      - socks5h://user:pass@host:port  (DNS über Proxy; intern als socks5:// an Chromium)
      - socks5:// socks4:// http(s)://
      - host:port:user:password   (password may contain ':')
    """
    if not proxy_str or not str(proxy_str).strip():
        return None
    s = str(proxy_str).strip().strip("'\"")
    low = s.lower()
    if low.startswith(
        ("socks5h://", "socks5://", "socks4://", "socks4a://")
    ) or (low.startswith("socks") and "://" in s):
        from urllib.parse import urlparse

        u = urlparse(s)
        if not u.hostname:
            raise ValueError("Invalid SOCKS proxy URL")
        port = u.port or 1080
        # Playwright: nur socks5/socks4; socks5h → socks5 (DNS typisch über SOCKS)
        scheme = "socks5" if low.startswith(("socks5",)) else "socks4"
        server = f"{scheme}://{u.hostname}:{port}"
        if u.username is not None:
            return {
                "server": server,
                "username": u.username,
                "password": u.password or "",
            }
        return {"server": server}
    if s.startswith("http://") or s.startswith("https://"):
        from urllib.parse import urlparse

        u = urlparse(s)
        if not u.hostname:
            raise ValueError("Invalid proxy URL")
        port = u.port or (443 if u.scheme == "https" else 80)
        server = f"http://{u.hostname}:{port}"
        if u.username is not None:
            return {
                "server": server,
                "username": u.username,
                "password": u.password or "",
            }
        return {"server": server}
    parts = s.split(":", 3)
    if len(parts) != 4:
        raise ValueError(
            "Proxy format: host:port:user:password or http://user:pass@host:port "
            f"(see env {ENV_PROXY})"
        )
    host, port_s, user, password = parts
    return {
        "server": f"http://{host}:{int(port_s)}",
        "username": user,
        "password": password,
    }


def _is_socks_upstream(cfg: dict[str, Any] | None) -> bool:
    if not cfg:
        return False
    return (cfg.get("server") or "").lower().startswith(("socks5://", "socks4://"))


def _install_bandwidth_saver(context, enabled: bool) -> None:
    """
    Blockiert schwere Ressourcen (Bilder/CSS/Fonts/… auf Sunbiz), nichts auf Cloudflare.
    Spart Proxy-Volumen; HTML bleibt für den Crawler nutzbar.
    """
    if not enabled:
        return

    def _handle(route) -> None:
        req = route.request
        url = req.url.lower()
        rt = req.resource_type

        if any(
            x in url
            for x in (
                "google-analytics",
                "googletagmanager",
                "doubleclick.net",
                "hotjar",
                "facebook.net",
                "mixpanel",
            )
        ):
            route.abort()
            return
        if any(x in url for x in ("cloudflare.com", "challenges.cloudflare", "turnstile")):
            route.continue_()
            return
        if rt in ("font", "media"):
            route.abort()
            return
        if "sunbiz.org" in url and rt in ("image", "stylesheet"):
            route.abort()
            return
        route.continue_()

    context.route("**/*", _handle)


def _open_persistent_context(
    pw,
    profile_dir: Path,
    headed: bool,
    proxy: dict[str, Any] | None = None,
    save_bandwidth: bool = True,
):
    """Chromium with persistent profile; stealth init scripts on the context."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    stealth = Stealth()
    launch_kw: dict[str, Any] = dict(
        user_data_dir=str(profile_dir),
        headless=not headed,
        viewport={"width": 1280, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        locale="en-US",
        args=["--disable-blink-features=AutomationControlled"],
    )
    stop_bridge: Callable[[], None] = lambda: None
    if proxy:
        if _is_socks_upstream(proxy) and proxy.get("username"):
            sys.stderr.write(
                "[sunbiz] Playwright: SOCKS5 mit Auth → lokaler HTTP-Bridge auf 127.0.0.1 "
                "(Upstream bleibt SOCKS5 / rdns).\n"
            )
            launch_kw["proxy"], stop_bridge = playwright_proxy_from_socks5(proxy)
        elif _is_socks_upstream(proxy):
            sys.stderr.write(
                "[sunbiz] Playwright: SOCKS5 ohne Auth → direkt an Chromium (kein Bridge).\n"
            )
            launch_kw["proxy"] = proxy
        else:
            launch_kw["proxy"] = proxy
    context = pw.chromium.launch_persistent_context(**launch_kw)
    stealth.apply_stealth_sync(context)
    _install_bandwidth_saver(context, save_bandwidth)
    page = context.pages[0] if context.pages else context.new_page()
    page.set_default_timeout(120_000)
    return context, page, stop_bridge


def setup_cloudflare_session(
    start_url: str,
    profile_dir: Path,
    proxy: dict[str, Any] | None = None,
    save_bandwidth: bool = True,
) -> int:
    """Open browser, load Sunbiz; user completes Cloudflare; Enter saves profile."""
    profile_dir = profile_dir.expanduser().resolve()
    pw = sync_playwright().start()
    context = None
    stop_bridge: Callable[[], None] = lambda: None
    try:
        context, page, stop_bridge = _open_persistent_context(
            pw, profile_dir, headed=True, proxy=proxy, save_bandwidth=save_bandwidth
        )
        print(f"Profilordner: {profile_dir}", flush=True)
        page.goto(start_url, wait_until="domcontentloaded", timeout=180_000)
        print(
            "\nBrowser ist offen. Bitte „Verifying you are human“ / Cloudflare abschließen, "
            "bis die Sunbiz-Suchliste sichtbar ist.\n"
            "Wenn fertig: hier im Terminal Enter drücken, um das Profil zu speichern und zu beenden.\n",
            flush=True,
        )
        if sys.stdin.isatty():
            try:
                input("Enter zum Beenden … ")
            except EOFError:
                print("(Warte 10 Minuten ohne Enter — dann Profil speichern.)")
                time.sleep(600)
        else:
            print(
                "(Kein interaktives Terminal — 10 Minuten Wartezeit, dann wird das Profil gespeichert.)"
            )
            time.sleep(600)
    finally:
        if context is not None:
            context.close()
        stop_bridge()
        pw.stop()
    print(f"Profil gespeichert unter: {profile_dir}", flush=True)
    return 0


def _is_active_status(s: str) -> bool:
    return re.sub(r"\s+", "", s).upper() == "ACTIVE"


def _wait_ready(page, timeout_ms: int = 120_000) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeout:
        pass
    # Entity list or detail
    for sel in (
        "text=Entity Name List",
        "text=Detail by Entity Name",
        "text=Event History",
        "table",
    ):
        try:
            page.wait_for_selector(sel, timeout=min(60_000, timeout_ms))
            return
        except PlaywrightTimeout:
            continue
    time.sleep(3)


def fetch_all_events(page, first_url: str | None, detail_fallback: dict) -> list[dict]:
    """Follow Events link chain (CurrentPage pagination if present)."""
    if first_url:
        url = first_url
    else:
        from urllib.parse import parse_qs, urlparse

        from sunbiz_parse import build_event_history_url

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
    max_pages = 200
    pages = 0
    while url and url not in seen_urls and pages < max_pages:
        pages += 1
        seen_urls.add(url)
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        _wait_ready(page, 90_000)
        html = page.content()
        rows, next_u = parse_event_history(html, page.url)
        all_rows.extend(rows)
        if next_u and next_u not in seen_urls:
            url = next_u
        else:
            break
    return all_rows


def run(
    start_url: str,
    out_path: Path,
    headed: bool,
    max_search_pages: int | None,
    max_entities: int | None,
    delay_s: float,
    profile_dir: Path,
    proxy: dict[str, Any] | None = None,
    save_bandwidth: bool = True,
) -> int:
    profile_dir = profile_dir.expanduser().resolve()
    pw = sync_playwright().start()
    all_flat: list[dict] = []
    all_officers: list[dict[str, Any]] = []
    all_events: list[dict[str, Any]] = []
    all_annual: list[dict[str, Any]] = []
    context = None
    stop_bridge: Callable[[], None] = lambda: None
    try:
        effective_max_search = max_search_pages
        if effective_max_search is None and max_entities is not None:
            effective_max_search = 40

        context, page, stop_bridge = _open_persistent_context(
            pw, profile_dir, headed=headed, proxy=proxy, save_bandwidth=save_bandwidth
        )
        search_url = start_url
        page_num = 0
        entity_count = 0

        while search_url:
            page_num += 1
            if effective_max_search is not None and page_num > effective_max_search:
                sys.stderr.write(
                    f"[sunbiz] Suchlisten-Limit ({effective_max_search} Seiten) — "
                    "--max-search-pages erhöhen.\n"
                )
                break

            page.goto(search_url, wait_until="domcontentloaded", timeout=180_000)
            _wait_ready(page, 120_000)
            if "Just a moment" in page.title() or "challenge" in (page.content()[:500] or "").lower():
                sys.stderr.write(
                    "Cloudflare challenge detected. Re-run with --headed and complete "
                    "verification in the browser window, or wait and retry.\n"
                )
                return 2

            search_page_url = page.url
            search_html = page.content()
            rows = parse_search_results(search_html, search_page_url)
            active_rows = [r for r in rows if _is_active_status(r.get("list_status", ""))]

            for r in active_rows:
                if max_entities is not None and entity_count >= max_entities:
                    search_url = ""
                    break
                detail_url = r["detail_url"]
                page.goto(detail_url, wait_until="domcontentloaded", timeout=120_000)
                _wait_ready(page, 90_000)
                detail = parse_detail_page(page.content(), page.url)
                keep, _reason = active_entity_consistent(r, detail)
                if not keep:
                    time.sleep(delay_s)
                    continue

                events = fetch_all_events(page, detail.get("events_first_url"), detail)
                flat = flatten_record(r, detail, events)
                all_flat.append(flat)
                all_officers.extend(build_personnel_rows(r, detail))
                all_events.extend(build_event_rows(r, detail, events))
                all_annual.extend(build_annual_report_rows(r, detail))
                entity_count += 1
                time.sleep(delay_s)

            if max_entities is not None and entity_count >= max_entities:
                break

            nxt = find_next_list_url(search_html, search_page_url)
            search_url = nxt or ""
            time.sleep(delay_s)

    finally:
        if context is not None:
            context.close()
        stop_bridge()
        pw.stop()

    if not all_flat:
        sys.stderr.write("No ACTIVE entities collected. Check filters or site availability.\n")
        return 1

    import pandas as pd

    df = pd.DataFrame(all_flat)
    out_path = out_path.expanduser()
    if out_path.suffix.lower() in (".xlsx", ".xls"):
        df.to_excel(out_path, index=False)
    else:
        df.to_csv(out_path, index=False)
    write_sidecar_csv_bundle(
        out_path.parent,
        out_path.stem,
        all_flat,
        all_officers,
        all_events,
        all_annual,
        live=False,
    )
    print(
        f"Wrote {len(df)} rows to {out_path}; sidecars: "
        f"{out_path.stem}_llc.csv, _officers.csv, _events.csv, _annual_reports.csv"
    )
    return 0


def main() -> None:
    # .env im gleichen Ordner wie dieses Skript; override=True: Werte aus .env überschreiben Shell
    env_path = _PROJECT_ROOT / ".env"
    load_dotenv(env_path, override=True)

    ap = argparse.ArgumentParser(description="Florida Sunbiz LLC crawler (ACTIVE only).")
    ap.add_argument(
        "--setup-cloudflare",
        action="store_true",
        help="Nur Browser öffnen, Sunbiz laden, du bestätigst CF, Enter = Profil speichern.",
    )
    ap.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_PROFILE_DIR,
        help=f"Persistenter Chromium-Profilordner (default: {DEFAULT_PROFILE_DIR}).",
    )
    ap.add_argument(
        "--start-url",
        default=DEFAULT_START,
        help="Search results entry URL (default: LLC Page1).",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("sunbiz_llc_active.xlsx"),
        help="Output .xlsx or .csv (default: sunbiz_llc_active.xlsx).",
    )
    ap.add_argument(
        "--headed",
        action="store_true",
        help="Browserfenster anzeigen (oft nötig bis CF im Profil gespeichert ist).",
    )
    ap.add_argument(
        "--max-search-pages",
        type=int,
        default=None,
        help="Stop after N search result pages (Next List). Default: unlimited.",
    )
    ap.add_argument(
        "--max-entities",
        type=int,
        default=None,
        help="Stop after N ACTIVE detail records (for testing).",
    )
    ap.add_argument(
        "--delay",
        type=float,
        default=0.8,
        help="Seconds between requests (politeness).",
    )
    ap.add_argument(
        "--no-proxy",
        action="store_true",
        help=f"Kein Proxy (ignoriert {ENV_PROXY} und .env).",
    )
    ap.add_argument(
        "--proxy",
        default=None,
        metavar="SPEC",
        help=f"Proxy: host:port:user:pass oder http://user:pass@host:port. "
        f"Sonst Umgebungsvariable {ENV_PROXY}.",
    )
    ap.add_argument(
        "--no-bandwidth-limit",
        action="store_true",
        help="Kein Blockieren von Bildern/CSS/Fonts (mehr Proxy-Traffic).",
    )
    ap.add_argument(
        "--skip-preflight",
        action="store_true",
        help="Keinen schnellen Proxy-Test vor dem Browser (Playwright kann dann lange hängen).",
    )
    ap.add_argument(
        "--preflight-timeout",
        type=float,
        default=8.0,
        metavar="S",
        help="Sekunden für den Proxy-Schnelltest (default: 8).",
    )
    args = ap.parse_args()

    proxy_raw = None if args.no_proxy else (args.proxy or os.environ.get(ENV_PROXY))
    proxy_cfg = None
    if args.no_proxy:
        sys.stderr.write("[sunbiz] Proxy: aus (--no-proxy)\n")
    elif proxy_raw:
        try:
            proxy_cfg = parse_proxy_config(proxy_raw)
            sys.stderr.write(
                f"[sunbiz] Proxy: aktiv {proxy_cfg['server']} "
                f"(Auth: {'ja' if proxy_cfg.get('username') else 'nein'})\n"
            )
        except ValueError as e:
            sys.stderr.write(f"Proxy: {e}\n")
            raise SystemExit(2)
    else:
        sys.stderr.write(
            f"[sunbiz] Proxy: keiner — in {env_path} {ENV_PROXY}=… setzen oder --proxy …\n"
        )

    if proxy_raw and not args.skip_preflight:
        preflight_proxy_check(proxy_raw, timeout=args.preflight_timeout)

    save_bw = not args.no_bandwidth_limit

    if args.setup_cloudflare:
        raise SystemExit(
            setup_cloudflare_session(
                args.start_url,
                args.profile_dir,
                proxy=proxy_cfg,
                save_bandwidth=save_bw,
            )
        )
    raise SystemExit(
        run(
            args.start_url,
            args.out,
            args.headed,
            args.max_search_pages,
            args.max_entities,
            args.delay,
            args.profile_dir,
            proxy=proxy_cfg,
            save_bandwidth=save_bw,
        )
    )


if __name__ == "__main__":
    main()
