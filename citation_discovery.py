"""Discover new local-citation directories for a client workbook.

Reads the "Local Citations" sheet of an uploaded client workbook, finds free, live business directories the
client is not yet listed on, and writes the approved ones back into that sheet - editing only that sheet's
XML inside the .xlsx so images, drawings, comments and tables elsewhere in the workbook are preserved.
"""
from __future__ import annotations

import io
import re
import time
import zipfile
import os
from collections import Counter
from datetime import date
from urllib.parse import urljoin, urlparse
from xml.sax.saxutils import escape
from contextlib import contextmanager
from threading import BoundedSemaphore
from xml.parsers import expat

import local_business_discovery as lbd

from _stream_add import stream_add_directories as _stream_add_directories

# Citation headers vary across client workbooks; only an explicit site header identifies the table.
HEADERS = {"site": ("submission site", "directory site", "citation site", "directory url", "listing site", "listing url"),
           "type": ("type of backlinks", "type"), "website": ("website", "client website"),
           "name": ("title/name", "business name", "client name"), "description": ("description", "business description"),
           "category": ("category", "business category"), "phone": ("phone", "phone number"),
           "address": ("address", "business address"), "email": ("email", "email address"), "remarks": ("remarks", "notes")}
CLIENT_FIELDS = ("website", "name", "description", "category", "phone", "address", "email")

# Sites that are never useful citations (search engines, social media we don't submit to, news, reference).
NOT_DIRECTORIES = {"google.com", "google.com.au", "bing.com", "youtube.com", "wikipedia.org", "reddit.com", "quora.com", "medium.com",
                   "twitter.com", "x.com", "tiktok.com", "pinterest.com", "instagram.com", "linkedin.com", "amazon.com", "ebay.com",
                   "seek.com.au", "indeed.com", "glassdoor.com", "abc.net.au", "news.com.au", "smh.com.au", "theage.com.au",
                   "bbc.co.uk", "nytimes.com", "forbes.com", "github.com", "apple.com", "microsoft.com", "issuu.com", "scribd.com"}
SUBMIT_LINK = re.compile(r"add\s+(?:your\s+|a\s+)?(?:business|listing|company)|list\s+your\s+(?:business|company)|submit\s+(?:your\s+|a\s+)?(?:business|listing|site|company)|"
                         r"free\s+listing|get\s+listed|register\s+(?:your\s+)?business|claim\s+(?:your\s+)?(?:business|listing)|create\s+(?:a\s+)?(?:free\s+)?listing|add\s+listing", re.I)
SUBMIT_PATH = re.compile(r"add[-_]?(?:your[-_]?)?(?:business|listing)|list[-_]?your[-_]?business|submit|free[-_]?listing|get[-_]?listed|register|signup|sign[-_]?up|claim", re.I)
# ---- Is listing actually free? -------------------------------------------------------------------------------------
# A clear free offer. Mentions such as "free and paid listing", "free trial" or "toll free" do not count.
FREE_OFFER = re.compile(
    r"(?:[$£€₱]|\b(?:AUD|NZD|USD|CAD|GBP|EUR|PHP)\s?)0(?:\.00)?\b(?!\s*[\d.,])"            # $0 / AUD 0
    r"|\bfree\s+(?:basic\s+)?(?:business\s+)?(?:listing|listings|plan|package|profile|account|membership|tier|forever)\b"
    r"|\b(?:basic|standard|starter)\s+(?:listing|plan|package)\s*[:(\-–]\s*free\b"
    r"|\b(?:list|add|submit|register)\s+(?:your\s+)?(?:business|company|listing)\s+(?:for\s+)?(?:free|at\s+no\s+cost)\b"
    r"|\bget\s+listed\s+(?:for\s+)?free\b|\b(?:it'?s|is|always|completely|totally|100%)\s+free\b|\bfree\s+to\s+(?:list|join|register|sign\s*up)\b"
    r"|\bno\s+(?:cost|charge|fee)s?\b(?:\s+to\s+(?:list|join))?|\bwithout\s+(?:any\s+)?(?:cost|charge|fee)\b", re.I)
NOT_FREE_CONTEXT = re.compile(r"free\s+(?:trial|quote|quotes|consultation|shipping|delivery|call|phone|estimate)|toll[\s-]?free|free\s+and\s+paid|free\s+or\s+paid|free\s+vs\.?\s+paid", re.I)
# A real price for listing/advertising: "$99.95 / Year", "$92 per month", "£15/mo", "AUD 199 annually"
PRICE = re.compile(r"(?:[$£€₱]|\b(?:AUD|NZD|USD|CAD|GBP|EUR|PHP)\s?)\s?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)\s*(?:\+\s*GST\s*)?(?:/|per|a|an|each)\s*"
                   r"(year|yr|annum|annually|month|mo|week|wk|listing|quarter)\b|(?:[$£€₱])\s?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)\s*(?:yearly|monthly|annually|p\.?a\.?|p\.?m\.?)\b", re.I)
PAID_ONLY = re.compile(r"\bpaid\s+listings?\s+only\b|\bno\s+free\s+listings?\b|\blisting\s+fee\b|\bsubscription\s+required\b|\bonly\s+paid\s+members\b", re.I)
PRICING_LINK = re.compile(r"pricing|prices|plans|packages|membership|advertis|premium|upgrade|list-?your-?business|get-?listed|join", re.I)


def listing_cost(texts: list[str]) -> tuple[str, str]:
    """('Yes'|'Freemium'|'No'|'Unclear', note) from the visible text of a directory's home, submission and pricing pages.

    Phase 4 classification:
    - 'Yes'      – confirmed free listing with no payment required
    - 'Freemium' – free basic listing available; paid tier/subscription also exists
    - 'No'       – paid only, or paid required to list
    - 'Unclear'  – insufficient evidence; verify manually
    """
    text = " ".join(texts)
    offers = [m for m in FREE_OFFER.finditer(text) if not NOT_FREE_CONTEXT.search(text[max(0, m.start() - 15):m.end() + 15])]
    prices = []
    per_year = {"year": 1, "yr": 1, "annum": 1, "annually": 1, "yearly": 1, "pa": 1, "p.a.": 1, "quarter": 4, "month": 12, "mo": 12, "monthly": 12, "pm": 12, "p.m.": 12, "week": 52, "wk": 52, "listing": 1}
    for m in PRICE.finditer(text):
        amount = float((m.group(1) or m.group(3) or "0").replace(",", ""))
        unit = (m.group(2) or re.search(r"(yearly|monthly|annually|p\.?a\.?|p\.?m\.?)\s*$", m.group(0), re.I).group(1)).lower().replace(".", "")
        if amount > 0: prices.append((amount * per_year.get(unit, 1), m.group(0).strip()))
    cheapest = min(prices)[1] if prices else ""
    if PAID_ONLY.search(text): return "No", f"Paid only{' - from ' + cheapest if cheapest else ''}"
    # Phase 4: freemium – free offer exists AND paid tier also exists
    if offers and prices: return "Freemium", f"Free listing available; paid upgrades from {cheapest}"
    if offers: return "Yes", "Free listing"
    if prices: return "No", f"Paid - from {cheapest}"
    return "Unclear", "Not confirmed - check before submitting"
DIRECTORY_SIGNAL = re.compile(r"business\s+directory|local\s+businesses|find\s+(?:a\s+)?(?:local\s+)?business|business\s+listings?|yellow\s*pages|search\s+businesses|browse\s+categories", re.I)
COUNTRY_TLDS = {"AU": ".au", "NZ": ".nz", "GB": ".uk", "CA": ".ca", "US": ".us", "IE": ".ie", "PH": ".ph", "SG": ".sg", "IN": ".in", "ZA": ".za"}


# ---- Reading the workbook ---------------------------------------------------------------------------------------
def _site_key(url: str) -> str:
    """Comparable directory identity: registrable domain without www / country subdomain
    (au.showmelocal.com -> showmelocal.com). Uses canonical URL normalisation for
    deduplication across http/https, www/non-www, tracking params and trailing slashes."""
    host = lbd.normalize_domain(str(url or "").strip())
    host = re.sub(r"^(?:au|en|uk|nz|ca|us|www\d?|m|business|directory)\.", "", host)
    return host


def _url_key(url: str) -> str:
    """Canonical URL identity for duplicate detection. Strips scheme, www, tracking
    parameters, fragments and trailing slashes so that equivalent URLs collapse to
    one key."""
    return lbd.normalize_url(str(url or "").strip())


# D1 package limits: configurable, conservative defaults that preserve 200 MB uploads.
def _limit_int(name: str, default: int, low: int, high: int) -> int:
    try: value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError): value = default
    return max(low, min(value, high))


def _limit_float(name: str, default: float, low: float, high: float) -> float:
    try: value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError): value = default
    return max(low, min(value, high))


MAX_ZIP_ENTRIES = _limit_int("MAX_WORKBOOK_ZIP_ENTRIES", 2000, 100, 10000)
MAX_ZIP_EXPANDED_BYTES = _limit_int("MAX_WORKBOOK_EXPANDED_MB", 512, 16, 2048) * 1024 * 1024
MAX_ZIP_ENTRY_BYTES = min(_limit_int("MAX_WORKBOOK_ENTRY_MB", 512, 16, 512) * 1024 * 1024, MAX_ZIP_EXPANDED_BYTES)
MAX_ZIP_COMPRESSION_RATIO = _limit_float("MAX_WORKBOOK_COMPRESSION_RATIO", 100.0, 10.0, 1000.0)
MAX_WORKSHEETS = _limit_int("MAX_WORKBOOK_SHEETS", 50, 1, 500)
MAX_ROWS = _limit_int("MAX_WORKBOOK_ROWS", 100000, 1000, 1000000)
MAX_COLUMNS = _limit_int("MAX_WORKBOOK_COLUMNS", 256, 16, 16384)
MAX_CELLS = _limit_int("MAX_WORKBOOK_CELLS", 2000000, 10000, 10000000)
MAX_CELL_TEXT = _limit_int("MAX_WORKBOOK_CELL_TEXT", 32767, 1024, 32767)

MAX_XML_DEPTH = _limit_int("MAX_WORKBOOK_XML_DEPTH", 64, 8, 512)
MAX_XML_EVENTS = _limit_int("MAX_WORKBOOK_XML_EVENTS", 2000000, 10000, 10000000)
_WORKBOOK_PROCESSING = BoundedSemaphore(_limit_int("MAX_WORKBOOK_PROCESSING", 1, 1, 4))


class WorkbookProcessingCapacityError(ValueError):
    pass


@contextmanager
def workbook_processing_slot():
    if not _WORKBOOK_PROCESSING.acquire(blocking=False):
        raise WorkbookProcessingCapacityError("Workbook processing capacity is temporarily full.")
    try:
        yield
    finally:
        _WORKBOOK_PROCESSING.release()


def _validate_xml_entry_from_bytes(data: bytes, name: str) -> None:
    """Validate one XML entry from an in-memory bytes buffer using expat.

    Feeds the data in 1 MB chunks so the parsed tree is never held whole.
    """
    parser = expat.ParserCreate()
    depth = events = merge_count = style_count = shared_count = shared_text = 0
    is_styles = name.lower().endswith("styles.xml")
    is_shared = name.lower().endswith("sharedstrings.xml")

    def start(tag, attrs):
        nonlocal depth, events, merge_count, style_count, shared_count
        depth += 1; events += 1
        if depth > MAX_XML_DEPTH or events > MAX_XML_EVENTS:
            raise ValueError("Workbook XML complexity exceeds the permitted limit.")
        local = tag.rsplit("}", 1)[-1].lower()
        if local == "mergecell":
            merge_count += 1
            if merge_count > MAX_MERGED_RANGES:
                raise ValueError("Workbook contains too many merged ranges.")
            ref = attrs.get("ref", "")
            if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*(?::[A-Z]{1,3}[1-9][0-9]*)?", ref, re.I):
                raise ValueError("Workbook contains an invalid merged range.")
        if is_styles and local in {"xf", "font", "fill", "border", "dxf"}:
            style_count += 1
            if style_count > MAX_STYLES:
                raise ValueError("Workbook contains too many styles.")
        if is_shared and local == "si":
            shared_count += 1
            if shared_count > MAX_SHARED_STRINGS:
                raise ValueError("Workbook contains too many shared strings.")

    def end(tag):
        nonlocal depth, events
        depth -= 1; events += 1

    def text(value):
        nonlocal shared_text
        if is_shared:
            shared_text += len(value)
            if len(value) > MAX_CELL_TEXT or shared_text > MAX_SHARED_STRINGS * MAX_CELL_TEXT:
                raise ValueError("Workbook shared strings exceed the permitted text budget.")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = lambda *args: (_ for _ in ()).throw(ValueError("Workbook XML declarations are not supported."))
    parser.EntityDeclHandler = lambda *args: (_ for _ in ()).throw(ValueError("Workbook XML entities are not supported."))

    chunk_size = 1024 * 1024
    for offset in range(0, len(data), chunk_size):
        try:
            parser.Parse(data[offset:offset + chunk_size], False)
        except expat.ExpatError as exc:
            raise ValueError("Workbook XML is malformed or unsafe.") from exc
    try:
        parser.Parse(b"", True)
    except expat.ExpatError as exc:
        raise ValueError("Workbook XML is malformed or unsafe.") from exc

def _validate_xml_stream(data: bytes) -> None:
    parser = expat.ParserCreate()
    depth = 0
    events = 0
    def start(*args):
        nonlocal depth, events
        depth += 1; events += 1
        if depth > MAX_XML_DEPTH or events > MAX_XML_EVENTS:
            raise ValueError("Workbook XML complexity exceeds the permitted limit.")
    def end(*args):
        nonlocal depth, events
        depth -= 1; events += 1
    def declaration(*args):
        raise ValueError("Workbook XML declarations are not supported.")
    def entity(*args):
        raise ValueError("Workbook XML entities are not supported.")
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = declaration
    parser.EntityDeclHandler = entity
    parser.ExternalEntityRefHandler = lambda *args: 0
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise ValueError("Workbook XML is malformed or unsafe.") from exc


def _validate_relationship_targets(archive: zipfile.ZipFile, names: set[str]) -> None:
    for name in names:
        if not name.lower().endswith(".rels"):
            continue
        data = archive.read(name)
        _validate_xml_stream(data)
        text = data.decode("utf-8", "replace")
        for target, mode, rel_type in re.findall(r'Target="([^"]+)"[^>]*TargetMode="([^"]+)"[^>]*Type="([^"]+)"', text, re.I):
            if mode.lower() == "external":
                if target.lower().startswith(("http://", "https://")) and "hyperlink" in rel_type.lower():
                    continue
                raise ValueError("Workbook contains an unsafe external relationship.")
            base = os.path.dirname(name.replace("\\", "/").removesuffix(".rels"))
            resolved = os.path.normpath(os.path.join(base, target.replace("\\", "/"))).replace("\\", "/")
            if resolved.startswith("../") or resolved.startswith("/") or resolved not in names:
                raise ValueError("Workbook contains an unsafe internal relationship.")

MAX_MERGED_RANGES = _limit_int("MAX_WORKBOOK_MERGED_RANGES", 10000, 100, 100000)
MAX_STYLES = _limit_int("MAX_WORKBOOK_STYLES", 20000, 1000, 100000)
MAX_SHARED_STRINGS = _limit_int("MAX_WORKBOOK_SHARED_STRINGS", 500000, 1000, 2000000)


def _safe_package_name(name: str) -> bool:
    normalized = name.replace("\\", "/")
    return bool(normalized and not normalized.startswith("/") and not normalized.startswith("../")
                and "/../" not in f"/{normalized}" and not re.match(r"^[A-Za-z]:", normalized))


def _scan_xml_bytes(data: bytes, name: str) -> None:
    """Single-pass expat validation + unsafe-content scan for one XML entry."""
    upper = data.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper or b"SYSTEM" in upper or b"PUBLIC" in upper:
        raise ValueError("Workbook contains unsafe external XML content.")
    if b"EXTERNAL_LINK" in upper or b"EXTERNALDATA" in upper:
        raise ValueError("Workbook contains unsafe external relationships.")
    _validate_xml_entry_from_bytes(data, name)


def validate_workbook_package(source, *, max_entries: int = MAX_ZIP_ENTRIES,
                              max_expanded_bytes: int = MAX_ZIP_EXPANDED_BYTES,
                              max_ratio: float = MAX_ZIP_COMPRESSION_RATIO) -> None:
    """Validate an XLSX ZIP package without extracting it to disk or memory.

    Each XML entry is read exactly once: expat validation and unsafe-content
    scanning are combined into a single pass. Non-XML entries are streamed
    chunk-by-chunk to verify readability without buffering.
    """
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > max_entries:
                raise ValueError("Workbook contains too many archive entries.")
            names = set()
            expanded = 0
            xml_names = []
            for entry in entries:
                name = entry.filename
                normalized = name.replace("\\", "/").lower()
                if any(ord(char) < 32 or char == "\x00" for char in name):
                    raise ValueError("Workbook contains an unsafe archive path.")
                if name in names or normalized in {item.lower().replace("\\", "/") for item in names} or not _safe_package_name(name):
                    raise ValueError("Workbook contains an unsafe archive path.")
                names.add(name)
                if entry.flag_bits & 0x1:
                    raise ValueError("Encrypted workbooks are not supported.")
                if entry.file_size > MAX_ZIP_ENTRY_BYTES:
                    raise ValueError("Workbook archive entry exceeds the permitted size.")
                expanded += entry.file_size
                if expanded > max_expanded_bytes:
                    raise ValueError("Workbook expands beyond the permitted size.")
                if entry.compress_size and entry.file_size / entry.compress_size > max_ratio:
                    raise ValueError("Workbook contains an unsafe compression ratio.")
                if name.lower().endswith((".xml", ".rels")):
                    xml_names.append(name)
                else:
                    # Stream non-XML entries to verify readability without buffering.
                    with archive.open(entry) as handle:
                        while handle.read(1024 * 1024):
                            pass
            required = {"[Content_Types].xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels"}
            if not required.issubset(names):
                raise ValueError("The workbook package is incomplete.")
            if any(name.lower().endswith(("vbaProject.bin", ".xlsm")) or "activeX" in name for name in names):
                raise ValueError("Macro-enabled or active workbook content is not supported.")
            # Single pass per XML entry: expat validation + content scan.
            for name in xml_names:
                with archive.open(name) as handle:
                    data = handle.read()
                _scan_xml_bytes(data, name)
            _validate_relationship_targets(archive, names)
            for name in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels"):
                if name not in names:
                    raise ValueError("Workbook package is missing required XML content.")
            if any(name.startswith("xl/externalLinks/") for name in names):
                raise ValueError("External workbook links are not supported.")
    except zipfile.BadZipFile as exc:
        raise ValueError("The uploaded workbook is not a valid XLSX package.") from exc



def read_workbook(source, sheet_name: str | None = None, header_row: int | None = None, columns: dict[str, str] | None = None) -> dict:
    """Existing citation sites and client details, detected or mapped from a workbook sheet."""
    import openpyxl
    from openpyxl.utils import column_index_from_string, get_column_letter

    with workbook_processing_slot():
        validate_workbook_package(source)
        book = openpyxl.load_workbook(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source, read_only=True, data_only=True)
    # The admission slot covers validation and parsing setup; the workbook handle is closed below.
    try:
        if len(book.sheetnames) > MAX_WORKSHEETS:
            raise ValueError("Workbook contains too many worksheets.")
        total_cells = 0
        for sheet in book.worksheets:
            # In read-only mode openpyxl reports None when the worksheet
            # declares no <dimension> element, so compare defensively.
            max_row = sheet.max_row or 0
            max_column = sheet.max_column or 0
            if max_row > MAX_ROWS or max_column > MAX_COLUMNS:
                raise ValueError("Worksheet dimensions exceed the permitted limits.")
            # openpyxl read-only iteration only yields used cells, so this is
            # bounded by sheet density rather than declared dimensions.
            for row in sheet.iter_rows():
                for cell in row:
                    total_cells += 1
                    if total_cells > MAX_CELLS:
                        raise ValueError("Workbook contains too many processed cells.")
                    if isinstance(cell.value, str) and len(cell.value) > MAX_CELL_TEXT:
                        raise ValueError("Workbook contains an oversized cell value.")
    except Exception:
        book.close()
        raise
    manual = columns is not None
    if columns is None:
        matches = []
        for name in sorted(book.sheetnames, key=lambda value: "citation" not in value.lower()):
            for number, row in enumerate(book[name].iter_rows(max_row=min(book[name].max_row or 1000, 1000), max_col=52, values_only=True), 1):
                header = [str(value or "").strip().lower() for value in row]
                found = {key: get_column_letter(next(i for i, value in enumerate(header, 1) if value in labels))
                         for key, labels in HEADERS.items() if any(value in labels for value in header)}
                if "site" in found:
                    matches.append((name, number, found)); break
            if matches and "citation" in name.lower(): break
        if not matches: raise ValueError("No citation table was found. Map its sheet and columns below.")
        sheet_name, header_row, columns = max(matches, key=lambda m: ("citation" in m[0].lower(), len(m[2])))
    else:
        if sheet_name not in book.sheetnames or not header_row or not 1 <= header_row <= 1000:
            raise ValueError("Choose a sheet and a header row from 1 to 1000.")
        if "site" not in columns or any(key not in HEADERS or not re.fullmatch(r"[A-Z]{1,2}", col) or column_index_from_string(col) > 52
                                        for key, col in columns.items()) or len(set(columns.values())) != len(columns):
            raise ValueError("Choose one site column and do not reuse columns for other fields.")
    rows = list(book[sheet_name].iter_rows(values_only=True))
    if not rows: raise ValueError(f"The '{sheet_name}' sheet is empty.")
    index = {key: column_index_from_string(col) - 1 for key, col in columns.items()}
    existing, values = [], {field: Counter() for field in CLIENT_FIELDS}
    for row in rows[header_row:]:
        site = str(row[index["site"]] or "").strip() if index["site"] < len(row) else ""
        if not site: continue
        existing.append(site)
        for field in CLIENT_FIELDS:
            value = row[index[field]] if field in index and index[field] < len(row) else None
            if value not in (None, ""): values[field][str(value).strip()] += 1
    site_keys = [_site_key(site) for site in existing]
    if (manual and existing and not any(re.match(r"^(?:https?://)?[\w-]+(?:\.[\w-]+)+", site, re.I) for site in existing)) or \
       (len(site_keys) >= 10 and len(set(site_keys[:10])) == 1) or \
       (len(existing) > 5 and Counter(site_keys).most_common(1)[0][1] >= len(existing) * 0.8):
        raise ValueError("The chosen site column has no distinct directory sites. Check the column mapping.")
    client = {field: (counter.most_common(1)[0][0] if counter else "") for field, counter in values.items()}
    town, state = _town_from_address(client.get("address", ""))
    result = {"sheet": sheet_name, "columns": columns, "existing": existing, "existing_keys": sorted(set(site_keys)), "client": client,
              "town": town, "state": state}
    book.close()
    return result


def _town_from_address(address: str) -> tuple[str, str]:
    """'337 Toorak Road, South Yarra Victoria 3141' -> ('South Yarra', 'Victoria')."""
    match = re.search(r",\s*([A-Za-z .'-]+?)\s*,?\s+(Victoria|VIC|New South Wales|NSW|Queensland|QLD|South Australia|SA|Western Australia|WA|Tasmania|TAS|Northern Territory|NT|ACT|[A-Z]{2})\b", address or "")
    return (match.group(1).strip(), match.group(2)) if match else ("", "")


# ---- Discovering directories ------------------------------------------------------------------------------------
def _queries(category: str, city: str, state: str, country: str, competitors: list[str]) -> list[tuple[str, str]]:
    base = [f"free business directory {country}", f"add your business free listing {country}", f"free local business listing {city} {state}".strip(),
            f"{category} directory {country}", f"{category} business listing {city}".strip(), f"submit business free directory {country}",
            f"{country} business directory add listing", f"local business directory {state or city} {country}".strip(),
            f"{category} directory {city} free listing".strip(), f"list your business free {country}"]
    # Phase 3: targeted queries for country-specific, regional, and industry-specific directories
    if city:
        base.append(f"business directory {city} add listing")
        base.append(f"local business register {city} {state}".strip())
    if state:
        base.append(f"business directory {state} {country} free listing")
        base.append(f"add business {state} online directory")
    if category:
        base.append(f"{category} business directory {country} add company")
        base.append(f"best {category} business listings {city or country}".strip())
        base.append(f"{category} registration platform {country}".strip())
    base.append(f"{country} citation directory business registration free")
    found = [(q, "search") for q in dict.fromkeys(q for q in base if q.strip())]
    for name in competitors: found.insert(0, (f'"{name}" {city or country}'.strip(), f"competitor: {name}"))   # citation gap first
    return found


def _check_directory(url: str, country: str, cc: str | None) -> dict | None:
    """Verify a candidate: live, accepts business submissions, shows free signals. None if not a directory."""
    parts = urlparse(url if "://" in url else "https://" + url)
    home = f"{parts.scheme or 'https'}://{parts.netloc}/"
    html = lbd._fetch_html(home, timeout=6)
    if not html: return None
    text = lbd._visible_text(html)
    links = re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.I | re.S)
    submit = ""
    for href, label in links:
        label_text = re.sub(r"<[^>]+>", " ", label)
        if SUBMIT_LINK.search(label_text) or SUBMIT_PATH.search(urlparse(urljoin(home, href)).path):
            target = urljoin(home, href.strip())
            t_host, h_host = lbd.normalize_domain(target), lbd.normalize_domain(home)
            if target.startswith("http") and (t_host == h_host or t_host.endswith("." + h_host) or h_host.endswith("." + t_host)):
                submit = target; break
    looks_like_directory = bool(submit) or bool(DIRECTORY_SIGNAL.search(text))
    if not looks_like_directory: return None
    submit_html = lbd._fetch_html(submit, timeout=6) if submit else ""
    texts = [text, lbd._visible_text(submit_html)]
    # pricing / plans pages linked from the homepage or submission page (up to 2)
    pricing = []
    for page_html, base in ((html, home), (submit_html, submit or home)):
        for href, label in re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', page_html or "", re.I | re.S):
            target = urljoin(base, href.strip()); label_text = re.sub(r"<[^>]+>", " ", label)
            if target.startswith("http") and lbd.normalize_domain(target).endswith(lbd.normalize_domain(home)) and \
               (PRICING_LINK.search(urlparse(target).path) or re.search(r"pricing|plans|packages|advertise|premium|membership", label_text, re.I)) and target not in pricing and target.rstrip("/") != (submit or "").rstrip("/"):
                pricing.append(target)
    for url_ in pricing[:2]: texts.append(lbd._visible_text(lbd._fetch_html(url_, timeout=6)))
    free, cost = listing_cost(texts)
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    host = lbd.normalize_domain(home)
    tld = COUNTRY_TLDS.get(cc or "", "")
    if tld and (host.endswith(tld) or f".{tld.strip('.')}." in host): fit = country
    elif country and re.search(rf"\b{re.escape(country)}\b", text, re.I): fit = f"Lists {country} businesses"
    elif re.search(r"\.(?:com|net|org|biz|info|online|co)$", host): fit = "International"
    else: fit = "Other country"
    return {"site": home, "domain": host, "title": lbd._clean_name(title.group(1))[:90] if title else host, "submission_url": submit or home,
            "free": free, "cost": cost, "country_fit": fit, "has_submit": bool(submit)}


def discover_directories(info: dict, category: str, city: str, state: str, country: str, competitors: list[str], api_key: str,
                         provider: str = "Tavily", target: int = 20, progress=None, cancelled=None) -> tuple[list[dict], list[str]]:
    from concurrent.futures import ThreadPoolExecutor
    cc = lbd.country_code(country)
    known = set(info.get("existing_keys", [])) | {_site_key(info.get("client", {}).get("website", ""))}
    known_urls = {_url_key(u) for u in info.get("existing", [])}
    competitor_names = [c.split("|")[0].strip() for c in competitors if c.split("|")[0].strip()]
    competitor_sites = {_site_key(c.split("|")[1]) for c in competitors if "|" in c and c.split("|")[1].strip()}
    competitor_urls = {_url_key(c.split("|")[1]) for c in competitors if "|" in c and c.split("|")[1].strip()}
    search = lbd.brave_search if provider.lower() == "brave" else lbd.tavily_search
    candidates: dict[str, dict] = {}; errors: list[str] = []; checked: set[str] = set(); results: list[dict] = []; paid_skipped: list[str] = []
    seen_url_keys: set[str] = set()
    def run(query):
        try:
            try: return search(api_key, query, country, 20, "basic", exclude_directories=False)
            except TypeError: return search(api_key, query, country, 20)
        except Exception as exc:
            errors.append(f"Search failed for '{query}': {type(exc).__name__}: {exc}"); return []
    queries = _queries(category, city, state, country, competitor_names)
    with ThreadPoolExecutor(max_workers=4) as search_pool, ThreadPoolExecutor(max_workers=10) as check_pool:
        for start in range(0, len(queries), 4):
            if cancelled and cancelled(): break
            batch = queries[start:start + 4]
            stats = lambda done: {"searches_done": done, "searches_total": len(queries), "checked": len(checked), "found": len(results),
                                  "free": sum(r["free"] in ("Yes", "Freemium") for r in results), "paid_skipped": len(paid_skipped), "target": target}
            if progress: progress(f"Searching for directories ({start + len(batch)}/{len(queries)} searches)", len(results), stats(start))
            for (query, source), found in zip(batch, search_pool.map(lambda q: run(q[0]), batch)):
                for item in found:
                    key = _site_key(item.get("url", ""))
                    url_key = _url_key(item.get("url", ""))
                    if not key or key in known or key in competitor_sites or key in NOT_DIRECTORIES or any(key.endswith("." + d) for d in NOT_DIRECTORIES): continue
                    if url_key in known_urls or url_key in competitor_urls or url_key in seen_url_keys: continue
                    seen_url_keys.add(url_key)
                    entry = candidates.setdefault(key, {"url": item.get("url", ""), "sources": set()})
                    entry["sources"].add(source)
            todo = [k for k in candidates if k not in checked]; checked.update(todo)
            if progress: progress(f"Checking {len(todo)} possible director{'y' if len(todo) == 1 else 'ies'}", len(results), stats(start + len(batch)))
            for key, verdict in zip(todo, check_pool.map(lambda k: _check_directory(candidates[k]["url"], country, cc), todo)):
                if not verdict: continue
                if verdict["free"] == "No": paid_skipped.append(verdict["domain"]); continue   # paid directories are never offered
                sources = candidates[key]["sources"]
                verdict["found_via"] = ", ".join(sorted(sources))
                verdict["competitors"] = sum(1 for s in sources if s.startswith("competitor"))
                results.append(verdict)
                if progress: progress(f"Found {verdict['domain']}", len(results), stats(start + len(batch)))
            if sum(r["free"] in ("Yes", "Freemium") for r in results) >= target: break   # stop once enough confirmed-free/freemium directories
    rank = lambda r: (r["free"] == "No", -r["competitors"], not r["has_submit"], r["free"] not in ("Yes", "Freemium"), r["country_fit"] not in (country, f"Lists {country} businesses"))
    results.sort(key=rank)
    if progress: progress(f"Found {len(results)} new director{'y' if len(results) == 1 else 'ies'}", len(results),
                          {"searches_done": len(queries), "searches_total": len(queries), "checked": len(checked), "found": len(results),
                           "free": sum(r["free"] in ("Yes", "Freemium") for r in results), "paid_skipped": len(paid_skipped), "target": target})
    if paid_skipped: errors.append(f"Skipped {len(paid_skipped)} paid director{'y' if len(paid_skipped) == 1 else 'ies'}: {', '.join(paid_skipped[:15])}")
    return results[: max(target, 1) * 2], errors


# ---- Writing approved directories back into the workbook --------------------------------------------------------
def _sheet_path(z: zipfile.ZipFile, sheet_name: str) -> str:
    workbook = z.read("xl/workbook.xml").decode("utf-8")
    rid = None
    for tag in re.findall(r"<(?:\w+:)?sheet\b[^>]*>", workbook):
        name = re.search(r'\bname="([^"]*)"', tag)
        if name and re.sub("&amp;", "&", name.group(1)) == sheet_name: rid = re.search(r'\br:id="([^"]+)"', tag).group(1)
    if not rid: raise ValueError(f"Sheet '{sheet_name}' not found in the workbook.")
    rels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    for tag in re.findall(r"<Relationship\b[^>]*>", rels):
        if f'Id="{rid}"' in tag:
            target = re.search(r'Target="([^"]+)"', tag).group(1)
            return target.lstrip("/") if target.startswith("/") else "xl/" + target
    raise ValueError("Could not locate the sheet inside the workbook.")


def add_directories(source, info: dict, chosen: list[dict], month_label: str | None = None, out_path: str | None = None):
    """Return a copy of the workbook with `chosen` appended to the Local Citations sheet.

    Only that sheet's XML changes (new <row>s with inline strings, styled like the last existing row);
    every other part of the file - images, drawings, comments, tables, other sheets - is copied unchanged.

    The modified worksheet XML is written to the output ZIP in bounded parts (prefix, new rows, suffix)
    so the complete modified sheet is never held as one large string. Unchanged ZIP entries are
    streamed chunk-by-chunk, so peak memory stays close to the size of one chunk.
    """
    with workbook_processing_slot():
        validate_workbook_package(source)
    if not chosen:
        raise ValueError("No directories selected.")
    from openpyxl.utils import column_index_from_string, get_column_letter
    import shutil
    source_zip = zipfile.ZipFile(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source)
    try:
        path = _sheet_path(source_zip, info["sheet"])
        label = month_label or f"Month of {date.today():%B}"
        out = out_path or io.BytesIO()
        with zipfile.ZipFile(out, "w") as target:
            for item in source_zip.infolist():
                if item.filename == path:
                    sheet_bytes = source_zip.read(path)
                    with target.open(item, "w") as writer:
                        _stream_add_directories(
                            sheet_bytes, info, chosen, label,
                            column_index_from_string, get_column_letter, writer,
                        )
                else:
                    with source_zip.open(item) as reader, target.open(item, "w") as writer:
                        shutil.copyfileobj(reader, writer, 1024 * 1024)
    finally:
        source_zip.close()
    return out_path if out_path else out.getvalue()
