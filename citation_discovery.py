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
from collections import Counter
from datetime import date
from urllib.parse import urljoin, urlparse
from xml.sax.saxutils import escape

import local_business_discovery as lbd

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
    """('Yes'|'No'|'Unclear', note) from the visible text of a directory's home, submission and pricing pages."""
    text = " ".join(texts)
    offers = [m for m in FREE_OFFER.finditer(text) if not NOT_FREE_CONTEXT.search(text[max(0, m.start() - 15):m.end() + 15])]
    prices = []
    per_year = {"year": 1, "yr": 1, "annum": 1, "annually": 1, "yearly": 1, "pa": 1, "p.a.": 1, "quarter": 4, "month": 12, "mo": 12, "monthly": 12, "pm": 12, "p.m.": 12, "week": 52, "wk": 52, "listing": 1}
    for m in PRICE.finditer(text):
        amount = float((m.group(1) or m.group(3) or "0").replace(",", ""))
        unit = (m.group(2) or re.search(r"(yearly|monthly|annually|p\.?a\.?|p\.?m\.?)\s*$", m.group(0), re.I).group(1)).lower().replace(".", "")
        if amount > 0: prices.append((amount * per_year.get(unit, 1), m.group(0).strip()))   # compare by yearly cost
    cheapest = min(prices)[1] if prices else ""
    if PAID_ONLY.search(text): return "No", f"Paid only{' - from ' + cheapest if cheapest else ''}"
    if offers and prices: return "Yes", f"Free listing (paid upgrades from {cheapest})"
    if offers: return "Yes", "Free listing"
    if prices: return "No", f"Paid - from {cheapest}"
    return "Unclear", "Not confirmed - check before submitting"
DIRECTORY_SIGNAL = re.compile(r"business\s+directory|local\s+businesses|find\s+(?:a\s+)?(?:local\s+)?business|business\s+listings?|yellow\s*pages|search\s+businesses|browse\s+categories", re.I)
COUNTRY_TLDS = {"AU": ".au", "NZ": ".nz", "GB": ".uk", "CA": ".ca", "US": ".us", "IE": ".ie", "PH": ".ph", "SG": ".sg", "IN": ".in", "ZA": ".za"}


# ---- Reading the workbook ---------------------------------------------------------------------------------------
def _site_key(url: str) -> str:
    """Comparable directory identity: registrable domain without www / country subdomain (au.showmelocal.com -> showmelocal.com)."""
    host = lbd.normalize_domain(str(url or "").strip())
    host = re.sub(r"^(?:au|en|uk|nz|ca|us|www\d?|m|business|directory)\.", "", host)
    return host


def read_workbook(source, sheet_name: str | None = None, header_row: int | None = None, columns: dict[str, str] | None = None) -> dict:
    """Existing citation sites and client details, detected or mapped from a workbook sheet."""
    import openpyxl
    from openpyxl.utils import column_index_from_string, get_column_letter

    book = openpyxl.load_workbook(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source, read_only=True, data_only=True)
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
    return {"sheet": sheet_name, "columns": columns, "existing": existing, "existing_keys": sorted(set(site_keys)), "client": client,
            "town": town, "state": state}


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
    competitor_names = [c.split("|")[0].strip() for c in competitors if c.split("|")[0].strip()]
    competitor_sites = {_site_key(c.split("|")[1]) for c in competitors if "|" in c and c.split("|")[1].strip()}
    search = lbd.brave_search if provider.lower() == "brave" else lbd.tavily_search
    candidates: dict[str, dict] = {}; errors: list[str] = []; checked: set[str] = set(); results: list[dict] = []; paid_skipped: list[str] = []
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
                                  "free": sum(r["free"] == "Yes" for r in results), "paid_skipped": len(paid_skipped), "target": target}
            if progress: progress(f"Searching for directories ({start + len(batch)}/{len(queries)} searches)", len(results), stats(start))
            for (query, source), found in zip(batch, search_pool.map(lambda q: run(q[0]), batch)):
                for item in found:
                    key = _site_key(item.get("url", ""))
                    if not key or key in known or key in competitor_sites or key in NOT_DIRECTORIES or any(key.endswith("." + d) for d in NOT_DIRECTORIES): continue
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
            if sum(r["free"] == "Yes" for r in results) >= target: break   # stop once enough confirmed-free directories
    rank = lambda r: (r["free"] == "No", -r["competitors"], not r["has_submit"], r["free"] != "Yes", r["country_fit"] not in (country, f"Lists {country} businesses"))
    results.sort(key=rank)
    if progress: progress(f"Found {len(results)} new director{'y' if len(results) == 1 else 'ies'}", len(results),
                          {"searches_done": len(queries), "searches_total": len(queries), "checked": len(checked), "found": len(results),
                           "free": sum(r["free"] == "Yes" for r in results), "paid_skipped": len(paid_skipped), "target": target})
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
    every other part of the file - images, drawings, comments, tables, other sheets - is copied unchanged."""
    if not chosen: raise ValueError("No directories selected.")
    from openpyxl.utils import column_index_from_string, get_column_letter
    source = zipfile.ZipFile(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source)
    path = _sheet_path(source, info["sheet"])
    xml = source.read(path).decode("utf-8")
    prefix = re.match(r"<\?xml[^>]*\?>\s*<(\w+:)?worksheet", xml); p = (prefix.group(1) or "") if prefix else ""
    rows = list(re.finditer(rf"<{p}row\b[^>]*\br=\"(\d+)\"[^>]*?(?:/>|>.*?</{p}row>)", xml, re.S))
    last_row = max((int(m.group(1)) for m in rows), default=1)
    # style of each column, taken from the last row that has a submission site
    styles: dict[str, str] = {}
    for match in reversed(rows):
        cells = re.findall(rf'<{p}c\b[^>]*\br="([A-Z]+)\d+"[^>]*?\bs="(\d+)"', match.group(0))
        if any(col == info["columns"]["site"] for col, _ in cells) and int(match.group(1)) > 1:
            styles = dict(cells); break
    client = info["client"]; columns = info["columns"]; label = month_label or f"Month of {date.today():%B}"
    def cell(col: str, row: int, value) -> str:
        style = f' s="{styles[col]}"' if col in styles else ""
        if value in (None, ""): return f'<{p}c r="{col}{row}"{style}/>' if style else ""
        return f'<{p}c r="{col}{row}"{style} t="inlineStr"><{p}is><{p}t xml:space="preserve">{escape(str(value))}</{p}t></{p}is></{p}c>'
    new_rows = []; row = last_row + 2   # one blank row between month groups, like the existing sheet
    for i, item in enumerate(chosen):
        values = {get_column_letter(col): "" for col in range(1, max(16, *(column_index_from_string(col) for col in columns.values())) + 1)}
        values.update({"A": label if i == 0 else "", columns["site"]: item["site"]})
        if "type" in columns: values[columns["type"]] = "Local Citation"
        for field in CLIENT_FIELDS:
            if field in columns: values[columns[field]] = client.get(field, "")
        if "remarks" in columns: values[columns["remarks"]] = f"To submit - {item.get('submission_url') or item['site']}"
        cells = "".join(cell(col, row, values[col]) for col in sorted(values, key=column_index_from_string))
        new_rows.append(f'<{p}row r="{row}">{cells}</{p}row>'); row += 1
    if f"</{p}sheetData>" in xml: xml = xml.replace(f"</{p}sheetData>", "".join(new_rows) + f"</{p}sheetData>", 1)
    else: xml = re.sub(rf"<{p}sheetData\s*/>", f"<{p}sheetData>{''.join(new_rows)}</{p}sheetData>", xml, count=1)
    def widen(match):
        start, end = (match.group(1).split(":") + [match.group(1)])[:2]
        end_col = re.match(r"[A-Z]+", end).group(0) if re.match(r"[A-Z]+", end) else "P"
        return f'<{p}dimension ref="{start}:{max(end_col, "P", *columns.values(), key=column_index_from_string)}{row - 1}"'
    xml = re.sub(rf'<{p}dimension ref="([^"]+)"', widen, xml, count=1)
    # Copy every part unchanged, entry by entry (streamed, so large workbooks never sit whole in memory),
    # replacing only the Local Citations sheet. Returns bytes, or writes to out_path when given.
    import shutil
    out = out_path or io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for item in source.infolist():
            if item.filename == path:
                target.writestr(item, xml.encode("utf-8"), compress_type=item.compress_type)
            else:
                with source.open(item) as reader, target.open(item, "w") as writer: shutil.copyfileobj(reader, writer, 1024 * 1024)
    source.close()
    return out_path if out_path else out.getvalue()
