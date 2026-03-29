#!/usr/bin/env python3
"""Kurztest: requests über SOCKS5 — IP-Check und Sunbiz."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
import requests

_ROOT = Path(__file__).resolve().parent
LIST_FILE = _ROOT / "free_socks_proxies.txt"


def _first_socks_from_list(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("socks"):
            return line
    raise SystemExit(f"Keine socks-Zeile in {path}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Proxy-URL-Test (requests + SOCKS).")
    ap.add_argument(
        "--free",
        action="store_true",
        help=f"Ersten Eintrag aus {LIST_FILE.name} nutzen (ohne Auth).",
    )
    ap.add_argument(
        "--proxy",
        metavar="URL",
        help="Ein SOCKS-URL (überschreibt --free und .env).",
    )
    ap.add_argument(
        "--insecure",
        action="store_true",
        help="TLS-Zertifikat nicht prüfen (bei öffentlichen Proxies oft nötig; unsicher).",
    )
    args = ap.parse_args()

    load_dotenv(_ROOT / ".env", override=True)

    if args.proxy:
        raw = args.proxy.strip()
    elif args.free:
        raw = _first_socks_from_list(LIST_FILE)
        print(f"[test] Nutze ersten Eintrag aus {LIST_FILE.name}:\n{raw}\n", flush=True)
    else:
        raw = (os.environ.get("SUNBIZ_PROXY") or "").strip()
        if not raw:
            print("SUNBIZ_PROXY in .env fehlt, oder --free / --proxy verwenden.", file=sys.stderr)
            sys.exit(2)

    if not raw.lower().startswith("socks"):
        print("Erwartet SOCKS-URL (socks5://… oder socks5h://…).", file=sys.stderr)
        sys.exit(2)

    proxies = {"http": raw, "https": raw}

    urls = [
        ("IP-Check (ipify)", "https://api.ipify.org?format=json"),
        ("Sunbiz Suche LLC Page1", "https://search.sunbiz.org/Inquiry/CorporationSearch/SearchResults/EntityName/LLC/Page1"),
    ]
    if "decodo" in raw.lower():
        urls.insert(
            1,
            ("Decodo IP-Check", "https://ip.decodo.com/json"),
        )

    verify_ssl = True
    if args.free or args.insecure:
        verify_ssl = False
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        print(
            "[test] verify=False (TLS nicht geprüft) — bei öffentlichen Proxies üblich, "
            "Sicherheitsrisiko.\n",
            flush=True,
        )

    for name, url in urls:
        print(f"\n=== {name} ===\n{url}\n")
        try:
            r = requests.get(url, proxies=proxies, timeout=45, verify=verify_ssl)
            print(f"status: {r.status_code}")
            body = r.text
            print(body[:2000] if len(body) > 2000 else body)
            if len(body) > 2000:
                print(f"... ({len(body)} Zeichen gesamt)")
        except requests.RequestException as e:
            print(f"FEHLER: {e!r}")


if __name__ == "__main__":
    main()
