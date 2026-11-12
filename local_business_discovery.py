from __future__ import annotations
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from tavily import TavilyClient


def tavily_search(api_key: str, query: str, country: str, max_results: int = 10) -> list[dict[str, str]]:
    response = TavilyClient(api_key=api_key).search(query=query, search_depth="advanced", max_results=max_results)
    return [{"title": item.get("title", ""), "url": item.get("url", ""), "snippet": item.get("content", "")} for item in response.get("results", [])]


def brave_search(api_key: str, query: str, country: str, max_results: int = 10) -> list[dict[str, str]]:
    request = Request("https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query, "count": max_results}), headers={"Accept": "application/json", "X-Subscription-Token": api_key, "User-Agent": "LocalCitationAutomation/1.0"})
    with urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))
    return [{"title": item.get("title", ""), "url": item.get("url", ""), "snippet": item.get("description", "")} for item in data.get("web", {}).get("results", [])]


def normalize_domain(url: str) -> str:
    host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower().removeprefix("www.")
    return host.rstrip(".")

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
}
LISTICLE_PATTERN = re.compile(
    r"\btop\s+\d+\b|\b\d+\s+(?:best|top)\b"
    r"|^\s*(?:the\s+)?(?:best|top)\b[^|\-–—]*\b(?:agencies|companies|contractors|services|businesses|providers|firms|experts)\b[^|\-–—]*\b(?:in|for|near|of)\b"
    r"|\b(?:best|top)\b.*\b20\d\d\b|\b(?:business directory|near me|list of)\b",
    re.I,
)


def _is_aggregator(url: str, title: str) -> bool:
    domain = normalize_domain(url)
    if any(domain == item or domain.endswith("." + item) for item in AGGREGATOR_DOMAINS):
        return True
    return bool(LISTICLE_PATTERN.search(title or ""))


def _query_variations(category: str, town: str, state: str, country: str, mode: str, radius_km: int, suburbs: list[str]) -> list[str]:
    mode = mode.lower()
    terms = [category] if mode == "quick" else [category, f"{category} company", f"{category} services", f"{category} agency", f"{category} business", f"local {category}"]
    queries = [f"{term} {town} {state} {country}" for term in terms]
    if mode != "quick":
        queries += [f"{category} near {town} {state}", f"{category} within {radius_km} km of {town} {state}", f"{category} {town} contact phone"]
    for suburb in suburbs:
        queries += [f"{category} {suburb} {state}", f"{category} company {suburb} {state}"]
    return list(dict.fromkeys(queries))


def nearby_suburbs(town: str, state: str, country: str, radius_km: int, limit: int = 15) -> list[str]:
    """Real nearby suburbs/towns from OpenStreetMap, closest first. Returns [] if the lookup fails."""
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

LEAD_COLUMNS = ["Lead #", "Business Name", "Business Category", "Full Address", "Town", "State", "Country", "Phone", "Email", "Website", "Google Maps URL", "Social Media URLs", "GBP Claimed Status", "Last Review Date", "Owner Name", "Years in Business", "Trade Type", "Current Map Pack Ranking", "Est. Google Rating", "Est. Google Reviews", "Top GBP Issues", "Priority", "Research Round", "Best Contact Method", "Outreach Status", "Lead Source", "Date Discovered", "Website HTTPS Status", "Mobile-Friendly Status", "Page Title Status", "Meta Description Status", "LocalBusiness Schema Status", "Site Response Time (sec)", "NAP Consistency Status", "Local Landing Pages Status", "SEO Opportunity Level", "SEO Opportunity Summary", "Pitch Hook", "Source URL", "Search Query"]

@dataclass
class LocalBusinessLead:
    business_name: str; town: str; state: str; country: str = ""; business_category: str = ""; full_address: str = "Not found"; google_maps_url: str = "Not found"; social_media_urls: str = "Not found"; gbp_claimed_status: str = "Not verified"; last_review_date: str = "Not found"; lead_source: str = "Public search result"; website_https_status: str = "Not checked"; mobile_friendly_status: str = "Not checked"; page_title_status: str = "Not checked"; meta_description_status: str = "Not checked"; localbusiness_schema_status: str = "Not checked"; site_response_time: str = "Not checked"; nap_consistency_status: str = "Not checked"; local_landing_pages_status: str = "Not checked"; seo_opportunity_level: str = ""; seo_opportunity_summary: str = ""; phone: str = "Not found"; email: str = "Not found"; website: str = "None found"; owner_name: str = "Not publicly named"; years_in_business: str = "Not found"; trade_type: str = ""; map_pack_ranking: str = "Not available from this search provider"; rating: float = 0.0; reviews: int = 0; issues: str = ""; priority: str = "MEDIUM"; research_round: str = "Round 1"; contact_method: str = "Phone"; outreach_status: str = ""; date_researched: str = ""; pitch_hook: str = ""; source_url: str = ""; search_query: str = ""
    def row(self, number: int) -> list[object]:
        values=asdict(self); return [number]+[values[key] for key in ("business_name","business_category","full_address","town","state","country","phone","email","website","google_maps_url","social_media_urls","gbp_claimed_status","last_review_date","owner_name","years_in_business","trade_type","map_pack_ranking","rating","reviews","issues","priority","research_round","contact_method","outreach_status","lead_source","date_researched","website_https_status","mobile_friendly_status","page_title_status","meta_description_status","localbusiness_schema_status","site_response_time","nap_consistency_status","local_landing_pages_status","seo_opportunity_level","seo_opportunity_summary","pitch_hook","source_url","search_query")]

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
def _audit_website(url,phone,town):
    if not url or url=="None found": return {key:"No website" for key in ("https","mobile","title","meta_desc","schema","speed","nap","landing")}
    target=url if "://" in url else "https://"+url; start=time.time()
    try:
        with urlopen(Request(target,headers={"User-Agent":"Mozilla/5.0 CitationLeadAuditor/1.0"}),timeout=6) as response: final_url=response.geturl(); html=response.read(250000).decode('utf-8','ignore')
        title=re.search(r"<title[^>]*>(.*?)</title>",html,re.I|re.S); description=re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',html,re.I|re.S); digits=re.sub(r"\D",'',phone)
        return {"https":"Secure (HTTPS)" if final_url.startswith('https://') else "Insecure (HTTP only)","mobile":"Mobile viewport configured" if re.search(r'<meta[^>]+name=["\']viewport["\']',html,re.I) else "Missing mobile viewport tag","title":"Present" if title and len(title.group(1).strip())>=15 else "Missing / weak title","meta_desc":"Present" if description and len(description.group(1).strip())>=30 else "Missing / too short","schema":"LocalBusiness detected" if re.search(r'["\']@type["\']\s*:\s*["\'](?:LocalBusiness|Plumber|HVACBusiness)',html,re.I) else "Missing LocalBusiness schema","speed":f"{round(time.time()-start,2)}s","nap":"Phone verified on site" if digits and digits in re.sub(r"\D",'',html) else "Phone mismatch / missing on site","landing":"Local landing signals detected" if re.search(r'(?:areas?|service-area|locations?)',html,re.I) else "No visible local area pages"}
    except Exception as exc: return {key:"Could not verify" for key in ("https","mobile","title","meta_desc","schema","nap","landing")}|{"speed":f"Failed: {type(exc).__name__}"}
def make_lead(result,category,town,state,country,query,ranking="Not available from this search provider"):
    text=' '.join((result.get('title',''),result.get('snippet',''))); name=_business_name(result.get('title',''),result.get('url','')); phone=_phone(text); email=_email(text); website=result.get('url','') or 'None found'; rating=_rating(text); reviews=_reviews(text); issues=[]
    if reviews==0: issues.append('zero visible reviews')
    elif reviews<10: issues.append('low review count')
    if website=='None found': issues.append('no website found')
    audit=_audit_website(website,phone,town); issues += [value for value in audit.values() if any(word in value.lower() for word in ('missing','insecure','slow','mismatch','no visible','failed','could not'))]; verified_issues=[issue for issue in issues if not any(marker in issue.lower() for marker in ('could not verify','failed:','not checked'))]; level='VERY HIGH' if len(verified_issues)>=5 else 'HIGH' if len(verified_issues)>=3 else 'MEDIUM' if verified_issues else 'UNKNOWN'
    return LocalBusinessLead(name,town,state,country,business_category=category,phone=phone,email=email,website=website,trade_type=category,map_pack_ranking=ranking,website_https_status=audit['https'],mobile_friendly_status=audit['mobile'],page_title_status=audit['title'],meta_description_status=audit['meta_desc'],localbusiness_schema_status=audit['schema'],site_response_time=audit['speed'],nap_consistency_status=audit['nap'],local_landing_pages_status=audit['landing'],seo_opportunity_level=level,seo_opportunity_summary='; '.join(issues) or 'No major website issue detected',rating=rating or 0,reviews=reviews,issues=', '.join(issues),priority=level,contact_method='Email' if email!='Not found' else 'Phone',date_researched=str(date.today()),pitch_hook=f"Your {category} business has an opportunity to become more visible in {town}.",source_url=result.get('url',''),search_query=query)
def discover_local_businesses(category,town,state,country,api_key,provider='Tavily',target=25,progress=None,cancelled=None,mode='standard',radius_km=10,suburbs=None,max_queries=None):
    if not all(value.strip() for value in (category,town,state,country,api_key)): raise ValueError('Category, town, state, country, and search API key are required')
    if mode.lower() not in {'quick','standard','deep'}: raise ValueError('Search mode must be Quick, Standard, or Deep')
    search=tavily_search if provider.lower()=='tavily' else brave_search; queries=_query_variations(category,town,state,country,mode,radius_km,suburbs or [])[:max_queries or {'quick':3,'standard':12,'deep':40}[mode.lower()]]; leads=[];errors=[];seen=set();rejected=0
    for query in queries:
        if cancelled and cancelled(): break
        try: results=search(api_key,query,state,min(20,max(10,target)))
        except TypeError: results=search(api_key,query,state)
        except Exception as exc: errors.append(f"Search failed for '{query}': {type(exc).__name__}: {exc}"); continue
        for result in results:
            if cancelled and cancelled(): break
            if _is_aggregator(result.get('url',''),result.get('title','')): rejected+=1; continue
            lead=make_lead(result,category,town,state,country,query,str(result.get('map_pack_ranking','Not available from this search provider')))
            if not _relevant_business(lead,category,f"{result.get('title','')} {result.get('snippet','')}"): rejected+=1; continue
            domain=normalize_domain(lead.website); key=domain or re.sub(r'[^a-z0-9]','',lead.business_name.lower())
            if key in seen: continue
            seen.add(key);leads.append(lead)
            if progress: progress(f'Qualified {len(leads)}/{target}: {lead.business_name}',len(leads),{'candidates':len(leads)+rejected,'rejected':rejected,'queries':len(queries)})
            if len(leads)>=target:return leads,errors
    if len(leads)<target: errors.append(f'Only {len(leads)} qualified businesses found after {len(queries)} search queries; {rejected} unrelated result(s) rejected')
    return leads,errors
