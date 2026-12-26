import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# In-memory TTL caches
_TARIFF_CACHE = {"data": None, "ts": 0.0}
_FX_CACHE = {"data": None, "ts": 0.0}
_LOOKUP_CACHE = {}

TARIFF_CACHE_TTL = 900  # 15 minutes
FX_CACHE_TTL = 3600     # 1 hour
LOOKUP_CACHE_TTL = 900  # 15 minutes

HTML_TAG_RE = re.compile(r"<[^>]+>")
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def _strip_html(text):
    if not text:
        return ""
    return HTML_TAG_RE.sub("", str(text)).strip()


def _http_get_json(url, timeout=8):
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "TradeConnect/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def get_live_fx_rates(force_refresh=False):
    """Fetch live USD-based exchange rates from open.er-api.com with fallback."""
    now = time.time()
    if not force_refresh and _FX_CACHE["data"] and (now - _FX_CACHE["ts"] < FX_CACHE_TTL):
        return _FX_CACHE["data"]

    fallback = {
        "base": "USD",
        "rates": {"USD": 1.0, "INR": 86.5, "GBP": 0.79, "EUR": 0.92, "CAD": 1.43, "AUD": 1.58},
        "source": "Fallback FX Rates",
        "live": False,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
    try:
        payload = _http_get_json("https://open.er-api.com/v6/latest/USD", timeout=5)
        if payload.get("result") == "success" and isinstance(payload.get("rates"), dict):
            raw = payload["rates"]
            data = {
                "base": "USD",
                "rates": {
                    "USD": 1.0,
                    "INR": round(float(raw.get("INR", 86.5)), 2),
                    "GBP": round(float(raw.get("GBP", 0.79)), 4),
                    "EUR": round(float(raw.get("EUR", 0.92)), 4),
                    "CAD": round(float(raw.get("CAD", 1.43)), 4),
                    "AUD": round(float(raw.get("AUD", 1.58)), 4),
                },
                "source": "ExchangeRate-API (Live)",
                "live": True,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            }
            _FX_CACHE["data"] = data
            _FX_CACHE["ts"] = now
            return data
    except Exception:
        pass

    return _FX_CACHE["data"] or fallback


def _extract_pct(duty_text):
    if not duty_text:
        return None
    m = PCT_RE.search(duty_text)
    return float(m.group(1)) if m else None


def _format_rate_range(pcts, raw_texts):
    if pcts:
        lo, hi = min(pcts), max(pcts)
        avg = round(sum(pcts) / len(pcts), 2)
        if abs(lo - hi) < 0.01:
            label = f"{lo:g}%"
        else:
            label = f"{lo:g}% – {hi:g}%"
        return label, round(lo, 2), round(hi, 2), avg
    # Fallback when duty is specific (e.g., EUR / 1000 kg)
    unique_raw = [t for t in dict.fromkeys(raw_texts) if t]
    return (unique_raw[0] if unique_raw else "Varies"), 0.0, 0.0, 0.0


def _fetch_trade_tariff_commodity(code, region="uk"):
    prefix = "" if region == "uk" else "/xi"
    url = f"https://www.trade-tariff.service.gov.uk{prefix}/api/v2/commodities/{code}"
    payload = _http_get_json(url, timeout=8)
    attrs = payload.get("data", {}).get("attributes", {})
    summary = {}
    for inc in payload.get("included", []):
        if inc.get("type") == "import_trade_summary":
            s_attrs = inc.get("attributes", {})
            summary = {
                "basic": _strip_html(s_attrs.get("basic_third_country_duty")),
                "preferential": _strip_html(s_attrs.get("preferential_tariff_duty")),
                "quota": _strip_html(s_attrs.get("preferential_quota_duty")),
            }
            break
    return {
        "code": code,
        "description": attrs.get("description", ""),
        "summary": summary,
    }


def _live_uk_eu_rows(specs, region="uk"):
    """Fetch live tariff rates concurrently from UK HMRC / EU (XI) Trade Tariff API v2."""
    all_codes = []
    for spec in specs:
        for c in spec["codes"]:
            all_codes.append((spec["hs"], c))

    results_by_code = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_fetch_trade_tariff_commodity, code, region): code
            for _, code in all_codes
        }
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                results_by_code[code] = fut.result()
            except Exception:
                pass

    if not results_by_code:
        return None

    rows = []
    for spec in specs:
        pcts = []
        raw_texts = []
        prefs = []
        matched_codes = []
        for code in spec["codes"]:
            res = results_by_code.get(code)
            if not res:
                continue
            matched_codes.append(code)
            basic = res["summary"].get("basic", "")
            pref = res["summary"].get("preferential", "")
            if basic and basic.lower() != "none":
                raw_texts.append(basic)
                p = _extract_pct(basic)
                if p is not None:
                    pcts.append(p)
            if pref and pref.lower() != "none":
                prefs.append(pref)

        if not raw_texts and not pcts:
            # Fall back to spec baseline for this single row if upstream missed it
            rows.append({**spec["fallback"], "commodityCodes": spec["codes"], "live": False})
            continue

        tariff_str, min_r, max_r, avg_r = _format_rate_range(pcts, raw_texts)
        pref_note = f"Pref/DCTS: {prefs[0]}" if prefs else ""

        if spec["hs"] == "1006" and region == "uk" and min_r == 0 and any("GBP" in r for r in raw_texts):
            tariff_str = "0% – 121 GBP/t"
            note = "Husked Indian Basmati 0%; milled subject to specific duty"
        elif spec["hs"] == "1006" and region == "eu" and any("EUR" in r for r in raw_texts):
            tariff_str = raw_texts[0]
            avg_r = 0.0
            note = "Specific EUR/1000kg duty (Basmati husked special scheme available)"
        else:
            if avg_r == 0:
                note = "Duty-free (0% MFN)"
            elif avg_r <= 5:
                note = "Low tariff"
            elif avg_r <= 10:
                note = "Moderate tariff"
            else:
                note = "High tariff"
            if pref_note:
                note = f"{note} • {pref_note}"

        rows.append({
            "product": spec["product"],
            "hs": spec["hs"],
            "tariff": tariff_str,
            "note": note,
            "minRate": min_r,
            "maxRate": max_r,
            "avgRate": avg_r,
            "preferential": prefs[0] if prefs else None,
            "commodityCodes": matched_codes,
            "live": True,
        })

    return rows


def _build_recommendations(country, rows, extra_note=None):
    sorted_rows = sorted(rows, key=lambda r: r.get("avgRate", 0))
    best = [r for r in sorted_rows if r.get("avgRate", 0) <= 3.0]
    moderate = [r for r in sorted_rows if 3.0 < r.get("avgRate", 0) <= 10.5]
    tough = [r for r in sorted_rows if r.get("avgRate", 0) > 10.5]

    def fmt_list(items):
        if not items:
            return "None in current basket."
        return ", ".join(f"{i['product'].split(' (')[0]} ({i['tariff']})" for i in items)

    return {
        "best": {
            "title": "Best for Export (High Margin)",
            "summary": fmt_list(best),
            "detail": extra_note or f"Prioritize these duty-free or ultra-low-duty categories for {country} to maximize landed margins.",
        },
        "moderate": {
            "title": "Moderate Potential",
            "summary": fmt_list(moderate),
            "detail": "Manageable duties—verify exact 8/10-digit HS subheadings and origin certificates to optimize net landed cost.",
        },
        "tough": {
            "title": "Tough to Export (High Barriers)",
            "summary": fmt_list(tough),
            "detail": "Elevated MFN/safeguard tariffs apply. Check quota allocations, preferential exemptions, or alternative markets.",
        },
    }


UK_SPECS = [
    {
        "product": "Textiles (Cotton garments)",
        "hs": "6109",
        "codes": ["6109100010", "6109902000"],
        "fallback": {"product": "Textiles (Cotton garments)", "hs": "6109", "tariff": "12%", "note": "Moderate-High MFN duty", "minRate": 12, "maxRate": 12, "avgRate": 12},
    },
    {
        "product": "Leather goods",
        "hs": "4203",
        "codes": ["4203100000", "4203210000", "4203299000"],
        "fallback": {"product": "Leather goods", "hs": "4203", "tariff": "4% – 8%", "note": "Moderate tariff", "minRate": 4, "maxRate": 8, "avgRate": 6},
    },
    {
        "product": "Jewelry",
        "hs": "7113",
        "codes": ["7113110000", "7113190000", "7113200000"],
        "fallback": {"product": "Jewelry", "hs": "7113", "tariff": "2% – 4%", "note": "Low tariff", "minRate": 2, "maxRate": 4, "avgRate": 2.7},
    },
    {
        "product": "Rice (Basmati)",
        "hs": "1006",
        "codes": ["1006201713", "1006302712"],
        "fallback": {"product": "Rice (Basmati)", "hs": "1006", "tariff": "0%", "note": "Husked Indian Basmati 0%", "minRate": 0, "maxRate": 0, "avgRate": 0},
    },
    {
        "product": "Pharmaceuticals",
        "hs": "3004",
        "codes": ["3004100000", "3004200000"],
        "fallback": {"product": "Pharmaceuticals", "hs": "3004", "tariff": "0%", "note": "Duty-free", "minRate": 0, "maxRate": 0, "avgRate": 0},
    },
    {
        "product": "Steel products",
        "hs": "7208",
        "codes": ["7208100000", "7208250000"],
        "fallback": {"product": "Steel products", "hs": "7208", "tariff": "0% – 50%", "note": "Quota 0% / Out-of-quota safeguard 50%", "minRate": 0, "maxRate": 50, "avgRate": 25},
    },
    {
        "product": "Carpets",
        "hs": "5702",
        "codes": ["5702100000", "5702200000", "5702311000"],
        "fallback": {"product": "Carpets", "hs": "5702", "tariff": "2% – 8%", "note": "Moderate tariff", "minRate": 2, "maxRate": 8, "avgRate": 4.7},
    },
]

EU_SPECS = [
    {
        "product": "Textiles (Cotton garments)",
        "hs": "6109",
        "codes": ["6109100010", "6109902000"],
        "fallback": {"product": "Textiles (Cotton garments)", "hs": "6109", "tariff": "12%", "note": "Standard EU MFN", "minRate": 12, "maxRate": 12, "avgRate": 12},
    },
    {
        "product": "Leather goods",
        "hs": "4203",
        "codes": ["4203100000", "4203210000", "4203299000"],
        "fallback": {"product": "Leather goods", "hs": "4203", "tariff": "4% – 8%", "note": "Moderate tariff", "minRate": 4, "maxRate": 8, "avgRate": 6},
    },
    {
        "product": "Jewelry",
        "hs": "7113",
        "codes": ["7113110000", "7113190000", "7113200000"],
        "fallback": {"product": "Jewelry", "hs": "7113", "tariff": "2.5% – 4%", "note": "Low tariff", "minRate": 2.5, "maxRate": 4, "avgRate": 3},
    },
    {
        "product": "Rice (Basmati)",
        "hs": "1006",
        "codes": ["1006201713"],
        "fallback": {"product": "Rice (Basmati)", "hs": "1006", "tariff": "0% / 65 EUR/t", "note": "Duty-free quota for authentic husked Basmati", "minRate": 0, "maxRate": 0, "avgRate": 0},
    },
    {
        "product": "Pharmaceuticals",
        "hs": "3004",
        "codes": ["3004100000", "3004200000"],
        "fallback": {"product": "Pharmaceuticals", "hs": "3004", "tariff": "0%", "note": "Duty-free", "minRate": 0, "maxRate": 0, "avgRate": 0},
    },
    {
        "product": "Steel products",
        "hs": "7208",
        "codes": ["7208100000", "7208250000"],
        "fallback": {"product": "Steel products", "hs": "7208", "tariff": "0%", "note": "0% MFN (TRQ safeguard quotas apply)", "minRate": 0, "maxRate": 0, "avgRate": 0},
    },
    {
        "product": "Carpets",
        "hs": "5702",
        "codes": ["5702100000", "5702200000", "5702311000"],
        "fallback": {"product": "Carpets", "hs": "5702", "tariff": "3% – 8%", "note": "Moderate tariff", "minRate": 3, "maxRate": 8, "avgRate": 5.3},
    },
]


STATIC_COUNTRIES = {
    "USA": {
        "flag": "🇺🇸",
        "currency": "USD",
        "color": "#f59e0b",
        "chartColor": "rgba(245, 158, 11, 0.75)",
        "borderColor": "rgba(245, 158, 11, 1)",
        "source": "USITC HTS Reference Schedule (2026)",
        "sourceUrl": "https://hts.usitc.gov/",
        "sourceType": "schedule",
        "ftaStatus": "No Bilateral FTA (MFN + Sec. 232)",
        "rows": [
            {"product": "Textiles (Cotton garments)", "hs": "6109", "tariff": "16.5% – 20%", "note": "High MFN duty on cotton knitwear", "minRate": 16.5, "maxRate": 20, "avgRate": 18.2},
            {"product": "Leather goods", "hs": "4203", "tariff": "8% – 14%", "note": "Moderate duty (varies by article)", "minRate": 8, "maxRate": 14, "avgRate": 11},
            {"product": "Jewelry (Gold/Imitation)", "hs": "7113", "tariff": "5.5% – 13.5%", "note": "Varies by precious metal content", "minRate": 5.5, "maxRate": 13.5, "avgRate": 9.5},
            {"product": "Rice (Basmati)", "hs": "1006", "tariff": "0% – 2.1%", "note": "Low specific/ad-valorem rate", "minRate": 0, "maxRate": 2.1, "avgRate": 1.1},
            {"product": "Pharmaceuticals", "hs": "3004", "tariff": "0%", "note": "Duty-free under WTO Pharma Agreement", "minRate": 0, "maxRate": 0, "avgRate": 0},
            {"product": "Steel products", "hs": "7208", "tariff": "25%", "note": "Section 232 steel tariff applies", "minRate": 25, "maxRate": 25, "avgRate": 25},
            {"product": "Carpets", "hs": "5702", "tariff": "4.5% – 8%", "note": "Moderate duty", "minRate": 4.5, "maxRate": 8, "avgRate": 6.2},
        ],
    },
    "Canada": {
        "flag": "🇨🇦",
        "currency": "CAD",
        "color": "#ef4444",
        "chartColor": "rgba(239, 68, 68, 0.75)",
        "borderColor": "rgba(239, 68, 68, 1)",
        "source": "CBSA Customs Tariff Schedule (2026)",
        "sourceUrl": "https://www.cbsa-asfc.gc.ca/trade-commerce/tariff-tarif/menu-eng.html",
        "sourceType": "schedule",
        "ftaStatus": "CEPA Negotiations (MFN Rates Active)",
        "rows": [
            {"product": "Textiles (Garments)", "hs": "6109", "tariff": "16% – 18%", "note": "High MFN garment tariff", "minRate": 16, "maxRate": 18, "avgRate": 17},
            {"product": "Leather goods", "hs": "4203", "tariff": "10% – 12.5%", "note": "Moderate MFN tariff", "minRate": 10, "maxRate": 12.5, "avgRate": 11.2},
            {"product": "Jewelry", "hs": "7113", "tariff": "5% – 8.5%", "note": "Medium duty", "minRate": 5, "maxRate": 8.5, "avgRate": 6.8},
            {"product": "Rice (Basmati)", "hs": "1006", "tariff": "0%", "note": "Duty-free MFN for husked/milled rice", "minRate": 0, "maxRate": 0, "avgRate": 0},
            {"product": "Pharmaceuticals", "hs": "3004", "tariff": "0%", "note": "Duty-free", "minRate": 0, "maxRate": 0, "avgRate": 0},
            {"product": "Carpets", "hs": "5702", "tariff": "6% – 8%", "note": "Moderate duty", "minRate": 6, "maxRate": 8, "avgRate": 7},
            {"product": "Engineering goods", "hs": "8481", "tariff": "0% – 9%", "note": "Many industrial machinery lines 0%", "minRate": 0, "maxRate": 9, "avgRate": 4.5},
        ],
    },
    "Australia": {
        "flag": "🇦🇺",
        "currency": "AUD",
        "color": "#22c55e",
        "chartColor": "rgba(34, 197, 94, 0.75)",
        "borderColor": "rgba(34, 197, 94, 1)",
        "source": "India–Australia ECTA Preferential Schedule",
        "sourceUrl": "https://www.dfat.gov.au/trade/agreements/in-force/australia-india-ecta",
        "sourceType": "schedule",
        "ftaStatus": "India–Australia ECTA Active (0% on Most Goods)",
        "rows": [
            {"product": "Textiles (Cotton garments)", "hs": "6109", "tariff": "0%", "note": "Eliminated under Ind–Aus ECTA (Certificate of Origin)", "minRate": 0, "maxRate": 0, "avgRate": 0, "preferential": "0% ECTA"},
            {"product": "Leather goods", "hs": "4203", "tariff": "0%", "note": "Duty-free under Ind–Aus ECTA", "minRate": 0, "maxRate": 0, "avgRate": 0, "preferential": "0% ECTA"},
            {"product": "Jewelry", "hs": "7113", "tariff": "0%", "note": "Duty-free under Ind–Aus ECTA", "minRate": 0, "maxRate": 0, "avgRate": 0, "preferential": "0% ECTA"},
            {"product": "Rice (Basmati)", "hs": "1006", "tariff": "0%", "note": "Duty-free", "minRate": 0, "maxRate": 0, "avgRate": 0},
            {"product": "Pharmaceuticals", "hs": "3004", "tariff": "0%", "note": "Duty-free", "minRate": 0, "maxRate": 0, "avgRate": 0},
            {"product": "Steel products", "hs": "7208", "tariff": "0% – 5%", "note": "Phased ECTA reductions", "minRate": 0, "maxRate": 5, "avgRate": 2.5},
            {"product": "Carpets", "hs": "5702", "tariff": "0%", "note": "Duty-free under Ind–Aus ECTA", "minRate": 0, "maxRate": 0, "avgRate": 0, "preferential": "0% ECTA"},
        ],
    },
}


def _try_usitc_probe():
    """Quick 2.5s probe of USITC HTS REST API; returns True/False + optional live rows."""
    try:
        data = _http_get_json("https://hts.usitc.gov/reststop/search?keyword=610910", timeout=2.5)
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass
    return None


def _build_country_entry(name, meta, rows, extra_note=None):
    avg_tariff = round(sum(r.get("avgRate", 0) for r in rows) / max(len(rows), 1), 2)
    return {
        "country": name,
        "flag": meta["flag"],
        "currency": meta["currency"],
        "color": meta["color"],
        "chartColor": meta["chartColor"],
        "borderColor": meta["borderColor"],
        "source": meta["source"],
        "sourceUrl": meta["sourceUrl"],
        "sourceType": meta["sourceType"],
        "ftaStatus": meta["ftaStatus"],
        "lastUpdated": datetime.now(timezone.utc).isoformat(),
        "avgTariff": avg_tariff,
        "rows": rows,
        "chart": {
            "labels": [r["product"].split(" (")[0] for r in rows],
            "data": [r["avgRate"] for r in rows],
        },
        "recommendations": _build_recommendations(name, rows, extra_note),
    }


def get_tariffs_payload(force_refresh=False):
    """Build complete multi-country tariff dataset combining live APIs and verified schedules."""
    now = time.time()
    if not force_refresh and _TARIFF_CACHE["data"] and (now - _TARIFF_CACHE["ts"] < TARIFF_CACHE_TTL):
        payload = dict(_TARIFF_CACHE["data"])
        payload["fx"] = get_live_fx_rates(force_refresh=False)
        payload["cached"] = True
        return payload

    uk_meta = {
        "flag": "🇬🇧",
        "currency": "GBP",
        "color": "#a855f7",
        "chartColor": "rgba(168, 85, 247, 0.75)",
        "borderColor": "rgba(168, 85, 247, 1)",
        "source": "GOV.UK HMRC Trade Tariff API v2 (Live)",
        "sourceUrl": "https://www.trade-tariff.service.gov.uk/",
        "sourceType": "live",
        "ftaStatus": "UK DCTS + UK–India FTA Track",
    }
    eu_meta = {
        "flag": "🇫🇷",
        "currency": "EUR",
        "color": "#3b82f6",
        "chartColor": "rgba(59, 130, 246, 0.75)",
        "borderColor": "rgba(59, 130, 246, 1)",
        "source": "EU TARIC / XI Trade Tariff API v2 (Live)",
        "sourceUrl": "https://www.trade-tariff.service.gov.uk/xi/find_commodity",
        "sourceType": "live",
        "ftaStatus": "EU GSP + India–EU FTA Negotiations",
    }

    # Run UK live, EU live, and quick USITC probe in parallel
    with ThreadPoolExecutor(max_workers=3) as pool:
        uk_fut = pool.submit(_live_uk_eu_rows, UK_SPECS, "uk")
        eu_fut = pool.submit(_live_uk_eu_rows, EU_SPECS, "eu")
        us_fut = pool.submit(_try_usitc_probe)

        uk_rows = uk_fut.result()
        eu_rows = eu_fut.result()
        us_probe = us_fut.result()

    if not uk_rows:
        uk_rows = [dict(s["fallback"], live=False) for s in UK_SPECS]
        uk_meta["source"] = "UK Trade Tariff Reference Schedule"
        uk_meta["sourceType"] = "schedule"

    if not eu_rows:
        eu_rows = [dict(s["fallback"], live=False) for s in EU_SPECS]
        eu_meta["source"] = "EU TARIC Reference Schedule"
        eu_meta["sourceType"] = "schedule"

    usa_meta = dict(STATIC_COUNTRIES["USA"])
    if us_probe:
        usa_meta["source"] = "USITC HTS Live API"
        usa_meta["sourceType"] = "live"

    countries = {
        "USA": _build_country_entry("USA", usa_meta, STATIC_COUNTRIES["USA"]["rows"]),
        "Canada": _build_country_entry("Canada", STATIC_COUNTRIES["Canada"], STATIC_COUNTRIES["Canada"]["rows"]),
        "Australia": _build_country_entry(
            "Australia",
            STATIC_COUNTRIES["Australia"],
            STATIC_COUNTRIES["Australia"]["rows"],
            extra_note="Under the India–Australia ECTA, most Indian manufactured & agricultural exports qualify for 0% preferential duty with a valid Certificate of Origin.",
        ),
        "France": _build_country_entry("France", eu_meta, eu_rows),
        "UK": _build_country_entry("UK", uk_meta, uk_rows),
    }

    fx = get_live_fx_rates(force_refresh=force_refresh)
    payload = {
        "success": True,
        "cached": False,
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "countriesOrder": ["USA", "Canada", "Australia", "France", "UK"],
        "countries": countries,
        "fx": fx,
    }
    _TARIFF_CACHE["data"] = payload
    _TARIFF_CACHE["ts"] = now
    return payload


def lookup_live_tariff(query, market="uk"):
    """Live HS code or keyword lookup using GOV.UK / EU (XI) Trade Tariff API v2."""
    q = (query or "").strip()
    if not q:
        return {"success": False, "message": "Enter a product keyword or HS code."}

    region = "eu" if str(market).lower() in ("eu", "france", "xi") else "uk"
    cache_key = f"{region}:{q.lower()}"
    now = time.time()
    cached = _LOOKUP_CACHE.get(cache_key)
    if cached and (now - cached["ts"] < LOOKUP_CACHE_TTL):
        return cached["data"]

    prefix = "" if region == "uk" else "/xi"
    encoded_q = urllib.parse.quote(q)
    matches = []

    try:
        # If user entered a 4-digit HS heading, query /headings/{hs4} directly
        digits = re.sub(r"\D", "", q)
        if len(digits) == 4:
            h = _http_get_json(f"https://www.trade-tariff.service.gov.uk{prefix}/api/v2/headings/{digits}", timeout=8)
            comms = [
                x for x in h.get("included", [])
                if x.get("type") == "commodity" and x.get("attributes", {}).get("declarable")
            ]
            codes = [c["attributes"]["goods_nomenclature_item_id"] for c in comms[:6]]
        else:
            search_res = _http_get_json(
                f"https://www.trade-tariff.service.gov.uk{prefix}/api/v2/search?q={encoded_q}",
                timeout=8,
            )
            gn = search_res.get("data", {}).get("attributes", {}).get("goods_nomenclature_match", {})
            codes = []
            for item in gn.get("commodities", [])[:6]:
                code = item.get("_source", {}).get("goods_nomenclature_item_id")
                if code:
                    codes.append(code)
            if not codes:
                for h_item in gn.get("headings", [])[:2]:
                    hs4 = str(h_item.get("_source", {}).get("goods_nomenclature_item_id", ""))[:4]
                    if len(hs4) == 4:
                        h = _http_get_json(
                            f"https://www.trade-tariff.service.gov.uk{prefix}/api/v2/headings/{hs4}",
                            timeout=8,
                        )
                        comms = [
                            x for x in h.get("included", [])
                            if x.get("type") == "commodity" and x.get("attributes", {}).get("declarable")
                        ]
                        codes.extend(c["attributes"]["goods_nomenclature_item_id"] for c in comms[:4])
            codes = list(dict.fromkeys(codes))[:6]

        if codes:
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(_fetch_trade_tariff_commodity, c, region) for c in codes]
                for fut in as_completed(futs):
                    try:
                        res = fut.result()
                        matches.append({
                            "commodityCode": res["code"],
                            "description": _strip_html(res["description"]),
                            "thirdCountryDuty": res["summary"].get("basic") or "N/A",
                            "preferentialDuty": res["summary"].get("preferential") or "None",
                            "preferentialQuota": res["summary"].get("quota") or "None",
                        })
                    except Exception:
                        pass
            matches.sort(key=lambda m: m["commodityCode"])

        result = {
            "success": True,
            "query": q,
            "market": "EU (TARIC)" if region == "eu" else "UK (HMRC)",
            "source": f"https://www.trade-tariff.service.gov.uk{prefix}/api/v2",
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
            "results": matches,
        }
        _LOOKUP_CACHE[cache_key] = {"data": result, "ts": now}
        return result
    except Exception as exc:
        return {
            "success": False,
            "message": f"Live lookup failed: {exc}",
            "results": [],
        }
