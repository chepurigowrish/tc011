import gzip
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

_AIS_CACHE = {"vessels": [], "ts": 0.0}
AIS_CACHE_TTL = 30  # 30 seconds for live AIS refresh

NAV_STATUS_MAP = {
    0: "Underway (Engine)",
    1: "At Anchor",
    2: "Not Under Command",
    3: "Restricted Manoeuvrability",
    4: "Constrained by Draught",
    5: "Moored",
    6: "Aground",
    7: "Engaged in Fishing",
    8: "Underway (Sailing)",
    15: "Not Defined",
}


def _ship_type_label(code):
    if code is None:
        return "Vessel"
    c = int(code)
    if 70 <= c <= 79:
        return "Cargo Ship"
    if 80 <= c <= 89:
        return "Tanker"
    if 60 <= c <= 69:
        return "Passenger"
    if c == 52:
        return "Tug"
    if 30 <= c <= 39:
        return "Fishing / Work"
    return f"Vessel (Type {c})"


def _is_export_vessel(code):
    if code is None:
        return False
    c = int(code)
    return 70 <= c <= 89


def _fetch_digitraffic_json(url, timeout=12):
    req = urllib.request.Request(
        url,
        headers={
            "Digitraffic-User": "TradeConnect/1.0",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8", errors="ignore"))


def _load_live_ais(force_refresh=False):
    now = time.time()
    if not force_refresh and _AIS_CACHE["vessels"] and (now - _AIS_CACHE["ts"] < AIS_CACHE_TTL):
        return _AIS_CACHE["vessels"], True

    with ThreadPoolExecutor(max_workers=2) as pool:
        loc_fut = pool.submit(_fetch_digitraffic_json, "https://meri.digitraffic.fi/api/ais/v1/locations")
        ves_fut = pool.submit(_fetch_digitraffic_json, "https://meri.digitraffic.fi/api/ais/v1/vessels")
        locs_data = loc_fut.result()
        vessels_meta = ves_fut.result()

    meta_by_mmsi = {}
    for v in vessels_meta:
        mmsi = v.get("mmsi")
        if mmsi:
            meta_by_mmsi[int(mmsi)] = v

    joined = []
    for feat in locs_data.get("features", []):
        props = feat.get("properties", {})
        coords = feat.get("geometry", {}).get("coordinates", [])
        if len(coords) < 2:
            continue
        mmsi = props.get("mmsi")
        if not mmsi:
            continue
        mmsi_int = int(mmsi)
        meta = meta_by_mmsi.get(mmsi_int, {})
        name = (meta.get("name") or "").strip() or f"MMSI {mmsi_int}"
        ship_type = meta.get("shipType")
        nav_stat = props.get("navStat", 15)
        sog = props.get("sog")
        if sog is not None and sog >= 102.0:
            sog = None

        ts_ms = props.get("timestampExternal")
        last_seen = (
            datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()
            if ts_ms
            else datetime.now(timezone.utc).isoformat()
        )

        joined.append({
            "mmsi": str(mmsi_int),
            "imo": str(meta.get("imo") or "") if meta.get("imo") else "",
            "name": name,
            "callSign": (meta.get("callSign") or "").strip(),
            "destination": (meta.get("destination") or "").strip() or "N/A",
            "shipTypeCode": ship_type,
            "shipType": _ship_type_label(ship_type),
            "isCargo": _is_export_vessel(ship_type),
            "draught": round(meta.get("draught", 0) / 10.0, 1) if meta.get("draught") else None,
            "lon": round(float(coords[0]), 5),
            "lat": round(float(coords[1]), 5),
            "sog": round(float(sog), 1) if sog is not None else 0.0,
            "cog": round(float(props.get("cog", 0)), 1),
            "heading": props.get("heading") if props.get("heading") not in (None, 511) else None,
            "navStatCode": nav_stat,
            "navStatus": NAV_STATUS_MAP.get(nav_stat, "Active"),
            "lastSeen": last_seen,
        })

    # Prioritize named cargo vessels that are underway first
    joined.sort(key=lambda x: (not x["isCargo"], x["sog"] == 0, x["name"].startswith("MMSI ")))
    _AIS_CACHE["vessels"] = joined
    _AIS_CACHE["ts"] = now
    return joined, False


def get_ais_vessels(query="", vessel_filter="cargo", underway_only=False, limit=60, force_refresh=False):
    """Return live AIS vessels filtered by search query, cargo/all, and underway status."""
    try:
        all_vessels, cached = _load_live_ais(force_refresh=force_refresh)
    except Exception as exc:
        return {
            "success": False,
            "message": f"Unable to reach live AIS feed: {exc}",
            "vessels": [],
            "totalAvailable": 0,
        }

    q = (query or "").strip().lower()
    filtered = []
    for v in all_vessels:
        if vessel_filter == "cargo" and not v["isCargo"]:
            continue
        if underway_only and v["sog"] <= 0.5:
            continue
        if q:
            hay = f"{v['name']} {v['mmsi']} {v['imo']} {v['callSign']} {v['destination']}".lower()
            if q not in hay:
                continue
        filtered.append(v)

    return {
        "success": True,
        "cached": cached,
        "source": "Fintraffic Digitraffic Marine AIS API (Live)",
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "totalAvailable": len(all_vessels),
        "totalMatched": len(filtered),
        "vessels": filtered[:max(1, min(int(limit), 150))],
    }
