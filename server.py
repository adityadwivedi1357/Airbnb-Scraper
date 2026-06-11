"""
Airbnb Tracker - Local Web Server
Run: python server.py  then open http://localhost:5000
"""

import json, os, threading, webbrowser, time, datetime
import urllib.request, re as _re
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
import importlib.util

def load_tracker():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "airbnb_tracker.py")
    spec = importlib.util.spec_from_file_location("tracker", path)
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

tracker = load_tracker()

def get_weekly_ranges():
    today = datetime.date.today()
    days_until_mon = (7 - today.weekday()) % 7
    start = today + datetime.timedelta(days=days_until_mon if days_until_mon else 7)
    ranges = []
    for i in range(4):
        checkin  = start + datetime.timedelta(weeks=i)
        checkout = checkin + datetime.timedelta(days=7)
        ranges.append({
            "label":    "Wk " + str(i+1) + ": " + checkin.strftime("%d %b"),
            "checkin":  str(checkin),
            "checkout": str(checkout),
        })
    return ranges

def get_monthly_ranges():
    today = datetime.date.today()
    ranges = []
    for i in range(1, 7):
        m = today.month + i
        y = today.year + (m - 1) // 12
        m = ((m - 1) % 12) + 1
        checkin = datetime.date(y, m, 1)
        # Use first of the NEXT month as checkout — this matches full-calendar-month
        # minimum stays (31 nights for July, 30 for September, etc.).
        # Listings that show "monthly" pricing often require a full calendar month
        # and are invisible to 28-night searches.
        nm = m + 1
        ny = y
        if nm > 12:
            nm = 1
            ny += 1
        checkout = datetime.date(ny, nm, 1)
        ranges.append({
            "label":    checkin.strftime("%b %Y"),
            "checkin":  str(checkin),
            "checkout": str(checkout),
        })
    return ranges

# Extend to 5 miles so auto-expand can find 10+ listings in sparse areas
RADIUS_STEPS = [0.3, 0.5, 0.8, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0]

def street_search_with_autoexpand(cfg, currency, target_bedrooms=None, min_count=10):
    start_radius = float(cfg.get("radius_miles", 0.5))
    steps = [r for r in RADIUS_STEPS if r >= start_radius - 0.01]
    if not steps:
        steps = [start_radius]
    best_result = None
    radius_used  = start_radius
    for r in steps:
        cfg_r = dict(cfg)
        cfg_r["radius_miles"] = r
        result = tracker.street_search(cfg_r, currency)
        if result is None:
            return None, r, False
        best_result  = result
        radius_used  = r
        if target_bedrooms is not None:
            if target_bedrooms == "10p":
                count = len([l for l in result.get("listings", []) if (l.get("bedrooms") or 0) >= 10])
            else:
                try:
                    count = len([l for l in result.get("listings", []) if l.get("bedrooms") == int(target_bedrooms)])
                except (ValueError, TypeError):
                    count = len(result.get("listings", []))
        else:
            count = len(result.get("listings", []))
        if count >= min_count:
            break
    radius_expanded = radius_used > start_radius + 0.01
    return best_result, radius_used, radius_expanded

def enrich_per_night(listings, nights):
    """Fill in per_night from total/nights when scraper could not parse nightly rate."""
    for lst in listings:
        if not lst.get("per_night") and lst.get("total") and nights > 0:
            lst["per_night"] = round(lst["total"] / nights, 2)
    return listings

def extract_listing_id(url_or_id):
    """Pull the numeric listing ID from an Airbnb URL or return it if already numeric."""
    s = str(url_or_id).strip()
    if s.isdigit():
        return s
    m = _re.search(r'/rooms/(\d+)', s)
    if m: return m.group(1)
    m = _re.search(r'listing_id=(\d+)', s)
    if m: return m.group(1)
    m = _re.search(r'(\d{7,})', s)   # Airbnb IDs are 7+ digits
    if m: return m.group(1)
    return None

def fetch_listing_calendar(listing_id, checkin_str, checkout_str, currency):
    """
    Call Airbnb calendar_months API for each month in [checkin, checkout).
    Returns {date_str: {price, available, min_nights}} for every date in the range.
    Works for booked / sold-out dates too — available will be False but price is still present.
    """
    try:
        start = datetime.date.fromisoformat(checkin_str)
        end   = datetime.date.fromisoformat(checkout_str)
    except ValueError:
        return {}

    # Collect unique (year, month) pairs needed
    months_needed = []
    cur = start.replace(day=1)
    while cur <= end:
        months_needed.append((cur.year, cur.month))
        if cur.month == 12:
            cur = cur.replace(year=cur.year + 1, month=1)
        else:
            cur = cur.replace(month=cur.month + 1)

    raw_days = {}
    for (year, month) in months_needed:
        api_url = (
            "https://www.airbnb.co.uk/api/v2/calendar_months"
            "?listing_id={}&month={}&year={}&count=1&currency={}"
            "&key=d306zoyjsyarp7ubb9dn7czapl"
        ).format(listing_id, month, year, currency)
        try:
            req = urllib.request.Request(api_url, headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-GB,en;q=0.9",
                "X-Airbnb-API-Key": "d306zoyjsyarp7ubb9dn7czapl",
                "Referer": "https://www.airbnb.co.uk/",
            })
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for cal_month in data.get("calendar_months", []):
                for day in cal_month.get("days", []):
                    date_str = day.get("date", "")
                    if not date_str:
                        continue
                    price = None
                    pd = day.get("price") or {}
                    if pd:
                        price = pd.get("local_price") or pd.get("native_price") or pd.get("amount")
                    raw_days[date_str] = {
                        "price":      price,
                        "available":  day.get("available", False),
                        "min_nights": day.get("min_nights", 1),
                    }
        except Exception:
            pass  # leave dates missing; front-end shows "no data"

    # Trim to exact requested range
    result = {}
    d = start
    while d < end:
        ds = str(d)
        result[ds] = raw_days.get(ds, {"price": None, "available": None, "min_nights": None})
        d += datetime.timedelta(days=1)
    return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass

    def send_json(self, data, status=200):
        body = json.dumps(data, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        if urlparse(self.path).path in ("/", "/index.html"):
            self.send_html(DASHBOARD_HTML)
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        length  = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))

        if self.path == "/search":
            address  = payload.get("address","").strip()
            checkin  = payload.get("checkin","")
            checkout = payload.get("checkout","")
            radius   = float(payload.get("radius", 0.5))
            adults   = int(payload.get("adults", 2))
            stype    = payload.get("type","street")
            currency = payload.get("currency","GBP")
            if not address or not checkin or not checkout:
                self.send_json({"error": "Address, check-in and check-out are required."}, 400)
                return
            try:
                if stype == "street":
                    target_br = payload.get("bedrooms", None) or None
                    result, radius_used, radius_expanded = street_search_with_autoexpand({
                        "label": address, "address": address,
                        "checkin": checkin, "checkout": checkout,
                        "adults": adults, "radius_miles": radius,
                    }, currency, target_bedrooms=target_br)
                    if result is None:
                        self.send_json({"error": "Could not geocode that address."}, 400)
                        return
                    # Enrich per_night for the regular street search too
                    try:
                        ci = datetime.date.fromisoformat(checkin)
                        co = datetime.date.fromisoformat(checkout)
                        nights = (co - ci).days
                    except Exception:
                        nights = 7
                    result["listings"] = enrich_per_night(result.get("listings", []), nights)
                    self.send_json({"ok": True, "type": "street", "data": result, "currency": currency,
                                    "radius_used": radius_used, "radius_expanded": radius_expanded,
                                    "target_bedrooms": target_br})
                else:
                    result = tracker.market_search({
                        "label": address, "location": address,
                        "checkin": checkin, "checkout": checkout,
                        "adults": adults,
                    }, currency)
                    self.send_json({"ok": True, "type": "market", "data": result, "currency": currency})
            except Exception as e:
                self.send_json({"error": str(e)}, 500)

        elif self.path in ("/search-weekly", "/search-monthly"):
            address  = payload.get("address","").strip()
            radius   = float(payload.get("radius", 0.5))
            adults   = int(payload.get("adults", 2))
            currency = payload.get("currency","GBP")
            if not address:
                self.send_json({"error": "Address is required."}, 400)
                return
            try:
                ranges = get_weekly_ranges() if self.path == "/search-weekly" else get_monthly_ranges()
                periods = []
                for r in ranges:
                    result = tracker.street_search({
                        "label": address, "address": address,
                        "checkin": r["checkin"], "checkout": r["checkout"],
                        "adults": adults, "radius_miles": radius,
                    }, currency)
                    if result:
                        # Compute nights for per_night fallback
                        try:
                            ci = datetime.date.fromisoformat(r["checkin"])
                            co = datetime.date.fromisoformat(r["checkout"])
                            nights = (co - ci).days
                        except Exception:
                            nights = 7
                        # Fill per_night from total when scraper couldn't parse nightly rate
                        listings = enrich_per_night(result.get("listings", []), nights)
                        # Recompute market stats after enrichment
                        prices = [l["per_night"] for l in listings if l.get("per_night")]
                        avg_p = round(sum(prices) / len(prices), 2) if prices else result.get("avg_price")
                        min_p = round(min(prices), 2) if prices else result.get("min_price")
                        max_p = round(max(prices), 2) if prices else result.get("max_price")
                        periods.append({
                            "label":     r["label"],
                            "checkin":   r["checkin"],
                            "checkout":  r["checkout"],
                            "avg_price": avg_p,
                            "min_price": min_p,
                            "max_price": max_p,
                            "count":     result.get("count", 0),
                            "listings":  listings,
                        })
                self.send_json({"ok": True, "periods": periods, "currency": currency})
            except Exception as e:
                self.send_json({"error": str(e)}, 500)

        elif self.path == "/listing-calendar":
            urls     = payload.get("urls", [])
            checkin  = payload.get("checkin", "")
            checkout = payload.get("checkout", "")
            currency = payload.get("currency", "GBP")
            if not urls or not checkin or not checkout:
                self.send_json({"error": "URLs, checkin, and checkout are required."}, 400)
                return
            try:
                results = []
                for raw_url in urls:
                    raw_url = str(raw_url).strip()
                    if not raw_url:
                        continue
                    lid = extract_listing_id(raw_url)
                    if not lid:
                        results.append({"url": raw_url, "id": None,
                                        "error": "Could not extract listing ID", "days": {}})
                        continue
                    days = fetch_listing_calendar(lid, checkin, checkout, currency)
                    results.append({"url": raw_url, "id": lid, "days": days})
                self.send_json({"ok": True, "results": results,
                                "checkin": checkin, "checkout": checkout, "currency": currency})
            except Exception as e:
                self.send_json({"error": str(e)}, 500)


        else:
            self.send_response(404); self.end_headers()

# ---------------------------------------------------------------------------
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Airbnb Rate Tracker</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css"/>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#EFF2F7;--card:#fff;
  --accent:#FF5A5F;--accent-dark:#D94F54;
  --navy:#1C3F5E;--teal:#00A699;
  --text:#1A202C;--sub:#718096;
  --border:#E2E8F0;
  --sh:0 1px 3px rgba(0,0,0,.06),0 4px 14px rgba(0,0,0,.05);
  --sh-md:0 4px 8px rgba(0,0,0,.06),0 12px 28px rgba(0,0,0,.09);
}
body{font-family:'Inter',system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--text);font-size:14px;line-height:1.5}
.topbar{background:linear-gradient(135deg,#1C3F5E 0%,#24527A 100%);padding:0 32px;height:62px;display:flex;align-items:center;gap:14px;box-shadow:0 2px 10px rgba(0,0,0,.18)}
.topbar-logo{width:38px;height:38px;background:var(--accent);border-radius:11px;display:flex;align-items:center;justify-content:center;font-size:18px;flex-shrink:0;box-shadow:0 2px 8px rgba(255,90,95,.4)}
.topbar h1{font-size:1.08rem;font-weight:800;color:#fff;letter-spacing:-.3px}
.topbar-sub{font-size:.76rem;color:rgba(255,255,255,.5);margin-left:2px}
.topbar-spacer{flex:1}
.topbar-pill{background:rgba(255,255,255,.1);color:rgba(255,255,255,.75);font-size:.7rem;font-weight:700;padding:4px 12px;border-radius:20px;border:1px solid rgba(255,255,255,.15);letter-spacing:.3px}
.main{padding:26px 32px;max-width:1420px;margin:0 auto}
.search-card{background:var(--card);border-radius:18px;padding:24px 28px 20px;margin-bottom:24px;box-shadow:var(--sh);border:1px solid var(--border)}
.tabs{display:flex;gap:3px;margin-bottom:20px;background:#F1F4F9;padding:4px;border-radius:12px;width:fit-content}
.tab{background:none;border:none;border-radius:9px;padding:7px 17px;font-size:.8rem;font-weight:500;cursor:pointer;color:var(--sub);transition:all .18s ease;white-space:nowrap;font-family:inherit}
.tab:hover{color:var(--text);background:rgba(0,0,0,.04)}
.tab.active{background:#fff;color:var(--accent);font-weight:700;box-shadow:0 1px 5px rgba(0,0,0,.1)}
.fields{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end}
.field{display:flex;flex-direction:column;gap:5px}
.field label{font-size:.65rem;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.7px}
.field input,.field select,.field textarea{border:1.5px solid var(--border);border-radius:9px;padding:8px 12px;font-size:.84rem;background:#fff;outline:none;color:var(--text);font-family:inherit;transition:border-color .15s,box-shadow .15s}
.field input:focus,.field select:focus,.field textarea:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(255,90,95,.12)}
.field input[type=text]{min-width:280px}
.field input[type=date]{min-width:148px}
.field select{min-width:116px;cursor:pointer}
.btn{background:var(--accent);color:#fff;border:none;border-radius:9px;padding:9px 22px;font-size:.84rem;font-weight:700;cursor:pointer;font-family:inherit;transition:all .16s ease;box-shadow:0 2px 8px rgba(255,90,95,.28)}
.btn:hover{background:var(--accent-dark);box-shadow:0 4px 14px rgba(255,90,95,.35);transform:translateY(-1px)}
.btn:active{transform:translateY(0)}
.btn:disabled{opacity:.5;cursor:not-allowed;transform:none;box-shadow:none}
.btn-blue{background:#0077B6;box-shadow:0 2px 8px rgba(0,119,182,.25)}
.btn-blue:hover{background:#005f8e;box-shadow:0 4px 14px rgba(0,119,182,.3)}
.status{font-size:.79rem;color:var(--sub);padding:10px 0 2px;min-height:28px;display:flex;align-items:center;gap:8px}
.spin{width:14px;height:14px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:sp .7s linear infinite;display:none;flex-shrink:0}
.spin.on{display:block}
@keyframes sp{to{transform:rotate(360deg)}}
.period-note{font-size:.78rem;color:var(--navy);background:#EEF4FB;border:1px solid #C5D9EE;border-radius:9px;padding:9px 14px;display:none;margin-top:12px}
.cal-ui{display:none;margin-top:16px;padding-top:16px;border-top:1px solid var(--border)}
.summary{display:grid;grid-template-columns:repeat(auto-fill,minmax(148px,1fr));gap:14px;margin-bottom:22px}
.stat-box{background:var(--card);border:1px solid var(--border);border-radius:13px;padding:16px 18px;box-shadow:var(--sh);position:relative;overflow:hidden;transition:box-shadow .18s}
.stat-box:hover{box-shadow:var(--sh-md)}
.stat-box::before{content:'';position:absolute;top:0;left:0;right:0;height:3px;background:linear-gradient(90deg,var(--accent),#FF9598)}
.stat-box.sb-teal::before{background:linear-gradient(90deg,var(--teal),#52CCC6)}
.stat-box.sb-navy::before{background:linear-gradient(90deg,var(--navy),#2E6FA0)}
.stat-box.sb-gold::before{background:linear-gradient(90deg,#D97706,#FBBF24)}
.stat-box.sb-purple::before{background:linear-gradient(90deg,#7B2FA8,#A855F7)}
.stat-box .val{font-size:1.5rem;font-weight:800;color:var(--navy);letter-spacing:-.5px;margin-top:2px}
.stat-box .lbl{font-size:.66rem;color:var(--sub);margin-top:4px;font-weight:700;text-transform:uppercase;letter-spacing:.5px}
.stat-box .sub-val{font-size:.72rem;color:var(--sub);margin-top:2px;font-weight:500}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(195px,1fr));gap:14px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--border);border-radius:13px;padding:18px;box-shadow:var(--sh)}
.card h3{font-size:.66rem;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.6px;margin-bottom:12px;padding-bottom:8px;border-bottom:1px solid var(--bg)}
.krow{display:flex;justify-content:space-between;align-items:center;margin-top:6px;font-size:.8rem;color:var(--sub);padding:2px 0}
.krow b{color:var(--text);font-weight:700}
.chart-box{background:var(--card);border:1px solid var(--border);border-radius:13px;padding:20px;margin-bottom:16px;box-shadow:var(--sh)}
.chart-box h4{font-size:.68rem;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.5px;margin-bottom:14px}
.table-wrap{background:var(--card);border:1px solid var(--border);border-radius:14px;overflow:auto;margin-bottom:22px;box-shadow:var(--sh)}
table{width:100%;border-collapse:collapse;font-size:.82rem}
thead tr:first-child th{background:var(--navy);color:#fff!important;font-size:.67rem;font-weight:700;border-bottom:none;padding:11px 14px;text-transform:uppercase;letter-spacing:.5px;white-space:nowrap}
thead tr:last-child th{background:#F8FAFC;font-size:.68rem;color:var(--sub);font-weight:700;border-bottom:2px solid var(--border);padding:8px 14px;text-transform:uppercase;letter-spacing:.3px;white-space:nowrap}
thead tr:only-child th{background:var(--navy);color:#fff!important;font-size:.68rem;font-weight:700;border-bottom:none;padding:11px 14px;text-transform:uppercase;letter-spacing:.5px;white-space:nowrap}
th.s{cursor:pointer;user-select:none}
th.s:hover{opacity:.8}
td{padding:9px 14px;border-bottom:1px solid #F1F5F9;vertical-align:middle}
tr:last-child td{border-bottom:none}
tbody tr:nth-child(even) td{background:#FAFBFF}
tbody tr:hover td{background:#EFF4FF!important;transition:background .12s}
.mkt-row td{background:#EEF4FB!important;font-weight:700;color:var(--navy)!important}
a{color:var(--accent);text-decoration:none;font-weight:600}
a:hover{text-decoration:underline;color:var(--accent-dark)}
.pill{display:inline-flex;align-items:center;gap:3px;border-radius:20px;padding:3px 9px;font-size:.69rem;font-weight:700;white-space:nowrap}
.p-super{background:#FFF0F0;color:#B91C1C;border:1px solid #FECACA}
.p-top{background:#F5ECFF;color:#7B2FA8;border:1px solid #DDD6FE}
.p-fav{background:#FFFBEB;color:#B45309;border:1px solid #FDE68A}
.p-none{background:#F1F5F9;color:#94A3B8;border:1px solid #E2E8F0}
.beds{background:#EFF6FF;color:#1D4ED8;border:1px solid #BFDBFE;border-radius:7px;padding:3px 8px;font-size:.73rem;font-weight:700;white-space:nowrap}
.rank{display:inline-flex;align-items:center;justify-content:center;min-width:26px;height:20px;border-radius:5px;font-size:.7rem;font-weight:800;padding:0 4px}
.rank-p1{background:#DCFCE7;color:#15803D;border:1px solid #BBF7D0}
.rank-p2{background:#EFF6FF;color:#1D4ED8;border:1px solid #BFDBFE}
.filter-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:16px;padding:12px 16px;background:#F8FAFC;border:1px solid var(--border);border-radius:10px}
.filter-row input,.filter-row select{border:1.5px solid var(--border);border-radius:8px;padding:6px 11px;font-size:.8rem;background:#fff;outline:none;font-family:inherit;transition:border-color .15s;color:var(--text)}
.filter-row input:focus,.filter-row select:focus{border-color:var(--accent)}
.filter-row label{font-size:.68rem;color:var(--sub);font-weight:700;text-transform:uppercase;letter-spacing:.4px}
.err{background:#FFF5F5;border:1px solid #FCA5A5;border-radius:12px;padding:14px 18px;color:#B91C1C;font-size:.83rem;margin-bottom:16px;display:flex;align-items:flex-start;gap:10px}
.err-icon{font-size:1.1rem;flex-shrink:0}
.expand-banner{background:#FFFBEB;border:1px solid #FDE68A;border-radius:10px;padding:10px 16px;font-size:.8rem;color:#92400E;margin-bottom:14px;display:flex;align-items:center;gap:8px}
.sec{font-size:.92rem;font-weight:800;margin:26px 0 14px;color:var(--navy);display:flex;align-items:center;gap:10px}
.sec::after{content:'';flex:1;height:1px;background:linear-gradient(90deg,var(--border),transparent);margin-left:2px}
.period-hdr th{background:var(--navy)!important;color:#fff!important;border-bottom:none!important}
.rate-cell{font-weight:600;color:var(--text)}
.rate-low{background:#ECFDF5!important;color:#065F46!important;font-weight:800}
.rate-hi{background:#FFF1F2!important;color:#9F1239!important;font-weight:800}
.leaflet-pane,.leaflet-tile,.leaflet-marker-icon,.leaflet-marker-shadow,.leaflet-tile-container,.leaflet-pane>svg,.leaflet-pane>canvas,.leaflet-zoom-box,.leaflet-image-layer,.leaflet-layer{position:absolute;left:0;top:0}
.leaflet-container{overflow:hidden;background:#e8eaed}
.leaflet-tile{visibility:hidden}.leaflet-tile-loaded{visibility:inherit}
.leaflet-pane{z-index:400}.leaflet-tile-pane{z-index:200}.leaflet-overlay-pane{z-index:400}
.leaflet-shadow-pane{z-index:500}.leaflet-marker-pane{z-index:600}.leaflet-popup-pane{z-index:700}
.leaflet-map-pane canvas{z-index:100}.leaflet-map-pane svg{z-index:200}
.leaflet-top,.leaflet-bottom{position:absolute;z-index:1000;pointer-events:none}
.leaflet-top{top:0}.leaflet-right{right:0}.leaflet-bottom{bottom:0}.leaflet-left{left:0}
.leaflet-control{float:left;clear:both;pointer-events:auto;margin:10px}
.leaflet-right .leaflet-control{float:right}
.leaflet-control-zoom{border:2px solid rgba(0,0,0,.2);border-radius:8px;overflow:hidden}
.leaflet-control-zoom a{width:28px;height:28px;line-height:28px;display:block;text-align:center;text-decoration:none;color:#333;background:#fff;font:bold 18px monospace}
.leaflet-popup-content-wrapper{background:#fff;border-radius:14px;padding:2px;box-shadow:0 4px 20px rgba(0,0,0,.15)}
.leaflet-popup-content{margin:14px 20px;line-height:1.6}
.leaflet-popup-tip-container{width:40px;height:20px;position:absolute;left:50%;margin-left:-20px;overflow:hidden;pointer-events:none}
.leaflet-popup-tip{background:#fff;width:17px;height:17px;margin:auto;transform:rotate(45deg) translate(-5px,-5px)}
.leaflet-popup-close-button{position:absolute;top:0;right:0;padding:4px 4px 0 0;text-align:center;width:18px;height:14px;color:#757575;text-decoration:none;font:16px/14px Tahoma,Verdana,sans-serif}
.leaflet-interactive{cursor:pointer}
.leaflet-zoom-animated{-webkit-transform-origin:0 0;transform-origin:0 0}
.leaflet-fade-anim .leaflet-popup{opacity:0;transition:opacity .2s linear}
.leaflet-fade-anim .leaflet-map-pane .leaflet-popup{opacity:1}
.leaflet-grab{cursor:grab}.leaflet-dragging .leaflet-grab{cursor:grabbing}
.leaflet-marker-icon,.leaflet-marker-shadow,.leaflet-image-layer,.leaflet-pane>svg path,.leaflet-tile-container{pointer-events:none}
.leaflet-marker-icon.leaflet-interactive,.leaflet-pane>svg path.leaflet-interactive{pointer-events:auto}
</style>
</head>
<body>
<div class="topbar">
  <div class="topbar-logo">&#127968;</div>
  <div>
    <h1>Airbnb Rate Tracker</h1>
  </div>
  <span class="topbar-sub">&mdash; Live market intelligence</span>
  <div class="topbar-spacer"></div>
  <span class="topbar-pill">&#10022; Pro Dashboard</span>
</div>
<div class="main">
  <div class="search-card">
    <div class="tabs">
      <button class="tab active" id="tabStreet"   onclick="setTab('street')">&#128205; Street Search</button>
      <button class="tab"        id="tabMarket"   onclick="setTab('market')">&#127758; City Market</button>
      <button class="tab"        id="tabWeekly"   onclick="setTab('weekly')">&#128197; 4-Week View</button>
      <button class="tab"        id="tabMonthly"  onclick="setTab('monthly')">&#128198; 6-Month View</button>
      <button class="tab"        id="tabCalendar" onclick="setTab('calendar')">&#128340; Competitor Calendar</button>
    </div>
    <div class="fields">
      <div class="field" style="flex:1;min-width:260px">
        <label id="addrLabel">Street Address</label>
        <input type="text" id="address" placeholder="e.g. 44 Bar Street, Scarborough, UK" />
      </div>
      <div id="dateWrap" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
        <div class="field"><label>Check-in</label><input type="date" id="checkin"/></div>
        <div class="field"><label>Check-out</label><input type="date" id="checkout"/></div>
      </div>
      <div class="field" id="radiusWrap">
        <label>Radius</label>
        <select id="radius">
          <option value="0.3">0.3 mi</option>
          <option value="0.5" selected>0.5 mi</option>
          <option value="0.8">0.8 mi</option>
          <option value="1.0">1.0 mi</option>
          <option value="1.5">1.5 mi</option>
        </select>
      </div>
      <div class="field" id="targetBrWrap">
        <label id="targetBrLabel">Bedrooms <span style="font-size:.62rem;color:#aaa;font-weight:400;text-transform:none">(auto-expand)</span></label>
        <select id="targetBr">
          <option value="">Any BRs</option>
          <option value="0">Studio</option>
          <option value="1">1 BR</option><option value="2">2 BR</option><option value="3">3 BR</option>
          <option value="4">4 BR</option><option value="5">5 BR</option><option value="6">6 BR</option>
          <option value="7">7 BR</option><option value="8">8 BR</option><option value="9">9 BR</option>
          <option value="10">10 BR</option><option value="10p">10+ BR</option>
        </select>
      </div>
      <div class="field">
        <label>Guests</label>
        <select id="adults">
          <option value="1">1</option><option value="2" selected>2</option>
          <option value="3">3</option><option value="4">4</option>
          <option value="5">5</option><option value="6">6</option>
          <option value="7">7</option><option value="8">8</option>
          <option value="9">9</option><option value="10">10</option>
          <option value="14">10+</option>
        </select>
      </div>
      <div class="field" id="bathWrap">
        <label>Bathrooms</label>
        <select id="fBath" onchange="topFilterChange()">
          <option value="">Any</option>
          <option value="1">1 bath</option><option value="2">2 bath</option>
          <option value="3">3 bath</option><option value="4">4 bath</option>
          <option value="5p">5+ bath</option>
        </select>
      </div>
      <div class="field" id="reviewsWrap">
        <label>Min. Rating <span style="font-size:.62rem;color:#aaa;font-weight:400;text-transform:none">(&#9733; score)</span></label>
        <select id="fReviews" onchange="topFilterChange()">
          <option value="">Any rating</option>
          <option value="4.0">4.0+</option>
          <option value="4.5">4.5+</option>
          <option value="4.7">4.7+</option>
          <option value="4.8">4.8+</option>
          <option value="4.9">4.9+</option>
          <option value="5.0">5.0 only</option>
        </select>
      </div>
      <div class="field">
        <label>Currency</label>
        <select id="currency">
          <option value="GBP">&#163; GBP</option>
          <option value="USD">&#36; USD</option>
          <option value="EUR">&#8364; EUR</option>
          <option value="AUD">A&#36; AUD</option>
          <option value="CAD">C&#36; CAD</option>
        </select>
      </div>
      <div style="display:flex;gap:8px;align-items:flex-end">
        <button class="btn" id="searchBtn" onclick="doSearch()">Search &rarr;</button>
        <button class="btn btn-blue" id="filterPeriodBtn" onclick="refilterPeriod()" style="display:none">Filter</button>
      </div>
    </div>
    <div class="cal-ui" id="calendarUI">
      <div class="field" style="width:100%">
        <label>Listing URLs or IDs &mdash; one per line</label>
        <textarea id="calUrls" rows="3" style="width:100%;min-width:0;resize:vertical" placeholder="https://www.airbnb.co.uk/rooms/12345678&#10;987654321"></textarea>
      </div>
      <div style="margin-top:10px">
        <button class="btn" onclick="doCalendarSearch()">Fetch Calendars &rarr;</button>
      </div>
    </div>
    <div class="period-note" id="periodNote"></div>
    <div class="status">
      <div class="spin" id="spin"></div>
      <span id="statusMsg">Enter an address and click Search to begin.</span>
    </div>
  </div>
  <div id="errBox" style="display:none"></div>
  <div id="results"></div>
</div>

<script>
var currentTab = 'street';
var chartObj   = null;
var trendChart = null;
var mapObj     = null;
var CUR        = { GBP:'£', USD:'$', EUR:'€', AUD:'A$', CAD:'C$' };
var _currency  = 'GBP';
var _listings  = [];
var _sortCol   = '';
var _sortDir   = 1;
var _missingRateCells = {};  // {key: {lid, url, checkin, checkout, label, periodIdx}}
var _periodsMeta = [];        // copy of periods passed to buildPeriodTable
var _lastPeriods  = [];
var _lastPeriodMode = '';

(function() {
  var d = new Date();
  function pad(n) { return String(n).padStart(2,'0'); }
  function fd(x)  { return x.getFullYear()+'-'+pad(x.getMonth()+1)+'-'+pad(x.getDate()); }
  document.getElementById('checkin').value  = fd(d);
  d.setDate(d.getDate()+7);
  document.getElementById('checkout').value = fd(d);
})();

function setTab(t) {
  currentTab = t;
  var tabs = ['Street','Market','Weekly','Monthly','Calendar'];
  for (var i=0;i<tabs.length;i++) {
    var el = document.getElementById('tab'+tabs[i]);
    if (el) el.className = 'tab'+(t===tabs[i].toLowerCase()?' active':'');
  }
  var isCalendar = (t==='calendar');
  var isPeriod   = (t==='weekly'||t==='monthly');
  document.getElementById('dateWrap').style.display      = isPeriod ? 'none' : '';
  document.getElementById('radiusWrap').style.display    = (t==='market'||isCalendar) ? 'none' : '';
  document.getElementById('targetBrWrap').style.display  = (t==='street'||isPeriod) ? '' : 'none';
  (document.getElementById('calendarUI')||{style:{}}).style.display    = isCalendar ? '' : 'none';
  var _bw = document.getElementById('bathWrap');
  var _rw = document.getElementById('reviewsWrap');
  if (_bw) _bw.style.display = isCalendar ? 'none' : '';
  if (_rw) _rw.style.display = isCalendar ? 'none' : '';
  var fpBtn = document.getElementById('filterPeriodBtn');
  if (fpBtn) fpBtn.style.display = isPeriod ? '' : 'none';
  var addrWrap = document.getElementById('address').parentNode.parentNode;
  addrWrap.style.display = isCalendar ? 'none' : '';
  var note = document.getElementById('periodNote');
  if (isPeriod) {
    note.style.display = '';
    note.textContent = t==='weekly'
      ? 'Will run 4 searches automatically: next 4 Mon-Sun weeks. Takes ~60-90 seconds.'
      : 'Will run 6 searches automatically: next 6 months. Takes ~90-120 seconds.';
  } else if (isCalendar) {
    note.style.display = '';
    note.textContent = 'Fetches per-day rates direct from Airbnb calendar — shows rates even on sold-out / booked dates.';
  } else {
    note.style.display = 'none';
  }
  document.getElementById('addrLabel').textContent = t==='market' ? 'City / neighbourhood' : 'Street address';
  /* Clear stale results/errors when switching tabs */
  document.getElementById('results').innerHTML = '';
  document.getElementById('errBox').style.display = 'none'; document.getElementById('errBox').innerHTML = '';
  var tbrLbl = document.getElementById('targetBrLabel');
  if (tbrLbl) tbrLbl.innerHTML = isPeriod
    ? 'Filter BRs <span style="font-size:.68rem;color:#aaa;font-weight:400">(period table)</span>'
    : 'Target BRs <span style="font-size:.68rem;color:#aaa;font-weight:400">(auto-expand)</span>';
  document.getElementById('address').placeholder = t==='market'
    ? 'e.g. Scarborough, North Yorkshire, UK'
    : 'e.g. 44 Bar Street, Scarborough, UK';
}

function topFilterChange() {
  if (currentTab==='street'||currentTab==='market') applyFilter();
  else if (currentTab==='weekly'||currentTab==='monthly') refilterPeriod();
}
function setStatus(msg, loading) {
  document.getElementById('statusMsg').textContent = msg;
  document.getElementById('spin').className = 'spin'+(loading?' on':'');
}

function sym() { return CUR[_currency] || '£'; }

function fmtMoney(v) {
  if (v==null) return '—';
  return sym()+Number(v).toLocaleString('en-US',{maximumFractionDigits:0});
}
function fmtDec(v) {
  if (v==null) return '—';
  return sym()+Number(v).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
}
function fmtNum(v) {
  if (v==null) return '—';
  return Number(v).toLocaleString('en-US');
}

function badgePill(l) {
  if (l.top_fav)   return '<span class="pill p-top">&#11088; Top Guest Fav</span>';
  if (l.guest_fav) return '<span class="pill p-fav">&#10084; Guest Fav</span>';
  if (l.superhost) return '<span class="pill p-super">&#127885; Superhost</span>';
  return '<span class="pill p-none">No badge</span>';
}
function ratingHtml(l) {
  if (!l.rating) return '—';
  return '&#9733;'+l.rating+' <span style="color:var(--sub);font-size:.76rem">('+fmtNum(l.reviews)+')</span>';
}
function bedsBadge(l) {
  if (l.bedrooms===null||l.bedrooms===undefined) return '—';
  var label = l.bedrooms===0 ? 'Studio' : l.bedrooms+'BR';
  var bath  = l.bathrooms ? ' · '+l.bathrooms+'ba' : '';
  var gst   = l.guests    ? ' · '+l.guests+'g'     : '';
  return '<span class="beds">'+label+bath+gst+'</span>';
}
function getNights() {
  var ci = new Date(document.getElementById('checkin').value);
  var co = new Date(document.getElementById('checkout').value);
  var n  = Math.round((co-ci)/86400000);
  return n>0 ? n : null;
}

/* ---- Sort ---- */
function arrow(col) {
  if (_sortCol!==col) return ' <span style="color:#ccc">&#8597;</span>';
  return _sortDir===1
    ? ' <span style="color:var(--accent)">&#8593;</span>'
    : ' <span style="color:var(--accent)">&#8595;</span>';
}
function sortBy(col) {
  _sortDir = (_sortCol===col) ? _sortDir*-1 : 1;
  _sortCol = col;
  applyFilter();
}
function sortedListings(arr) {
  if (!_sortCol) return arr;
  var nights = getNights();
  return arr.slice().sort(function(a,b) {
    var av=0, bv=0;
    if      (_sortCol==='name')    { av=(a.name||'').toLowerCase();          bv=(b.name||'').toLowerCase(); }
    else if (_sortCol==='type')    { av=(a.property_type||'').toLowerCase(); bv=(b.property_type||'').toLowerCase(); }
    else if (_sortCol==='beds')    { av=a.bedrooms!=null?a.bedrooms:999;     bv=b.bedrooms!=null?b.bedrooms:999; }
    else if (_sortCol==='dist')    { av=a.dist_miles!=null?a.dist_miles:999; bv=b.dist_miles!=null?b.dist_miles:999; }
    else if (_sortCol==='rating')  { av=a.rating||0;    bv=b.rating||0; }
    else if (_sortCol==='reviews') { av=a.reviews||0;   bv=b.reviews||0; }
    else if (_sortCol==='rank')    { av=a.search_rank||999; bv=b.search_rank||999; }
    else if (_sortCol==='pn')      { av=a.per_night||0; bv=b.per_night||0; }
    else if (_sortCol==='total')   {
      av=a.total!=null?a.total:(a.per_night&&nights?a.per_night*nights:0);
      bv=b.total!=null?b.total:(b.per_night&&nights?b.per_night*nights:0);
    }
    if (av<bv) return -1*_sortDir;
    if (av>bv) return  1*_sortDir;
    return 0;
  });
}

/* ---- Filter ---- */
function filterListings() {
  var q  = (document.getElementById('fSearch') ||{value:''}).value.toLowerCase();
  var br = (document.getElementById('fBR')     ||{value:''}).value;
  var fg = (document.getElementById('fGuests') ||{value:''}).value;
  var bg = (document.getElementById('fBadge')  ||{value:''}).value;
  var fb = (document.getElementById('fBath')   ||{value:''}).value;
  var fr = (document.getElementById('fReviews')||{value:''}).value;
  return _listings.filter(function(l) {
    if (q && (l.name||'').toLowerCase().indexOf(q)===-1 && (l.property_type||'').toLowerCase().indexOf(q)===-1) return false;
    if (br!=='') {
      if (br==='10p') { if ((l.bedrooms||0)<10) return false; }
      else            { if (l.bedrooms!==parseInt(br)) return false; }
    }
    if (fg!=='') {
      if (fg==='10p') { if ((l.guests||0)<10) return false; }
      else            { if ((l.guests||0)!==parseInt(fg)) return false; }
    }
    if (bg==='superhost' && !l.superhost) return false;
    if (bg==='guest_fav' && !l.guest_fav) return false;
    if (bg==='top_fav'   && !l.top_fav)  return false;
    if (fb!=='') {
      if (fb==='5p') { if ((l.bathrooms||0)<5) return false; }
      else           { if (Math.floor(l.bathrooms||0)!==parseInt(fb)) return false; }
    }
    if (fr!=='') {
      var rt=parseFloat(l.rating)||0;
      if (fr==='5.0') { if (rt<5.0) return false; }
      else            { if (rt<parseFloat(fr)) return false; }
    }
    return true;
  });
}

/* ---- Standard table ---- */
function buildTable(listings) {
  if (!listings.length) return '<p style="color:var(--sub);padding:20px;font-size:.85rem">No listings match the current filters.</p>';
  var nights = getNights();
  var rows   = sortedListings(listings);
  var hasD   = rows[0].dist_miles!==undefined;
  var h = '<div class="table-wrap"><table><thead><tr>';
  h += '<th style="width:32px">#</th>';
  h += '<th class="s" onclick="sortBy(\'rank\')">Rank'+arrow('rank')+'</th>';
  h += '<th class="s" onclick="sortBy(\'name\')">Listing'+arrow('name')+'</th>';
  h += '<th class="s" onclick="sortBy(\'type\')">Type'+arrow('type')+'</th>';
  h += '<th class="s" onclick="sortBy(\'beds\')">Beds'+arrow('beds')+'</th>';
  if (hasD) h += '<th class="s" onclick="sortBy(\'dist\')">Dist'+arrow('dist')+'</th>';
  h += '<th>Badge</th>';
  h += '<th class="s" onclick="sortBy(\'rating\')">Rating'+arrow('rating')+'</th>';
  h += '<th class="s" onclick="sortBy(\'reviews\')">Reviews'+arrow('reviews')+'</th>';
  h += '<th class="s" onclick="sortBy(\'pn\')">Per Night'+arrow('pn')+'</th>';
  h += '<th class="s" onclick="sortBy(\'total\')">Total'+(nights?' ('+nights+'n)':'')+arrow('total')+'</th>';
  h += '<th>Link</th></tr></thead><tbody>';
  for (var i=0;i<rows.length;i++) {
    var l=rows[i];
    var tot=l.total!=null?l.total:(l.per_night&&nights?Math.round(l.per_night*nights):null);
    h += '<tr>';
    h += '<td style="color:var(--sub);font-size:.75rem;font-weight:700">'+(i+1)+'</td>';
    var _rk=l.search_rank||''; var _rp=l.search_page||1;
    h += '<td>'+(_rk?'<span class="rank rank-p'+_rp+'">'+(_rp===2?'P2 ':'')+'#'+_rk+'</span>':'<span style="color:var(--sub)">—</span>')+'</td>';
    h += '<td>'+(l.name||l.id||'?')+'</td>';
    h += '<td style="color:var(--sub);font-size:.78rem">'+(l.property_type||'—')+'</td>';
    h += '<td>'+bedsBadge(l)+'</td>';
    if (hasD) h += '<td style="color:var(--sub);font-size:.78rem">'+(l.dist_miles!=null?l.dist_miles+' mi':'—')+'</td>';
    h += '<td>'+badgePill(l)+'</td>';
    h += '<td>'+ratingHtml(l)+'</td>';
    h += '<td>'+fmtNum(l.reviews)+'</td>';
    h += '<td>'+fmtDec(l.per_night)+'</td>';
    h += '<td>'+fmtMoney(tot)+'</td>';
    h += '<td>'+(l.url?'<a href="'+l.url+'" target="_blank">View &#8599;</a>':'—')+'</td>';
    h += '</tr>';
  }
  return h+'</tbody></table></div>';
}

function applyFilter() {
  var filtered = filterListings();
  var area = document.getElementById('tableArea');
  if (area) area.innerHTML = buildTable(filtered);
  var cnt = document.getElementById('filterCount');
  if (cnt) cnt.textContent = filtered.length+' listing'+(filtered.length!==1?'s':'')+' shown';
}

/* ---- Map ---- */
function initMap(type, data) {
  var mapDiv = document.getElementById('listingMap');
  if (!mapDiv) return;
  if (mapObj) { try { mapObj.remove(); } catch(e){} mapObj=null; }
  var listings = (data.listings||[]).filter(function(l){ return l.lat&&l.lng; });
  if (!listings.length) {
    mapDiv.innerHTML='<p style="padding:20px;color:var(--sub)">No coordinates returned for these listings.</p>';
    return;
  }
  mapObj = L.map('listingMap');
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{
    attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
  }).addTo(mapObj);
  var bounds=[];
  if (type==='street'&&data.anchor_lat&&data.anchor_lng) {
    var aIcon=L.divIcon({
      html:'<div style="width:18px;height:18px;background:#111;border:3px solid #fff;border-radius:50%;box-shadow:0 2px 6px rgba(0,0,0,.5)"></div>',
      iconSize:[18,18],iconAnchor:[9,9],className:''
    });
    L.marker([data.anchor_lat,data.anchor_lng],{icon:aIcon})
     .bindPopup('<b>Your search point</b><br>'+data.address).addTo(mapObj);
    bounds.push([data.anchor_lat,data.anchor_lng]);
  }
  listings.forEach(function(l,idx){
    var color=l.top_fav?'#8b2fc9':l.guest_fav?'#c27a00':l.superhost?'#FF5A5F':'#0077B6';
    var sz=l.top_fav||l.guest_fav?16:13;
    var icon=L.divIcon({
      html:'<div style="width:'+sz+'px;height:'+sz+'px;background:'+color+';border:2px solid #fff;border-radius:50%;box-shadow:0 1px 4px rgba(0,0,0,.35)"></div>',
      iconSize:[sz,sz],iconAnchor:[sz/2,sz/2],className:''
    });
    var s=sym();
    var pop='<div style="min-width:180px">';
    pop+='<span style="font-size:.7rem;color:#999;font-weight:700">#'+(idx+1)+'</span> ';
    pop+='<b style="font-size:.85rem">'+(l.name||'').substring(0,50)+'</b><br>';
    pop+='<span style="font-size:.78rem;color:#777">'+(l.property_type||'')+'</span><br>';
    if (l.bedrooms!=null) pop+='<span style="font-size:.78rem">'+(l.bedrooms===0?'Studio':l.bedrooms+' BR')+(l.bathrooms?' &bull; '+l.bathrooms+'ba':'')+'</span><br>';
    if (l.per_night) pop+='<span style="font-weight:700;color:#FF5A5F">'+s+l.per_night.toFixed(2)+'/night</span><br>';
    if (l.rating)    pop+='<span style="font-size:.78rem">&#9733;'+l.rating+' ('+(l.reviews||0)+' reviews)</span><br>';
    if (l.dist_miles!=null) pop+='<span style="font-size:.78rem;color:#777">'+l.dist_miles+' mi away</span><br>';
    if (l.url) pop+='<a href="'+l.url+'" target="_blank" style="font-size:.78rem;color:#FF5A5F">View on Airbnb &#8599;</a>';
    pop+='</div>';
    L.marker([l.lat,l.lng],{icon:icon}).bindPopup(pop).addTo(mapObj);
    bounds.push([l.lat,l.lng]);
  });
  if (bounds.length) mapObj.fitBounds(bounds,{padding:[30,30],maxZoom:15});
  mapObj.invalidateSize();
}

/* ---- Standard render (street/market) ---- */
function renderResults(type, data, currency, radiusExpanded, radiusUsed, targetBedrooms) {
  _currency = currency||'GBP';
  _listings = data.listings||[];
  _sortCol  = '';
  _sortDir  = 1;

  var prices=[];
  for (var i=0;i<_listings.length;i++) { if (_listings[i].per_night) prices.push(_listings[i].per_night); }
  var avg=prices.length?prices.reduce(function(a,b){return a+b;})/prices.length:null;
  var mn=prices.length?Math.min.apply(null,prices):null;
  var mx=prices.length?Math.max.apply(null,prices):null;
  var sh=_listings.filter(function(l){return l.superhost;}).length;
  var gf=_listings.filter(function(l){return l.guest_fav||l.top_fav;}).length;
  // Median
  var priceSorted=prices.slice().sort(function(a,b){return a-b;});
  var median=priceSorted.length?(
    priceSorted.length%2===0?(priceSorted[priceSorted.length/2-1]+priceSorted[priceSorted.length/2])/2
    :priceSorted[Math.floor(priceSorted.length/2)]):null;
  // Avg rating
  var ratings=_listings.filter(function(l){return l.rating;}).map(function(l){return parseFloat(l.rating);});
  var avgRating=ratings.length?(ratings.reduce(function(a,b){return a+b;})/ratings.length).toFixed(2):null;
  var r49=_listings.filter(function(l){return parseFloat(l.rating||0)>=4.9;}).length;
  var r47=_listings.filter(function(l){var r=parseFloat(l.rating||0);return r>=4.7&&r<4.9;}).length;
  var r45=_listings.filter(function(l){var r=parseFloat(l.rating||0);return r>=4.5&&r<4.7;}).length;
  var rLow=_listings.filter(function(l){var r=parseFloat(l.rating||0);return r>0&&r<4.5;}).length;
  var rNone=_listings.filter(function(l){return !l.rating;}).length;
  var topFavC=_listings.filter(function(l){return l.top_fav;}).length;

  var h='';
  h+='<div class="summary">';
  h+='<div class="stat-box sb-navy"><div class="val">'+_listings.length+'</div><div class="lbl">Listings found</div></div>';
  h+='<div class="stat-box"><div class="val">'+fmtMoney(avg)+'</div><div class="lbl">Avg / night</div><div class="sub-val">Median '+fmtMoney(median)+'</div></div>';
  h+='<div class="stat-box"><div class="val">'+fmtMoney(mn)+'</div><div class="lbl">Cheapest</div></div>';
  h+='<div class="stat-box"><div class="val">'+fmtMoney(mx)+'</div><div class="lbl">Most expensive</div></div>';
  h+='<div class="stat-box sb-teal">';
  h+='<div class="val">'+(avgRating?'&#9733; '+avgRating:'—')+'</div>';
  h+='<div class="lbl">Avg rating</div>';
  h+='<div class="sub-val">'+r49+' scored 4.9+</div>';
  h+='</div>';
  h+='<div class="stat-box sb-gold">';
  h+='<div class="val">'+sh+'</div><div class="lbl">Superhosts</div>';
  h+='<div class="sub-val">'+(prices.length?Math.round(sh/_listings.length*100):0)+'% of market</div>';
  h+='</div>';
  h+='<div class="stat-box sb-purple">';
  h+='<div class="val">'+topFavC+'</div><div class="lbl">Top Guest Favs</div>';
  h+='<div class="sub-val">'+(gf-topFavC)+' Guest Favs</div>';
  h+='</div>';
  h+='</div>';

  if (type==='street') {
    var radiusLabel = radiusUsed ? radiusUsed : data.radius_miles;
    h+='<p style="font-size:.82rem;color:var(--sub);margin-bottom:16px">'+data.address+' &bull; '+radiusLabel+' mi radius &bull; '+data.checkin+' &rarr; '+data.checkout+'</p>';
  }

  var studio=_listings.filter(function(l){return l.bedrooms===0;}).length;
  var br1=_listings.filter(function(l){return l.bedrooms===1;}).length;
  var br2=_listings.filter(function(l){return l.bedrooms===2;}).length;
  var br3=_listings.filter(function(l){return l.bedrooms===3;}).length;
  var br4=_listings.filter(function(l){return l.bedrooms===4;}).length;
  var br5=_listings.filter(function(l){return l.bedrooms===5;}).length;
  var br6=_listings.filter(function(l){return l.bedrooms===6;}).length;
  var br7=_listings.filter(function(l){return l.bedrooms===7;}).length;
  var br8=_listings.filter(function(l){return l.bedrooms===8;}).length;
  var br9=_listings.filter(function(l){return l.bedrooms===9;}).length;
  var br10=_listings.filter(function(l){return l.bedrooms===10;}).length;
  var br10p=_listings.filter(function(l){return (l.bedrooms||0)>10;}).length;
  var topFav=_listings.filter(function(l){return l.top_fav;}).length;
  var gfOnly=_listings.filter(function(l){return l.guest_fav&&!l.top_fav;}).length;
  var shOnly=_listings.filter(function(l){return l.superhost&&!l.guest_fav&&!l.top_fav;}).length;
  var nobadge=_listings.filter(function(l){return !l.superhost&&!l.guest_fav&&!l.top_fav;}).length;

  h+='<div class="cards">';
  h+='<div class="card"><h3>Bedroom mix</h3>';
  h+='<div class="krow"><span>Studio</span><b>'+studio+'</b></div>';
  h+='<div class="krow"><span>1 BR</span><b>'+br1+'</b></div>';
  h+='<div class="krow"><span>2 BR</span><b>'+br2+'</b></div>';
  h+='<div class="krow"><span>3 BR</span><b>'+br3+'</b></div>';
  h+='<div class="krow"><span>4 BR</span><b>'+br4+'</b></div>';
  h+='<div class="krow"><span>5 BR</span><b>'+br5+'</b></div>';
  h+='<div class="krow"><span>6 BR</span><b>'+br6+'</b></div>';
  h+='<div class="krow"><span>7 BR</span><b>'+br7+'</b></div>';
  h+='<div class="krow"><span>8 BR</span><b>'+br8+'</b></div>';
  h+='<div class="krow"><span>9 BR</span><b>'+br9+'</b></div>';
  h+='<div class="krow"><span>10 BR</span><b>'+br10+'</b></div>';
  h+='<div class="krow"><span>10+ BR</span><b>'+br10p+'</b></div>';
  h+='</div>';
  h+='<div class="card"><h3>Badge mix</h3>';
  h+='<div class="krow"><span>&#11088; Top Guest Fav</span><b>'+topFav+'</b></div>';
  h+='<div class="krow"><span>&#10084; Guest Fav</span><b>'+gfOnly+'</b></div>';
  h+='<div class="krow"><span>&#127885; Superhost</span><b>'+shOnly+'</b></div>';
  h+='<div class="krow"><span>No badge</span><b>'+nobadge+'</b></div>';
  h+='</div>';
  // Rating distribution card
  h+='<div class="card"><h3>&#9733; Rating breakdown</h3>';
  h+='<div class="krow"><span>&#9733; 4.9 &ndash; 5.0</span><b style="color:#065F46">'+r49+'</b></div>';
  h+='<div class="krow"><span>&#9733; 4.7 &ndash; 4.8</span><b style="color:#0369A1">'+r47+'</b></div>';
  h+='<div class="krow"><span>&#9733; 4.5 &ndash; 4.6</span><b style="color:#92400E">'+r45+'</b></div>';
  h+='<div class="krow"><span>&#9733; Below 4.5</span><b style="color:#9F1239">'+rLow+'</b></div>';
  h+='<div class="krow"><span>No rating yet</span><b style="color:var(--sub)">'+rNone+'</b></div>';
  h+='</div>';
  // Price spread card
  h+='<div class="card"><h3>&#128176; Price spread</h3>';
  h+='<div class="krow"><span>Avg / night</span><b>'+fmtMoney(avg)+'</b></div>';
  h+='<div class="krow"><span>Median / night</span><b>'+fmtMoney(median)+'</b></div>';
  h+='<div class="krow"><span>Lowest</span><b style="color:#065F46">'+fmtMoney(mn)+'</b></div>';
  h+='<div class="krow"><span>Highest</span><b style="color:#9F1239">'+fmtMoney(mx)+'</b></div>';
  h+='<div class="krow"><span>Range</span><b>'+(mn!=null&&mx!=null?fmtMoney(mx-mn):'—')+'</b></div>';
  h+='</div>';
  h+='</div>';

  if (prices.length) {
    h+='<div class="chart-box"><h4>Nightly rates (colour = badge)</h4><canvas id="rateChart" height="70"></canvas></div>';
  }

  h+='<div class="sec">Listings</div>';
  h+='<div class="filter-row">';
  h+='<label>Filter:</label>';
  h+='<input type="text" id="fSearch" placeholder="Search name..." oninput="applyFilter()" style="min-width:170px">';
  h+='<select id="fBR" onchange="applyFilter()">';
  h+='<option value="">Any BRs</option><option value="0">Studio</option>';
  h+='<option value="1">1 BR</option><option value="2">2 BR</option><option value="3">3 BR</option>';
  h+='<option value="4">4 BR</option><option value="5">5 BR</option><option value="6">6 BR</option>';
  h+='<option value="7">7 BR</option><option value="8">8 BR</option><option value="9">9 BR</option>';
  h+='<option value="10">10 BR</option><option value="10p">10+ BR</option>';
  h+='</select>';
  h+='<select id="fGuests" onchange="applyFilter()">';
  h+='<option value="">Any guests</option>';
  h+='<option value="1">1</option><option value="2">2</option><option value="3">3</option>';
  h+='<option value="4">4</option><option value="5">5</option><option value="6">6</option>';
  h+='<option value="7">7</option><option value="8">8</option><option value="9">9</option>';
  h+='<option value="10">10</option><option value="10p">10+</option>';
  h+='</select>';
  h+='<select id="fBadge" onchange="applyFilter()">';
  h+='<option value="">Any badge</option><option value="superhost">Superhost</option><option value="guest_fav">Guest Fav</option><option value="top_fav">Top Guest Fav</option>';
  h+='</select>';
  h+='<span id="filterCount" style="font-size:.78rem;color:var(--sub)"></span>';
  h+='</div>';
  h+='<div id="tableArea"></div>';

  h+='<div class="sec">&#128205; Listing Map</div>';
  h+='<div style="background:#fff;border:2px solid var(--accent);border-radius:12px;margin-bottom:32px">';
  h+='<div id="listingMap" style="height:500px;width:100%;border-radius:10px 10px 0 0"></div>';
  h+='<div style="padding:8px 16px;font-size:.72rem;color:var(--sub);display:flex;gap:16px;flex-wrap:wrap;border-top:1px solid var(--border)">';
  h+='<b style="color:var(--text)">Pin colours:</b>';
  h+='<span><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#8b2fc9;margin-right:4px"></span>Top Guest Fav</span>';
  h+='<span><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#c27a00;margin-right:4px"></span>Guest Fav</span>';
  h+='<span><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#FF5A5F;margin-right:4px"></span>Superhost</span>';
  h+='<span><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#0077B6;margin-right:4px"></span>No badge</span>';
  if (type==='street') h+='<span><span style="display:inline-block;width:12px;height:12px;border-radius:50%;background:#111;margin-right:4px"></span>Your address</span>';
  h+='</div></div>';

  document.getElementById('results').innerHTML = h;
  document.getElementById('errBox').style.display = 'none'; document.getElementById('errBox').innerHTML = '';

  /* Auto-set BR filter to match target */
  if (targetBedrooms) {
    var fbrEl = document.getElementById('fBR');
    if (fbrEl) fbrEl.value = targetBedrooms;
  }

  /* Show auto-expand banner */
  if (radiusExpanded && radiusUsed) {
    var banner = document.createElement('div');
    banner.className = 'expand-banner';
    banner.innerHTML = '&#128269; Radius auto-expanded to <b>'+radiusUsed+' mi</b> to find 10+ listings with the selected bedroom count.';
    var tableAreaEl = document.getElementById('tableArea');
    if (tableAreaEl && tableAreaEl.parentNode) tableAreaEl.parentNode.insertBefore(banner, tableAreaEl);
  }

  applyFilter();
  setTimeout(function(){ initMap(type,data); }, 400);

  if (prices.length) {
    var priced=_listings.filter(function(l){return l.per_night;});
    var colors=priced.map(function(l){
      return l.top_fav?'#8b2fc9':l.guest_fav?'#c27a00':l.superhost?'#FF5A5F':'#0077B6';
    });
    if (chartObj) { try { chartObj.destroy(); } catch(e){} }
    var s=sym();
    chartObj=new Chart(document.getElementById('rateChart'),{
      type:'bar',
      data:{
        labels:priced.map(function(l){ return (l.name||'?').substring(0,22)+'...'; }),
        datasets:[{label:s+'/night',data:priced.map(function(l){return l.per_night;}),backgroundColor:colors,borderRadius:4}]
      },
      options:{
        plugins:{legend:{display:false},tooltip:{callbacks:{label:function(ctx){return s+ctx.raw+'/night';}}}},
        scales:{x:{ticks:{maxRotation:38,font:{size:10}}},y:{ticks:{callback:function(v){return s+v;}}}}
      }
    });
  }
}

/* ======================================================
   PERIOD VIEW (weekly / monthly)
   ====================================================== */

function objVals(obj) {
  var vals=[];
  for (var k in obj) { if (obj.hasOwnProperty(k)) vals.push(obj[k]); }
  return vals;
}

function buildPeriodTable(periods) {
  _missingRateCells = {};
  _periodsMeta = periods;
  var map = {};
  for (var pi=0; pi<periods.length; pi++) {
    var period = periods[pi];
    var llist  = period.listings || [];
    for (var li=0; li<llist.length; li++) {
      var l = llist[li];
      if (!l.id) continue;
      if (!map[l.id]) {
        map[l.id] = {
          id:l.id, name:l.name, property_type:l.property_type,
          superhost:l.superhost, guest_fav:l.guest_fav, top_fav:l.top_fav,
          rating:l.rating, reviews:l.reviews, bedrooms:l.bedrooms,
          bathrooms:l.bathrooms, guests:l.guests, url:l.url,
          rates:{}
        };
      }
      map[l.id].rates[period.label] = l.per_night;
    }
  }

  /* Apply BR / bath / reviews filters */
  var _brSel   = (document.getElementById('targetBr')       ||{value:''}).value;
  var _bathSel = (document.getElementById('fBath')    ||{value:''}).value;
  var _revSel  = (document.getElementById('fReviews') ||{value:''}).value; // rating threshold
  var rows = objVals(map).filter(function(row) {
    if (_brSel) {
      if (_brSel==='10p') { if ((row.bedrooms||0)<10) return false; }
      else                { if (row.bedrooms!==parseInt(_brSel)) return false; }
    }
    if (_bathSel) {
      if (_bathSel==='5p') { if ((row.bathrooms||0)<5) return false; }
      else                 { if (Math.floor(row.bathrooms||0)!==parseInt(_bathSel)) return false; }
    }
    if (_revSel) {
      var rt=parseFloat(row.rating)||0;
      if (_revSel==='5.0') { if (rt<5.0) return false; }
      else                 { if (rt<parseFloat(_revSel)) return false; }
    }
    return true;
  });
  rows.sort(function(a,b) {
    var ap=a.top_fav?3:a.guest_fav?2:a.superhost?1:0;
    var bp=b.top_fav?3:b.guest_fav?2:b.superhost?1:0;
    if (bp!==ap) return bp-ap;
    var av=objVals(a.rates).filter(Boolean);
    var bv=objVals(b.rates).filter(Boolean);
    var aa=av.length?av.reduce(function(x,y){return x+y;})/av.length:0;
    var ba=bv.length?bv.reduce(function(x,y){return x+y;})/bv.length:0;
    return aa-ba;
  });

  var labels = periods.map(function(p){return p.label;});
  var s = sym();

  var pmins=[]; var pmaxs=[];
  for (var ci=0;ci<periods.length;ci++) {
    var pr = (periods[ci].listings||[]).map(function(l){return l.per_night;}).filter(Boolean);
    pmins.push(pr.length?Math.min.apply(null,pr):null);
    pmaxs.push(pr.length?Math.max.apply(null,pr):null);
  }

  var h='<div class="table-wrap"><table>';
  h+='<thead>';
  h+='<tr class="period-hdr"><th colspan="5"></th>';
  for (var i=0;i<labels.length;i++) h+='<th style="text-align:center;color:#fff;background:var(--accent)">'+labels[i]+'</th>';
  h+='<th style="background:var(--accent);color:#fff;text-align:center">Avg</th><th style="background:var(--accent)"></th></tr>';
  h+='<tr><th>#</th><th>Listing</th><th>Badge</th><th>Rating</th><th>Beds</th>';
  for (var i=0;i<labels.length;i++) h+='<th style="text-align:center">Rate/night</th>';
  h+='<th style="text-align:center">Avg</th><th>Link</th></tr>';
  h+='</thead><tbody>';

  h+='<tr class="mkt-row"><td>—</td><td colspan="4">Market Avg / night</td>';
  for (var i=0;i<periods.length;i++) h+='<td style="text-align:center">'+fmtMoney(periods[i].avg_price)+'</td>';
  var allA=periods.map(function(p){return p.avg_price;}).filter(Boolean);
  var grandA=allA.length?allA.reduce(function(a,b){return a+b;})/allA.length:null;
  h+='<td style="text-align:center">'+fmtMoney(grandA)+'</td><td>—</td></tr>';

  for (var ri=0;ri<rows.length;ri++) {
    var row=rows[ri];
    var rates=labels.map(function(lbl){return row.rates[lbl]||null;});
    var valid=rates.filter(Boolean);
    var avg=valid.length?valid.reduce(function(a,b){return a+b;})/valid.length:null;
    h+='<tr>';
    h+='<td style="color:var(--sub);font-size:.75rem;font-weight:700">'+(ri+1)+'</td>';
    h+='<td>'+(row.name||row.id||'?')+'</td>';
    h+='<td>'+badgePill(row)+'</td>';
    h+='<td>'+ratingHtml(row)+'</td>';
    h+='<td>'+bedsBadge(row)+'</td>';
    for (var ci=0;ci<rates.length;ci++) {
      var rate=rates[ci];
      var cls='rate-cell';
      if (rate!==null&&pmins[ci]!==null&&pmaxs[ci]!==null) {
        if (rate===pmins[ci]) cls='rate-low';
        else if (rate===pmaxs[ci]) cls='rate-hi';
      }
      if (rate!=null) {
        h+='<td class="'+cls+'" style="text-align:center">'+s+rate.toFixed(2)+'</td>';
      } else {
        /* Mark this cell as missing so calendar fill can populate it */
        var ckey = row.id+'|'+ci;
        _missingRateCells[ckey] = {
          lid:row.id, url:row.url||row.id,
          checkin:periods[ci].checkin, checkout:periods[ci].checkout,
          label:labels[ci], periodIdx:ci
        };
        h+='<td id="rc-'+row.id+'-'+ci+'" class="rate-cell" style="text-align:center;color:#bbb">—</td>';
      }
    }
    /* avg cell also gets an id so we can update it after fill */
    h+='<td id="ravg-'+row.id+'" style="text-align:center;font-weight:600">'+(avg!=null?s+avg.toFixed(2):'—')+'</td>';
    h+='<td>'+(row.url?'<a href="'+row.url+'" target="_blank">View &#8599;</a>':'—')+'</td>';
    h+='</tr>';
  }
  h+='</tbody></table></div>';
  return h;
}

/* Fill "—" cells in period table using Airbnb calendar API */
async function fillMissingRates() {
  var btn = document.getElementById('fillMissingBtn');
  if (btn) { btn.disabled=true; btn.textContent='Fetching calendar data...'; }
  var currency = _currency;
  var s = sym();

  /* Group missing cells by listing ID so we make one calendar call per listing
     covering all its missing periods in one shot */
  var byLid = {};
  for (var key in _missingRateCells) {
    var cell = _missingRateCells[key];
    if (!byLid[cell.lid]) byLid[cell.lid] = {url:cell.url, periods:[]};
    byLid[cell.lid].periods.push(cell);
  }

  var filled = 0;

  for (var lid in byLid) {
    var entry = byLid[lid];
    /* Fetch one period at a time (they may be non-contiguous weeks/months) */
    for (var pi=0; pi<entry.periods.length; pi++) {
      var p = entry.periods[pi];
      var cellEl = document.getElementById('rc-'+lid+'-'+p.periodIdx);
      if (cellEl) { cellEl.style.background='#fffde7'; cellEl.textContent='…'; }

      try {
        var resp = await fetch('/listing-calendar', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({
            urls: [entry.url || lid],
            checkin:  p.checkin,
            checkout: p.checkout,
            currency: currency
          })
        });
        var result = await resp.json();
        var rate = null;
        if (result.ok && result.results && result.results.length) {
          var r = result.results[0];
          if (!r.error && r.days) {
            /* Prefer available-day prices; fall back to all prices (incl. booked) */
            var avPrices=[], allPrices=[];
            for (var d in r.days) {
              var dd = r.days[d];
              if (dd && dd.price!=null) {
                allPrices.push(dd.price);
                if (dd.available===true) avPrices.push(dd.price);
              }
            }
            var pool = avPrices.length ? avPrices : allPrices;
            if (pool.length) rate = pool.reduce(function(a,b){return a+b;})/pool.length;
          }
        }

        if (cellEl) {
          if (rate!=null) {
            cellEl.style.background='#fffde7';
            cellEl.style.color='#7a6000';
            cellEl.style.fontStyle='italic';
            cellEl.innerHTML=s+Math.round(rate)+'<div style="font-size:.6rem;color:#aaa;font-style:normal">~cal</div>';
            filled++;
            /* Update the avg cell for this listing */
            /* Collect all sibling rates (search-derived + now calendar) */
            var avgCell = document.getElementById('ravg-'+lid);
            if (avgCell) {
              var allRates=[];
              var nPeriods = _periodsMeta.length;
              for (var xi=0; xi<nPeriods; xi++) {
                var xCell = document.getElementById('rc-'+lid+'-'+xi);
                if (xCell) {
                  /* calendar-filled cell */
                  var raw=xCell.textContent.replace(/[^0-9.]/g,'');
                  if (raw) allRates.push(parseFloat(raw));
                } else {
                  /* search-found cell — read from DOM by scanning the row */
                }
              }
              /* Simpler: just recompute from _missingRateCells updates — skip for now */
            }
          } else {
            cellEl.style.background='';
            cellEl.style.color='#bbb';
            cellEl.textContent='—';
          }
        }
      } catch(e) {
        if (cellEl) { cellEl.style.background=''; cellEl.textContent='—'; }
      }
    }
  }

  if (btn) {
    btn.textContent = filled ? '&#10003; '+filled+' rate'+(filled!==1?'s':'')+' filled from calendar' : 'No additional rates found';
    btn.style.opacity='0.65';
    btn.disabled=true;
  }
}

function renderPeriodResults(periods, currency, mode) {
  _currency = currency||'GBP';
  _lastPeriods = periods;
  _lastPeriodMode = mode;
  if (!periods.length) {
    document.getElementById('results').innerHTML='<div class="err">No data returned. Try a different address or wider radius.</div>';
    return;
  }

  var s = sym();
  var labels = periods.map(function(p){return p.label;});
  var avgs   = periods.map(function(p){return p.avg_price;});
  var mins   = periods.map(function(p){return p.min_price;});
  var maxs   = periods.map(function(p){return p.max_price;});
  var counts = periods.map(function(p){return p.count;});

  var allAvgs=avgs.filter(Boolean);
  var overallAvg=allAvgs.length?allAvgs.reduce(function(a,b){return a+b;})/allAvgs.length:null;
  var allMins=mins.filter(Boolean);
  var overallMin=allMins.length?Math.min.apply(null,allMins):null;
  var allMaxs=maxs.filter(Boolean);
  var overallMax=allMaxs.length?Math.max.apply(null,allMaxs):null;
  var totalListings=counts.reduce(function(a,b){return a+b;},0);

  var modeLabel = mode==='weekly' ? 'Next 4 Weeks' : 'Next 6 Months';
  var h='';
  h+='<div class="sec">'+modeLabel+' Rate Overview</div>';
  h+='<div class="summary">';
  h+='<div class="stat-box"><div class="val">'+periods.length+'</div><div class="lbl">Periods searched</div></div>';
  h+='<div class="stat-box"><div class="val">'+fmtMoney(overallAvg)+'</div><div class="lbl">Overall avg/night</div></div>';
  h+='<div class="stat-box"><div class="val">'+fmtMoney(overallMin)+'</div><div class="lbl">Lowest seen</div></div>';
  h+='<div class="stat-box"><div class="val">'+fmtMoney(overallMax)+'</div><div class="lbl">Highest seen</div></div>';
  h+='<div class="stat-box"><div class="val">'+totalListings+'</div><div class="lbl">Total listing results</div></div>';
  h+='</div>';

  h+='<div class="sec">Rate Trend</div>';
  h+='<div class="chart-box"><canvas id="trendChart" height="60"></canvas></div>';

  h+='<div class="sec">Competitor Rates by Period</div>';
  h+='<p style="font-size:.78rem;color:var(--sub);margin-bottom:10px">&#128994; Green = cheapest that period &nbsp; &#128308; Red = most expensive &nbsp; Bold row = market average</p>';
  h+=buildPeriodTable(periods);
  var missingCount = Object.keys(_missingRateCells).length;
  if (missingCount>0) {
    h+='<div style="margin:8px 0 20px;display:flex;align-items:center;gap:12px">';
    h+='<button class="btn" id="fillMissingBtn" onclick="fillMissingRates()" style="background:#7a5c00;font-size:.8rem">&#128340; Fill '+missingCount+' missing rate'+(missingCount!==1?'s':'')+' from calendar</button>';
    h+='<span style="font-size:.75rem;color:var(--sub)">Fetches actual rates for sold-out / min-stay-mismatch listings via Airbnb calendar API</span>';
    h+='</div>';
  }

  document.getElementById('results').innerHTML = h;
  document.getElementById('errBox').style.display = 'none'; document.getElementById('errBox').innerHTML = '';

  if (trendChart) { try { trendChart.destroy(); } catch(e){} }
  trendChart = new Chart(document.getElementById('trendChart'),{
    type:'line',
    data:{
      labels:labels,
      datasets:[
        {label:'Avg/night',data:avgs,borderColor:'#FF5A5F',backgroundColor:'rgba(255,90,95,.1)',tension:.3,fill:true,pointRadius:5,pointBackgroundColor:'#FF5A5F'},
        {label:'Cheapest', data:mins,borderColor:'#0077B6',borderDash:[5,4],tension:.3,fill:false,pointRadius:4},
        {label:'Priciest', data:maxs,borderColor:'#8b2fc9',borderDash:[5,4],tension:.3,fill:false,pointRadius:4}
      ]
    },
    options:{
      plugins:{
        tooltip:{callbacks:{label:function(ctx){return ctx.dataset.label+': '+s+ctx.raw;}}}
      },
      scales:{y:{ticks:{callback:function(v){return s+v;}}}}
    }
  });
}

/* ======================================================
   SEARCH ENTRY POINTS
   ====================================================== */

function refilterPeriod() {
  if (!_lastPeriods.length) return;
  var newHtml = buildPeriodTable(_lastPeriods);
  var oldWrap = document.querySelector('.table-wrap');
  if (oldWrap) {
    var tmp = document.createElement('div');
    tmp.innerHTML = newHtml;
    oldWrap.parentNode.replaceChild(tmp.firstChild, oldWrap);
  }
  /* refresh fill-missing button count */
  var mc = Object.keys(_missingRateCells).length;
  var mb = document.getElementById('fillMissingBtn');
  if (mb) {
    mb.textContent = '\u{1F4D0} Fill '+mc+' missing rate'+(mc!==1?'s':'')+' from calendar';
    mb.style.display = mc > 0 ? '' : 'none';
    mb.disabled = false; mb.style.opacity = '1';
  }
}

function doSearch() {
  if      (currentTab==='street')  doStreetMarketSearch('street');
  else if (currentTab==='market')  doStreetMarketSearch('market');
  else if (currentTab==='weekly')  doPeriodSearch('weekly');
  else if (currentTab==='monthly') doPeriodSearch('monthly');
}

async function doStreetMarketSearch(mode) {
  var address  = document.getElementById('address').value.trim();
  var checkin  = document.getElementById('checkin').value;
  var checkout = document.getElementById('checkout').value;
  var radius   = document.getElementById('radius').value;
  var adults   = document.getElementById('adults').value;
  var currency = document.getElementById('currency').value;
  var targetBr = (document.getElementById('targetBr')||{value:''}).value;
  if (!address)  { setStatus('Please enter an address.',false); return; }
  if (!checkin)  { setStatus('Please select a check-in date.',false); return; }
  if (!checkout) { setStatus('Please select a check-out date.',false); return; }
  document.getElementById('searchBtn').disabled=true;
  document.getElementById('results').innerHTML='';
  document.getElementById('errBox').style.display='none'; document.getElementById('errBox').innerHTML='';
  var statusTxt = targetBr
    ? 'Searching for 10+ '+targetBr+' BR listings — may auto-expand up to 5 mi (20-60 sec)...'
    : 'Searching — this takes 10-20 seconds...';
  setStatus(statusTxt,true);
  try {
    var body={address:address,checkin:checkin,checkout:checkout,radius:radius,adults:adults,currency:currency,type:mode};
    if (targetBr) body.bedrooms=targetBr;
    var resp=await fetch('/search',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify(body)
    });
    var result=await resp.json();
    if (!resp.ok||result.error) {
      document.getElementById('errBox').innerHTML='<div class="err">&#9888; '+(result.error||'Something went wrong.')+'</div>';
      document.getElementById('errBox').style.display='block';
      setStatus('Search failed.',false);
    } else {
      var n=(result.data.listings||[]).length;
      var statusExtra='';
      if (result.radius_expanded) statusExtra=' (radius expanded to '+result.radius_used+' mi)';
      setStatus('Found '+n+' listings.'+statusExtra,false);
      renderResults(result.type,result.data,result.currency,result.radius_expanded,result.radius_used,result.target_bedrooms);
    }
  } catch(e) {
    setStatus('Cannot reach server. Is server.py still running?',false);
  }
  document.getElementById('searchBtn').disabled=false;
}

async function doPeriodSearch(mode) {
  var address  = document.getElementById('address').value.trim();
  var radius   = document.getElementById('radius').value;
  var adults   = document.getElementById('adults').value;
  var currency = document.getElementById('currency').value;
  if (!address) { setStatus('Please enter an address.',false); return; }
  document.getElementById('searchBtn').disabled=true;
  document.getElementById('results').innerHTML='';
  document.getElementById('errBox').style.display='none'; document.getElementById('errBox').innerHTML='';
  var n = mode==='weekly' ? 4 : 6;
  setStatus('Running '+n+' searches — please wait (this takes 1-3 minutes)...',true);
  try {
    var endpoint = mode==='weekly' ? '/search-weekly' : '/search-monthly';
    var resp=await fetch(endpoint,{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({address:address,radius:radius,adults:adults,currency:currency})
    });
    var result=await resp.json();
    if (!resp.ok||result.error) {
      document.getElementById('errBox').innerHTML='<div class="err">&#9888; '+(result.error||'Something went wrong.')+'</div>';
      document.getElementById('errBox').style.display='block';
      setStatus('Search failed.',false);
    } else {
      setStatus('Done — '+result.periods.length+' periods loaded.',false);
      renderPeriodResults(result.periods,result.currency,mode);
    }
  } catch(e) {
    setStatus('Cannot reach server. Is server.py still running?',false);
  }
  document.getElementById('searchBtn').disabled=false;
}


/* ======================================================
   COMPETITOR CALENDAR
   ====================================================== */

async function doCalendarSearch() {
  var urlsRaw  = (document.getElementById('calUrls')||{value:''}).value;
  var checkin  = document.getElementById('checkin').value;
  var checkout = document.getElementById('checkout').value;
  var currency = document.getElementById('currency').value;
  var urls = urlsRaw.split('\n').map(function(u){return u.trim();}).filter(Boolean);
  if (!urls.length) { setStatus('Paste at least one Airbnb URL or listing ID.',false); return; }

  // For calendar we re-show dateWrap temporarily to read dates; user must enter them.
  // But we hid the address wrapper, so checkin/checkout inputs are still in DOM.
  if (!checkin||!checkout) {
    // Show a helper prompt inside results
    document.getElementById('results').innerHTML =
      '<div class="err">&#9888; Please enter check-in and check-out dates above first. ' +
      'Switch to the Street tab to set dates, then come back to Calendar.</div>';
    return;
  }

  document.getElementById('searchBtn').disabled = true;
  document.getElementById('results').innerHTML  = '';
  document.getElementById('errBox').style.display = 'none'; document.getElementById('errBox').innerHTML = '';
  setStatus('Fetching calendars for '+urls.length+' listing(s) — please wait...',true);

  try {
    var resp = await fetch('/listing-calendar', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({urls:urls, checkin:checkin, checkout:checkout, currency:currency})
    });
    var result = await resp.json();
    if (!resp.ok || result.error) {
      document.getElementById('errBox').innerHTML = '<div class="err">&#9888; '+(result.error||'Something went wrong.')+'</div>';
      document.getElementById('errBox').style.display = 'block';
      setStatus('Fetch failed.',false);
    } else {
      setStatus('Calendar data loaded for '+result.results.length+' listing(s).',false);
      renderCalendar(result);
    }
  } catch(e) {
    setStatus('Cannot reach server. Is server.py still running?',false);
  }
  document.getElementById('searchBtn').disabled = false;
}

function renderCalendar(result) {
  _currency = result.currency || 'GBP';
  var s = sym();
  var listings = result.results;
  var checkin  = result.checkin;
  var checkout = result.checkout;

  // Build sorted date list
  var dates = [];
  var d = new Date(checkin+'T00:00:00');
  var dEnd = new Date(checkout+'T00:00:00');
  while (d < dEnd) {
    dates.push(d.toISOString().slice(0,10));
    d.setDate(d.getDate()+1);
  }

  if (!dates.length || !listings.length) {
    document.getElementById('results').innerHTML = '<div class="err">No data returned.</div>';
    return;
  }

  // Day-of-week labels
  var DOW = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
  var MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

  var h = '';
  h += '<div class="sec">&#128340; Competitor Calendar &mdash; ' + checkin + ' to ' + checkout + '</div>';
  h += '<p style="font-size:.78rem;color:var(--sub);margin-bottom:10px">';
  h += '<span style="display:inline-block;width:12px;height:12px;background:#e8f8f0;border:1px solid #a8d5b8;border-radius:3px;margin-right:4px;vertical-align:middle"></span>Available &nbsp;';
  h += '<span style="display:inline-block;width:12px;height:12px;background:#fff0f0;border:1px solid #f5a0a0;border-radius:3px;margin-right:4px;vertical-align:middle"></span>Booked/sold-out &nbsp;';
  h += '<span style="display:inline-block;width:12px;height:12px;background:#f5f5f5;border:1px solid #ddd;border-radius:3px;margin-right:4px;vertical-align:middle"></span>No data</p>';

  h += '<div style="overflow-x:auto;margin-bottom:24px">';
  h += '<table style="border-collapse:collapse;font-size:.75rem;min-width:max-content">';

  // Header rows: month labels + day labels
  // Group dates by month for colspan header
  var monthGroups = [];
  var prevM = null;
  for (var di=0; di<dates.length; di++) {
    var dt = dates[di];
    var m = MON[parseInt(dt.slice(5,7))-1] + ' ' + dt.slice(0,4);
    if (m !== prevM) { monthGroups.push({label:m, count:0}); prevM=m; }
    monthGroups[monthGroups.length-1].count++;
  }
  h += '<thead>';
  h += '<tr><th style="text-align:left;padding:6px 10px;background:#f8f9fb;border:1px solid var(--border);min-width:180px;position:sticky;left:0;z-index:2">Listing</th>';
  for (var mg=0; mg<monthGroups.length; mg++) {
    h += '<th colspan="'+monthGroups[mg].count+'" style="text-align:center;padding:4px 6px;background:var(--accent);color:#fff;border:1px solid var(--accent)">'+monthGroups[mg].label+'</th>';
  }
  h += '</tr>';

  h += '<tr><th style="text-align:left;padding:4px 10px;background:#f8f9fb;border:1px solid var(--border);position:sticky;left:0;z-index:2"></th>';
  for (var di=0; di<dates.length; di++) {
    var dt = dates[di];
    var dayNum = parseInt(dt.slice(8,10));
    var dow = DOW[new Date(dt+'T12:00:00').getDay()];
    var isWknd = (dow==='Sat'||dow==='Sun');
    h += '<th style="text-align:center;padding:3px 5px;background:'+(isWknd?'#fef3cd':'#f8f9fb')+';border:1px solid var(--border);min-width:54px">';
    h += '<div style="font-size:.65rem;color:var(--sub)">' + dow + '</div>';
    h += '<div style="font-weight:700">' + dayNum + '</div>';
    h += '</th>';
  }
  h += '</tr></thead><tbody>';

  // Data rows
  for (var li=0; li<listings.length; li++) {
    var lst = listings[li];
    var lid = lst.id || '?';
    var url = lst.url || '';
    var name = 'Listing ' + lid;
    if (url) name = '<a href="'+url+'" target="_blank" style="color:var(--accent)">'+lid+'</a>';

    h += '<tr>';
    h += '<td style="padding:5px 10px;border:1px solid var(--border);background:#fff;position:sticky;left:0;z-index:1;min-width:180px;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">';
    if (lst.error) {
      h += '<span style="color:#b91c1c;font-size:.72rem">&#9888; '+lst.error+'</span>';
    } else {
      h += name;
    }
    h += '</td>';

    if (lst.error) {
      h += '<td colspan="'+dates.length+'" style="text-align:center;color:#999;font-size:.72rem;border:1px solid var(--border)">Could not fetch</td>';
    } else {
      var days = lst.days || {};
      // Compute avg and min/max for this listing to show summary
      var prices = [];
      for (var di=0; di<dates.length; di++) {
        var dd = days[dates[di]];
        if (dd && dd.price!=null) prices.push(dd.price);
      }

      for (var di=0; di<dates.length; di++) {
        var dt = dates[di];
        var dd = days[dt] || {};
        var price = dd.price;
        var avail = dd.available;
        var dow = DOW[new Date(dt+'T12:00:00').getDay()];
        var isWknd = (dow==='Sat'||dow==='Sun');

        var bg, borderC, textC;
        if (price == null) {
          bg='#f5f5f5'; borderC='#ddd'; textC='#bbb';
        } else if (avail===true) {
          bg='#e8f8f0'; borderC='#a8d5b8'; textC='#1a7a45';
        } else if (avail===false) {
          bg='#fff0f0'; borderC='#f5a0a0'; textC='#c0392b';
        } else {
          bg='#fffde7'; borderC='#ffe082'; textC='#7a6000';
        }

        h += '<td style="text-align:center;padding:4px 3px;border:1px solid '+borderC+';background:'+bg+';color:'+textC+';font-weight:600;font-size:.72rem">';
        if (price != null) {
          h += s + Math.round(price);
        } else {
          h += '<span style="font-size:.65rem;color:#bbb">—</span>';
        }
        h += '</td>';
      }
    }
    h += '</tr>';

    // Summary row under each listing
    if (!lst.error && lst.days) {
      var days2 = lst.days;
      var av_prices = [], bk_prices = [];
      for (var di=0; di<dates.length; di++) {
        var dd2 = days2[dates[di]] || {};
        if (dd2.price!=null) {
          if (dd2.available===true)  av_prices.push(dd2.price);
          if (dd2.available===false) bk_prices.push(dd2.price);
        }
      }
      var avAvg = av_prices.length ? av_prices.reduce(function(a,b){return a+b;})/av_prices.length : null;
      var bkAvg = bk_prices.length ? bk_prices.reduce(function(a,b){return a+b;})/bk_prices.length : null;
      h += '<tr>';
      h += '<td style="padding:3px 10px 8px;border:1px solid var(--border);background:#fafbfc;font-size:.68rem;color:var(--sub);position:sticky;left:0;z-index:1">';
      h += 'Avail avg: '+(avAvg!=null?'<b style=\'color:#1a7a45\'>'+s+avAvg.toFixed(0)+'</b>':'—');
      h += '  &bull;  Booked avg: '+(bkAvg!=null?'<b style=\'color:#c0392b\'>'+s+bkAvg.toFixed(0)+'</b>':'—');
      h += '  &bull;  Days available: <b>'+av_prices.length+'</b>';
      h += '  &bull;  Days booked: <b>'+bk_prices.length+'</b>';
      h += '</td>';
      h += '<td colspan="'+dates.length+'" style="border:1px solid var(--border);background:#fafbfc"></td>';
      h += '</tr>';
    }
  }

  h += '</tbody></table></div>';

  document.getElementById('results').innerHTML = h;
  document.getElementById('errBox').style.display = 'none'; document.getElementById('errBox').innerHTML = '';
}

document.getElementById('address').addEventListener('keydown',function(e){
  if (e.key==='Enter') doSearch();
});
</script>
</body>
</html>"""

PORT = 5000

def open_browser():
    time.sleep(1.2)
    webbrowser.open("http://localhost:" + str(PORT))

if __name__ == "__main__":
    print("=" * 50)
    print("  Airbnb Rate Tracker")
    print("  http://localhost:" + str(PORT))
    print("  Ctrl+C to stop")
    print("=" * 50)
    threading.Thread(target=open_browser, daemon=True).start()
    server = HTTPServer(("localhost", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")
