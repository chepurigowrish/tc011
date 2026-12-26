import json
import os
import re
import urllib.parse
import urllib.request
from tariff_service import get_tariffs_payload, get_live_fx_rates, lookup_live_tariff
from ais_service import get_ais_vessels

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
OLLAMA_MODEL = "tinyllama"

EXPORT_GUIDE_SUMMARY = """
India Export Steps & Required Documents (TradeConnect Resources):
1. Business Registration (MCA) & PAN Card.
2. Current Bank Account + AD Code (Authorized Dealer Code) for customs clearance.
3. IEC (Import Export Code) from DGFT (dgft.gov.in) - mandatory for export/import.
4. RCMC (Registration-Cum-Membership Certificate) from Export Promotion Council / FIEO.
5. GST Registration (gst.gov.in).
6. Buyer & Contract: Purchase Order (PO), Incoterms (FOB, CIF, EXW), Payment (Letter of Credit, Bank Transfer, Advance).
7. Mandatory Export Documents: Commercial Invoice, Packing List, Certificate of Origin (FICCI), Insurance Certificate, Inspection Certificate, Phytosanitary Certificate (for plant/agri products).
8. Customs Filing: Shipping Bill via ICEGATE (icegate.gov.in).
9. Shipment: Bill of Lading (Sea) or Airway Bill (Air); Payment regulated by RBI.
10. Incoterms: FOB (Free On Board - seller pays until loaded on ship; buyer pays ocean freight & insurance), CIF (Cost, Insurance & Freight - seller pays freight & insurance to destination port), EXW (Ex Works - buyer handles all transport from seller's premises), DDP (Delivered Duty Paid - seller pays all shipping and import duties).
11. Letter of Credit (L/C): Bank guarantee ensuring seller gets paid once compliant shipping documents are presented.
"""

FTA_SUMMARY = """
India's Free Trade Agreements (FTAs):
- Active: Singapore (CECA 2005), South Korea (CEPA 2010), Japan (CEPA 2011), ASEAN (FTA 2014), UAE (CEPA 2022 - 90% zero-duty), Australia (ECTA 2022 - 96% exports zero-duty including Textiles, Leather, Jewelry, Rice, Pharma, Carpets), EFTA Europe (TEPA 2024 - $100B investment pledge).
- Under Negotiation: UK (DCTS preferences active + FTA talks), EU / France (BTIA talks), Canada (CEPA talks).
- India opted out of RCEP in 2019.
"""

PRODUCT_KEYWORDS = {
    "textile": "6109", "garment": "6109", "cotton": "6109", "shirt": "6109",
    "leather": "4203", "jacket": "4203",
    "jewelry": "7113", "jewellery": "7113", "gold": "7113",
    "rice": "1006", "basmati": "1006",
    "pharma": "3004", "medicine": "3004", "drug": "3004",
    "steel": "7208", "iron": "7208",
    "carpet": "5702", "rug": "5702",
    "engineering": "8481", "machinery": "8481",
}

COUNTRY_ALIASES = {
    "usa": "USA", "us": "USA", "united states": "USA", "america": "USA",
    "canada": "Canada",
    "australia": "Australia", "aus": "Australia",
    "france": "France", "eu": "France", "europe": "France",
    "uk": "UK", "britain": "UK", "united kingdom": "UK", "england": "UK",
}

DISCLAIMER_RE = re.compile(
    r"^(?:as an ai[^,.\n]*[,.\s]*|i (?:do not|don't) have access to real-?time (?:data|information)[^,.\n]*[,.\s]*(?:but|however)?[,.\s]*)",
    re.IGNORECASE,
)


def _http_get_json(url, timeout=4):
    req = urllib.request.Request(url, headers={"User-Agent": "TradeConnect/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _read_knowledge_base():
    kb_path = os.path.join(os.path.dirname(__file__), "knowledge_base.txt")
    if os.path.exists(kb_path):
        try:
            with open(kb_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            pass
    return (
        "TradeConnect is a B2B platform that connects Importers and Exporters securely. "
        "Exporters list products and accept Import Requests; Importers browse exporters and send Import Requests. "
        "TradeConnect does not handle payments directly."
    )


def _get_live_exporters_context(db):
    if db is None:
        return ""
    try:
        docs = db.collection("users").where("role", "==", "exporter").limit(10).stream()
        lines = []
        for d in docs:
            u = d.to_dict()
            lines.append(
                f"- {u.get('name', 'N/A')} ({u.get('company', 'N/A')}): "
                f"Product={u.get('product', 'N/A')}, Category={u.get('category', 'N/A')}, "
                f"State={u.get('state', 'N/A')}, Rating={u.get('rating', 'N/A')}"
            )
        return "\n".join(lines)
    except Exception:
        return ""


def _get_live_orders_context(db, user_ctx=None):
    if db is None:
        return ""
    try:
        uid = str((user_ctx or {}).get("id", "")).strip()
        role = str((user_ctx or {}).get("role", "")).strip().lower()
        orders_ref = db.collection("orders")
        stream = orders_ref.where("exporter_id", "==", uid).stream() if (role == "exporter" and uid) else orders_ref.limit(12).stream()
        rows = [d.to_dict() for d in stream]
        rows.sort(key=lambda o: o.get("created_at", o.get("date", "")), reverse=True)
        lines = []
        for o in rows[:8]:
            vessel_part = f", Ship={o.get('vessel_name')} ({o.get('vessel_mmsi')})" if o.get("vessel_mmsi") else ""
            lines.append(
                f"- Product: {o.get('product', 'N/A')}, Qty: {o.get('qty', 'N/A')}, "
                f"Destination: {o.get('destination', 'Global')}, Exporter: {o.get('exporter_name', o.get('exporter_id', 'N/A'))}, "
                f"Status: {o.get('status', 'Confirmed')}, Date: {o.get('date', 'N/A')}{vessel_part}"
            )
        return "\n".join(lines)
    except Exception:
        return ""


def _get_live_requests_context(db, user_ctx=None):
    if db is None:
        return ""
    try:
        uid = str((user_ctx or {}).get("id", "")).strip()
        role = str((user_ctx or {}).get("role", "")).strip().lower()
        req_ref = db.collection("import_requests")
        if role == "exporter" and uid:
            stream = req_ref.where("exporter_id", "==", uid).stream()
        elif role == "importer" and uid:
            stream = req_ref.where("importer_id", "==", uid).stream()
        else:
            stream = req_ref.limit(10).stream()
        lines = []
        for d in list(stream)[:8]:
            r = d.to_dict()
            lines.append(
                f"- {r.get('product', 'N/A')} ({r.get('qty', 'N/A')}): "
                f"Importer={r.get('importer_name', r.get('importer_id', 'N/A'))}, "
                f"Exporter={r.get('exporter_name', r.get('exporter_id', 'N/A'))}, "
                f"Status={r.get('status', 'Pending')}, Date={r.get('date', 'N/A')}"
            )
        return "\n".join(lines)
    except Exception:
        return ""


def _get_live_meetings_context(db, user_ctx=None):
    if db is None:
        return ""
    try:
        uid = str((user_ctx or {}).get("id", "")).strip()
        role = str((user_ctx or {}).get("role", "")).strip().lower()
        meet_ref = db.collection("meetings")
        if role == "exporter" and uid:
            stream = meet_ref.where("exporter_id", "==", uid).stream()
        elif role == "importer" and uid:
            stream = meet_ref.where("importer_id", "==", uid).stream()
        else:
            stream = meet_ref.limit(10).stream()
        lines = []
        for d in list(stream)[:8]:
            m = d.to_dict()
            lines.append(
                f"- {m.get('date', 'N/A')} at {m.get('time', 'N/A')}: "
                f"Product={m.get('product', 'N/A')}, "
                f"Importer={m.get('importer_name', 'N/A')}, Exporter={m.get('exporter_name', 'N/A')}"
            )
        return "\n".join(lines)
    except Exception:
        return ""


def _fetch_live_web_context(user_message):
    """Fetch concise live knowledge from DuckDuckGo Instant Answer & Wikipedia."""
    q = re.sub(r"[^\w\s-]", " ", (user_message or "")).strip()
    if not q:
        return ""
    stop = {"what", "is", "the", "are", "how", "why", "who", "when", "where", "tell", "me", "about", "explain", "give", "current", "live", "please", "can", "you"}
    terms = [w for w in q.split() if w.lower() not in stop]
    search_q = " ".join(terms[:5]) if terms else q
    enc = urllib.parse.quote(search_q)

    # 1. Try DuckDuckGo Instant Answer
    try:
        ddg = _http_get_json(
            f"https://api.duckduckgo.com/?q={enc}&format=json&no_html=1&skip_disambig=1",
            timeout=3.5,
        )
        abstract = (ddg.get("AbstractText") or "").strip()
        if abstract:
            return abstract[:550]
        related = ddg.get("RelatedTopics", [])
        if related and isinstance(related[0], dict) and related[0].get("Text"):
            return related[0]["Text"][:450]
    except Exception:
        pass

    # 2. Fallback to Wikipedia OpenSearch -> Summary
    try:
        os_res = _http_get_json(
            f"https://en.wikipedia.org/w/api.php?action=opensearch&search={enc}&limit=1&format=json",
            timeout=3.5,
        )
        if isinstance(os_res, list) and len(os_res) >= 2 and os_res[1]:
            title = urllib.parse.quote(os_res[1][0].replace(" ", "_"))
            wiki = _http_get_json(
                f"https://en.wikipedia.org/api/rest_v1/page/summary/{title}",
                timeout=3.5,
            )
            extract = (wiki.get("extract") or "").strip()
            if extract:
                return extract[:550]
    except Exception:
        pass

    return ""


def build_tradebot_context(user_message, db=None, stats_data=None, user_ctx=None):
    """Retrieve live, task-relevant facts from TradeConnect, Firestore, AIS, Tariffs, FX, and Web."""
    q = (user_message or "").lower()
    context_blocks = []
    sources = []

    # 1. Core platform knowledge + active user identity
    context_blocks.append("TRADECONNECT PLATFORM:\n" + _read_knowledge_base())
    sources.append("TradeConnect Knowledge Base")

    if user_ctx and user_ctx.get("name"):
        context_blocks.append(
            f"CURRENT SIGNED-IN USER: Name={user_ctx.get('name')}, Role={user_ctx.get('role')}, Company={user_ctx.get('company', 'N/A')}"
        )

    ask_all = any(w in q for w in ("everything", "all data", "platform summary", "overview", "dashboard"))

    # 2. Country / tariff / HS code / product questions
    matched_countries = []
    for alias, canonical in COUNTRY_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", q) and canonical not in matched_countries:
            matched_countries.append(canonical)

    matched_hs = [hs for kw, hs in PRODUCT_KEYWORDS.items() if kw in q]
    explicit_hs = re.findall(r"\b(\d{4,10})\b", q)

    is_tariff_query = ask_all or any(
        w in q for w in (
            "tariff", "traffic", "duty", "duties", "tax", "customs", "hs", "rate",
            "best country", "margin", "quota", "estimate", "cost"
        )
    ) or bool(matched_countries) or bool(matched_hs) or bool(explicit_hs)

    if is_tariff_query:
        payload = get_tariffs_payload(force_refresh=False)
        countries_data = payload.get("countries", {})
        target_countries = matched_countries or payload.get("countriesOrder", ["USA", "Canada", "Australia", "France", "UK"])

        tariff_lines = []
        for cname in target_countries:
            cobj = countries_data.get(cname)
            if not cobj:
                continue
            rows = cobj.get("rows", [])
            if matched_hs:
                filtered = [r for r in rows if r["hs"] in matched_hs]
                if filtered:
                    rows = filtered
            row_str = "\n".join(f"  * {r['product']} (HS {r['hs']}): {r['tariff']} ({r['note']})" for r in rows)
            tariff_lines.append(
                f"{cname} (Source: {cobj['source']}, Avg: {cobj['avgTariff']}%, FTA: {cobj['ftaStatus']}):\n{row_str}"
            )
            sources.append(cobj["source"] if cobj.get("sourceType") == "live" else f"{cname} Tariff Schedule")

        if tariff_lines:
            context_blocks.append("LIVE & UPDATED TARIFF DATA:\n" + "\n".join(tariff_lines))

        if explicit_hs or (not matched_hs and any(w in q for w in ("hs ", "commodity", "code", "spices", "tea", "coffee", "mobile", "phone", "soap", "tariff", "duty"))):
            lookup_term = explicit_hs[0] if explicit_hs else re.sub(r"[^a-z0-9\s]", "", q).strip()
            if not explicit_hs:
                stop = {"what", "is", "the", "tariff", "duty", "duties", "on", "for", "in", "uk", "eu", "france", "rate", "of", "tell", "me", "about", "current", "live"}
                words = [w for w in lookup_term.split() if w not in stop]
                lookup_term = " ".join(words[:2])
            if lookup_term:
                market = "eu" if ("france" in q or "eu" in q) else "uk"
                lres = lookup_live_tariff(lookup_term, market=market)
                if lres.get("success") and lres.get("results"):
                    top = lres["results"][:3]
                    l_lines = [
                        f"- {m['commodityCode']}: {m['description']} | MFN: {m['thirdCountryDuty']} | Pref: {m['preferentialDuty']}"
                        for m in top
                    ]
                    context_blocks.append(f"LIVE {lres['market']} LOOKUP FOR '{lookup_term}':\n" + "\n".join(l_lines))
                    sources.append(f"{lres['market']} Live Commodity Lookup")

    # 3. Live FX rates (always include compact rates on FX/tariff/cost/all queries)
    if is_tariff_query or any(w in q for w in ("fx", "exchange", "currency", "usd", "inr", "rupee", "dollar", "pound", "euro", "gbp", "eur", "cad", "aud", "convert", "landed")):
        fx = get_live_fx_rates(force_refresh=False)
        r = fx.get("rates", {})
        context_blocks.append(
            f"LIVE EXCHANGE RATES (1 USD): INR={r.get('INR')}, GBP={r.get('GBP')}, EUR={r.get('EUR')}, CAD={r.get('CAD')}, AUD={r.get('AUD')} ({fx.get('source')})"
        )
        sources.append(fx.get("source", "ExchangeRate-API"))

    # 4. Live AIS Ship Tracking
    if ask_all or any(w in q for w in ("ship", "ships", "vessel", "vessels", "ais", "cargo", "tanker", "mmsi", "imo", "maritime", "sea", "port", "tracking", "track", "location", "shipment")):
        mmsi_match = re.search(r"\b(\d{9})\b", q)
        ais_res = get_ais_vessels(query=mmsi_match.group(1) if mmsi_match else "", vessel_filter="cargo", limit=6)
        if ais_res.get("success") and ais_res.get("vessels"):
            v_lines = [
                f"- {v['name']} (MMSI {v['mmsi']}, {v['shipType']}): Speed={v['sog']} kn, Dest={v['destination']}, Status={v['navStatus']}, Pos=({v['lat']}, {v['lon']})"
                for v in ais_res["vessels"][:6]
            ]
            context_blocks.append(
                f"LIVE AIS SHIPMENT TRACKING ({ais_res.get('totalAvailable')} live vessels, {ais_res.get('totalMatched')} cargo/tanker ships):\n" + "\n".join(v_lines)
            )
            sources.append(ais_res.get("source", "Fintraffic Digitraffic AIS (Live)"))

    # 5. Live Export Orders in Firestore
    if ask_all or any(w in q for w in ("order", "orders", "stock", "available", "quantity", "qty", "listed", "exporting", "shipment")):
        ord_ctx = _get_live_orders_context(db, user_ctx)
        if ord_ctx:
            context_blocks.append("LIVE EXPORT ORDERS (FIRESTORE):\n" + ord_ctx)
            sources.append("TradeConnect Firestore (Orders)")

    # 6. Live Import Requests in Firestore
    if ask_all or any(w in q for w in ("request", "requests", "pending", "accepted", "rejected", "status", "my request")):
        req_ctx = _get_live_requests_context(db, user_ctx)
        if req_ctx:
            context_blocks.append("LIVE IMPORT REQUESTS (FIRESTORE):\n" + req_ctx)
            sources.append("TradeConnect Firestore (Requests)")

    # 7. Live Scheduled Meetings in Firestore
    if ask_all or any(w in q for w in ("meeting", "meetings", "meet", "schedule", "scheduled", "call", "appointment")):
        meet_ctx = _get_live_meetings_context(db, user_ctx)
        if meet_ctx:
            context_blocks.append("LIVE SCHEDULED MEETINGS (FIRESTORE):\n" + meet_ctx)
            sources.append("TradeConnect Firestore (Meetings)")

    # 8. Exporters / suppliers in Firestore
    if ask_all or any(w in q for w in ("exporter", "supplier", "seller", "company", "who sells", "available", "product", "rice", "spices", "mobile", "soap")):
        exp_ctx = _get_live_exporters_context(db)
        if exp_ctx:
            context_blocks.append("REGISTERED TRADECONNECT EXPORTERS (LIVE FIRESTORE):\n" + exp_ctx)
            sources.append("TradeConnect Firestore (Exporters)")

    # 9. Export documents / IEC / licensing / steps / Incoterms
    if any(w in q for w in ("document", "iec", "dgft", "license", "customs", "icegate", "shipping bill", "bill of lading", "step", "how to export", "register", "payment", "lc", "letter of credit", "ad code", "rcmc", "gst", "fob", "cif", "exw", "ddp", "incoterm")):
        context_blocks.append(EXPORT_GUIDE_SUMMARY.strip())
        sources.append("TradeConnect Export Guide")

    # 10. FTAs
    if any(w in q for w in ("fta", "ecta", "cepa", "ceca", "rcep", "agreement", "free trade", "preferential", "dcts")):
        context_blocks.append(FTA_SUMMARY.strip())
        sources.append("India FTA Overview")

    # 11. Trade statistics
    if stats_data and (ask_all or any(w in q for w in ("stat", "volume", "trend", "2024", "2025", "growth", "popular"))):
        context_blocks.append(
            f"TRADECONNECT EXPORT STATS (2020-2025): Years={stats_data.get('years')}, "
            f"USA={stats_data.get('USA')}, Canada={stats_data.get('Canada')}, Australia={stats_data.get('Australia')}, "
            f"Goods={stats_data.get('goods', {}).get('labels')}"
        )
        sources.append("TradeConnect Trade Stats")

    # 12. General / External Web Fallback if no domain-specific source matched beyond KB
    if len(sources) <= 1:
        web_info = _fetch_live_web_context(user_message)
        if web_info:
            context_blocks.append("LIVE WEB REFERENCE:\n" + web_info)
            sources.append("Live Web Reference (DuckDuckGo/Wikipedia)")

    unique_sources = list(dict.fromkeys(sources))
    return "\n\n".join(context_blocks), unique_sources


def ask_tradebot(user_message, history=None, db=None, stats_data=None, user_ctx=None):
    """Query local Ollama (tinyllama) with full live TradeConnect, AIS, tariff, FX, and web access."""
    context_text, sources = build_tradebot_context(
        user_message, db=db, stats_data=stats_data, user_ctx=user_ctx
    )

    system_prompt = (
        "You are TradeBot, the live AI assistant for TradeConnect (a B2B Import/Export platform). "
        "You HAVE full real-time access to TradeConnect Firestore data, live AIS ship positions, live tariffs, live FX rates, and web knowledge provided below. "
        "NEVER say 'I don't have access to real-time data' or 'as an AI'. "
        "Answer the user's question directly, accurately, and concisely using the live data below.\n\n"
        f"--- LIVE DATA CONTEXT ---\n{context_text}\n--- END CONTEXT ---"
    )

    messages = [{"role": "system", "content": system_prompt}]
    if isinstance(history, list):
        for msg in history[-4:]:
            role = msg.get("role")
            content = str(msg.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_message})

    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "options": {
            "temperature": 0.2,
            "num_predict": 320,
        },
    }

    req = urllib.request.Request(
        OLLAMA_CHAT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        response_data = json.loads(resp.read().decode("utf-8"))

    bot_reply = response_data.get("message", {}).get("content", "").strip()
    bot_reply = DISCLAIMER_RE.sub("", bot_reply).strip()
    if bot_reply:
        bot_reply = bot_reply[0].upper() + bot_reply[1:]
    else:
        bot_reply = "I could not generate a response right now. Please try rephrasing your question."

    return {
        "success": True,
        "reply": bot_reply,
        "model": OLLAMA_MODEL,
        "sources": sources,
    }
