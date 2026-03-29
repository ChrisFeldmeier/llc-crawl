"""HTML parsers for Florida Sunbiz (search.sunbiz.org)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup

BASE = "https://search.sunbiz.org"


def _norm(s: str | None) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", s).strip()


def _abs_url(href: str, page_url: str) -> str:
    return urljoin(BASE + "/", href) if href.startswith("/") else urljoin(page_url, href)


def parse_search_results(html: str, page_url: str) -> list[dict[str, str]]:
    """
    Parse Entity Name List table: Corporate Name | Document Number | Status.
    Skips cross-reference rows without a detail link.
    """
    soup = BeautifulSoup(html, "lxml")
    rows_out: list[dict[str, str]] = []
    for table in soup.find_all("table"):
        first_tr = table.find("tr")
        if not first_tr:
            continue
        headers = [_norm(c.get_text()) for c in first_tr.find_all(["th", "td"])]
        header_join = " ".join(headers)
        if "Corporate Name" not in header_join or "Status" not in header_join:
            continue
        for tr in table.find_all("tr")[1:]:
            cells = tr.find_all("td")
            if len(cells) < 3:
                continue
            link = cells[0].find("a", href=True)
            if not link:
                continue
            name = _norm(link.get_text())
            href = link["href"]
            doc = _norm(cells[1].get_text())
            status = _norm(cells[2].get_text())
            rows_out.append(
                {
                    "corporate_name": name,
                    "document_number": doc,
                    "list_status": status,
                    "detail_url": _abs_url(href, page_url),
                }
            )
    return rows_out


def _table_to_kv_rows(table) -> dict[str, str]:
    """Two-column tables: label | value."""
    out: dict[str, str] = {}
    for tr in table.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) == 2:
            k = _norm(cells[0].get_text())
            v = _norm(cells[1].get_text())
            if k and k not in out:
                out[k] = v
    return out


_FILING_KEYS = frozenset(
    {
        "Document Number",
        "FEI/EIN Number",
        "Status",
        "Date Filed",
        "Effective Date",
        "State",
        "Last Event",
        "Event Date Filed",
        "Event Effective Date",
    }
)

# Sunbiz zeigt den Rechtsform-Typ oft nicht als zweites <h2>, sondern als Fließtext /
# anderes Heading — daher zusätzlich Suche im Kopfbereich vor „Filing Information“.
# Längere Phrasen zuerst (Substring-Kollisionen vermeiden).
_ENTITY_TYPE_PHRASES: tuple[str, ...] = tuple(
    sorted(
        {
            "Florida Limited Liability Limited Partnership",
            "Foreign Limited Liability Limited Partnership",
            "Florida Limited Liability Company",
            "Foreign Limited Liability Company",
            "Domestic Limited Liability Company",
            "Florida Limited Partnership",
            "Foreign Limited Partnership",
            "Florida Profit Corporation",
            "Florida Nonprofit Corporation",
            "Foreign Profit Corporation",
            "Foreign Nonprofit Corporation",
            "Domestic Profit Corporation",
            "Domestic Nonprofit Corporation",
            "Foreign Corporation",
            "Domestic Corporation",
            "Trademark",
        },
        key=len,
        reverse=True,
    )
)

_SKIP_ENTITY_NAME_HEADINGS = frozenset(
    {
        "Document Number",
        "FEI/EIN Number",
        "Date Filed",
        "Effective Date",
        "State",
        "Status",
        "Last Event",
        "Event Date Filed",
        "Event Effective Date",
        "Principal Address",
        "Mailing Address",
        "Registered Agent Name & Address",
        "Registered Agent",
        "Annual Reports",
        "Document Images",
        "Officer/Director Details",
        "Authorized Person(s)",
        "Filing Information",
    }
)


def _looks_like_entity_type_line(s: str) -> bool:
    """
    Heuristik für eine Rechtsform-Zeile (nicht Firmenname/Adresse/Navigation).
    Erlaubt auch künftige oder seltene DOS-Formulierungen mit Florida/Foreign/Domestic.
    """
    s = _norm(s)
    if len(s) < 6 or len(s) > 180:
        return False
    sl = s.lower()
    if re.search(r"\bFL\s+\d{5}\b", s) or re.search(r",\s*[A-Z]{2}\s+\d{5}\b", s):
        return False
    if sl.startswith(
        (
            "previous on list",
            "next on list",
            "return to list",
            "search records",
            "search by entity name",
            "department of state",
        )
    ):
        return False
    # Typische DOS-/Sunbiz-Rechtsformen (Substring, nicht nur „LLC“ im Namen)
    if any(
        k in sl
        for k in (
            "limited liability company",
            "limited liability limited partnership",
            "limited partnership",
            "profit corporation",
            "nonprofit corporation",
            "foreign corporation",
            "domestic corporation",
            "cooperative",
            "co-operative",
        )
    ):
        return True
    if "trademark" in sl and len(s) < 40:
        return True
    # z. B. „Florida … Corporation/Partnership/…“ auch wenn nicht in der Phrasenliste
    if re.match(r"^(Florida|Foreign|Domestic)\s+[A-Za-z]", s, re.I) and not re.search(
        r"\d{3,}", s
    ):
        return True
    return False


def _fallback_entity_type_from_header_block(
    text: str, entity_name_hint: str
) -> str:
    """
    Wenn keine bekannte Phrase passt: erste sinnvolle Zeile zwischen
    „Detail by Entity Name“ und „Filing Information“ (exakt der Seiteninhalt).
    """
    m = re.search(
        r"Detail by Entity Name\s*(.*?)(?=Filing Information)",
        text,
        re.S | re.I,
    )
    if not m:
        return ""
    block = m.group(1)
    lines = [_norm(L) for L in block.splitlines() if _norm(L)]
    for line in lines:
        if entity_name_hint and line == entity_name_hint:
            continue
        if line in _SKIP_ENTITY_NAME_HEADINGS:
            continue
        if not _looks_like_entity_type_line(line):
            continue
        return line
    return ""


def _extract_entity_type_from_header_text(
    text: str, entity_name_hint: str = ""
) -> str:
    """
    Erster bekannter Rechtsform-Text im Seitenkopf (vor „Filing Information“),
    damit entity_type auch ohne zweites <h2> erkannt wird.
    Danach Fallback: tatsächliche Zeile auf der Detailseite, auch wenn nicht in der Liste.
    """
    m = re.search(r"Filing Information", text, re.I)
    chunk = text[: m.start()] if m else text[:8000]
    low = chunk.lower()
    for phrase in _ENTITY_TYPE_PHRASES:
        if phrase.lower() in low:
            return phrase
    return _fallback_entity_type_from_header_block(text, entity_name_hint)


def _pick_entity_name_from_headings(
    candidates: list[str], entity_type: str
) -> str:
    """Corporate Name: nicht Footer, nicht Tabellen-Überschriften, nicht = entity_type."""
    for cand in candidates:
        if not cand or len(cand) < 2:
            continue
        if entity_type and cand == entity_type:
            continue
        if "Florida Department" in cand:
            continue
        if cand in _SKIP_ENTITY_NAME_HEADINGS:
            continue
        return cand
    return ""


def _merge_all_filing_kv(soup: BeautifulSoup) -> dict[str, str]:
    """
    Sunbiz nutzt mehrere Tabellen / leicht abweichende Spaltennamen — alle
    relevanten Key/Value-Paare zusammenführen (letzte nicht-leere gewinnt).
    """
    merged: dict[str, str] = {}
    for table in soup.find_all("table"):
        kv = _table_to_kv_rows(table)
        if not kv:
            continue
        keys = set(kv.keys())
        if "Report Year" in keys:
            continue
        if keys & _FILING_KEYS:
            for k, v in kv.items():
                if v or k not in merged:
                    merged[k] = v
            continue
        # Heuristik: kleine Tabelle mit typischen Bezeichnern
        if len(kv) >= 2 and any(
            any(x in k.lower() for x in ("document", "filed", "fei", "ein", "status", "effective"))
            for k in keys
        ):
            for k, v in kv.items():
                if v or k not in merged:
                    merged[k] = v
    return merged


def _parse_filing_kv_blob(text: str) -> dict[str, str]:
    """
    Viele Sunbiz-Seiten liefern Filing Information als eine zusammenhängende Zeile
    (Label und Wert oft ohne Leerzeichen dazwischen) — nicht als Zwei-Spalten-Tabelle.
    """
    m = re.search(
        r"Filing Information\s*(.*?)(?=Principal Address|Mailing Address|Registered Agent Name|Officer/Director|Authorized Person|Annual Reports|Document Images|\Z)",
        text,
        re.S | re.I,
    )
    if not m:
        return {}
    chunk = _norm(m.group(1).replace("\n", " "))
    out: dict[str, str] = {}
    for pat, key in (
        (r"Document Number\s*([A-Z0-9]+)\b", "Document Number"),
        (r"FEI/EIN Number\s*([\d\-]+)", "FEI/EIN Number"),
        (r"Date Filed\s*([\d/]+)", "Date Filed"),
        (r"Effective Date\s*([\d/]+)", "Effective Date"),
        (r"State\s*([A-Z]{2})\b", "State"),
        (r"Last Event\s*([A-Za-z0-9\s,/&.$'\-]+?)(?=\s*Event Date Filed\b)", "Last Event"),
        (r"Event Date Filed\s*([\d/]+)", "Event Date Filed"),
        (r"Event Effective Date\s*([\d/]+)", "Event Effective Date"),
    ):
        mm = re.search(pat, chunk, re.I)
        if mm:
            val = _norm(mm.group(1))
            if val:
                out[key] = val
    ms = re.search(r"Status\s*([A-Z][A-Za-z\s/.-]+?)(?=\s*Last Event\b)", chunk, re.I)
    if ms:
        out["Status"] = _norm(ms.group(1))
    elif not out.get("Status"):
        ms2 = re.search(
            r"Status\s*(ACTIVE|INACTIVE|DISSOLVED|MERGED|CONVERTED|CONVERTED OUT|REVOKED|CANCELLED|WITHDRAWN)\b",
            chunk,
            re.I,
        )
        if ms2:
            out["Status"] = ms2.group(1).upper()
    return out


def _strip_trailing_section_junk(s: str, markers: tuple[str, ...]) -> str:
    """Schneidet ab, wenn spätere Seitenabschnitte in den Text geraten sind."""
    if not s:
        return s
    low = s
    cut = len(s)
    for m in markers:
        idx = low.find(m)
        if idx != -1 and idx < cut:
            cut = idx
    return _norm(s[:cut]) if cut < len(s) else _norm(s)


def _document_number_from_aggregate_id(agg_id: str) -> str:
    """
    aggregateId z. B. flal-l05000097869-<uuid>, domp-k43711-<uuid>, domp-017109-<uuid>
    → zweites Pfadsegment (alte reine Nummern wie 017109 eingeschlossen).
    """
    if not agg_id:
        return ""
    parts = agg_id.strip().split("-")
    if len(parts) < 2:
        return ""
    seg = parts[1]
    if re.match(r"^[a-z]\d", seg, re.I):
        return seg.upper()
    if seg.isdigit() or re.match(r"^[a-z0-9]+$", seg, re.I):
        return seg.upper() if seg[0].isalpha() else seg
    return ""


def _document_number_from_events_url(url: str | None) -> str:
    """EventHistory-Links enthalten entityId (= Document Number)."""
    if not url:
        return ""
    q = parse_qs(urlparse(url).query)
    return (q.get("entityId") or [""])[0].strip()


def _parse_officer_blocks(soup: BeautifulSoup) -> list[dict[str, str]]:
    """Officer/Director section from page text."""
    officers: list[dict[str, str]] = []
    text = soup.get_text("\n", strip=True)
    block = re.search(
        r"Officer/Director(?:\s+Detail)?.*?(?=Annual Reports|Document Images|\Z)",
        text,
        re.S | re.I,
    )
    if not block:
        return officers
    chunk = block.group(0)
    for m in re.finditer(
        r"Title\s+([^\n]+)\s*\n\s*([^\n]+)(?:\s*\n((?:[^\n]+\n?)+?))?(?=\n\s*Title\s+|\Z)",
        chunk,
        re.I | re.S,
    ):
        title = _norm(m.group(1))
        name = _norm(m.group(2))
        addr = _norm(m.group(3)) if m.lastindex and m.group(3) else ""
        if title or name:
            officers.append({"title": title, "name": name, "address": addr})
    return officers


def _parse_authorized_persons(soup: BeautifulSoup) -> list[dict[str, str]]:
    """LLC: Authorized Person(s) Detail — gleiche Title/Name/Address-Struktur wie Officers."""
    text = soup.get_text("\n", strip=True)
    block = re.search(
        r"Authorized Person\(s\) Detail.*?(?=Annual Reports|Document Images|Officer/Director|\Z)",
        text,
        re.S | re.I,
    )
    if not block:
        return []
    chunk = block.group(0)
    persons: list[dict[str, str]] = []
    for m in re.finditer(
        r"Title\s+([^\n]+)\s*\n\s*([^\n]+)(?:\s*\n((?:[^\n]+\n?)+?))?(?=\n\s*Title\s+|\Z)",
        chunk,
        re.I | re.S,
    ):
        title = _norm(m.group(1))
        name = _norm(m.group(2))
        addr = _norm(m.group(3)) if m.lastindex and m.group(3) else ""
        if title or name:
            persons.append({"title": title, "name": name, "address": addr})
    return persons


_ANNUAL_DOC_LABEL = re.compile(
    r"ANNUAL\s+REPORT|AMENDED\s+ANNUAL|DOM/FOR\s+AR|Dom/For\s+AR",
    re.I,
)


def _is_annual_report_document_label(label: str) -> bool:
    return bool(label and _ANNUAL_DOC_LABEL.search(label))


def _parse_document_images_section(soup: BeautifulSoup, page_url: str) -> list[dict[str, str]]:
    """
    Document Images: erste Spalte pro Zeile mit GetDocument / ConvertTiffToPDF
    (laut Sunbiz-Layout; Duplikat-Spalte „View PDF“ wird ignoriert).
    """
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for h in soup.find_all(["h2", "h3", "h4"]):
        if "document images" not in _norm(h.get_text()).lower():
            continue
        tbl = h.find_next("table")
        if not tbl:
            continue
        for tr in tbl.find_all("tr"):
            td0 = tr.find("td")
            if not td0:
                continue
            link_a = td0.find(
                "a", href=re.compile(r"GetDocument|ConvertTiffToPDF", re.I)
            )
            if not link_a:
                continue
            href = (link_a.get("href") or "").strip()
            if not href:
                continue
            pdf_url = _abs_url(href, page_url)
            if pdf_url in seen:
                continue
            seen.add(pdf_url)
            rows.append({"label": _norm(link_a.get_text()), "pdf_url": pdf_url})
        break
    return rows


def _fallback_document_images(soup: BeautifulSoup, page_url: str) -> list[dict[str, str]]:
    """Ältere Layouts ohne klare Document-Images-Tabelle."""
    out: list[dict[str, str]] = []
    for a in soup.select('a[href*="GetDocument"], a[href*="ConvertTiffToPDF"]'):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        label = _norm(a.get_text())
        if "View image in PDF" in label and "GetDocument" not in href:
            continue
        out.append({"label": label or "document", "pdf_url": _abs_url(href, page_url)})
    seen: set[str] = set()
    deduped: list[dict[str, str]] = []
    for d in out:
        u = d["pdf_url"]
        if u not in seen:
            seen.add(u)
            deduped.append(d)
    return deduped


def parse_detail_page(html: str, page_url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    out: dict[str, Any] = {
        "detail_url": page_url,
        "entity_name": "",
        "entity_type": "",
        "filing_kv": {},
        "principal_address": "",
        "principal_address_changed": "",
        "mailing_address": "",
        "mailing_address_changed": "",
        "registered_agent": "",
        "officers": [],
        "authorized_persons": [],
        "annual_reports": [],
        "annual_report_links": [],
        "document_images": [],
        "raw_sections": {},
    }

    head_text = soup.get_text("\n", strip=True)
    h2_candidates: list[str] = []
    for h in soup.find_all("h2"):
        t = _norm(h.get_text())
        if not t or t == "Detail by Entity Name":
            continue
        if "Florida Department" in t:
            continue
        if t == "Filing Information":
            continue
        h2_candidates.append(t)

    provisional_name = ""
    if len(h2_candidates) >= 2:
        provisional_name = h2_candidates[1]
    elif len(h2_candidates) == 1:
        provisional_name = h2_candidates[0]

    et_from_text = _extract_entity_type_from_header_text(head_text, provisional_name)
    if et_from_text:
        out["entity_type"] = et_from_text
        out["entity_name"] = _pick_entity_name_from_headings(
            h2_candidates, et_from_text
        )
    elif len(h2_candidates) >= 2:
        out["entity_type"] = h2_candidates[0]
        out["entity_name"] = h2_candidates[1]
    elif len(h2_candidates) == 1:
        out["entity_name"] = h2_candidates[0]

    if not out["entity_name"]:
        for h in soup.find_all(["h3", "h1"]):
            t = _norm(h.get_text())
            if not t or t == "Detail by Entity Name":
                continue
            if "Florida Department" in t:
                continue
            if out.get("entity_type") and t == out["entity_type"]:
                continue
            if t in _SKIP_ENTITY_NAME_HEADINGS:
                continue
            out["entity_name"] = t
            break

    # Filing Information: first main two-col table after name
    out["filing_kv"] = _merge_all_filing_kv(soup)

    # dl/dt/dd (manche Sunbiz-Layouts)
    for dl in soup.find_all("dl"):
        for dt, dd in zip(dl.find_all("dt"), dl.find_all("dd")):
            k = _norm(dt.get_text())
            v = _norm(dd.get_text())
            if k and k in _FILING_KEYS | {"Document Number", "Status"}:
                if v or k not in out["filing_kv"]:
                    out["filing_kv"][k] = v

    # Addresses — labeled paragraphs / tables
    text = soup.get_text("\n", strip=True)

    for k, v in _parse_filing_kv_blob(text).items():
        if not v:
            continue
        if k not in out["filing_kv"] or not (out["filing_kv"].get(k) or "").strip():
            out["filing_kv"][k] = v

    # Fallback: Status steht manchmal nicht in der erkannten Tabelle (Layout/API-Änderung)
    if not (out["filing_kv"].get("Status") or "").strip():
        for pat in (
            r"\bStatus\s*([A-Z][A-Za-z\s/.-]{1,48}?)(?=\s*(?:FEI|EIN|Date\s*Filed|Effective|State|Last\s*Event|Principal|Mailing|Registered)\b)",
            r"Status\s*\n\s*([^\n]+)",
        ):
            m = re.search(pat, text, re.I | re.M)
            if m:
                cand = _norm(m.group(1))
                if cand and len(cand) < 60:
                    out["filing_kv"]["Status"] = cand
                    break
    pa = re.search(
        r"Principal Address\s*(.*?)\s*Changed:\s*([\d/]+)",
        text,
        re.S | re.I,
    )
    if pa:
        raw_p = pa.group(1)
        out["principal_address"] = _strip_trailing_section_junk(
            raw_p,
            ("Mailing Address", "Registered Agent", "Authorized Person(s)"),
        )
        out["principal_address_changed"] = pa.group(2)
    ma = re.search(
        r"Mailing Address\s*(.*?)\s*Changed:\s*([\d/]+)",
        text,
        re.S | re.I,
    )
    if ma:
        raw_m = ma.group(1)
        out["mailing_address"] = _strip_trailing_section_junk(
            raw_m,
            ("Registered Agent", "Authorized Person(s)", "Officer/Director"),
        )
        out["mailing_address_changed"] = ma.group(2)

    ra = re.search(
        r"Registered Agent Name & Address\s*(.*?)(?=Officer/Director|Annual Reports|Authorized Person\(s\)|\Z)",
        text,
        re.S | re.I,
    )
    if ra:
        out["registered_agent"] = _strip_trailing_section_junk(
            ra.group(1),
            ("Name Changed:", "Address Changed:", "Authorized Person"),
        )

    # Annual Reports table (Header oft th, manchmal erste Zeile nur td)
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        header_cells = rows[0].find_all(["th", "td"])
        row0 = " ".join(_norm(x.get_text()) for x in header_cells)
        if "Report Year" in row0 and "Filed Date" in row0:
            for tr in rows[1:]:
                tds = tr.find_all("td")
                if len(tds) >= 2:
                    out["annual_reports"].append(
                        {
                            "report_year": _norm(tds[0].get_text()),
                            "filed_date": _norm(tds[1].get_text()),
                        }
                    )

    # Document Images: Tabelle unter Überschrift (alle PDFs inkl. Annual Reports)
    table_docs = _parse_document_images_section(soup, page_url)
    if table_docs:
        out["document_images"] = table_docs
    else:
        out["document_images"] = _fallback_document_images(soup, page_url)
        seen_u = {d["pdf_url"] for d in out["document_images"]}
        for a in soup.find_all("a", href=True):
            if "View image in PDF" not in _norm(a.get_text()):
                continue
            href = a.get("href") or ""
            if not href:
                continue
            pdf_url = _abs_url(href, page_url)
            if pdf_url in seen_u:
                continue
            prev = a.find_previous(string=re.compile(r"\d{2}/\d{2}/\d{4}"))
            lbl = _norm(prev) if prev else "document"
            seen_u.add(pdf_url)
            out["document_images"].append({"label": lbl, "pdf_url": pdf_url})

    out["annual_report_links"] = [
        r for r in out["document_images"] if _is_annual_report_document_label(r["label"])
    ]

    for ar in out["annual_reports"]:
        fd = ar.get("filed_date", "")
        ar["pdf_url"] = ""
        ar["document_label"] = ""
        for link in out["annual_report_links"]:
            if fd and fd in link["label"]:
                ar["pdf_url"] = link["pdf_url"]
                ar["document_label"] = link["label"]
                break

    out["officers"] = _parse_officer_blocks(soup)
    out["authorized_persons"] = _parse_authorized_persons(soup)

    q = parse_qs(urlparse(page_url).query)
    out["aggregate_id"] = (q.get("aggregateId") or [""])[0]
    # entityId in der URL ist oft = Document Number (ohne führende Leerzeichen)
    _eid = (q.get("entityId") or [""])[0].strip()
    if _eid and not out["filing_kv"].get("Document Number"):
        out["filing_kv"]["Document Number"] = _eid
    if not out["filing_kv"].get("Document Number"):
        _dn = _document_number_from_aggregate_id(out["aggregate_id"])
        if _dn:
            out["filing_kv"]["Document Number"] = _dn

    for a in soup.find_all("a", href=True):
        if _norm(a.get_text()) == "Events":
            out["events_first_url"] = _abs_url(a["href"], page_url)
            break
    else:
        out["events_first_url"] = None

    if not out["filing_kv"].get("Document Number") and out.get("events_first_url"):
        _ev = _document_number_from_events_url(out["events_first_url"])
        if _ev:
            out["filing_kv"]["Document Number"] = _ev

    return out


def parse_event_history(html: str, page_url: str) -> tuple[list[dict[str, str]], str | None]:
    """
    Returns (events, next_page_url or None).
    """
    soup = BeautifulSoup(html, "lxml")
    events: list[dict[str, str]] = []
    for table in soup.find_all("table"):
        ths = [_norm(x.get_text()) for x in table.find_all("th")]
        row0 = " ".join(ths)
        if "Event Type" in row0 and "Description" in row0:
            for tr in table.find_all("tr")[1:]:
                tds = tr.find_all("td")
                if len(tds) >= 4:
                    events.append(
                        {
                            "event_type": _norm(tds[0].get_text()),
                            "filed_date": _norm(tds[1].get_text()),
                            "effective_date": _norm(tds[2].get_text()),
                            "description": _norm(tds[3].get_text()),
                        }
                    )
                elif len(tds) == 3:
                    events.append(
                        {
                            "event_type": _norm(tds[0].get_text()),
                            "filed_date": _norm(tds[1].get_text()),
                            "effective_date": "",
                            "description": _norm(tds[2].get_text()),
                        }
                    )

    next_href = None
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        label = _norm(a.get_text()).lower()
        if "EventHistory" in href and "CurrentPage" in href:
            if label in ("next", ">", "»") or "next" in label:
                next_href = _abs_url(href, page_url)
                break
    return events, next_href


def build_event_history_url(
    aggregate_id: str,
    entity_id: str,
    search_term: str,
    search_name_order: str,
    list_name_order: str,
    current_page: int = 0,
) -> str:
    params = [
        ("aggregateId", aggregate_id),
        ("entityId", entity_id),
        ("CurrentPage", str(current_page)),
        ("SearchTerm", search_term),
        ("InquiryType", "EntityName"),
        ("inquiryDirectionType", "CurrentList"),
        ("SearchNameOrder", search_name_order),
        ("ListNameOrder", list_name_order),
    ]
    qs = urlencode(params)
    return f"{BASE}/Inquiry/CorporationSearch/EventHistory?{qs}"


def active_entity_consistent(
    list_row: dict, detail: dict[str, Any]
) -> tuple[bool, str]:
    """
    Suchliste ist auf ACTIVE gefiltert. Wenn die Detailseite keinen Status liefert
    (häufig bei Sunbiz), gilt die Zeile trotzdem als ACTIVE. Nur ein ausdrücklich
    abweichender Detail-Status führt zum Verwerfen.
    """
    _ = list_row  # reserviert für spätere Kreuzprüfung
    st = (detail.get("filing_kv") or {}).get("Status", "")
    compact = re.sub(r"\s+", "", st or "").upper()
    if st:
        if compact == "ACTIVE":
            return True, "Detail ACTIVE"
        return False, f"Detail-Status nicht ACTIVE: {st!r}"
    return True, "Detail-Status leer — vertraue Suchliste (ACTIVE)"


def company_name(list_row: dict, detail: dict[str, Any]) -> str:
    """Einheitlicher Anzeigename für Joins zwischen CSVs."""
    return (
        (detail.get("entity_name") or "").strip()
        or (list_row.get("corporate_name") or "").strip()
    )


def resolve_document_number(list_row: dict, detail: dict[str, Any]) -> str:
    fk = detail.get("filing_kv") or {}
    return (
        (fk.get("Document Number") or "").strip()
        or (list_row.get("document_number") or "").strip()
        or _document_number_from_events_url(detail.get("events_first_url"))
        or _document_number_from_aggregate_id(detail.get("aggregate_id") or "")
    )


def flatten_record(
    list_row: dict,
    detail: dict[str, Any],
    events: list[dict[str, str]],
) -> dict[str, Any]:
    """One flat dict for CSV/Excel."""
    fk = detail.get("filing_kv") or {}
    doc_from_list = (list_row.get("document_number") or "").strip()
    doc_from_detail = (fk.get("Document Number") or "").strip()
    doc_from_events = _document_number_from_events_url(detail.get("events_first_url"))
    doc_from_agg = _document_number_from_aggregate_id(detail.get("aggregate_id") or "")
    doc_final = (
        doc_from_detail
        or doc_from_list
        or doc_from_events
        or doc_from_agg
    )
    ent_name = company_name(list_row, detail)
    officers = detail.get("officers") or []
    auth = detail.get("authorized_persons") or []
    docs = detail.get("document_images") or []
    reports = detail.get("annual_reports") or []
    ar_links = detail.get("annual_report_links") or []
    row: dict[str, Any] = {
        "company_name": ent_name,
        "corporate_name_list": list_row.get("corporate_name"),
        "list_status": list_row.get("list_status"),
        "detail_url": detail.get("detail_url"),
        "events_first_url": detail.get("events_first_url"),
        "entity_name": ent_name,
        "entity_type": detail.get("entity_type"),
        "aggregate_id": detail.get("aggregate_id", ""),
        "document_number": doc_final,
        "document_number_search": doc_from_list,
        "document_number_detail": doc_from_detail,
        "document_number_events": doc_from_events,
        "document_number_aggregate": doc_from_agg,
        "fei_ein": fk.get("FEI/EIN Number", ""),
        "date_filed": fk.get("Date Filed", ""),
        "effective_date": fk.get("Effective Date", ""),
        "state": fk.get("State", ""),
        "status_detail": fk.get("Status", ""),
        "last_event": fk.get("Last Event", ""),
        "event_date_filed": fk.get("Event Date Filed", ""),
        "event_effective_date": fk.get("Event Effective Date", ""),
        "principal_address": detail.get("principal_address", ""),
        "principal_address_changed": detail.get("principal_address_changed", ""),
        "mailing_address": detail.get("mailing_address", ""),
        "mailing_address_changed": detail.get("mailing_address_changed", ""),
        "registered_agent": detail.get("registered_agent", ""),
        "officers_count": len(officers),
        "authorized_persons_count": len(auth),
        "annual_reports_count": len(reports),
        "annual_report_links_count": len(ar_links),
        "document_pdf_links_count": len(docs),
        "events_count": len(events),
        "filing_kv_json": json.dumps(fk, ensure_ascii=False),
        "officers_json": json.dumps(officers, ensure_ascii=False),
        "authorized_persons_json": json.dumps(auth, ensure_ascii=False),
        "annual_reports_json": json.dumps(reports, ensure_ascii=False),
        "annual_report_links_json": json.dumps(ar_links, ensure_ascii=False),
        "document_images_json": json.dumps(docs, ensure_ascii=False),
        "events_json": json.dumps(events, ensure_ascii=False),
    }
    return row


def flatten_llc_row(flat: dict[str, Any]) -> dict[str, Any]:
    """Eine Zeile für die schlanke LLC-CSV ohne eingebettete JSON-Arrays."""
    drop = {
        "officers_json",
        "authorized_persons_json",
        "events_json",
        "annual_reports_json",
        "document_images_json",
        "annual_report_links_json",
    }
    return {k: v for k, v in flat.items() if k not in drop}


def build_personnel_rows(
    list_row: dict,
    detail: dict[str, Any],
) -> list[dict[str, Any]]:
    """Officers + Authorized Persons (ein Sheet) mit company_name."""
    company = company_name(list_row, detail)
    doc = resolve_document_number(list_row, detail)
    agg = detail.get("aggregate_id", "")
    detail_url = detail.get("detail_url", "")
    rows: list[dict[str, Any]] = []
    for i, o in enumerate(detail.get("officers") or []):
        rows.append(
            {
                "company_name": company,
                "document_number": doc,
                "aggregate_id": agg,
                "person_kind": "officer_director",
                "row_index": i + 1,
                "title": o.get("title", ""),
                "name": o.get("name", ""),
                "address": o.get("address", ""),
                "detail_url": detail_url,
            }
        )
    for i, o in enumerate(detail.get("authorized_persons") or []):
        rows.append(
            {
                "company_name": company,
                "document_number": doc,
                "aggregate_id": agg,
                "person_kind": "authorized_person",
                "row_index": i + 1,
                "title": o.get("title", ""),
                "name": o.get("name", ""),
                "address": o.get("address", ""),
                "detail_url": detail_url,
            }
        )
    return rows


def _year_from_label(label: str) -> str:
    m = re.search(r"\b(19\d{2}|20\d{2})\b", label or "")
    return m.group(1) if m else ""


def build_annual_report_rows(
    list_row: dict,
    detail: dict[str, Any],
) -> list[dict[str, Any]]:
    """Eine Zeile pro Annual-Report-PDF (inkl. Dom/For AR, Amended)."""
    company = company_name(list_row, detail)
    doc = resolve_document_number(list_row, detail)
    agg = detail.get("aggregate_id", "")
    detail_url = detail.get("detail_url", "")
    rows: list[dict[str, Any]] = []
    for i, link in enumerate(detail.get("annual_report_links") or []):
        lbl = link.get("label", "")
        pdf_url = link.get("pdf_url", "")
        row: dict[str, Any] = {
            "company_name": company,
            "document_number": doc,
            "aggregate_id": agg,
            "detail_url": detail_url,
            "annual_index": i + 1,
            "document_label": lbl,
            "pdf_url": pdf_url,
            "year_in_label": _year_from_label(lbl),
            "report_year_from_table": "",
            "filed_date_from_table": "",
        }
        fd = ""
        for ar in detail.get("annual_reports") or []:
            fd = ar.get("filed_date", "")
            if fd and fd in lbl:
                row["report_year_from_table"] = ar.get("report_year", "")
                row["filed_date_from_table"] = fd
                break
        rows.append(row)
    return rows


def build_event_rows(
    list_row: dict,
    detail: dict[str, Any],
    events: list[dict[str, str]],
) -> list[dict[str, Any]]:
    company = company_name(list_row, detail)
    doc = resolve_document_number(list_row, detail)
    agg = detail.get("aggregate_id", "")
    detail_url = detail.get("detail_url", "")
    events_url = detail.get("events_first_url") or ""
    rows: list[dict[str, Any]] = []
    for i, ev in enumerate(events):
        rows.append(
            {
                "company_name": company,
                "document_number": doc,
                "aggregate_id": agg,
                "detail_url": detail_url,
                "events_first_url": events_url,
                "event_index": i + 1,
                "event_type": ev.get("event_type", ""),
                "filed_date": ev.get("filed_date", ""),
                "effective_date": ev.get("effective_date", ""),
                "description": ev.get("description", ""),
            }
        )
    return rows


PERSONNEL_EXPORT_COLUMNS = [
    "company_name",
    "document_number",
    "aggregate_id",
    "person_kind",
    "row_index",
    "title",
    "name",
    "address",
    "detail_url",
]
EVENT_EXPORT_COLUMNS = [
    "company_name",
    "document_number",
    "aggregate_id",
    "detail_url",
    "events_first_url",
    "event_index",
    "event_type",
    "filed_date",
    "effective_date",
    "description",
]
ANNUAL_EXPORT_COLUMNS = [
    "company_name",
    "document_number",
    "aggregate_id",
    "detail_url",
    "annual_index",
    "document_label",
    "pdf_url",
    "year_in_label",
    "report_year_from_table",
    "filed_date_from_table",
]


def write_sidecar_csv_bundle(
    parent: Path | str,
    stem: str,
    all_flat: list[dict[str, Any]],
    all_officers: list[dict[str, Any]],
    all_events: list[dict[str, Any]],
    all_annual: list[dict[str, Any]],
    *,
    live: bool = False,
) -> None:
    """
    Schreibt LLC-schmal, Officers, Events, Annual-Reports.
    live=True → Dateinamen *_{llc_,officers_,events_,annual_reports_}live.csv
    """
    import pandas as pd

    parent = Path(parent).expanduser()
    sfx = "_live" if live else ""

    pd.DataFrame([flatten_llc_row(r) for r in all_flat]).to_csv(
        parent / f"{stem}_llc{sfx}.csv", index=False
    )
    df_off = (
        pd.DataFrame(all_officers)
        if all_officers
        else pd.DataFrame(columns=PERSONNEL_EXPORT_COLUMNS)
    )
    df_off.to_csv(parent / f"{stem}_officers{sfx}.csv", index=False)

    df_ev = (
        pd.DataFrame(all_events)
        if all_events
        else pd.DataFrame(columns=EVENT_EXPORT_COLUMNS)
    )
    df_ev.to_csv(parent / f"{stem}_events{sfx}.csv", index=False)

    df_ar = (
        pd.DataFrame(all_annual)
        if all_annual
        else pd.DataFrame(columns=ANNUAL_EXPORT_COLUMNS)
    )
    df_ar.to_csv(parent / f"{stem}_annual_reports{sfx}.csv", index=False)


def find_next_list_url(html: str, page_url: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    for a in soup.find_all("a", href=True):
        if _norm(a.get_text()) == "Next List":
            return _abs_url(a["href"], page_url)
    return None
