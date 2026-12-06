"""Citation Audit module.

Discovers existing public business listings, compares NAP (Name, Address, Phone)
consistency, detects duplicate listings, and identifies citation opportunities.

All results are temporary and in-memory. No persistent storage is used.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import local_business_discovery as lbd
import citation_discovery as cd


# ---- NAP Normalisation -------------------------------------------------------------------

def normalize_phone(raw: str, country: str = "") -> str:
    """Normalise a phone number for comparison: strip formatting, keep digits only.

    If `country` is "Australia" and the number starts with "+61", convert to
    the local "0" prefix form (e.g. "+61 400 123 456" -> "0400123456") so
    it can be compared against locally-stored numbers.
    """
    digits = re.sub(r"[^\d+]", "", (raw or "").strip())
    if country and country.lower() == "australia" and digits.startswith("+61"):
        digits = "0" + digits[3:]
    return digits


def normalize_address(raw: str) -> str:
    """Normalise an address for fuzzy comparison: lowercase, strip punctuation and
    collapse whitespace. Preserves street numbers, postal codes, and state/country."""
    if not raw:
        return ""
    text = (raw or "").lower().replace(",", " ").replace(".", " ").replace("#", " ")
    text = re.sub(r"\b(st|street|ave|avenue|rd|road|dr|drive|blvd|boulevard|hwy|highway|ln|lane|ct|court|pl|place|way|cir|circle)\b",
                  lambda m: m.group(1), text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_name(raw: str) -> str:
    """Normalise a business name for comparison: lowercase, strip legal suffixes."""
    LEGAL_SUFFIXES = re.compile(
        r"\b(llc|l\.l\.c|inc|incorporated|corp|corporation|ltd|limited|llp|plc|pty|p\.t\.y|co|company|group)\b", re.I)
    if not raw:
        return ""
    text = LEGAL_SUFFIXES.sub("", raw.lower())
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_url(raw: str) -> str:
    """Normalise a website URL for domain comparison."""
    return lbd.normalize_domain(raw or "")


# ---- Evidence-based Classification --------------------------------------------------------

@dataclass
class NapComparison:
    """Comparison result for one NAP field."""
    consistent: bool
    supplied: str
    discovered: str
    note: str = ""
    source: str = "listing page"  # 'listing page' or 'search snippet'

    @property
    def status(self) -> str:
        if not self.supplied:
            return "Unable to Verify"
        if not self.discovered:
            return "Needs Review"
        if self.consistent:
            return "Consistent"
        return "Inconsistent"


def compare_nap(supplied: dict, discovered: dict, business_name: str,
               evidence_source: str = "listing page") -> dict[str, NapComparison]:
    """Compare NAP fields between supplied business details and a discovered listing.

    Returns a dict with keys: 'name', 'address', 'phone', 'website'.
    Missing discovered values produce "Needs Review", not "Inconsistent".
    Search snippets alone are not treated as fully verified.

    evidence_source records how the discovered values were obtained
    ('listing page' or 'search snippet') and is preserved on each comparison.
    """
    country = supplied.get("country", "")

    s_name = normalize_name(supplied.get("name", ""))
    d_name = normalize_name(discovered.get("name", ""))
    name_match = (s_name == d_name) or (s_name in d_name and len(s_name) > 5) or (d_name in s_name and len(d_name) > 5)

    s_addr = normalize_address(supplied.get("address", ""))
    d_addr = normalize_address(discovered.get("address", ""))
    addr_match = (s_addr and d_addr and s_addr in d_addr) or (s_addr and d_addr and d_addr in s_addr) or (s_addr == d_addr)

    s_phone = normalize_phone(supplied.get("phone", ""), country=country)
    d_phone = normalize_phone(discovered.get("phone", ""), country=country)
    phone_match = (s_phone and d_phone and (s_phone in d_phone or d_phone in s_phone)) or (s_phone == d_phone and s_phone != "")

    s_site = normalize_url(supplied.get("website", ""))
    d_site = normalize_url(discovered.get("website", ""))
    site_match = (s_site and d_site and s_site == d_site) or (s_site and d_site and s_site in d_site)

    return {
        "name": NapComparison(name_match, supplied.get("name", ""), discovered.get("name", ""),
                              "" if name_match else "Name formatting differs", source=evidence_source),
        "address": NapComparison(addr_match, supplied.get("address", ""), discovered.get("address", ""),
                                 "" if addr_match else "Address differs", source=evidence_source),
        "phone": NapComparison(phone_match, supplied.get("phone", ""), discovered.get("phone", ""),
                                "" if phone_match else "Phone number differs", source=evidence_source),
        "website": NapComparison(site_match, supplied.get("website", ""), discovered.get("website", ""),
                                  "" if site_match else "Website domain differs", source=evidence_source),
    }


def nap_status(comparisons: dict[str, NapComparison]) -> str:
    """Overall NAP status for a listing."""
    if all(c.status == "Consistent" for c in comparisons.values()):
        return "Consistent"
    if any(c.status == "Inconsistent" for c in comparisons.values()):
        return "Inconsistent"
    if any(c.status == "Needs Review" for c in comparisons.values()):
        return "Needs Review"
    return "Unable to Verify"


# ---- Duplicate Detection ------------------------------------------------------------------

def detect_duplicates(listings: list[dict]) -> list[tuple[int, int, str]]:
    """Return pairs of listing indices that are potential duplicates.

    A pair is flagged when they share the same directory domain AND at least one
    of: matching phone, matching name, matching address.
    Distinct branches (different addresses in different cities) are NOT merged
    automatically — they are flagged for manual review.
    """
    flagged: list[tuple[int, int, str]] = []
    for i in range(len(listings)):
        for j in range(i + 1, len(listings)):
            li, lj = listings[i], listings[j]
            if lbd.normalize_domain(li.get("site", "")) != lbd.normalize_domain(lj.get("site", "")):
                continue
            reasons = []
            if normalize_phone(li.get("phone", "")) == normalize_phone(lj.get("phone", "")) and li.get("phone"):
                reasons.append("matching phone")
            if normalize_name(li.get("name", "")) == normalize_name(lj.get("name", "")) and li.get("name"):
                reasons.append("matching name")
            if normalize_address(li.get("address", "")) == normalize_address(lj.get("address", "")) and li.get("address"):
                reasons.append("matching address")
            if reasons:
                flagged.append((i, j, "Possible duplicate: " + ", ".join(reasons)))
    return flagged


# ---- Citation Opportunity Discovery -------------------------------------------------------

def find_opportunities(supplied: dict, discovered_sites: set[str],
                       category: str, city: str, state: str, country: str,
                       api_key: str, provider: str = "Tavily",
                       progress=None, cancelled=None) -> tuple[list[dict], list[str]]:
    """Identify directories where no existing listing was found.

    Reuses the existing `discover_directories` logic but filters out any site
    that already appeared in the discovery results.
    """
    # Use existing discover_directories with a minimal "info" that has no existing entries
    fake_info = {"existing": [], "existing_keys": set(discovered_sites), "client": {"website": supplied.get("website", "")}}
    chosen = cd.discover_directories(
        fake_info, category, city, state, country, [],
        api_key, provider, target=15,
        progress=progress, cancelled=cancelled,
    )
    results, errors = chosen
    # Filter to sites not already discovered
    opportunities = []
    for item in results:
        domain = item.get("domain", "")
        if domain in discovered_sites:
            continue
        opportunities.append({
            "site": item.get("site", ""),
            "domain": domain,
            "title": item.get("title", ""),
            "submission_url": item.get("submission_url", ""),
            "free": item.get("free", "Unclear"),
            "cost": item.get("cost", ""),
            "country_fit": item.get("country_fit", ""),
            "has_submit": item.get("has_submit", False),
            "found_via": item.get("found_via", ""),
            "note": "No listing found - check manually",
        })
    return opportunities, errors


# ---- Main Audit Runner --------------------------------------------------------------------

def run_audit(supplied: dict, api_key: str, provider: str = "Tavily",
              progress=None, cancelled=None) -> dict:
    """Run a full citation audit. Returns a dict with all results.

    All results are in-memory and temporary.
    """
    import json
    from concurrent.futures import ThreadPoolExecutor

    name = supplied.get("name", "")
    website = supplied.get("website", "")
    phone = supplied.get("phone", "")
    address = supplied.get("address", "")
    city = supplied.get("city", "")
    state = supplied.get("state", "")
    country = supplied.get("country", "")
    category = supplied.get("category", "")
    alt_names = [a for a in supplied.get("alt_names", []) if a.strip()]
    prev_address = supplied.get("prev_address", "")
    prev_phone = supplied.get("prev_phone", "")

    if not name and not website:
        raise ValueError("Business name or website is required.")

    # Build search queries
    queries: list[str] = []
    if name and city:
        queries.append(f'"{name}" {city} directory')
    if name and phone:
        queries.append(f'{name} {phone} business listing')
    if name and address:
        queries.append(f'"{name}" {address}')
    if website:
        queries.append(f'site:{lbd.normalize_domain(website)} OR {lbd.normalize_domain(website)} business directory')
    for alt in alt_names[:3]:
        if alt and city:
            queries.append(f'"{alt}" {city}')
    if prev_address and name:
        queries.append(f'"{name}" {prev_address}')
    if prev_phone:
        queries.append(f'{name} {prev_phone}')

    # Deduplicate
    queries = list(dict.fromkeys(q for q in queries if q.strip()))

    # Run searches
    search = lbd.brave_search if provider.lower() == "brave" else lbd.tavily_search
    candidates: list[dict] = []
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=4) as pool:
        def run_search(q: str) -> list[dict]:
            try:
                return search(api_key, q, country or "world", 10, "basic", exclude_directories=False)
            except TypeError:
                return search(api_key, q, country or "world", 10)
            except Exception as exc:
                errors.append(f"Search failed: {type(exc).__name__}")
                return []

        futures = [pool.submit(run_search, q) for q in queries]
        for f in futures:
            try:
                results = f.result()
                for item in results:
                    url = item.get("url", "")
                    if url and url not in [c.get("url") for c in candidates]:
                        candidates.append(item)
            except Exception:
                pass

    if progress:
        progress(f"Found {len(candidates)} candidate listings, checking details…", len(candidates))

    # Verify each candidate: fetch the page, extract business info
    listings: list[dict] = []
    checked = 0
    for cand in candidates:
        if cancelled and cancelled():
            break
        url = cand.get("url", "")
        if not url:
            continue
        html = lbd._fetch_html(url, timeout=8)
        if not html:
            continue
        text = lbd._visible_text(html)
        # Check if this page actually references our business
        search_text = text.lower()
        name_lower = (name or "").lower()
        matched = (name_lower in search_text or
                   any(alt.lower() in search_text for alt in alt_names if alt))
        if not matched and website and lbd.normalize_domain(website) in search_text:
            matched = True
        if not matched:
            continue

        # Extract business details from the page
        discovered_name, discovered_phone, discovered_addr = "", "", ""
        # Try to extract phone
        phone_match = re.search(r"(?:(?:\+?\d{1,3}[-.\s]?)?(?:\d{3}[-.\s]?)?\d{3}[-.\s]?\d{3,4})\b", text)
        if phone_match:
            discovered_phone = phone_match.group(0).strip()
        # Try to extract address
        addr_match = re.search(r"\b\d+\s+[A-Z][a-zA-Z]+\s+(?:Street|St|Road|Rd|Avenue|Ave|Drive|Dr|Lane|Ln|Circuit|Cir|Way|Boulevard|Blvd)\b", text)
        if addr_match:
            discovered_addr = addr_match.group(0).strip()

        listings.append({
            "site": url,
            "domain": lbd.normalize_domain(url),
            "name": name,
            "address": discovered_addr,
            "phone": discovered_phone,
            "website": website,
            "evidence": "search result + page content",
            "url": url,
        })
        checked += 1
        if progress:
            progress(f"Checked {checked}/{len(candidates)} listings", checked)

    # Compare NAP — evidence is always "listing page" because only candidates
    # that matched against inspected page content reach this point. Search
    # snippets alone never produce a listing here.
    import dataclasses
    for listing in listings:
        comparisons = compare_nap(supplied, listing, name, evidence_source="listing page")
        listing["nap"] = {k: dataclasses.asdict(v) for k, v in comparisons.items()}
        listing["nap_status"] = nap_status(comparisons)

    # Detect duplicates
    dupes = detect_duplicates(listings)
    dup_map: dict[int, str] = {}
    for i, j, reason in dupes:
        dup_map[i] = reason
        dup_map[j] = reason
    for idx, listing in enumerate(listings):
        listing["duplicate"] = dup_map.get(idx, "")

    # Find opportunities
    discovered_sites = {lbd.normalize_domain(l["site"]) for l in listings}
    progress2 = lambda msg, n, extra=None: None  # no progress in this sub-phase
    opportunities, opp_errors = find_opportunities(
        supplied, discovered_sites, category, city, state, country,
        api_key, provider,
        progress=progress2, cancelled=cancelled,
    )

    errors.extend(opp_errors)

    return {
        "supplied": {k: supplied.get(k, "") for k in ("name", "website", "address", "phone", "city", "state", "country", "category")},
        "listings": listings,
        "duplicates": dupes,
        "opportunities": opportunities,
        "errors": errors,
        "searches_run": len(queries),
        "candidates_checked": checked,
    }


# ---- Export worksheet building ------------------------------------------------------------

def build_audit_summary(supplied: dict, listings: list[dict], opportunities: list[dict], errors: list[str]) -> list[list[Any]]:
    """Build the 'Audit Summary' worksheet rows."""
    consistent = sum(1 for l in listings if l.get("nap_status") == "Consistent")
    inconsistent = sum(1 for l in listings if l.get("nap_status") == "Inconsistent")
    needs_review = sum(1 for l in listings if l.get("nap_status") in ("Needs Review", "Unable to Verify"))
    duplicates = sum(1 for l in listings if l.get("duplicate"))
    rows = [
        ["Field", "Value"],
        ["Audit date", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())],
        ["Business name", supplied.get("name", "")],
        ["Website", supplied.get("website", "")],
        ["Address", supplied.get("address", "")],
        ["Phone", supplied.get("phone", "")],
        ["Country", supplied.get("country", "")],
        ["State / region", supplied.get("state", "")],
        ["City / town", supplied.get("city", "")],
        ["Category", supplied.get("category", "")],
        ["Existing citations found", len(listings)],
        ["Consistent listings", consistent],
        ["Inconsistent listings", inconsistent],
        ["Needs review", needs_review],
        ["Possible duplicates", duplicates],
        ["Proposed opportunities", len(opportunities)],
        ["Errors / warnings", len(errors)],
    ]
    return rows


def build_existing_citations(listings: list[dict]) -> list[list[Any]]:
    """Build the 'Existing Citations' worksheet rows."""
    rows = [["Directory", "Listing URL", "Business Name", "Address", "Phone", "Website", "NAP Status", "Duplicate Status", "Evidence", "Recommended Action"]]
    for l in listings:
        dup = l.get("duplicate", "")
        action = "Verify NAP details" if l.get("nap_status") == "Consistent" else ("Correct listing" if l.get("nap_status") == "Inconsistent" else "Review manually")
        if dup:
            action = "Resolve duplicate"
        rows.append([
            l.get("site", ""),
            l.get("url", ""),
            l.get("name", ""),
            l.get("address", ""),
            l.get("phone", ""),
            l.get("website", ""),
            l.get("nap_status", ""),
            dup,
            l.get("evidence", ""),
            action,
        ])
    return rows


def build_nap_inconsistencies(listings: list[dict]) -> list[list[Any]]:
    """Build the 'NAP Inconsistencies' worksheet rows."""
    rows = [["Directory", "Field", "Supplied Value", "Discovered Value", "Status", "Evidence Source"]]
    for l in listings:
        nap = l.get("nap", {})
        for field_name in ("name", "address", "phone", "website"):
            comp = nap.get(field_name)
            if not comp:
                continue
            if comp.status in ("Inconsistent", "Needs Review"):
                rows.append([
                    l.get("site", ""),
                    field_name.title(),
                    comp.supplied,
                    comp.discovered,
                    comp.status,
                    comp.source,
                ])
    return rows


def build_possible_duplicates(listings: list[dict], dupes: list[tuple[int, int, str]]) -> list[list[Any]]:
    """Build the 'Possible Duplicates' worksheet rows."""
    seen: set[tuple[int, int]] = set()
    rows = [["Directory", "Listing 1", "Listing 2", "Reason", "Recommended Action"]]
    for i, j, reason in dupes:
        if (i, j) in seen:
            continue
        seen.add((i, j))
        li, lj = listings[i], listings[j]
        action = "Verify they are separate branches" if "branch" in reason.lower() else "Merge or remove duplicate"
        rows.append([
            li.get("site", ""),
            li.get("name", ""),
            lj.get("name", ""),
            reason,
            action,
        ])
    return rows


def build_proposed_opportunities(opportunities: list[dict]) -> list[list[Any]]:
    """Build the 'Proposed Opportunities' worksheet rows."""
    rows = [["Directory", "Listing URL", "Submission URL", "Category Fit", "Country Fit", "Cost", "Confidence", "Note"]]
    for o in opportunities:
        rows.append([
            o.get("title", ""),
            o.get("site", ""),
            o.get("submission_url", ""),
            o.get("category_fit", ""),
            o.get("country_fit", ""),
            o.get("cost", ""),
            o.get("confidence", ""),
            o.get("note", ""),
        ])
    return rows


def build_all_worksheets(supplied: dict, listings: list[dict], opportunities: list[dict],
                         dupes: list[tuple[int, int, str]], errors: list[str]) -> dict[str, list[list[Any]]]:
    """Build all five audit export worksheets."""
    return {
        "Audit Summary": build_audit_summary(supplied, listings, opportunities, errors),
        "Existing Citations": build_existing_citations(listings),
        "NAP Inconsistencies": build_nap_inconsistencies(listings),
        "Possible Duplicates": build_possible_duplicates(listings, dupes),
        "Proposed Opportunities": build_proposed_opportunities(opportunities),
    }
