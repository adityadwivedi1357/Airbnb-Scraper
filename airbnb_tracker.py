"""
Airbnb Personal Rate Tracker  v2
==================================
Scrapes Airbnb search result pages (no API key, no proxies needed).
Supports:
  - Street / address hyper-local compset search (bounding box)
  - Superhost, Guest Favorite, Top Guest Favorite badges
  - Ratings + review counts
  - Nightly & total pricing in USD
  - Self-contained HTML dashboard with charts

Usage:
    python airbnb_tracker.py

Edit the CONFIG block below before running.
"""

import json, gzip, re, time, random, datetime, os, base64, math
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

# ─────────────────────────────────────────────────────────
#  CONFIG  ← edit this
# ─────────────────────────────────────────────────────────

CONFIG = {
    # Hyper-local searches: geocodes your address then pulls all
    # Airbnb listings within radius_miles of it.
    "street_searches": [
        {
            "label":        "My listing comps",
            "address":      "1234 Ocean Drive, Miami Beach, FL",
            "checkin":      "2026-07-01",
            "checkout":     "2026-07-08",
            "adults":       2,
            "radius_miles": 0.5,
        },
    ],

    # Broader city / neighborhood searches
    "market_searches": [
        {
            "label":    "Miami Beach — Summer",
            "location": "Miami Beach, FL",
            "checkin":  "2026-07-01",
            "checkout": "2026-07-08",
            "adults":   2,
        },
    ],

    "currency":    "USD",
    "output_html": os.path.join(os.path.dirname(os.path.abspath(__file__)), "airbnb_dashboard.html"),
    "output_json": os.path.join(os.path.dirname(os.path.abspath(__file__)), "airbnb_data.json"),
}

# ─────────────────────────────────────────────────────────
#  HTTP HELPERS
# ─────────────────────────────────────────────────────────

HEADERS = {
    "User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
}

def polite_sleep():
    time.sleep(random.uniform(2.0, 4.5))

def fetch_html(url):
    req = Request(url, headers=HEADERS)
    try:
        with urlopen(req, timeout=20) as r:
            raw = r.read()
        try:
            return gzip.decompress(raw).decode("utf-8")
        except Exception:
            return raw.decode("utf-8")
    except HTTPError as e:
        print(f"  HTTP {e.code}: {url[:80]}")
        return None
    except URLError as e:
        print(f"  URL error: {e.reason}")
        return None

def fetch_json(url, extra_headers=None):
    h = {**HEADERS, "Accept": "application/json"}
    if extra_headers:
        h.update(extra_headers)
    req = Request(url, headers=h)
    try:
        with urlopen(req, timeout=15) as r:
            raw = r.read()
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
        return json.loads(raw)
    except Exception as e:
        print(f"  fetch_json error: {e}")
        return None

# ─────────────────────────────────────────────────────────
#  GEOCODING  (OpenStreetMap, free, no key)
# ─────────────────────────────────────────────────────────

def geocode(address):
    url = "https://nominatim.openstreetmap.org/search?" + urlencode({"q": address, "format": "json", "limit": 1})
    # Use identity encoding so we don't get gzip from Nominatim
    req = Request(url, headers={"User-Agent": "AirbnbPersonalTracker/2.0", "Accept-Encoding": "identity"})
    try:
        with urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data:
            return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception as e:
        print(f"  Geocode error: {e}")
    return None

def bounding_box(lat, lng, radius_miles):
    d = radius_miles / 69.0
    return {"ne_lat": lat+d, "ne_lng": lng+d, "sw_lat": lat-d, "sw_lng": lng-d}

# ─────────────────────────────────────────────────────────
#  AIRBNB PAGE PARSER
# ─────────────────────────────────────────────────────────

def decode_id(encoded):
    try:
        return base64.b64decode(encoded + "==").decode("utf-8").split(":")[-1]
    except Exception:
        return encoded

def parse_price(s):
    if s is None:
        return None
    cleaned = re.sub(r"[^\d.]", "", str(s).replace(",", ""))
    try:
        return float(cleaned)
    except Exception:
        return None

def extract_listings(html, start_rank=0):
    if not html:
        return []

    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
    target = None
    for s in scripts:
        if "niobeClientData" in s and "StaysSearch" in s and len(s) > 50000:
            try:
                target = json.loads(s.strip())
                break
            except json.JSONDecodeError:
                continue

    if not target:
        print("  Warning: Could not find listing data — Airbnb may have changed page structure.")
        return []

    try:
        niobe = target.get("niobeClientData", [])
        raw_results = []
        for key, val in niobe:
            if "StaysSearch" in key:
                raw_results = (
                    val.get("data", {})
                       .get("presentation", {})
                       .get("staysSearch", {})
                       .get("results", {})
                       .get("searchResults", [])
                ) or []
                break
    except Exception as e:
        print(f"  Parse error: {e}")
        return []

    out = []
    for _rank_i, item in enumerate(raw_results):
        demand = item.get("demandStayListing") or {}
        badges = item.get("badges") or []
        sdp    = item.get("structuredDisplayPrice") or {}
        sc     = item.get("structuredContent") or {}

        raw_id = demand.get("id", "")
        lid    = decode_id(raw_id) if raw_id else None
        desc   = demand.get("description") or {}
        name   = (desc.get("name") or {}).get("localizedStringWithTranslationPreference", f"Listing {lid}")

        coord  = (demand.get("location") or {}).get("coordinate") or {}
        lat    = coord.get("latitude")
        lng    = coord.get("longitude")

        badge_types  = [b.get("loggingContext", {}).get("badgeType", "") for b in badges if b.get("loggingContext")]
        is_superhost = "SUPERHOST" in badge_types
        is_guest_fav = "GUEST_FAVORITE" in badge_types
        is_top_fav   = "TOP_X_GUEST_FAVORITE" in badge_types

        rating_label = item.get("avgRatingA11yLabel") or ""
        r_m  = re.search(r"([\d.]+) out of 5", rating_label)
        rv_m = re.search(r"([\d,]+) review", rating_label)
        rating  = float(r_m.group(1)) if r_m else None
        reviews = int(rv_m.group(1).replace(",", "")) if rv_m else None

        # Per-night price — extracted from description text "N nights x $X.XX"
        # (priceString holds the total for that line, not the per-night rate)
        per_night = None
        exp_data  = sdp.get("explanationData") or {}
        for group in (exp_data.get("priceDetails") or []):
            for line in (group.get("items") or []):
                desc_text = line.get("description", "") or ""
                if re.search(r"nights? x", desc_text, re.IGNORECASE):
                    # e.g. "7 nights x $222.74 USD"  →  extract 222.74
                    m = re.search(r"x\s*[^\d]*([\d,]+(?:\.\d+)?)", desc_text, re.IGNORECASE)
                    if m:
                        per_night = float(m.group(1).replace(",", ""))

        primary = sdp.get("primaryLine") or {}
        total   = parse_price(primary.get("discountedPrice") or primary.get("originalPrice"))

        # Bedrooms / bathrooms / guests from structuredContent.mapPrimaryLine
        bedrooms  = None
        bathrooms = None
        guests    = None
        for line in (sc.get("mapPrimaryLine") or []):
            body = (line.get("body") or "").lower().strip()
            t    = line.get("type", "")
            if t == "GUESTINFO" or ("guest" in body and re.search(r"\d", body)):
                m = re.search(r"(\d+)", body)
                if m:
                    guests = int(m.group(1))
            elif t == "BEDINFO" or "bed" in body:
                if "studio" in body:
                    bedrooms = 0
                else:
                    m = re.search(r"(\d+)", body)
                    bedrooms = int(m.group(1)) if m else None
            elif t == "BATHROOMINFO" or "bath" in body:
                m = re.search(r"([\d.]+)", body)
                bathrooms = float(m.group(1)) if m else None

        # Fallback: try personCapacity from demand listing fields
        if guests is None:
            for key in ("personCapacity", "maxGuestCapacity", "person_capacity"):
                v = demand.get(key)
                if v:
                    try:
                        guests = int(v)
                    except Exception:
                        pass
                    break

        # Property type from title ("Apartment in South Beach" → "Apartment")
        title_str    = item.get("title") or ""
        property_type = title_str.split(" in ")[0].strip() if " in " in title_str else title_str.strip() or None

        out.append({
            "id":            lid,
            "name":          name,
            "lat":           lat,
            "lng":           lng,
            "superhost":     is_superhost,
            "guest_fav":     is_guest_fav,
            "top_fav":       is_top_fav,
            "badge_types":   badge_types,
            "rating":        rating,
            "reviews":       reviews,
            "per_night":     per_night,
            "total":         total,
            "bedrooms":      bedrooms,
            "bathrooms":     bathrooms,
            "guests":        guests,
            "property_type": property_type,
            "url":           f"https://www.airbnb.com/rooms/{lid}" if lid else None,
            "search_rank":   start_rank + _rank_i + 1,
            "search_page":   (start_rank // 18) + 1,
        })
    return out

# ─────────────────────────────────────────────────────────
#  SEARCH BUILDERS
# ─────────────────────────────────────────────────────────

def build_url(checkin, checkout, adults, currency, location=None, bbox=None, items_offset=0):
    params = {
        "checkin": checkin, "checkout": checkout,
        "adults": adults, "currency": currency,
        "locale": "en", "refinement_paths[]": "/homes", "tab_id": "home_tab",
    }
    if items_offset:
        params["items_offset"]   = items_offset
        params["items_per_grid"] = 18
    slug = (location or "homes").replace(" ", "-").replace(",", "")
    if bbox:
        params.update(bbox)
        params["search_by_map"] = "true"
        params["zoom_level"]    = "14"
    return f"https://www.airbnb.com/s/{slug}/homes?" + urlencode(params)

def city_slug_from_address(address):
    """Extract 'City--ST' slug from a full address string."""
    parts = [p.strip() for p in address.split(",")]
    if len(parts) >= 2:
        city  = parts[-2].replace(" ", "-")
        state = parts[-1].strip().split()[0]   # take just state abbreviation
        return f"{city}--{state}"
    return parts[-1].replace(" ", "-") if parts else "homes"

def street_search(cfg, currency):
    print(f"  Geocoding: {cfg['address']}")
    coords = geocode(cfg["address"])
    if not coords:
        print(f"  Could not geocode address.")
        return None
    lat, lng = coords
    print(f"  lat={lat:.4f}, lng={lng:.4f}")

    bbox     = bounding_box(lat, lng, cfg.get("radius_miles", 0.5))
    location = city_slug_from_address(cfg["address"])

    # Fetch 2 pages (~18 listings each)
    all_listings = []
    seen_ids     = set()
    for _pg in range(2):
        _offset = _pg * 18
        _url    = build_url(cfg["checkin"], cfg["checkout"], cfg.get("adults", 2), currency,
                            location=location, bbox=bbox, items_offset=_offset)
        _html   = fetch_html(_url)
        polite_sleep()
        _page_listings = extract_listings(_html, start_rank=_offset)
        for l in _page_listings:
            if l["id"] and l["id"] not in seen_ids:
                seen_ids.add(l["id"])
                all_listings.append(l)
            elif not l["id"]:
                all_listings.append(l)
        print(f"  Page {_pg+1}: {len(_page_listings)} listings fetched")

    listings = all_listings

    for l in listings:
        if l["lat"] and l["lng"]:
            dlat = (l["lat"] - lat) * 69.0
            dlng = (l["lng"] - lng) * 69.0 * math.cos(math.radians(lat))
            l["dist_miles"] = round(math.sqrt(dlat**2 + dlng**2), 2)
        else:
            l["dist_miles"] = None

    listings.sort(key=lambda x: x["dist_miles"] or 999)
    prices = [l["per_night"] for l in listings if l["per_night"]]

    return {
        "label": cfg["label"], "address": cfg["address"],
        "anchor_lat": lat, "anchor_lng": lng,
        "radius_miles": cfg.get("radius_miles", 0.5),
        "checkin": cfg["checkin"], "checkout": cfg["checkout"],
        "count": len(listings),
        "avg_price":    round(sum(prices)/len(prices), 2) if prices else None,
        "median_price": sorted(prices)[len(prices)//2]   if prices else None,
        "min_price":    min(prices) if prices else None,
        "max_price":    max(prices) if prices else None,
        "listings": listings,
    }

def market_search(cfg, currency):
    # Fetch 2 pages (~18 listings each)
    all_listings = []
    seen_ids     = set()
    for _pg in range(2):
        _offset = _pg * 18
        _url    = build_url(cfg["checkin"], cfg["checkout"], cfg.get("adults", 2), currency,
                            location=cfg["location"], items_offset=_offset)
        _html   = fetch_html(_url)
        polite_sleep()
        _page_listings = extract_listings(_html, start_rank=_offset)
        for l in _page_listings:
            if l["id"] and l["id"] not in seen_ids:
                seen_ids.add(l["id"])
                all_listings.append(l)
            elif not l["id"]:
                all_listings.append(l)
        print(f"  Page {_pg+1}: {len(_page_listings)} listings fetched")
    listings = all_listings
    prices = [l["per_night"] for l in listings if l["per_night"]]

    return {
        "label": cfg["label"], "location": cfg["location"],
        "checkin": cfg["checkin"], "checkout": cfg["checkout"],
        "count": len(listings),
        "avg_price":    round(sum(prices)/len(prices), 2) if prices else None,
        "median_price": sorted(prices)[len(prices)//2]   if prices else None,
        "min_price":    min(prices) if prices else None,
        "max_price":    max(prices) if prices else None,
        "listings": listings,
    }

# ─────────────────────────────────────────────────────────
#  DATA COLLECTION
# ─────────────────────────────────────────────────────────

def collect(config):
    currency = config.get("currency", "USD")
    output = {
        "run_at": datetime.datetime.now().isoformat(),
        "currency": currency,
        "street_searches": [],
        "market_searches": [],
    }
    for cfg in config.get("street_searches", []):
        print(f"\n[Street: {cfg['label']}]")
        r = street_search(cfg, currency)
        if r:
            output["street_searches"].append(r)
            print(f"  {r['count']} listings | avg ${r['avg_price']}/night")

    for cfg in config.get("market_searches", []):
        print(f"\n[Market: {cfg['label']}]")
        r = market_search(cfg, currency)
        output["market_searches"].append(r)
        print(f"  {r['count']} listings | avg ${r['avg_price']}/night")

    return output

# ─────────────────────────────────────────────────────────
#  DASHBOARD GENERATOR
# ─────────────────────────────────────────────────────────

def generate_dashboard(data, output_path):
    template_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_template.html")
    if not os.path.exists(template_path):
        print(f"  Warning: dashboard_template.html not found at {template_path}")
        return
    with open(template_path, encoding="utf-8") as f:
        template = f.read()
    html = template.replace("__DATA__", json.dumps(data, default=str))
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  Dashboard saved: {output_path}")

# ─────────────────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    data = collect(CONFIG)
    out_json = CONFIG.get("output_json")
    if out_json:
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        print(f"\nJSON saved: {out_json}")
    generate_dashboard(data, CONFIG["output_html"])
    print("\nDone.")
