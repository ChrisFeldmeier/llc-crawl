# llcpy — Florida Sunbiz Crawler (Botasaurus)

Crawler für [search.sunbiz.org](https://search.sunbiz.org) (Florida Division of Corporations): durchsucht die **Entity-Name-Suchliste**, öffnet **Detailseiten** für Treffer mit Status **ACTIVE**, lädt optional die **Event-Historie** und schreibt strukturierte Ausgaben (Excel/CSV/JSONL).

**Einstieg:** `sunbiz_crawler_bota.py` (Chrome über [Botasaurus](https://github.com/omkarcloud/botasaurus), geeignet für **Cloudflare**).

---

## Voraussetzungen

- Python 3.10+ (empfohlen)
- Abhängigkeiten:

```bash
pip install -r requirements.txt
```

Wichtige Pakete: `botasaurus`, `beautifulsoup4`, `lxml`, `pandas`, `openpyxl`.

---

## Schnellstart

```bash
# Optional: einmalig Session/Cloudflare im sichtbaren Browser „warm“ machen
python3 sunbiz_crawler_bota.py --setup-cloudflare

# Kleiner Test: eine ACTIVE-Entity, Ausgabe mit festem Dateistamm
python3 sunbiz_crawler_bota.py --max-entities 1 --out sunbiz_llc_active.xlsx
```

Standard ist **sichtbares Browserfenster** (weniger Cloudflare-Probleme als `--headless`).

---

## Aufruf & wichtige Optionen

| Option | Bedeutung |
| --- | --- |
| `--out PATH` | Hauptdatei (`.xlsx` oder `.csv`). **Dateiname ohne Endung** = Präfix für alle Sidecars und `*_live*`. Default: `sunbiz_llc_active.xlsx`. Für Wiederholungen und `--resume` **immer dieselbe** Datei verwenden. |
| `--start-url URL` | Start-URL der Suchergebnisse. Default: LLC-Suche, Seite 1 (`…/EntityName/LLC/Page1`). |
| `--max-entities N` | Nach **N** verarbeiteten ACTIVE-Entities stoppen (`None` = kein Limit). |
| `--max-search-pages N` | Max. Seiten der **Suchliste** („Next List“). Wenn gesetzt und `--max-entities` gesetzt ist, sonst intern oft **40** als Sicherheitslimit — für große Läufe **explizit erhöhen** (z. B. 500). |
| `--max-event-pages N` | Event-Historie pro Firma: max. **N** Seiten (Default **50**; `0` = bis **200**). |
| `--delay SEK` | Pause zwischen Schritten (Default **0.8**). |
| `--proxy URL` | Optional **HTTP**-Proxy, z. B. `http://user:pass@host:port` (**kein** SOCKS in diesem Skript). |
| `--no-incremental` | Keine Zwischenstandsdateien `*_live*` nach jeder Entity. |
| `--resume` | Vorhandene `{stem}_live.jsonl` oder `{stem}_live.csv` einlesen; fertige `aggregate_id` **überspringen** und anhängen (gleiches `--out`, gleiche `--start-url`). |
| `--log-file PATH` | Log zusätzlich in Datei (append). |
| `--profile NAME` | Botasaurus-Profilname (Default `sunbiz`), Cookies/Session. |
| `--headless` | Headless-Chrome (höheres CF-Risiko). |

Vollständige Liste: `python3 sunbiz_crawler_bota.py --help`.

### Beispiel: viele Entities

```bash
python3 sunbiz_crawler_bota.py \
  --out sunbiz_llc_active.xlsx \
  --max-entities 1000 \
  --max-search-pages 500 \
  --log-file sunbiz_llc_active_run.log
```

Nach Abbruch mit demselben `--out` und `--resume` weitermachen.

### Cloudflare

- Erste Navigation nutzt u. a. Google-Referer und `bypass_cloudflare` (siehe Code-Kommentare in `sunbiz_crawler_bota.py`).
- Bei hartnäckigen Challenges: `--setup-cloudflare` ausführen, Seite manuell freigeben, **Enter** — Profil bleibt gespeichert.

---

## Ausgabedateien (`{stem}` = Dateiname von `--out` ohne Endung)

**Inkrementell** (Default): nach jeder vollständigen Entity aktualisiert:

| Datei | Inhalt |
| --- | --- |
| `{stem}_live.jsonl` | Eine JSON-Zeile pro Entity (alle Felder) |
| `{stem}_live.csv` | Breite Tabelle |
| `{stem}_live.xlsx` | Wie `_live.csv` |
| `{stem}_llc_live.csv` | Schlanke LLC-/Detail-Spalten (ohne große JSON-Arrays) |
| `{stem}_officers_live.csv` | Officers & Authorized Persons |
| `{stem}_events_live.csv` | Event-Historie |
| `{stem}_annual_reports_live.csv` | Annual-Report-PDFs (Labels + URLs) |

**Am Laufende:** finale `{stem}.xlsx`/`.csv` plus Sidecars **ohne** `_live`:

- `{stem}_llc.csv`, `{stem}_officers.csv`, `{stem}_events.csv`, `{stem}_annual_reports.csv`

**Join:** über **`company_name`** und **`document_number`** / **`aggregate_id`**.

---

## Extrahierte Felder (Kurz)

Parsing und Normalisierung liegen in `sunbiz_parse.py` (u. a. Filing Info, FEI/EIN, Adressen, Registered Agent, `entity_type`, Document Images, Annual Reports, Events).

---

## Repository-Übersicht

| Datei | Rolle |
| --- | --- |
| **`sunbiz_crawler_bota.py`** | **Haupt-Crawler** (Botasaurus): CLI, Navigation, inkrementelles Schreiben, `--resume`. |
| **`sunbiz_parse.py`** | **Pflicht:** HTML-Parser, Tabellen/KV, Export-Helfer (`flatten_record`, Sidecar-Zeilen, `find_next_list_url`, …). Wird von beiden Crawlern genutzt. |
| **`sunbiz_crawler.py`** | **Optional:** alternativer Crawler mit **Playwright** + persistentem Profil; kann `SUNBIZ_PROXY` aus `.env` nutzen. Gleiche Parse-/Export-Logik wie oben. |
| **`socks_http_bridge.py`** | **Nur für `sunbiz_crawler.py`:** lokaler HTTP→SOCKS-Tunnel, wenn der Browser kein SOCKS-Auth spricht. Für **Botasaurus** nicht nötig (dort `--proxy` = HTTP). |
| **`test_proxy_urls.py`** | **Optional:** kleines Hilfsskript zum Testen von Proxy-URLs (nicht Teil des Crawl-Flows). |
| **`free_socks_proxies.txt`** | **Optional:** Daten für `test_proxy_urls.py` (falls verwendet). |
| **`requirements.txt`** | Python-Abhängigkeiten für Crawler + Parser. |

Alte Artefakte wie `error_logs/` können bei Bedarf gelöscht werden; sie gehören nicht zum regulären Ablauf.

---

---

## Lizenz / Nutzung

Nur für öffentlich zugängliche Registerdaten nutzen; [search.sunbiz.org](https://search.sunbiz.org)-Nutzungsbedingungen beachten.
