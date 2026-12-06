from __future__ import annotations
import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from types import SimpleNamespace
from tavily import TavilyClient

from safe_http import safe_fetch, SafeHTTPError


def tavily_search(api_key: str, query: str, country: str, max_results: int = 10, depth: str = "advanced", exclude_directories: bool = True) -> list[dict[str, str]]:
    client = TavilyClient(api_key=api_key)
    extra = {"exclude_domains": sorted(AGGREGATOR_DOMAINS)[:100]} if exclude_directories else {}
    try: response = client.search(query=query, search_depth=depth, max_results=max_results, **extra)
    except TypeError: response = client.search(query=query, search_depth=depth, max_results=max_results)
    return [{"title": item.get("title", ""), "url": item.get("url", ""), "snippet": item.get("content", "")} for item in response.get("results", [])]


def brave_search(api_key: str, query: str, country: str, max_results: int = 10, depth: str = "advanced") -> list[dict[str, str]]:
    request = Request("https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query, "count": max_results}), headers={"Accept": "application/json", "X-Subscription-Token": api_key, "User-Agent": "LocalCitationAutomation/1.0"})
    with urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))
    return [{"title": item.get("title", ""), "url": item.get("url", ""), "snippet": item.get("description", "")} for item in data.get("web", {}).get("results", [])]


def normalize_domain(url: str) -> str:
    """Normalise a URL to its registrable domain (lowercase, no www, no trailing dot)."""
    raw = url.strip().lower()
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower().removeprefix("www.")
    return host.rstrip(".")


def normalize_url(url: str) -> str:
    """Canonical URL form for deduplication: https, no fragment, no tracking params, no trailing slash.

    Handles:
    - http → https normalisation
    - query string stripping of known tracking parameters (utm_*, fbclid, gclid, etc.)
    - fragment removal
    - trailing slash removal on path (except root)
    - www subdomain stripping
    """
    raw = url.strip().lower()
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlparse(raw)
    host = (parts.hostname or "").removeprefix("www.")
    # Strip known tracking / session parameters
    TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
                        "fbclid", "gclid", "ref", "referrer", "source", "session", "token",
                        "sid", "sessionid", "s", "ref_url", "refUrl", "affiliate", "aff", "aff_id"}
    query_pairs = []
    for pair in parts.query.split("&"):
        if not pair:
            continue
        key = pair.split("=", 1)[0].lower()
        if key in TRACKING_PARAMS:
            continue
        query_pairs.append(pair)
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    netloc = host
    query = "&".join(query_pairs)
    return f"https://{netloc}{path}" + (f"?{query}" if query else "")

CATEGORY_SYNONYMS = {
    "swimming pool contractor": {"swimming", "pool", "pools", "poolbuilder", "poolbuilders", "poolconstruction", "poolinstallation"},
    "digital marketing": {"digital", "marketing", "seo", "search", "advertising", "agency"},
}


def _relevant_business(lead, category: str, evidence: str = "") -> bool:
    text = f"{lead.business_name} {evidence}".lower(); normalized = re.sub(r"[^a-z0-9 ]", " ", text)
    words = [word for word in re.findall(r"[a-z0-9]+", category.lower()) if len(word) > 3]
    required = CATEGORY_SYNONYMS.get(category.strip().lower(), set(words))
    hits = sum(1 for word in required if word in normalized.replace(" ", "") or re.search(rf"\b{re.escape(word)}\b", normalized))
    return hits >= 1 if required else True


AGGREGATOR_DOMAINS = {
    "yelp.com", "yelp.com.au", "yellowpages.com", "yellowpages.com.au", "truelocal.com.au", "hotfrog.com.au", "hotfrog.com",
    "clutch.co", "designrush.com", "goodfirms.co", "sortlist.com", "upcity.com", "themanifest.com", "agencyspotter.com",
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "youtube.com", "tiktok.com", "pinterest.com",
    "reddit.com", "quora.com", "wikipedia.org", "indeed.com", "seek.com.au", "glassdoor.com", "hipages.com.au",
    "oneflare.com.au", "airtasker.com", "productreview.com.au", "localsearch.com.au", "startlocal.com.au", "word-of-mouth.com.au",
    "tripadvisor.com", "tripadvisor.com.au", "bbb.org", "angi.com", "thumbtack.com", "houzz.com", "houzz.com.au", "expertise.com",
    "threebestrated.com.au", "threebestrated.com", "google.com", "maps.google.com", "bing.com", "medium.com", "nextdoor.com",
    # business directories / company databases / listing platforms
    "mapquest.com", "dnb.com", "wheree.com", "cylex.com.au", "cylex-australia.com", "yellow.place", "kompass.com", "aussieweb.com.au",
    "brownbook.net", "find-us-here.com", "n49.com", "manta.com", "chamberofcommerce.com", "opencorporates.com", "abr.business.gov.au",
    "crunchbase.com", "zoominfo.com", "bizapedia.com", "rocketreach.co", "apollo.io", "signalhire.com", "cbinsights.com", "owler.com",
    "jora.com", "gumtree.com.au", "serviceseeking.com.au", "bark.com", "agencyvista.com", "digitalagencynetwork.com", "topseos.com",
    "semrush.com", "whitepages.com.au", "superpages.com", "nicelocal.com", "nicelocal.com.au", "infobel.com", "tuugo.com.au", "tuugo.us",
    "cybo.com", "showmelocal.com", "ourbis.com", "ourbis.com.au", "localbusinessguide.com.au", "australia247.info", "hotfrog.co.uk",
    "businesslist.com.au", "auspages.com.au", "pureprofile.com", "yably.com.au", "fyple.com.au", "brownbook.com", "freeindex.co.uk",
    "bni.com.au", "bnims.com.au", "bni.com", "eventbrite.com", "eventbrite.com.au", "meetup.com", "trustpilot.com", "au.trustpilot.com",
    "f6s.com", "sitejabber.com", "glassdoor.com.au", "ziprecruiter.com", "craft.co", "pitchbook.com", "dataforseo.com", "similarweb.com",
    # jobs
    "seek.com", "talent.com", "smartrecruiters.com", "careerone.com.au", "adzuna.com.au", "jooble.org", "jobted.com.au", "workforceaustralia.gov.au",
    "lever.co", "greenhouse.io", "workable.com", "employmenthero.com", "applytojob.com", "linkedin.cn",
    # maps / places / review & booking platforms
    "mapcarta.com", "wanderlog.com", "foursquare.com", "waze.com", "here.com", "apple.com", "local.com.au", "dlook.com.au", "wordofmouth.com.au",
    "fresha.com", "booksy.com", "vagaro.com", "treatwell.com.au", "treatwell.co.uk", "mindbodyonline.com", "mindbody.io", "timely.com.au", "gettimely.com",
    "bookwell.com.au", "setmore.com", "simplybook.me", "styleseat.com", "schedulicity.com", "healthengine.com.au", "hotdoc.com.au", "halaxy.com",
    "cliniko.com", "nookal.com", "whatclinic.com", "ratemds.com", "healthshare.com.au", "healthdirect.gov.au", "naturaltherapypages.com.au",
    "therapytribe.com", "psychologytoday.com", "findahealthcareprofessional.com.au", "massagefinder.com.au", "bookme.com.au", "groupon.com.au",
    "scoopon.com.au", "realestate.com.au", "domain.com.au", "businessesforsale.com.au", "linktr.ee", "beacons.ai", "carrd.co",
    # document / content hosting
    "issuu.com", "scribd.com", "yumpu.com", "slideshare.net", "pdfcoffee.com", "dokumen.pub", "calameo.com", "flipsnack.com", "anyflip.com",
    "fliphtml5.com", "docplayer.net", "studocu.com", "coursehero.com", "academia.edu", "researchgate.net", "prezi.com", "google.com.au",
    "archive.org", "pinterest.com.au",
    # (free website builders such as wixsite.com / wordpress.com / weebly.com are NOT blocked: small businesses use them)
}
NON_BUSINESS_TLDS = (".org", ".org.au", ".gov", ".gov.au", ".edu", ".edu.au", ".asn.au", ".id.au", ".org.nz", ".govt.nz", ".org.uk", ".gov.uk")
LISTING_PATH = re.compile(r"/(?:biz|listing|listings|company-profile|companies|profile|profiles|directory|place|places|members?|business-directory|local|find|search|categories|category|tag|tags|location|locations)/[^/]+", re.I)
LISTING_HOST = re.compile(r"^(?:members|directory|listings?|find|search|local|business|companies|jobs?|careers?|apply|hiring|book|booking|bookings|au|en-au|uk|nz|us)\.", re.I)
NON_BUSINESS_TITLE = re.compile(r"\b(?:chapter|networking|chamber of commerce|association|council|tourism|visit\s+[A-Z]\w+|business directory|jobs? in|careers? at|vacanc(?:y|ies)|wikipedia|government|university|tafe|school of|course|courses|training program)\b")
LISTING_PAGE_PHRASES = ("claim this business", "claim this listing", "claim your listing", "is this your business", "own this business", "add your business", "list your business", "add a business", "write a review", "businesses near", "similar businesses", "nearby businesses", "people also viewed", "report incorrect", "suggest an edit", "improve this listing", "company profile", "business profile")
LISTICLE_PATTERN = re.compile(
    r"\btop\s+\d+\b|\b\d+\s+(?:best|top)\b"
    r"|^\s*(?:the\s+)?(?:best|top)\b[^|\-–—]*\b(?:agencies|companies|contractors|services|businesses|providers|firms|experts)\b[^|\-–—]*\b(?:in|for|near|of)\b"
    r"|\b(?:best|top)\b.*\b20\d\d\b|\b(?:business directory|near me|list of)\b",
    re.I,
)


def _is_aggregator(url: str, title: str) -> bool:
    """True for anything that is not a business's own website: directories, listing pages, associations, lists."""
    domain = normalize_domain(url)
    if any(domain == item or domain.endswith("." + item) for item in AGGREGATOR_DOMAINS): return True
    if domain.endswith(NON_BUSINESS_TLDS) or LISTING_HOST.match(domain): return True
    if LISTING_PATH.search(urlparse(url if "://" in url else "https://" + url).path or ""): return True
    return bool(LISTICLE_PATTERN.search(title or "") or NON_BUSINESS_TITLE.search(title or ""))


def _looks_like_listing_page(html: str) -> bool:
    """A directory/listing page about a business, rather than the business's own website."""
    text = _visible_text(html).lower() if html else ""
    return sum(phrase in text for phrase in LISTING_PAGE_PHRASES) >= 2


NAME_KEY_STOPWORDS = {"pty", "ltd", "limited", "inc", "llc", "co", "the", "au", "australia", "and"}


def _name_key(name: str) -> str:
    """Comparable form of a business name: 'The Coastal Co. Pty Ltd' -> 'coastal'."""
    words = [w for w in re.findall(r"[a-z0-9]+", (name or "").lower().replace("&", " and ")) if w not in NAME_KEY_STOPWORDS]
    return "".join(words)[:40]


def _domain_matches_name(name: str, url: str) -> bool:
    key = _name_key(name); stem = re.sub(r"[^a-z0-9]", "", _domain_name(url).lower())
    return bool(key) and (key[:8] in stem or stem[:8] in key)


def _query_variations(category: str, town: str, state: str, country: str, mode: str, radius_km: int, suburbs: list[str]) -> list[str]:
    mode = mode.lower()
    terms = [category] if mode == "quick" else [category, f"{category} company", f"{category} services", f"{category} agency", f"{category} business", f"local {category}"]
    queries = [f"{term} {town} {state} {country}" for term in terms]
    if mode != "quick":
        queries += [f"{category} near {town} {state}", f"{category} within {radius_km} km of {town} {state}", f"{category} {town} contact phone"]
    for suburb in suburbs:
        queries += [f"{category} {suburb} {state}", f"{category} company {suburb} {state}"]
    return list(dict.fromkeys(queries))


def _suburbs_within(known, town, state, country, radius_km, limit):
    """Nearby suburb names within radius_km: from the browser-supplied list when given, else OpenStreetMap."""
    if known:   # an empty list means the browser lookup failed, not that there are no suburbs
        return [name for name, km in known if km <= radius_km and name.lower() != town.lower()][:limit]
    return nearby_suburbs(town, state, country, radius_km, limit=limit)


def nearby_suburbs(town: str, state: str, country: str, radius_km: int, limit: int = 15) -> list[str]:
    """Real nearby suburbs/towns, closest first: bundled data for Australia, else OpenStreetMap. [] if unknown."""
    center = place_locate(town, state, country)
    if center: return [name for name, _ in place_nearby(center, radius_km, country) if name.lower() != town.strip().lower()][:limit]
    headers = {"User-Agent": "LocalCitationAutomation/1.0"}
    try:
        url = "https://nominatim.openstreetmap.org/search?" + urlencode({"q": f"{town}, {state}, {country}", "format": "json", "limit": 1})
        with urlopen(Request(url, headers=headers), timeout=10) as response:
            places = json.loads(response.read().decode("utf-8"))
        if not places: return []
        lat, lon = float(places[0]["lat"]), float(places[0]["lon"])
        query = f'[out:json][timeout:20];node(around:{radius_km * 1000},{lat},{lon})[place~"^(suburb|town|village|city)$"][name];out;'
        elements = None
        for server in ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"):
            try:
                with urlopen(Request(server, data=urlencode({"data": query}).encode(), headers=headers), timeout=25) as response:
                    elements = json.loads(response.read().decode("utf-8")).get("elements", []); break
            except Exception:
                continue
        if not elements: return []
        elements.sort(key=lambda e: (e["lat"] - lat) ** 2 + (e["lon"] - lon) ** 2)
        names = [e["tags"]["name"] for e in elements if e["tags"]["name"].strip().lower() != town.strip().lower()]
        return list(dict.fromkeys(names))[:limit]
    except Exception:
        return []

LEAD_COLUMNS = ["Lead #", "Business Name", "Business Category", "Full Address", "Town", "State", "Country", "Phone", "Email", "Website", "Google Maps URL", "Google Place ID", "GBP Link", "GBP Link Status", "Social Media URLs", "GBP Claimed Status", "Last Review Date", "Owner Name", "Years in Business", "Trade Type", "Current Map Pack Ranking", "Est. Google Rating", "Est. Google Reviews", "Top GBP Issues", "Priority", "Research Round", "Best Contact Method", "Outreach Status", "Lead Source", "Date Discovered", "Website HTTPS Status", "Mobile-Friendly Status", "Page Title Status", "Meta Description Status", "LocalBusiness Schema Status", "Site Response Time (sec)", "NAP Consistency Status", "Local Landing Pages Status", "SEO Opportunity Level", "SEO Opportunity Summary", "Pitch Hook", "Source URL", "Search Query"]

@dataclass
class LocalBusinessLead:
    business_name: str; town: str; state: str; country: str = ""; business_category: str = ""; full_address: str = "Not found"; google_maps_url: str = "Not found"; place_id: str = "Not found"; gbp_link: str = "Not found"; gbp_link_status: str = "Not found"; social_media_urls: str = "Not found"; gbp_claimed_status: str = "Not verified"; last_review_date: str = "Not found"; lead_source: str = "Public search result"; website_https_status: str = "Not checked"; mobile_friendly_status: str = "Not checked"; page_title_status: str = "Not checked"; meta_description_status: str = "Not checked"; localbusiness_schema_status: str = "Not checked"; site_response_time: str = "Not checked"; nap_consistency_status: str = "Not checked"; local_landing_pages_status: str = "Not checked"; seo_opportunity_level: str = ""; seo_opportunity_summary: str = ""; phone: str = "Not found"; email: str = "Not found"; website: str = "None found"; owner_name: str = "Not publicly named"; years_in_business: str = "Not found"; trade_type: str = ""; map_pack_ranking: str = "Not available from this search provider"; rating: float = 0.0; reviews: int = 0; issues: str = ""; priority: str = "MEDIUM"; research_round: str = "Round 1"; contact_method: str = "Phone"; outreach_status: str = ""; date_researched: str = ""; pitch_hook: str = ""; source_url: str = ""; search_query: str = ""
    def row(self, number: int) -> list[object]:
        values=asdict(self); return [number]+[values[key] for key in ("business_name","business_category","full_address","town","state","country","phone","email","website","google_maps_url","place_id","gbp_link","gbp_link_status","social_media_urls","gbp_claimed_status","last_review_date","owner_name","years_in_business","trade_type","map_pack_ranking","rating","reviews","issues","priority","research_round","contact_method","outreach_status","lead_source","date_researched","website_https_status","mobile_friendly_status","page_title_status","meta_description_status","localbusiness_schema_status","site_response_time","nap_consistency_status","local_landing_pages_status","seo_opportunity_level","seo_opportunity_summary","pitch_hook","source_url","search_query")]

def _phone(text):
    for match in re.finditer(r"(?:\+?\(?\d[\d(). -]{7,}\d)",text):
        value=re.sub(r"(?:\s+\d\.\d{1,2})+$","",match.group(0)).strip()
        if len(re.sub(r"\D","",value))>=8: return value
    return "Not found"
def _email(text):
    match=re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",text); return match.group(0) if match else "Not found"
def _rating(text):
    values=[float(value) for value in re.findall(r"(?<![\d.])([0-5](?:\.\d{1,2})?)\s*(?:/\s*5|out of 5|stars?)",text,re.I)]; return max(values) if values else None
def _safe_int(value: object, default: int = 0) -> int:
    try:
        cleaned = re.sub(r"[^0-9]", "", str(value or "")); return int(cleaned) if cleaned else default
    except (TypeError, ValueError): return default
def _reviews(text: str) -> int:
    matches=re.findall(r"(?:([\d,]+)\s*(?:Google\s+)?reviews?|reviews?\s*[:\-]?\s*([\d,]+))",text,re.I); return max((_safe_int(a or b) for a,b in matches),default=0)
def _business_name(title,url):
    value=re.split(r"\s*[|–—-]\s*",title,maxsplit=1)[0].strip(); return value or (urlparse(url).hostname or "Unknown business").removeprefix("www.")
GENERIC_NAME_WORDS = {"best","top","leading","local","professional","affordable","expert","experts","agency","agencies","company","companies","services","service","solutions","business","businesses","small","near","me","and","the","for","in","of","a","your","our","home","welcome","to","australia","australian","official","site","website","contact","us","about","page","group","team","specialists","specialist","provider","providers","it","builder","builders","installer","installers","installation","contractor","contractors","construction","repair","repairs","maintenance","design","designers","cheap","quality","trusted","certified","licensed","pros","online","web","website","websites","development","developer","developers","seo","creative","branding","media","advertising","social","marketing","digital","consultant","consultants","consulting","studio","firm","specialists","near","melbourne","sydney","brisbane","perth","adelaide"}


def _clean_name(value: str) -> str:
    import html as _html
    value = _html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return re.sub(r"\s+", " ", value).strip(" -|–—:·•\t")


def _is_generic_name(name: str, category: str = "", town: str = "", state: str = "", country: str = "") -> bool:
    """True when a 'name' is really a description, e.g. 'Digital Marketing Agency in Australia'."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    if not words or len(name) > 70 or len(words) > 6: return True
    if words[0] in {"how", "what", "why", "when", "where", "privacy", "terms", "contact", "about", "meet", "blog", "our", "your", "page", "services", "service", "home", "welcome"}: return True
    filler = set(GENERIC_NAME_WORDS) | set(re.findall(r"[a-z0-9]+", f"{category} {town} {state} {country}".lower())) | CATEGORY_SYNONYMS.get(category.strip().lower(), set())
    if all(word in filler or word.isdigit() for word in words): return True
    place = re.search(r"\s(?:in|near|across|throughout)\s+[A-Z]", name or "")
    if place:
        before = re.findall(r"[a-z0-9]+", name[:place.start()].lower())
        return not before or all(word in filler for word in before)
    return False


def _site_name(html: str, declared_only: bool = False) -> list[str]:
    """Business-name candidates declared by the website itself, most reliable first."""
    candidates: list[str] = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.I | re.S):
        try: data = json.loads(block.strip())
        except Exception: continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list): stack.extend(item); continue
            if not isinstance(item, dict): continue
            stack.extend(item.get("@graph", []) if isinstance(item.get("@graph"), list) else [])
            types = item.get("@type", []); types = [types] if isinstance(types, str) else types if isinstance(types, list) else []
            if isinstance(item.get("name"), str) and any(t in {"Organization", "LocalBusiness", "ProfessionalService", "Corporation", "WebSite"} or t.endswith("Business") or t.endswith("Store") or t.endswith("Contractor") for t in types if isinstance(t, str)):
                candidates.append(item["name"])
    for pattern in (r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)', r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name',
                    r'<meta[^>]+name=["\']application-name["\'][^>]+content=["\']([^"\']+)', r'<img[^>]+class=["\'][^"\']*logo[^"\']*["\'][^>]+alt=["\']([^"\']{2,60})'):
        candidates += re.findall(pattern, html, re.I)
    if not declared_only:
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        if title: candidates += re.split(r"\s+[|–—-]\s+|\s*[|–—]\s*", title.group(1))[::-1]
    parts = [part for c in candidates for part in re.split(r"\s+[|–—-]\s+|\s*[|–—]\s*", _clean_name(c))]
    return [name for name in (_clean_name(c) for c in parts) if name and not re.search(r"\blogo\b", name, re.I)]


def _domain_name(url: str) -> str:
    host = normalize_domain(url)
    stem = re.sub(r"\.(?:com|net|org|biz|co|info)(?:\.[a-z]{2})?$|\.[a-z]{2,3}$", "", host).split(".")[-1]
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", stem) if part) or host


def _copyright_holder(html: str) -> str:
    text = _visible_text(html)
    match = re.search(r"(?:©|&copy;|\(c\)|copyright)\s*(?:\d{4}(?:\s*[-–]\s*\d{4})?\s*)?(?:by\s+)?([A-Z0-9][\w&.'’ -]{1,48}?)(?=\s*(?:pty\.?|ltd\.?|limited|inc\.?|llc|\.|,|\||-|–|all rights|$|\n))", text, re.I)
    name = _clean_name(match.group(1)) if match else ""
    return "" if re.search(r"\b(?:all rights|rights reserved|reserved|copyright|privacy|terms|website by|designed by|powered by|site by)\b", name, re.I) else name


def _brand_from_text(html: str, url: str) -> str:
    """The brand as written on the page, matched to the domain: oacdigital.com.au -> 'OAC Digital'."""
    stem = re.sub(r"[^a-z0-9]", "", _domain_name(url).lower())
    if len(stem) < 4 or not html: return ""
    pattern = r"\b" + r"[\s.\-]?".join(re.escape(ch) for ch in stem) + r"\b"
    counts: dict[str, int] = {}
    for match in re.finditer(pattern, _visible_text(html), re.I):
        value = re.sub(r"\s+", " ", match.group(0)).strip()
        if value.lower() == value or value.upper() == value and len(value) > 6: weight = 1   # all-lower (urls/emails) or shouting
        else: weight = 3
        counts[value] = counts.get(value, 0) + weight
    if not counts: return ""
    best = max(counts, key=counts.get)
    return _domain_name(url) if best.lower() == best else best


def choose_business_name(title: str, url: str, html: str = "", category: str = "", town: str = "", state: str = "", country: str = "") -> str:
    generic = lambda n: _is_generic_name(n, category, town, state, country)
    split = lambda value: [_clean_name(part) for part in re.split(r"\s+[|–—-]\s+|\s*[|–—]\s*", value or "")]
    page_title = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    title_parts = [part for part in split(page_title.group(1) if page_title else "") + split(title) if part and not generic(part) and "," not in part]
    # 1) the name the site declares (schema.org, og:site_name, application-name, logo alt)
    for name in _site_name(html, declared_only=True):
        if not generic(name): return name
    # 2) a title part that matches the domain
    for part in title_parts:
        if url and _domain_matches_name(part, url): return part
    # 3) the copyright holder, 4) the brand written on the page
    for name in (_copyright_holder(html), _brand_from_text(html, url)):
        if name and not generic(name) and len(name.split()) <= 6: return name
    # 5) any other non-generic title part
    if title_parts: return title_parts[0]
    declared = [name for name in _site_name(html, declared_only=True) if len(name.split()) <= 6 and name.lower() not in {"home", "welcome"}]
    if declared: return declared[0]
    return _domain_name(url) if url else (_clean_name(title) or "Unknown business")


def _audit_website(url,phone,town):
    if not url or url=="None found": return {key:"No website" for key in ("https","mobile","title","meta_desc","schema","speed","nap","landing")}
    target=url if "://" in url else "https://"+url; start=time.time()
    if _host_dead(target): return {key:"Could not verify" for key in ("https","mobile","title","meta_desc","schema","nap","landing")}|{"speed":"Failed: site unreachable"}
    try:
        use_tls = target.startswith("https://")
        with safe_fetch(target, max_size=250000, timeout=PAGE_TIMEOUT+1) as response:
            final_url = response.url or target
            html = response.read(250000).decode("utf-8","ignore")
        clean = '' if _is_challenge_page(html) else html; _remember(final_url, clean); _remember(target, clean)
        if _is_challenge_page(html): return {key:"Could not verify (site blocks automated checks)" for key in ("https","mobile","title","meta_desc","schema","nap","landing")}|{"speed":"Could not verify (bot protection)"}
        title=re.search(r"<title[^>]*>(.*?)</title>",html,re.I|re.S); description=re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',html,re.I|re.S); digits=re.sub(r"\D",'',phone)
        return {"_html":html,"https":"Secure (HTTPS)" if (use_tls or str(final_url).startswith("https://")) else "Insecure (HTTP only)","mobile":"Mobile viewport configured" if re.search(r'<meta[^>]+name=["\']viewport["\']',html,re.I) else "Missing mobile viewport tag","title":"Present" if title and len(title.group(1).strip())>=15 else "Missing / weak title","meta_desc":"Present" if description and len(description.group(1).strip())>=30 else "Missing / too short","schema":"LocalBusiness detected" if re.search(r'["\']@type["\']\s*:\s*["\'](?:LocalBusiness|Plumber|HVACBusiness)',html,re.I) else "Missing LocalBusiness schema","speed":f"{round(time.time()-start,2)}s","nap":"Phone verified on site" if digits and digits in re.sub(r"\D",'',html) else "Phone mismatch / missing on site","landing":"Local landing signals detected" if re.search(r'(?:areas?|service-area|locations?)',html,re.I) else "No visible local area pages"}
    except SafeHTTPError:
        _remember(target, None); return {key:"Could not verify" for key in ("https","mobile","title","meta_desc","schema","nap","landing")}|{"speed":"Failed: blocked or unreachable"}
    except Exception as exc:
        if getattr(exc,'code',None) is None: _remember(target,None)
        return {key:"Could not verify" for key in ("https","mobile","title","meta_desc","schema","nap","landing")}|{"speed":f"Failed: {type(exc).__name__}"}
COUNTRY_REGIONS = {"australia": "AU", "new zealand": "NZ", "united states": "US", "usa": "US", "united states of america": "US", "united kingdom": "GB", "uk": "GB", "england": "GB", "canada": "CA", "philippines": "PH", "ireland": "IE", "singapore": "SG", "india": "IN", "south africa": "ZA"}
JUNK_EMAIL = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|css|js)$|@(?:\d+x|example\.|domain\.|email\.|yourdomain|sentry|wixpress|.*\.wix\.com)|^(?:name|your|user|username|email|john|jane)@", re.I)
AU_ADDRESS = re.compile(r"((?:(?:Level|Suite|Unit|Shop)\s+\d+[A-Za-z]?(?:,\s*|/|\s+))?\d+[A-Za-z]?(?:[-/]\d+[A-Za-z]?)?\s+[A-Z][A-Za-z' ]{1,40}?\s(?:Street|St|Road|Rd|Avenue|Ave|Drive|Dr|Highway|Hwy|Parade|Pde|Court|Ct|Place|Pl|Lane|Ln|Boulevard|Blvd|Way|Crescent|Cres|Terrace|Tce|Close|Esplanade|Grove|Circuit|Cct)\.?,?\s+[A-Z][A-Za-z ]{1,30}?,?\s+(?:VIC|NSW|QLD|WA|SA|TAS|ACT|NT)\s+\d{4})")


STREET_TYPES = r"(?:Street|St|Road|Rd|Avenue|Ave|Drive|Dr|Highway|Hwy|Boulevard|Blvd|Lane|Ln|Way|Court|Ct|Place|Pl|Parkway|Pkwy|Circle|Cir|Terrace|Crescent|Close|Square|Sq)"
# US / Canada: "123 Main St, Austin, TX 78701" / "100 King St W, Toronto, ON M5X 1A9"
NA_ADDRESS = re.compile(rf"(\d+[A-Za-z]?\s+[A-Z][A-Za-z0-9' .]{{1,40}}?\s{STREET_TYPES}\.?(?:\s+[NSEW]\.?)?(?:,?\s+(?:Suite|Ste|Unit|#)\s*[\w-]+)?,?\s+[A-Z][A-Za-z .'-]{{1,30}},?\s+(?:[A-Z]{{2}})\s+(?:\d{{5}}(?:-\d{{4}})?|[A-Z]\d[A-Z]\s?\d[A-Z]\d))")
# UK: "12 High Street, Manchester M1 1AE"
UK_ADDRESS = re.compile(rf"(\d+[A-Za-z]?\s+[A-Z][A-Za-z' .]{{1,40}}?\s{STREET_TYPES}\.?,?\s+[A-Z][A-Za-z .'-]{{1,30}},?\s+[A-Z]{{1,2}}\d[A-Z\d]?\s?\d[A-Z]{{2}})")


def _region(country: str) -> str | None:
    value = (country or "").strip()
    return country_code(value) or COUNTRY_REGIONS.get(value.lower()) or (value.upper() if len(value) == 2 else None)


def _format_phone(raw: str, region: str | None) -> str:
    """Validate and format a phone number; returns '' when it isn't a real phone number."""
    import phonenumbers
    raw = (raw or "").strip()
    attempts = [raw]
    digits = re.sub(r"\D", "", raw)
    if not raw.startswith("+") and region:
        code = str(phonenumbers.country_code_for_region(region))
        if digits.startswith(code) and len(digits) > len(code) + 6: attempts.append("+" + digits)
    for attempt in attempts:
        try: number = phonenumbers.parse(attempt, region)
        except Exception: continue
        if phonenumbers.is_valid_number(number):
            local = region and phonenumbers.region_code_for_number(number) == region
            return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.NATIONAL if local else phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    return ""


def _decode_cfemail(encoded: str) -> str:
    try:
        key = int(encoded[:2], 16); return "".join(chr(int(encoded[i:i + 2], 16) ^ key) for i in range(2, len(encoded), 2))
    except ValueError: return ""


def _visible_text(html: str) -> str:
    import html as _html
    text = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>|</(?:p|div|li|h\d|span|a|td)>", "\n", text)
    return _html.unescape(re.sub(r"<[^>]+>", " ", text))


def _jsonld_items(html: str) -> list[dict]:
    items, stack = [], []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.I | re.S):
        try: stack.append(json.loads(block.strip()))
        except Exception: continue
    while stack:
        item = stack.pop()
        if isinstance(item, list): stack.extend(item)
        elif isinstance(item, dict):
            items.append(item)
            for value in item.values():
                if isinstance(value, (list, dict)): stack.append(value)
    return items


def extract_contacts(html: str, country: str = "", website: str = "") -> dict[str, str]:
    """Phone, email and address found in a web page. Missing values are ''."""
    import html as _html
    from urllib.parse import unquote
    region = _region(country); phones: list[str] = []; emails: list[str] = []; addresses: list[str] = []
    items = _jsonld_items(html)
    # 1) explicit links and structured data (most reliable)
    phones += [unquote(_html.unescape(v)) for v in re.findall(r'href=["\']tel:([^"\']+)', html, re.I)]
    phones += [str(i["telephone"]) for i in items if isinstance(i.get("telephone"), (str, int))]
    emails += [unquote(_html.unescape(v)).split("?")[0] for v in re.findall(r'href=["\']mailto:([^"\']+)', html, re.I)]
    emails += [_decode_cfemail(v) for v in re.findall(r'data-cfemail=["\']([0-9a-fA-F]+)', html)]
    emails += [_decode_cfemail(v) for v in re.findall(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)', html)]
    emails += [str(i["email"]).removeprefix("mailto:") for i in items if isinstance(i.get("email"), str)]
    for item in items:
        address = item.get("address")
        if isinstance(address, dict):
            parts = [address.get(k) for k in ("streetAddress", "addressLocality", "addressRegion", "postalCode")]
            street = str(address.get("streetAddress") or "")
            if re.search(r"\d", street) and re.search(r"[A-Za-z]{3}", street): addresses.append(", ".join(str(p).strip() for p in parts if p))
        elif isinstance(address, str) and re.search(r"\d", address): addresses.append(address)
    # 2) visible page text
    text = _visible_text(html)
    try:
        import phonenumbers
        for match in phonenumbers.PhoneNumberMatcher(text, region or "AU", leniency=phonenumbers.Leniency.VALID):
            context = text[max(0, match.start - 12):match.start].lower()
            if not re.search(r"\b(?:abn|acn|licen[cs]e|lic\.?|reg\.?|no\.)\s*[:#]?\s*$", context): phones.append(match.raw_string)
    except Exception:
        pass
    emails += re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}", re.sub(r"\\?u00[0-9a-fA-F]{2}", " ", text))
    addresses += [re.sub(r"\s+", " ", a) for pattern in (AU_ADDRESS, NA_ADDRESS, UK_ADDRESS) for a in pattern.findall(text)]
    # clean up, keep first valid of each
    phone = next((f for f in (_format_phone(p, region) for p in phones) if f), "")
    clean = [e.strip().strip(".").lower() for e in emails if e and "@" in e]
    clean = [e for e in dict.fromkeys(clean) if re.fullmatch(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", e) and not JUNK_EMAIL.search(e)]
    domain = normalize_domain(website) if website else ""
    clean.sort(key=lambda e: (not (domain and e.endswith("@" + domain)), not re.match(r"(?:hello|info|enquiries|contact|admin|office|sales)@", e)))
    return {"phone": phone, "email": clean[0] if clean else "", "address": addresses[0].strip(" ,") if addresses else ""}


CHALLENGE_PAGE = re.compile(r"<title[^>]*>\s*(?:one moment,? please|just a moment|attention required|access denied|checking your browser|please wait|ddos protection|security check|are you a robot|robot or human)|cf-browser-verification|challenge-platform|sgcaptcha|_incapsula_resource|/cdn-cgi/challenge", re.I)


def _is_challenge_page(html: str) -> bool:
    """Bot-protection screens (Cloudflare, SiteGround, Incapsula...) that hide the real site."""
    return bool(html) and len(html) < 60000 and bool(CHALLENGE_PAGE.search(html))


_PAGE_CACHE: dict[str, tuple[float, str]] = {}   # url -> (fetched at, html); avoids loading a page twice
_DEAD_HOSTS: dict[str, float] = {}                # host -> when it failed; skip its other pages for a while
_CACHE_LOCK = threading.Lock()
PAGE_TIMEOUT = 4


def _page_key(url: str) -> str:
    return url.split("#")[0].rstrip("/").lower()


def _host_dead(url: str) -> bool:
    host = urlparse(url if "://" in url else "https://" + url).netloc.lower()
    with _CACHE_LOCK: failed = _DEAD_HOSTS.get(host)
    return bool(failed and time.time() - failed < 900)


def _remember(url: str, html: str | None) -> None:
    """Cache a fetched page, or mark its host as unreachable when html is None."""
    with _CACHE_LOCK:
        if html is None: _DEAD_HOSTS[urlparse(url).netloc.lower()] = time.time()
        else:
            if len(_PAGE_CACHE) > 3000: _PAGE_CACHE.clear()
            _PAGE_CACHE[_page_key(url)] = (time.time(), html)


def _fetch_html(url: str, timeout: int = PAGE_TIMEOUT) -> str:
    if not url: return ""
    with _CACHE_LOCK: cached = _PAGE_CACHE.get(_page_key(url))
    if cached and time.time() - cached[0] < 1800: return cached[1]
    if _host_dead(url): return ""
    try:
        with safe_fetch(url, max_size=400000, timeout=timeout) as response:
            html = response.read(400000).decode("utf-8", "ignore")
        html = "" if _is_challenge_page(html) else html
        _remember(url, html); return html
    except SafeHTTPError:
        _remember(url, None); return ""
    except Exception as exc:
        if getattr(exc, "code", None) is None: _remember(url, None)
        return ""


def _contact_page_url(html: str, base_url: str) -> str:
    from urllib.parse import urljoin
    base_host = normalize_domain(base_url)
    links = re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', html, re.I | re.S)
    scored = []
    for href, label in links:
        target = urljoin(base_url, href.strip()); label = re.sub(r"<[^>]+>", " ", label).lower()
        if not target.startswith("http") or normalize_domain(target) != base_host: continue
        path = urlparse(target).path.lower()
        if re.search(r"contact", path) or "contact" in label: scored.append((0 if "contact" in path else 1, len(path), target))
        elif re.search(r"about|location|find-us|get-in-touch", path): scored.append((2, len(path), target))
    if scored: return sorted(scored)[0][2]
    root = f"{urlparse(base_url).scheme or 'https'}://{urlparse(base_url).netloc}"
    return root + "/contact" if urlparse(base_url).netloc else ""


def find_contacts(website: str, first_html: str, country: str) -> dict[str, str]:
    """Look for contact details on the page that was found, then the site's contact page,
    then the homepage (and the homepage's contact link). Stops once phone and email are found."""
    found = {"phone": "", "email": "", "address": "", "checked": "", "_html": ""}
    if not website or website == "None found": return found
    url = website if "://" in website else "https://" + website
    parts = urlparse(url); root = f"{parts.scheme}://{parts.netloc}/"
    checked: list[str] = []
    norm = lambda u: u.split("#")[0].rstrip("/").lower()
    def complete() -> bool: return bool(found["phone"] and found["email"])
    def scan(page_url: str, html: str | None = None) -> str:
        if not page_url or norm(page_url) in {norm(u) for u in checked} or len(checked) >= 4: return ""
        html = html if html else _fetch_html(page_url)
        checked.append(page_url); found["_html"] += html or ""
        for key, value in extract_contacts(html, country, website).items():
            if value and not found[key]: found[key] = value
        return html
    first = scan(url, first_html)
    if not complete(): scan(_contact_page_url(first, url) if first else root + "contact")
    if not complete():
        home = scan(root)
        if home and not complete(): scan(_contact_page_url(home, root))
    found["checked"] = ", ".join(checked)
    return found


# ---- Bundled place data (GeoNames, CC BY 4.0 - see assets/world_places.NOTICE.md) ----------------------------
ASSETS = Path(__file__).resolve().parent / "assets"
COUNTRY_ALIASES = {"usa": "US", "us": "US", "u.s.": "US", "u.s.a.": "US", "america": "US", "united states of america": "US", "uk": "GB", "u.k.": "GB",
                   "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB", "great britain": "GB", "britain": "GB", "uae": "AE",
                   "korea": "KR", "south korea": "KR", "russia": "RU", "vietnam": "VN", "czech republic": "CZ", "holland": "NL", "the netherlands": "NL",
                   "ivory coast": "CI", "turkey": "TR", "türkiye": "TR", "the philippines": "PH", "phillipines": "PH", "philipines": "PH"}
# common state/province abbreviations whose GeoNames region codes are numeric
REGION_ALIASES = {"AU": {"act": "01", "nsw": "02", "nt": "03", "qld": "04", "sa": "05", "tas": "06", "vic": "07", "wa": "08"},
                  "CA": {"ab": "01", "bc": "02", "mb": "03", "nb": "04", "nl": "05", "ns": "07", "on": "08", "pe": "09", "pei": "09", "qc": "10", "sk": "11", "yt": "12", "nt": "13", "nu": "14"},
                  "GB": {"england": "ENG", "scotland": "SCT", "wales": "WLS", "northern ireland": "NIR"}}
_COUNTRIES: dict[str, str] | None = None
_REGIONS: dict[str, dict[str, str]] | None = None
_PLACES: dict[str, list[tuple[str, str, str, float, float, int]]] = {}


def country_code(country: str) -> str | None:
    """ISO country code for what the user typed: 'Australia', 'AU', 'AUS', 'UK', 'United States'..."""
    global _COUNTRIES
    if _COUNTRIES is None:
        _COUNTRIES = {}
        try:
            for line in (ASSETS / "world_countries.tsv").read_text(encoding="utf-8").splitlines()[1:]:
                iso2, iso3, name = line.split("\t")
                _COUNTRIES[iso2.lower()] = iso2; _COUNTRIES[iso3.lower()] = iso2; _COUNTRIES[name.lower()] = iso2
        except Exception:
            pass
    value = (country or "").strip().lower()
    return COUNTRY_ALIASES.get(value) or _COUNTRIES.get(value) or _COUNTRIES.get(re.sub(r"^the\s+", "", value))


def _region_code(cc: str, state: str) -> str | None:
    """GeoNames region (admin1) code for a state/province/region name or abbreviation, or None if unknown."""
    global _REGIONS
    if _REGIONS is None:
        import gzip
        _REGIONS = {}
        try:
            with gzip.open(ASSETS / "world_admin1.tsv.gz", "rt", encoding="utf-8") as handle:
                next(handle)
                for line in handle:
                    code, name, ascii_name = line.rstrip("\n").split("\t")
                    country, region = code.split(".", 1)
                    table = _REGIONS.setdefault(country, {})
                    for key in (name, ascii_name, region): table[key.lower()] = region
        except Exception:
            pass
    value = (state or "").strip().lower()
    if not value: return None
    return REGION_ALIASES.get(cc, {}).get(value) or _REGIONS.get(cc, {}).get(value) or _REGIONS.get(cc, {}).get(re.sub(r"^(state|province|region) of\s+", "", value))


def _places(cc: str) -> list[tuple[str, str, str, float, float, int]]:
    """(name, ascii name, region, lat, lon, population) for one country, loaded on first use."""
    if cc not in _PLACES:
        import gzip
        rows = []
        try:
            with gzip.open(ASSETS / "world_places.tsv.gz", "rt", encoding="utf-8") as handle:
                next(handle)
                prefix = cc + "\t"
                for line in handle:
                    if not line.startswith(prefix): continue
                    _, region, name, ascii_name, lat, lon, pop = line.rstrip("\n").split("\t")
                    rows.append((name, ascii_name or name, region, float(lat), float(lon), int(pop or 0)))
        except Exception:
            pass
        _PLACES[cc] = rows
    return _PLACES[cc]


_REGION_NAMES: dict[str, list[tuple[str, str]]] | None = None


def list_countries() -> list[dict]:
    """All countries for the location picker: [{code, name, aliases}]."""
    rows = []
    try:
        for line in (ASSETS / "world_countries.tsv").read_text(encoding="utf-8").splitlines()[1:]:
            iso2, iso3, name = line.split("\t")
            aliases = sorted({a for a, code in COUNTRY_ALIASES.items() if code == iso2} | {iso2.lower(), iso3.lower()})
            rows.append({"code": iso2, "name": name, "aliases": aliases})
    except Exception:
        pass
    return sorted(rows, key=lambda r: r["name"])


def list_regions(country: str) -> list[dict]:
    """States / provinces / regions of a country with how many places each holds: [{code, name, places}]."""
    global _REGION_NAMES
    cc = country_code(country) or (country or "").upper()
    if _REGION_NAMES is None:
        import gzip
        _REGION_NAMES = {}
        try:
            with gzip.open(ASSETS / "world_admin1.tsv.gz", "rt", encoding="utf-8") as handle:
                next(handle)
                for line in handle:
                    code, name, _ = line.rstrip("\n").split("\t")
                    c, r = code.split(".", 1); _REGION_NAMES.setdefault(c, []).append((r, name))
        except Exception:
            pass
    counts: dict[str, int] = {}
    for _, _, region, _, _, _ in _places(cc): counts[region] = counts.get(region, 0) + 1
    return sorted(({"code": r, "name": n, "places": counts.get(r, 0)} for r, n in _REGION_NAMES.get(cc, [])), key=lambda r: r["name"])


def list_towns(country: str, region: str) -> list[str]:
    """Towns and suburbs in a region, largest first. `region` may be a code or a name."""
    cc = country_code(country) or (country or "").upper()
    rc = region if any(p[2] == region for p in _places(cc)) else _region_code(cc, region)
    if not rc: return []
    rows = sorted((p for p in _places(cc) if p[2] == rc), key=lambda p: (-p[5], p[0]))
    return list(dict.fromkeys(p[0] for p in rows))


def place_locate(town: str, state: str = "", country: str = "") -> tuple[float, float] | None:
    """Centre of a town/suburb from the bundled data (no network). State narrows the match when recognised."""
    cc = country_code(country)
    if not cc or not town.strip(): return None
    wanted = town.strip().lower()
    matches = [p for p in _places(cc) if p[0].lower() == wanted or p[1].lower() == wanted]
    region = _region_code(cc, state)
    if region and any(p[2] == region for p in matches): matches = [p for p in matches if p[2] == region]
    if not matches: return None
    best = max(matches, key=lambda p: p[5])
    return (best[3], best[4])


NOT_A_SUBURB = re.compile(r"\b(?:university|college|campus|airport|air base|station|military|hospital|prison|mine|port of)\b", re.I)


def place_nearby(center: tuple[float, float], radius_km: float, country: str) -> list[tuple[str, float]]:
    """(town/suburb, km) within radius_km of center, closest first, one entry per name (no network)."""
    import math
    cc = country_code(country)
    if not cc: return []
    dlat = radius_km / 111.0; dlon = radius_km / max(1.0, 111.0 * math.cos(math.radians(center[0])))
    found: dict[str, tuple[str, float]] = {}
    for name, _, _, lat, lon, _ in _places(cc):
        if abs(lat - center[0]) > dlat or abs(lon - center[1]) > dlon: continue
        if NOT_A_SUBURB.search(name): continue
        km = distance_km(center, (lat, lon))
        if km <= radius_km and (name.lower() not in found or km < found[name.lower()][1]): found[name.lower()] = (name, round(km, 1))
    return sorted(found.values(), key=lambda item: item[1])


_GEOCODE_CACHE: dict[str, tuple[float, float] | None] = {}


def geocode(town: str, state: str, country: str) -> tuple[float, float] | None:
    """Town centre (lat, lon) from OpenStreetMap; None if unknown."""
    local = place_locate(town, state, country)
    if local: return local
    key = f"{town}|{state}|{country}".lower()
    if key not in _GEOCODE_CACHE:
        try:
            url = "https://nominatim.openstreetmap.org/search?" + urlencode({"q": f"{town}, {state}, {country}", "format": "json", "limit": 1})
            with urlopen(Request(url, headers={"User-Agent": "LocalCitationAutomation/1.0"}), timeout=10) as response:
                found = json.loads(response.read().decode("utf-8"))
            _GEOCODE_CACHE[key] = (float(found[0]["lat"]), float(found[0]["lon"])) if found else None
        except Exception:
            return None
    return _GEOCODE_CACHE[key]


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    import math
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


PLACES_FIELDS = ",".join("places." + field for field in ("id", "displayName", "formattedAddress", "location", "types", "primaryType", "primaryTypeDisplayName",
    "nationalPhoneNumber", "internationalPhoneNumber", "websiteUri", "rating", "userRatingCount", "businessStatus", "googleMapsUri")) + ",nextPageToken"


def places_search(api_key: str, query: str, center: tuple[float, float] | None = None, radius_km: float | None = None, page_token: str | None = None) -> tuple[list[dict], str | None]:
    """Google Places API (New) Text Search. Returns (results, next_page_token); results use the web-result shape plus a 'place' dict."""
    body: dict = {"textQuery": query, "pageSize": 20}
    if page_token: body["pageToken"] = page_token
    if center and radius_km: body["locationBias"] = {"circle": {"center": {"latitude": center[0], "longitude": center[1]}, "radius": min(50000.0, radius_km * 1000.0)}}
    request = Request("https://places.googleapis.com/v1/places:searchText", data=json.dumps(body).encode(), method="POST",
                      headers={"Content-Type": "application/json", "X-Goog-Api-Key": api_key, "X-Goog-FieldMask": PLACES_FIELDS})
    try:
        with urlopen(request, timeout=20) as response: data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        detail = ""
        try: detail = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")  # type: ignore[attr-defined]
        except Exception: pass
        raise RuntimeError(f"Google Places request failed: {detail or exc}") from exc
    results = []
    for place in data.get("places", []):
        location = place.get("location") or {}
        results.append({"title": (place.get("displayName") or {}).get("text", ""), "url": place.get("websiteUri", ""),
                        "snippet": " ".join([(place.get("primaryTypeDisplayName") or {}).get("text", "")] + [t.replace("_", " ") for t in place.get("types", [])]),
                        "place": {"id": place.get("id", ""), "name": (place.get("displayName") or {}).get("text", ""), "address": place.get("formattedAddress", ""),
                                  "phone": place.get("nationalPhoneNumber") or place.get("internationalPhoneNumber") or "", "rating": place.get("rating") or 0,
                                  "reviews": place.get("userRatingCount") or 0, "maps_url": place.get("googleMapsUri", ""), "status": place.get("businessStatus", ""),
                                  "type": (place.get("primaryTypeDisplayName") or {}).get("text", ""), "types": place.get("types", []),
                                  "lat": location.get("latitude"), "lon": location.get("longitude")}})
    return results, data.get("nextPageToken")


OVERPASS_SERVERS = ("https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter", "https://overpass.kumi.systems/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter")
# Official OpenStreetMap tags for common categories (https://wiki.openstreetmap.org/wiki/Map_features)
OSM_CATEGORY_TAGS = {
    "digital marketing": ['office="advertising_agency"', 'office="marketing"'],
    "marketing": ['office="advertising_agency"', 'office="marketing"'], "seo": ['office="advertising_agency"', 'office="it"'],
    "web design": ['office="it"', 'office="advertising_agency"', 'craft="web_design"'],
    "plumber": ['craft="plumber"'], "electrician": ['craft="electrician"'], "carpenter": ['craft="carpenter"'], "builder": ['craft="builder"', 'office="construction_company"'],
    "roofer": ['craft="roofer"'], "painter": ['craft="painter"'], "landscaper": ['craft="gardener"', 'craft="landscaper"'], "hvac": ['craft="hvac"'],
    "swimming pool contractor": ['shop="swimming_pool"', 'craft="swimming_pool"'], "pool": ['shop="swimming_pool"'],
    "accountant": ['office="accountant"', 'office="tax_advisor"'],
    "insurance": ['office="insurance"'], "insurance broker": ['office="insurance"'], "insurance company": ['office="insurance"'],
    "mortgage broker": ['office="financial"', 'office="financial_advisor"'], "finance broker": ['office="financial"', 'office="financial_advisor"'],
    "financial planner": ['office="financial_advisor"'], "financial adviser": ['office="financial_advisor"'], "financial advisor": ['office="financial_advisor"'], "lawyer": ['office="lawyer"'], "real estate": ['office="estate_agent"'],
    "dentist": ['amenity="dentist"', 'healthcare="dentist"'], "physiotherapist": ['healthcare="physiotherapist"'], "chiropractor": ['healthcare="chiropractor"'],
    "mechanic": ['shop="car_repair"'], "hairdresser": ['shop="hairdresser"'], "beauty salon": ['shop="beauty"'], "florist": ['shop="florist"'],
    "veterinarian": ['amenity="veterinary"'], "cafe": ['amenity="cafe"'], "restaurant": ['amenity="restaurant"'], "gym": ['leisure="fitness_centre"'],
    "cleaning": ['craft="cleaning"', 'office="cleaning"'], "locksmith": ['craft="locksmith"', 'shop="locksmith"'], "photographer": ['craft="photographer"'],
}


def _osm_query(category: str, center: tuple[float, float], radius_km: float) -> str:
    around = f"(around:{int(radius_km * 1000)},{center[0]},{center[1]})"
    key = category.strip().lower()
    tags = OSM_CATEGORY_TAGS.get(key) or next((v for k, v in OSM_CATEGORY_TAGS.items() if k in key or key in k), [])
    words = sorted(_category_words(category) | set(re.findall(r"[a-z]{4,}", key)))
    name_regex = "|".join(re.escape(w) for w in words) or re.escape(key)
    parts = [f"nwr[{tag}][name]{around};" for tag in tags]
    parts.append(f'nwr[name~"{name_regex}",i][~"^(office|shop|craft|amenity|healthcare|leisure)$"~"."]{around};')
    return f"[out:json][timeout:25];({''.join(parts)});out center tags 200;"


def osm_search(category: str, center: tuple[float, float], radius_km: float) -> list[dict]:
    """Businesses mapped on OpenStreetMap within radius_km of center, closest first (free, no key)."""
    query = _osm_query(category, center, radius_km); data = None; last_error = None
    for server in OVERPASS_SERVERS:
        try:
            with urlopen(Request(server, data=urlencode({"data": query}).encode(), headers={"User-Agent": "LocalCitationAutomation/1.0"}), timeout=15) as response:
                data = json.loads(response.read().decode("utf-8")); break
        except Exception as exc:
            last_error = exc
    if data is None: raise RuntimeError(f"OpenStreetMap lookup failed: {last_error}")
    return osm_parse(data, center)


def osm_parse(data: dict, center: tuple[float, float]) -> list[dict]:
    """Turn an Overpass JSON response into search results (closest first)."""
    results = []
    for element in data.get("elements", []):
        tags = element.get("tags", {}); lat = element.get("lat") or (element.get("center") or {}).get("lat"); lon = element.get("lon") or (element.get("center") or {}).get("lon")
        if not tags.get("name") or lat is None: continue
        if tags.get("disused") or tags.get("abandoned") or str(tags.get("opening_hours", "")).lower() == "closed": continue
        kind = next((f"{k}={tags[k]}" for k in ("office", "craft", "shop", "amenity", "healthcare", "leisure") if k in tags), "")
        street = " ".join(filter(None, [tags.get("addr:housenumber"), tags.get("addr:street")]))
        if street and tags.get("addr:unit"): street = f"{tags['addr:unit']}/{street}"
        address = ", ".join(filter(None, [street, tags.get("addr:suburb") or tags.get("addr:city"), tags.get("addr:state"), tags.get("addr:postcode")]))
        website = tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
        results.append({"title": tags["name"], "url": website, "snippet": f"{kind.replace('_', ' ').replace('=', ' ')} {tags.get('description', '')}",
                        "place": {"id": f"osm:{element.get('type')}/{element.get('id')}", "name": tags["name"], "address": address if street else "",
                                  "phone": tags.get("phone") or tags.get("contact:phone") or tags.get("contact:mobile") or "", "email": tags.get("email") or tags.get("contact:email") or "",
                                  "rating": 0, "reviews": 0, "maps_url": f"https://www.openstreetmap.org/{element.get('type')}/{element.get('id')}", "status": "OPERATIONAL",
                                  "type": kind, "types": [], "lat": float(lat), "lon": float(lon), "source": "osm",
                                  "social": tags.get("contact:facebook") or tags.get("facebook") or tags.get("contact:instagram") or ""}})
    results.sort(key=lambda r: distance_km(center, (r["place"]["lat"], r["place"]["lon"])))
    return results


def osm_status() -> dict[str, str]:
    """Run a tiny real query against each Overpass server: {server_host: 'ok' | error}."""
    status = {}
    for server in OVERPASS_SERVERS:
        host = urlparse(server).netloc
        try:
            request = Request(server, data=urlencode({"data": "[out:json][timeout:5];node(1);out ids;"}).encode(), headers={"User-Agent": "LocalCitationAutomation/1.0"})
            with urlopen(request, timeout=12) as response:
                json.loads(response.read().decode("utf-8")); status[host] = "ok"
        except Exception as exc:
            status[host] = f"{type(exc).__name__}: {getattr(exc, 'code', '') or exc}"[:120]
    return status


def osm_available() -> bool:
    return "ok" in osm_status().values()


def _category_words(category: str) -> set[str]:
    words = {w for w in re.findall(r"[a-z0-9]+", category.lower()) if len(w) > 3}
    return CATEGORY_SYNONYMS.get(category.strip().lower(), words) or words


def _site_matches_category(html: str, category: str) -> bool:
    """The business's own homepage talks about the category (at least 2 mentions of its key words)."""
    text = _visible_text(html).lower() if html else ""
    return sum(len(re.findall(rf"\b{re.escape(word)}", text)) for word in _category_words(category)) >= 2


SERVICE_WORDS = {"remedial", "deep", "tissue", "sports", "relaxation", "pregnancy", "therapeutic", "swedish", "hot", "stone", "dry", "needling", "cupping",
    "treatment", "treatments", "therapy", "therapies", "clinic", "centre", "center", "studio", "services", "service", "repairs", "installation",
    "emergency", "residential", "commercial", "maintenance", "pricing", "prices", "booking", "book", "online", "appointment", "appointments", "gallery"}


def _profile_on_other_site(title: str, url: str, html: str = "", category: str = "", town: str = "", state: str = "", country: str = "") -> bool:
    """A page about one business on someone else's site, e.g. 'Serenity Spa | Fresha' on fresha.com/a/serenity-spa.

    Fires for a deep page whose title leads with a distinctive business name that is neither the domain nor the
    name the site declares, when that name is in the URL or the title ends with the site's own brand."""
    path = urlparse(url if "://" in url else "https://" + url).path.lower()
    if not path.strip("/"): return False   # a homepage is the business's own site
    parts = [_clean_name(p) for p in re.split(r"\s+[|–—-]\s+|\s*[|–—]\s*", title or "")]
    named = [p for p in parts if p and not _is_generic_name(p, category, town, state, country)]
    if not named: return False
    first = named[0]
    if _domain_matches_name(first, url): return False
    if _name_key(first) in {_name_key(n) for n in _site_name(html, declared_only=True) + [_copyright_holder(html)] if n}: return False
    filler = set(GENERIC_NAME_WORDS) | SERVICE_WORDS | _category_words(category) | set(re.findall(r"[a-z0-9]+", f"{category} {town} {state} {country}".lower()))
    tokens = [w for w in re.findall(r"[a-z0-9]+", first.lower().replace("'s", "")) if len(w) > 2]
    if not [w for w in tokens if w not in filler]: return False   # a service name, not a business name
    in_url = sum(w in path for w in tokens) >= min(2, len(tokens))
    platform_suffix = any(p and p != first and _domain_matches_name(p, url) for p in parts)
    return in_url or platform_suffix


def _mentions_place(html: str, places: list[str]) -> bool:
    text = re.sub(r"\s+", " ", _visible_text(html)).lower() if html else ""
    return any(place and re.search(rf"\b{re.escape(place.lower())}\b", text) for place in places)


def _many_businesses_on_page(html: str, country: str) -> bool:
    """Directories show many different phone numbers on one page."""
    if not html: return False
    try:
        import phonenumbers
        numbers = {m.number.national_number for m in phonenumbers.PhoneNumberMatcher(_visible_text(html), _region(country) or "AU", leniency=phonenumbers.Leniency.VALID)}
        return len(numbers) >= 5
    except Exception:
        return False


class Reject(str):
    """Why make_lead() turned a result down (counted per reason in the search diagnostics)."""


REJECT_LABELS = {"directory": "directories, lists & platforms", "profile": "profiles on other sites", "not_local": "not local",
                 "wrong_category": "wrong category", "closed": "closed businesses", "error": "could not be checked"}


PLACE_ID_PATTERNS = (
    re.compile(r"(?:place_?id|placeid|query_place_id)(?:=|%3D|:|%3A)\s*([A-Za-z0-9_-]{20,})", re.I),   # review links, maps URLs, embeds
    re.compile(r"\b(ChIJ[A-Za-z0-9_-]{19,})"),                                                          # bare Google Place IDs
)


GBP_LINK_PATTERNS = (   # most direct first
    re.compile(r"https?://g\.page/[A-Za-z0-9_\-./?=&]+", re.I),
    re.compile(r"https?://(?:www\.)?google\.[a-z.]{2,6}/maps\?cid=\d{5,}|https?://maps\.google\.[a-z.]{2,6}/(?:maps)?\?cid=\d{5,}", re.I),
    re.compile(r"https?://(?:www\.)?google\.[a-z.]{2,6}/maps/place/[^\s\"'<>]+", re.I),
    re.compile(r"https?://maps\.app\.goo\.gl/[A-Za-z0-9]+", re.I),
    re.compile(r"https?://goo\.gl/maps/[A-Za-z0-9]+", re.I),
    re.compile(r"https?://share\.google/[A-Za-z0-9]+", re.I),
)


def find_gbp_link(html: str) -> str:
    """Link to the business's Google Business Profile / Maps listing found on its own pages (not map embeds)."""
    import html as _html
    text = _html.unescape(html or "")
    for pattern in GBP_LINK_PATTERNS:
        for match in pattern.finditer(text):
            url = match.group(0).rstrip(").,;'\"")
            if "/maps/embed" in url or "/maps/api" in url: continue
            url = re.sub(r"(https?://g\.page/(?:r/)?[^/?#]+)/review\b.*$", r"\1", url, flags=re.I)   # open the profile, not the review form
            return url[:500]
    return ""


def gbp_search_links(name: str, address: str, town: str, state: str, country: str) -> tuple[str, str]:
    """(Google search that shows the Business Profile panel, Google Maps search) for a business."""
    from urllib.parse import quote_plus
    where = address if address and address != "Not found" else " ".join(x for x in (town, state, country) if x)
    query = quote_plus(f"{name} {where}".strip())
    return f"https://www.google.com/search?q={query}", f"https://www.google.com/maps/search/?api=1&query={query}"


def find_place_id(html: str) -> str:
    """Google Place ID linked from a business's own pages (e.g. a 'Leave us a review' link or Google Maps embed)."""
    from urllib.parse import unquote
    text = unquote(html or "")
    for pattern in PLACE_ID_PATTERNS:
        for match in pattern.finditer(text):
            value = match.group(1)
            if value.startswith(("ChIJ", "GhIJ", "EhI", "Ei", "IhoS")) and 20 <= len(value) <= 300: return value
    return ""


def make_lead(result,category,town,state,country,query,ranking="Not available from this search provider",search_town=None,nearby=None):
    text=' '.join((result.get('title',''),result.get('snippet',''))); name=_business_name(result.get('title',''),result.get('url','')); phone=_phone(text); email=_email(text); website=result.get('url','') or 'None found'; rating=_rating(text); reviews=_reviews(text); issues=[]
    if reviews==0: issues.append('zero visible reviews')
    elif reviews<10: issues.append('low review count')
    place=result.get('place'); social='Not found'
    if place:
        if website!='None found' and _is_aggregator(website,''): social=website; website='None found'   # e.g. a Facebook page as the "website"
        rating=float(place.get('rating') or 0); reviews=int(place.get('reviews') or 0); issues=[]
        if place.get('source')=='osm': rating=rating or (_rating(text) or 0); reviews=reviews or _reviews(text)
        elif reviews==0: issues.append('zero Google reviews')
        elif reviews<10: issues.append('low Google review count')
        if rating and rating<4: issues.append(f'Google rating {rating:.1f}')
    if website=='None found': issues.append('no website found')
    if website!='None found':
        parsed=urlparse(website if '://' in website else 'https://'+website); website=f"{parsed.scheme}://{parsed.netloc}/"
    audit=dict(_audit_website(website,phone,town)); page_html=audit.pop('_html','')
    found_url=result.get('url','')
    found_html=page_html if not found_url or found_url.rstrip('/')==website.rstrip('/') else _fetch_html(found_url)
    if not place and (_looks_like_listing_page(found_html) or _looks_like_listing_page(page_html)): return Reject('directory')
    if not place and website!='None found':
        if _profile_on_other_site(result.get('title',''),result.get('url',''),found_html,category,town,state,country): return Reject('profile')
        if _many_businesses_on_page(found_html,country): return Reject('directory')
    if place and not _relevant_business(SimpleNamespace(business_name=place['name']),category,result.get('snippet','')) and not _site_matches_category(page_html,category): return Reject('wrong_category')
    if not place and website!='None found':
        # cheap "is it local?" check before loading contact pages: page(s) already loaded, then the contact page only
        places=[town, search_town or town] + list(nearby or [])
        seen_text=found_html+page_html
        if seen_text.strip() and not _mentions_place(seen_text, places):
            contact_html=_fetch_html(_contact_page_url(page_html or found_html, website) or website.rstrip('/')+'/contact')
            if not _mentions_place(seen_text+contact_html, places): return Reject('not_local')
    site_down=website!='None found' and not page_html and _host_dead(website)
    contacts=find_contacts(website,page_html,country) if website!='None found' and not site_down else {}
    region=_region(country)
    if contacts.get('phone'): phone=contacts['phone']
    elif phone!='Not found': phone=_format_phone(phone,region) or 'Not found'
    email=contacts.get('email') or email; address=contacts.get('address') or 'Not found'
    if not place and website!='None found':
        places=[town, search_town or town] + list(nearby or [])
        site_text=found_html+page_html+contacts.get('_html','')
        evidence=site_text+' '+address if site_text.strip() else f"{result.get('title','')} {result.get('snippet','')} {address}"   # site unreachable: use the search result
        if not _mentions_place(evidence, places): return Reject('not_local')
    if place:
        phone=_format_phone(place.get('phone',''),region) or place.get('phone') or phone; address=place.get('address') or address
        if place.get('email') and email=='Not found': email=place['email']
        if place.get('social') and social=='Not found': social=place['social']
    if contacts.get('phone') and audit.get('nap','').startswith('Phone mismatch'): audit['nap']='Phone verified on site'
    name=place['name'] if place else choose_business_name(result.get('title',''),result.get('url',''),page_html+contacts.get('_html',''),category,town,state,country); issues += [value for value in audit.values() if any(word in value.lower() for word in ('missing','insecure','slow','mismatch','no visible','failed','could not'))]; verified_issues=[issue for issue in issues if not any(marker in issue.lower() for marker in ('could not verify','failed:','not checked'))]; level='VERY HIGH' if len(verified_issues)>=5 else 'HIGH' if len(verified_issues)>=3 else 'MEDIUM' if verified_issues else 'UNKNOWN'
    lead=LocalBusinessLead(name,town,state,country,business_category=category,full_address=address,phone=phone,email=email,website=website,trade_type=category,map_pack_ranking=ranking,website_https_status=audit['https'],mobile_friendly_status=audit['mobile'],page_title_status=audit['title'],meta_description_status=audit['meta_desc'],localbusiness_schema_status=audit['schema'],site_response_time=audit['speed'],nap_consistency_status=audit['nap'],local_landing_pages_status=audit['landing'],seo_opportunity_level=level,seo_opportunity_summary='; '.join(issues) or 'No major website issue detected',rating=rating or 0,reviews=reviews,issues=', '.join(issues),priority=level,contact_method='Email' if email!='Not found' else 'Phone',date_researched=str(date.today()),pitch_hook=f"Your {category} business has an opportunity to become more visible in {town}.",source_url=result.get('url',''),search_query=query)
    if place:
        if place.get('source')=='osm': lead.source_url=place.get('maps_url') or lead.source_url   # OpenStreetMap link is the source, not a Google link
        else: lead.google_maps_url=place.get('maps_url') or lead.google_maps_url
        lead.lead_source='OpenStreetMap' if place.get('source')=='osm' else 'Google Business Profile (Google Places)'
        if place.get('source')!='osm' and str(place.get('id','')).strip(): lead.place_id=str(place['id']).strip()   # Google Places id = Place ID
        if social!='Not found': lead.social_media_urls=social
    if lead.place_id=='Not found':
        found_id=find_place_id(found_html+page_html+contacts.get('_html',''))   # linked from the business's own site
        if found_id: lead.place_id=found_id
    # GBP / Google Maps links: verified when possible, otherwise a search link (clearly labelled)
    site_link=find_gbp_link(found_html+page_html+contacts.get('_html',''))
    if place and place.get('source')!='osm' and place.get('maps_url'):
        lead.gbp_link=place['maps_url']; lead.gbp_link_status='Verified (Google Places)'
    elif site_link:
        lead.gbp_link=site_link; lead.gbp_link_status='Verified (linked from website)'
    elif lead.place_id!='Not found':
        lead.gbp_link=f"https://www.google.com/maps/place/?q=place_id:{lead.place_id}"; lead.gbp_link_status='Verified (from Place ID)'
    if lead.google_maps_url=='Not found' and lead.gbp_link!='Not found': lead.google_maps_url=lead.gbp_link
    search_gbp,search_map=gbp_search_links(lead.business_name,lead.full_address,town,state,country)
    if lead.gbp_link=='Not found': lead.gbp_link=search_gbp; lead.gbp_link_status='Search link - profile not confirmed'
    if lead.google_maps_url=='Not found': lead.google_maps_url=search_map
    return lead
EXTRA_TERMS = ["consultant", "specialist", "firm", "studio", "experts", "contractor", "contact us", "about us", "reviews", "small business"]


def _expansion_stages(category, town, state, country, mode, radius_km, suburbs, known=None):
    """Ever-wider groups of (label, location, queries). Later stages are only used when earlier ones run dry.

    Order: the town, chosen suburbs, nearby suburbs within the radius (most productive), more wording in
    the town, suburbs at 2x/4x the radius, then state-wide."""
    yield "town", town, _query_variations(category, town, state, country, mode, radius_km, [])
    seen = {town.lower()}
    def suburb_stage(names, radius=None):
        for suburb in names:
            if suburb.lower() in seen: continue
            seen.add(suburb.lower())
            yield (f"suburb {suburb}" + (f" (within {radius} km)" if radius else "")), suburb, [f"{category} {suburb} {state}", f"{category} services {suburb} {state}"]
    yield from suburb_stage(suburbs)
    yield from suburb_stage(_suburbs_within(known, town, state, country, radius_km, 25), radius_km)
    yield "more wording", town, [f"{category} {term} {town} {state}" for term in EXTRA_TERMS]
    for radius in dict.fromkeys([min(100, radius_km * 2), min(100, radius_km * 4), 100]):
        if radius > radius_km: yield from suburb_stage(_suburbs_within(known, town, state, country, radius, 25), radius)
    yield "state-wide", town, [f"{category} {state} {country}", f"{category} company {state}", f"{category} services {state} {country}", f"local {category} {state}", f"{category} agency {state}", f"{category} business {state} {country}"]


def _places_stages(category, town, state, country, radius_km, suburbs, known=None):
    """(label, location, search radius km, query) for Google Places, widening only when needed."""
    yield "town", town, radius_km, f"{category} in {town}, {state}, {country}"
    yield "town", town, radius_km, f"{category} near {town}, {state}"
    seen = {town.lower()}
    for suburb in list(suburbs) + _suburbs_within(known, town, state, country, radius_km, 15):
        if suburb.lower() in seen: continue
        seen.add(suburb.lower())
        yield f"suburb {suburb}", suburb, radius_km, f"{category} in {suburb}, {state}, {country}"
    for radius in dict.fromkeys([min(50, radius_km * 2), min(50, radius_km * 4), 50]):
        if radius > radius_km: yield f"within {radius} km", town, radius, f"{category} near {town}, {state}, {country}"


SEARCHES_AT_ONCE = 4    # web searches run in parallel
SITES_AT_ONCE = 10      # websites checked in parallel


def discover_local_businesses(category,town,state,country,api_key,provider='Tavily',target=25,progress=None,cancelled=None,mode='standard',radius_km=10,suburbs=None,max_queries=None,time_budget_s=None,places_key=None,use_osm=True,osm_data=None,osm_center=None,known_suburbs=None):
    """Keep searching ever-wider areas until `target` leads are found, or a safety limit is hit.

    provider 'Google Places' searches Google Business Profiles first (verified businesses, real ratings,
    distance-checked), then falls back to web search with `api_key` if it is given and more leads are needed."""
    from concurrent.futures import ThreadPoolExecutor
    use_places=provider.lower().startswith('google')
    if not all(value.strip() for value in (category,town,state,country)): raise ValueError('Category, town, state and country are required')
    if use_places and not places_key: raise ValueError('A Google Places API key is required for the Google Places provider')
    if not use_places and not (api_key or '').strip(): raise ValueError('A search API key is required')
    if mode.lower() not in {'quick','standard','deep'}: raise ValueError('Search mode must be Quick, Standard, or Deep')
    search=brave_search if provider.lower()=='brave' else tavily_search
    max_queries=max_queries or min(150, max(40, target*4)); time_budget_s=time_budget_s or 20*60
    started=time.time(); leads=[]; errors=[]; seen=set(); rejected=0; out_of_area=0; queries_run=0; used_queries=set(); areas=[]
    stop=SimpleNamespace(reason=''); reasons={}
    local_places=list(suburbs or [])+[name for name,_ in (known_suburbs or [])]   # places that count as 'local'
    def report(message):
        if progress: progress(message,len(leads),{'map_places':len(osm_data.get('elements',[])) if osm_data else None,'suburbs':len(known_suburbs) if known_suburbs else 0,'candidates':len(leads)+rejected,'rejected':rejected,'out_of_area':out_of_area,'queries':queries_run,'areas':len(areas),'reasons':{REJECT_LABELS.get(k,k):v for k,v in sorted(reasons.items(),key=lambda kv:-kv[1])}})
    def build(item):
        result, query, location, ranking = item
        try: return make_lead(result,category,location,state,country,query,ranking,search_town=town,nearby=local_places)
        except Exception as exc: errors.append(f"Could not process {result.get('url','')}: {type(exc).__name__}: {exc}"); return Reject('error')
    def can_continue():
        if len(leads)>=target or stop.reason: return False
        if cancelled and cancelled(): stop.reason='Search was stopped'
        elif queries_run>=max_queries: stop.reason=f'Stopped at the safety limit of {max_queries} searches'
        elif time.time()-started>time_budget_s: stop.reason=f'Stopped at the {time_budget_s//60}-minute time limit'
        return not stop.reason
    def add(candidates, pool):
        nonlocal rejected
        while candidates and len(leads)<target:
            batch=candidates[:max(1,min(SITES_AT_ONCE,target-len(leads)+2))]; candidates=candidates[len(batch):]
            report(f'Found {len(leads)}/{target} - checking {len(batch)} business(es)')
            for lead in pool.map(build,batch):
                if lead is None or isinstance(lead,Reject): rejected+=1; reasons[lead or 'error']=reasons.get(lead or 'error',0)+1; continue
                key=_name_key(lead.business_name)
                twin=next((i for i,other in enumerate(leads) if key and _name_key(other.business_name)==key),None)
                if twin is not None:
                    keep_existing=leads[twin].lead_source.startswith(('Google','OpenStreetMap'))
                    if not keep_existing and _domain_matches_name(lead.business_name,lead.website) and not _domain_matches_name(leads[twin].business_name,leads[twin].website): leads[twin]=lead
                    continue
                if len(leads)<target:
                    leads.append(lead); report(f'Qualified {len(leads)}/{target}: {lead.business_name}')
    with ThreadPoolExecutor(max_workers=SITES_AT_ONCE) as pool:
        # 0) OpenStreetMap: free, no key, verified map locations.
        #    osm_data is fetched by the user's browser (public Overpass servers throttle shared cloud IPs);
        #    otherwise the server queries Overpass itself when use_osm is True.
        center=tuple(osm_center) if osm_center else (geocode(town,state,country) if (use_osm or osm_data) else None)
        if (use_osm or osm_data) and not center: errors.append(f'Could not locate {town}, {state} on the map; skipped OpenStreetMap')
        browser_results=osm_parse(osm_data,center) if (osm_data and center) else None
        if center and (use_osm or browser_results is not None):
            for radius in dict.fromkeys([radius_km, min(50, radius_km*2), min(50, radius_km*4)]):
                if not can_continue(): break
                label=f'OpenStreetMap within {radius} km'; areas.append(label); queries_run+=1
                report(f'Found {len(leads)}/{target} - searching {label}')
                if browser_results is not None: results=[r for r in browser_results if distance_km(center,(r['place']['lat'],r['place']['lon']))<=radius*1.05]
                else:
                    try: results=osm_search(category,center,radius)
                    except Exception as exc: errors.append(str(exc)); break
                candidates=[]
                for result in results:
                    info=result['place']
                    key=normalize_domain(result.get('url','')) if result.get('url') and not _is_aggregator(result['url'],'') else 'place:'+info['id']
                    if key in seen: continue
                    seen.add(key)
                    candidates.append((result,label,town,f"Mapped on OpenStreetMap, {distance_km(center,(info['lat'],info['lon'])):.1f} km from {town}"))
                add(candidates,pool)
        # 1) Google Business Profiles
        if use_places:
            center=center or geocode(town,state,country)
            if not center: errors.append(f'Could not locate {town}, {state} on the map; Google results are not distance-checked')
            for label, location, radius, query in _places_stages(category,town,state,country,radius_km,suburbs or [],known_suburbs):
                if not can_continue(): break
                if query.lower() in used_queries: continue
                used_queries.add(query.lower())
                if label not in areas: areas.append(label)
                token=None
                for page in range(3):
                    if not can_continue(): break
                    queries_run+=1; report(f'Found {len(leads)}/{target} - searching Google Maps ({label})')
                    try: results,token=places_search(places_key,query,center,radius,token)
                    except Exception as exc: errors.append(str(exc)); break
                    candidates=[]
                    for rank,result in enumerate(results,page*20+1):
                        info=result['place']
                        if info.get('status') and info['status']!='OPERATIONAL': rejected+=1; reasons['closed']=reasons.get('closed',0)+1; continue
                        if center and info.get('lat') is not None and distance_km(center,(info['lat'],info['lon']))>radius*1.1: out_of_area+=1; continue
                        key=normalize_domain(result.get('url','')) if result.get('url') and not _is_aggregator(result['url'],'') else 'place:'+info.get('id','')
                        if key in seen: continue
                        seen.add(key)
                        ranking=f"#{rank} in Google Maps for '{query}'" if label=='town' else f"#{rank} in Google Maps ({label})"
                        candidates.append((result,query,location,ranking))
                    add(candidates,pool)
                    if not token: break
        # 2) Web search (main source for Tavily/Brave, fallback for Google Places)
        if (api_key or '').strip() and can_continue():
            if use_places: errors.append(f'Google Maps had {len(leads)} matching businesses; continuing with web search')
            def web_queries():
                for label, location, stage_queries in _expansion_stages(category,town,state,country,mode,radius_km,suburbs or [],known_suburbs):
                    for query in stage_queries: yield label, location, query
            def run_search(query):
                try: return search(api_key,query,state,20,'basic'), None
                except TypeError:
                    try: return search(api_key,query,state,20), None
                    except Exception as exc: return [], f"Search failed for '{query}': {type(exc).__name__}: {exc}"
                except Exception as exc: return [], f"Search failed for '{query}': {type(exc).__name__}: {exc}"
            pending=web_queries()
            with ThreadPoolExecutor(max_workers=SEARCHES_AT_ONCE) as search_pool:
                while can_continue():
                    batch=[]
                    for label, location, query in pending:   # next few new queries, in stage order
                        if query.lower() in used_queries: continue
                        used_queries.add(query.lower()); batch.append((label,location,query))
                        if len(batch)>=min(SEARCHES_AT_ONCE, max(1, max_queries-queries_run)): break
                    if not batch: break
                    queries_run+=len(batch)
                    for label,_,_ in batch:
                        if label not in areas: areas.append(label)
                    report(f'Found {len(leads)}/{target} - searching the web ({batch[0][0]})')
                    for (label,location,query),(results,error) in zip(batch,search_pool.map(lambda b:run_search(b[2]),batch)):
                        if error: errors.append(error); continue
                        candidates=[]
                        for result in results:
                            preview=SimpleNamespace(business_name=_business_name(result.get('title',''),result.get('url','')))
                            key=result.get('url','').split('#')[0].rstrip('/').lower() if _is_aggregator(result.get('url',''),result.get('title','')) else (normalize_domain(result.get('url','')) or re.sub(r'[^a-z0-9]','',preview.business_name.lower()))
                            if key in seen: continue   # each site/page is judged (and counted) once
                            seen.add(key)
                            if _is_aggregator(result.get('url',''),result.get('title','')): rejected+=1; reasons['directory']=reasons.get('directory',0)+1; continue
                            if not _relevant_business(preview,category,f"{result.get('title','')} {result.get('snippet','')}"): rejected+=1; reasons['wrong_category']=reasons.get('wrong_category',0)+1; continue
                            candidates.append((result,query,location,'Not available from this search provider'))
                        add(candidates,pool)
                        if len(leads)>=target or stop.reason: break
    report(f'Finished: {len(leads)}/{target}')
    if len(leads)<target:
        why=stop.reason or 'No more matching businesses were found'
        errors.append(f'{why}: found {len(leads)} of {target} after {queries_run} searches across {len(areas)} area(s) (widest: {areas[-1] if areas else town}); {rejected} unrelated and {out_of_area} out-of-area result(s) rejected')
    return leads,errors
