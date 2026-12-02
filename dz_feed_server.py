#!/usr/bin/env python3
"""
Skydiving Dashboard - Local JSON Feed Server (REV)

What this server provides (stable API for dashboard.html):
  GET  /status.json
  GET  /dzs.json
  GET  /config.json
  GET  /snapshot.json
  POST /set_dz         {"code": "<dz_code>"}
  GET  /profiles.json
  POST /set_profile    {"profile_id": "<id>"}
  POST /save_profile   {"profile_id": "<id>", "name": "...", "limits": {...}}
  POST /delete_profile {"profile_id": "<id>"}  (refuses to delete built-ins)

Design rules enforced:
- No runtime geocoding; DZ metadata must be curated.
- If required live data is missing/stale, dashboard should show it and default NO-GO.
- Winds aloft come from Open-Meteo by coordinates (airport lat/lon).

This file is intentionally "boring": stable endpoints, defensive parsing, explicit error payloads.

Run:
  python dz_feed_server_REV.py --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Fallback version used when version.json is not present (standalone / Pi mode).
# This is the ONLY version string in this file — do not add others.
__version__ = "1.2.0"

BASE_DIR = Path(__file__).resolve().parent

# Prefer ./config/ but fall back to BASE_DIR if running from a flat folder.
CONFIG_DIR = BASE_DIR / "config"
if not CONFIG_DIR.exists():
    CONFIG_DIR = BASE_DIR

def _select_dz_profiles_path(config_dir: Path, base_dir: Path) -> Path:
    """Find dz_profiles.json in the most likely locations.

    Priority:
      1) <project>/config/dz_profiles.json
      2) <project>/dz_profiles.json
      3) <project>/config/dz_profiles.json (even if config_dir==base_dir)

    This prevents the "empty list" situation when the file is simply in a different folder.
    """
    candidates = [
        config_dir / "dz_profiles.json",
        base_dir / "dz_profiles.json",
        (base_dir / "config") / "dz_profiles.json",
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return p
    # Default (so error messages are deterministic)
    return config_dir / "dz_profiles.json"

DZ_PROFILES_PATH = _select_dz_profiles_path(CONFIG_DIR, BASE_DIR)
ACTIVE_DZ_PATH = CONFIG_DIR / "active_dz.json"
JUMP_PROFILES_PATH = CONFIG_DIR / "jump_profiles.json"
MANUAL_OVERRIDES_PATH = CONFIG_DIR / "manual_overrides.json"

DEFAULT_LIMITS = {
    "max_surface_wind_kt": 19,
    "max_gust_spread_kt": 10,
    "max_gust_kt": 20,
    "min_visibility_sm": 3,
    "min_ceiling_ft_agl": 3500,
    "max_density_altitude_ft": 6000,
    "max_aloft_14k_kt": 34,
    "min_temp_f": 68,
    "max_temp_f": 120,
    "planned_exit_altitude_msl_ft": 13500,
    "deployment_altitude_agl_ft": 4000,
    }


BUILTIN_JUMP_PROFILES = {
    "student": {
        "name": "Student",
        "limits": {
            "max_surface_wind_kt": 14,
            "max_gust_kt": 14,
            "min_visibility_sm": 3,
            "min_ceiling_ft_agl": 6000,
            "max_density_altitude_ft": 4000,
            "min_temp_f": 68,
            "max_temp_f": 120,
            "max_gust_spread_kt": 6,
            "max_aloft_14k_kt": 22,
            "planned_exit_altitude_msl_ft": 13500,
            "deployment_altitude_agl_ft": 6000,
        },
    },
    "a_license": {
        "name": "A-B License",
        "limits": {
            "max_surface_wind_kt": 19,
            "max_gust_kt": 20,
            "min_visibility_sm": 5,
            "min_ceiling_ft_agl": 4000,
            "max_density_altitude_ft": 6000,
            "min_temp_f": 30,
            "max_temp_f": 95,
            "max_gust_spread_kt": 10,
            "max_aloft_14k_kt": 34,
            "planned_exit_altitude_msl_ft": 13500,
            "deployment_altitude_agl_ft": 4000,
        },
    },
    "experienced": {
        "name": "Experienced",
        "limits": {
            "max_surface_wind_kt": 25,
            "max_gust_kt": 34,
            "min_visibility_sm": 5,
            "min_ceiling_ft_agl": 4000,
            "max_density_altitude_ft": 8000,
            "min_temp_f": 68,
            "max_temp_f": 120,
            "max_gust_spread_kt": 12,
            "max_aloft_14k_kt": 80,
            "planned_exit_altitude_msl_ft": 13500,
            "deployment_altitude_agl_ft": 3000,
        },
    },
}


def c_to_f(c: Optional[float]) -> Optional[int]:
    """Celsius → Fahrenheit (rounded int)."""
    if c is None:
        return None
    try:
        return int(round((float(c) * 9.0 / 5.0) + 32.0))
    except Exception:
        return None


def _safe_read_json(path: Path, default: Any) -> Any:
    try:
        if not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _safe_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _http_get_text(url: str, timeout: float = 12.0, headers: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = int(getattr(r, "status", 200))
            body = r.read().decode("utf-8", errors="replace")
            return status, body
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(e.code), body
    except Exception:
        return 0, ""


def _http_get_json(url: str, timeout: float = 12.0, headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
    if params:
        parsed = urllib.parse.urlparse(url)
        query_params = urllib.parse.parse_qs(parsed.query)
        query_params.update({k: [str(v)] for k, v in params.items()})
        new_query = urllib.parse.urlencode(query_params, doseq=True)
        url = urllib.parse.urlunparse((
            parsed.scheme, parsed.netloc, parsed.path,
            parsed.params, new_query, parsed.fragment
        ))
    status, txt = _http_get_text(url, timeout=timeout, headers=headers)
    if status != 200:
        return status, None
    try:
        return status, json.loads(txt)
    except Exception:
        return status, None


def _to_float(x: Any) -> Optional[float]:
    try:
        if x is None:
            return None
        return float(x)
    except Exception:
        return None


def build_radar_image_url(station: str, state: str = "") -> str:
    """Return a radar loop image URL.

    If a per-site NEXRAD station is provided, we use it. If coverage is a problem (common in far-north
    New England), we fall back to an NWS regional mosaic loop based on state.
    """
    st = (station or "").strip().upper()
    if st:
        return f"https://radar.weather.gov/ridge/standard/{urllib.parse.quote(st)}_loop.gif"

    region_by_state = {
        # NWS RIDGE regional mosaics
        "ME": "northeast", "NH": "northeast", "VT": "northeast", "MA": "northeast", "RI": "northeast", "CT": "northeast",
        "NY": "northeast", "NJ": "northeast", "PA": "northeast",
        "FL": "southeast", "GA": "southeast", "AL": "southeast", "MS": "southeast", "SC": "southeast", "NC": "southeast", "TN": "southeast",
        "IL": "central", "IN": "central", "OH": "central", "MI": "central", "WI": "central", "MN": "central", "IA": "central", "MO": "central",
        "TX": "southcentral", "OK": "southcentral", "AR": "southcentral", "LA": "southcentral",
        "CA": "pacnorthwest",
    }
    region = region_by_state.get((state or "").strip().upper(), "")
    if region:
        return f"https://radar.weather.gov/ridge/standard/{region}_loop.gif"
    return ""


def build_windy_iframe_src(lat: float, lon: float, zoom: int = 10) -> str:
    params = {
        "lat": f"{lat:.5f}",
        "lon": f"{lon:.5f}",
        "zoom": str(zoom),
        "level": "surface",
        "overlay": "wind",
        "product": "ecmwf",
    }
    return "https://embed.windy.com/embed2.html?" + urllib.parse.urlencode(params)


def fetch_metar_from_aviationweather(icao: str) -> Dict[str, Any]:
    """
    Fetch METAR in a way that does NOT get browser-style 403s.

    Strategy (most reliable first):
      1) NWS TGFTP station text file (public, simple, rarely blocked)
         https://tgftp.nws.noaa.gov/data/observations/metar/stations/KAAA.TXT
      2) AviationWeather ADDS dataserver XML (structured)
         https://(www.)aviationweather.gov/adds/dataserver_current/httpparam

    Output fields are stable for the dashboard:
      ok, station, raw, obs_time_iso, wind_dir_deg, wind_speed_kt, wind_gust_kt,
      temp_c, dewpoint_c, temp_f, dewpoint_f, altim_in_hg, error
    """
    import xml.etree.ElementTree as ET

    icao = (icao or "").strip().upper()
    out: Dict[str, Any] = {
        "source": None,
        "ok": False,
        "station": icao,
        "raw": None,
        "obs_time": None,          # ISO if available
        "fetched_unix": int(time.time()),
        "wind_dir_deg": None,
        "wind_speed_kt": None,
        "wind_gust_kt": None,
        "temp_c": None,
        "dewpoint_c": None,
        "temp_f": None,
        "dewpoint_f": None,
        "altim_in_hg": None,
        "visibility_sm": None,
        "cloud_layers": [],
        "ceiling_ft_agl": None,
        "cloud_summary": None,
        "present_weather": [],
        "weather_summary": None,
        "thunderstorm": False,
        "hazardous_weather": False,
        "error": None,
    }
    if not icao:
        out["error"] = "missing ICAO"
        return out

    def _augment_metar_fields_from_raw(raw_text: Optional[str]) -> None:
        raw_text = (raw_text or "").strip()
        if not raw_text:
            return
        tokens = raw_text.split()
        vis = None
        cloud_layers = []
        ceiling = None
        summary = None
        wx_tokens = []
        thunderstorm = False
        hazardous_weather = False

        wx_re = re.compile(r"^(?:\+|-|VC)?(?:MI|PR|BC|DR|BL|SH|TS|FZ)?(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)+$")

        for i, t in enumerate(tokens):
            if t == "RMK":
                break

            if t in ("CLR", "SKC", "NSC", "NCD"):
                summary = "Clear"
                continue

            if t == "CAVOK":
                vis = 10.0
                summary = "Clear"
                continue

            if t.endswith("SM"):
                if i >= 1 and re.fullmatch(r"\d+", tokens[i - 1]) and re.fullmatch(r"\d+/\d+SM", t):
                    try:
                        whole = float(tokens[i - 1])
                        num, den = t[:-2].split("/")
                        vis = whole + (float(num) / float(den))
                    except Exception:
                        pass
                    continue
                mm = re.fullmatch(r"(\d+)(SM)", t)
                if mm:
                    try:
                        vis = float(mm.group(1))
                    except Exception:
                        pass
                    continue
                mm = re.fullmatch(r"(\d+)/(\d+)SM", t)
                if mm:
                    try:
                        vis = float(mm.group(1)) / float(mm.group(2))
                    except Exception:
                        pass
                    continue

            mm = re.fullmatch(r"VV(\d{3})", t)
            if mm:
                base_ft = int(mm.group(1)) * 100
                cloud_layers.append({"cover": "VV", "base_ft_agl": base_ft, "convective": False})
                ceiling = base_ft if ceiling is None else min(ceiling, base_ft)
                continue

            mm = re.fullmatch(r"(FEW|SCT|BKN|OVC)(\d{3})(CB|TCU)?", t)
            if mm:
                cover = mm.group(1)
                base_ft = int(mm.group(2)) * 100
                suffix = mm.group(3)
                convective = suffix in ("CB", "TCU")
                cloud_layers.append({"cover": cover, "base_ft_agl": base_ft, "convective": convective, "suffix": suffix})
                if cover in ("BKN", "OVC"):
                    ceiling = base_ft if ceiling is None else min(ceiling, base_ft)
                if convective:
                    thunderstorm = True
                    hazardous_weather = True
                continue

            if wx_re.fullmatch(t):
                wx_tokens.append(t)
                if "TS" in t or "SQ" in t or "FC" in t or "DS" in t or "SS" in t or "GR" in t or "GS" in t:
                    hazardous_weather = True
                if "TS" in t:
                    thunderstorm = True
                    hazardous_weather = True
                continue

        if vis is not None:
            out["visibility_sm"] = vis
        if cloud_layers:
            out["cloud_layers"] = cloud_layers
        if ceiling is not None:
            out["ceiling_ft_agl"] = ceiling
        if summary is None:
            if cloud_layers:
                parts = []
                for layer in cloud_layers:
                    c = layer.get("cover") or ""
                    b = layer.get("base_ft_agl")
                    suffix = layer.get("suffix")
                    parts.append(" ".join([x for x in [c, f"{b} ft" if b is not None else None, suffix] if x]))
                summary = ", ".join(parts)
            elif raw_text:
                summary = "Clear"
        if summary is not None:
            out["cloud_summary"] = summary
        out["present_weather"] = wx_tokens
        out["weather_summary"] = ", ".join(wx_tokens) if wx_tokens else None
        out["thunderstorm"] = thunderstorm
        out["hazardous_weather"] = hazardous_weather

    # ---- (1) TGFTP plain text ----
    # Format:
    #   line1: YYYY/MM/DD HH:MM
    #   line2: METAR ...
    tgftp_url = f"https://tgftp.nws.noaa.gov/data/observations/metar/stations/{urllib.parse.quote(icao)}.TXT"
    status, txt = _http_get_text(
        tgftp_url,
        timeout=10.0,
        headers={
            "User-Agent": "SkydivingDashboard/1.0",
            "Accept": "text/plain,*/*",
        },
    )
    if status == 200 and txt:
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        if len(lines) >= 2:
            ts = lines[0]
            raw = lines[1]
            out["source"] = "tgftp.nws.noaa.gov"
            out["raw"] = raw
            # Parse timestamp line "YYYY/MM/DD HH:MM" as UTC (NWS serves UTC)
            try:
                dt = _dt.datetime.strptime(ts, "%Y/%m/%d %H:%M").replace(tzinfo=_dt.timezone.utc)
                out["obs_time"] = dt.isoformat().replace("+00:00", "Z")
            except Exception:
                out["obs_time"] = None

            # Lightweight METAR parsing for wind/temp/dew/altim (same logic as before).
            tokens = raw.split()
            wind_dir = wind_spd = wind_gust = None
            temp_c = dew_c = altim = None

            # Wind token: 18012G18KT or 00000KT or VRB05KT
            for t in tokens:
                if t.endswith("KT") and (len(t) >= 5):
                    mm = re.fullmatch(r"(VRB|\d{3})(\d{2,3})(G(\d{2,3}))?KT", t)
                    if mm:
                        wd = mm.group(1)
                        wind_dir = None if wd == "VRB" else int(wd)
                        wind_spd = int(mm.group(2))
                        wind_gust = int(mm.group(4)) if mm.group(4) else None
                        break

            # Temp/dew token: 18/12 or M02/M05
            for t in tokens:
                mm = re.fullmatch(r"(M?\d{2})/(M?\d{2})", t)
                if mm:
                    def _parse_td(s: str) -> int:
                        return -int(s[1:]) if s.startswith("M") else int(s)
                    temp_c = _parse_td(mm.group(1))
                    dew_c = _parse_td(mm.group(2))
                    break

            # Altimeter: A2992
            for t in tokens:
                mm = re.fullmatch(r"A(\d{4})", t)
                if mm:
                    altim = round(int(mm.group(1)) / 100.0, 2)
                    break

            out.update({
                "wind_dir_deg": wind_dir,
                "wind_speed_kt": wind_spd,
                "wind_gust_kt": wind_gust,
                "temp_c": temp_c,
                "dewpoint_c": dew_c,
                "altim_in_hg": altim,
            })
            out["temp_f"] = c_to_f(out["temp_c"])
            out["dewpoint_f"] = c_to_f(out["dewpoint_c"])
            _augment_metar_fields_from_raw(out.get("raw"))

            # Consider OK if we at least got a raw METAR.
            out["ok"] = True
            return out

    # ---- (2) ADDS XML fallback ----
    params = {
        "dataSource": "metars",
        "requestType": "retrieve",
        "format": "xml",
        "stationString": icao,
        "hoursBeforeNow": "2",
        "mostRecentForEachStation": "true",
    }

    # Try both hostnames; some networks/proxies behave differently.
    adds_urls = [
        "https://aviationweather.gov/adds/dataserver_current/httpparam?" + urllib.parse.urlencode(params),
        "https://www.aviationweather.gov/adds/dataserver_current/httpparam?" + urllib.parse.urlencode(params),
    ]

    last_status = 0
    last_body = ""
    for url in adds_urls:
        status, body = _http_get_text(
            url,
            timeout=12.0,
            headers={
                "User-Agent": "SkydivingDashboard/1.0",
                "Accept": "application/xml,text/xml,*/*",
            },
        )
        last_status, last_body = status, body
        if status == 200 and body:
            try:
                root = ET.fromstring(body)
            except Exception:
                continue

            metar_el = None
            data_el = root.find(".//data")
            if data_el is not None:
                metar_el = data_el.find("METAR")
            if metar_el is None:
                continue

            def _get_text(tag: str) -> Optional[str]:
                el = metar_el.find(tag)
                if el is None or el.text is None:
                    return None
                return el.text.strip()

            out["source"] = "aviationweather.gov/adds"
            out["raw"] = _get_text("raw_text")
            out["obs_time"] = _get_text("observation_time")
            out["wind_dir_deg"] = _to_float(_get_text("wind_dir_degrees"))
            out["wind_speed_kt"] = _to_float(_get_text("wind_speed_kt"))
            out["wind_gust_kt"] = _to_float(_get_text("wind_gust_kt"))
            out["temp_c"] = _to_float(_get_text("temp_c"))
            out["dewpoint_c"] = _to_float(_get_text("dewpoint_c"))
            out["altim_in_hg"] = _to_float(_get_text("altim_in_hg"))
            out["temp_f"] = c_to_f(out["temp_c"])
            out["dewpoint_f"] = c_to_f(out["dewpoint_c"])
            _augment_metar_fields_from_raw(out.get("raw"))

            # OK if we got an obs time and at least one numeric field.
            if out["obs_time"] and (out["wind_speed_kt"] is not None or out["temp_c"] is not None or out["altim_in_hg"] is not None):
                out["ok"] = True
                return out

            out["error"] = "metar missing expected fields"
            return out

    out["error"] = f"metar fetch failed (HTTP {last_status})"
    return out

    params = {
        "dataSource": "metars",
        "requestType": "retrieve",
        "format": "xml",
        "stationString": icao,
        # give us a little buffer; many stations are 55–60 min cadence
        "hoursBeforeNow": "2",
        "mostRecentForEachStation": "true",
    }
    url = "https://aviationweather.gov/adds/dataserver_current/httpparam?" + urllib.parse.urlencode(params)

    status, txt = _http_get_text(url, timeout=12.0, headers={"User-Agent": "SkydivingDashboard/1.0"})
    if status != 200 or not txt:
        out["error"] = f"metar fetch failed (HTTP {status})"
        return out

    try:
        root = ET.fromstring(txt)
    except Exception:
        out["error"] = "metar parse failed (bad XML)"
        return out

    # ADDS structure: <data><METAR>...</METAR></data>
    metar_el = None
    data_el = root.find(".//data")
    if data_el is not None:
        metar_el = data_el.find("METAR")
    if metar_el is None:
        out["error"] = "no METAR in response"
        return out

    def _get_text(tag: str) -> Optional[str]:
        el = metar_el.find(tag)
        if el is None or el.text is None:
            return None
        return el.text.strip()

    raw = _get_text("raw_text")
    if raw:
        out["raw"] = raw

    out["obs_time"] = _get_text("observation_time")

    # Numeric fields
    out["wind_dir_deg"] = _to_float(_get_text("wind_dir_degrees"))
    out["wind_speed_kt"] = _to_float(_get_text("wind_speed_kt"))
    out["wind_gust_kt"] = _to_float(_get_text("wind_gust_kt"))
    out["temp_c"] = _to_float(_get_text("temp_c"))
    out["dewpoint_c"] = _to_float(_get_text("dewpoint_c"))
    out["altim_in_hg"] = _to_float(_get_text("altim_in_hg"))

    out["temp_f"] = c_to_f(out["temp_c"])
    out["dewpoint_f"] = c_to_f(out["dewpoint_c"])

    # Treat as OK if we got an obs time and at least one wind/temp/alt field.
    if out["obs_time"] and (out["wind_speed_kt"] is not None or out["temp_c"] is not None or out["altim_in_hg"] is not None):
        out["ok"] = True
        return out

    out["error"] = "metar missing expected fields"
    return out

    # Use the dataserver with XML? We'll keep it super simple: plain text endpoint.
    # Note: If a network blocks NOAA, this will fail visibly (by design).
    url = "https://aviationweather.gov/metar/data?ids=" + urllib.parse.quote(icao) + "&format=raw&date=0&hours=0"
    status, txt = _http_get_text(url, timeout=12.0, headers={"User-Agent": "SkydivingDashboard/1.0"})
    if status != 200 or not txt:
        out["error"] = f"metar fetch failed (HTTP {status})"
        return out

    # AviationWeather returns HTML; METAR appears in <code> or in pre blocks.
    raw = None
    for pat in [r"<code>(.*?)</code>", r"<pre[^>]*>(.*?)</pre>"]:
        m = re.search(pat, txt, re.DOTALL | re.IGNORECASE)
        if m:
            raw = m.group(1)
            break
    if raw:
        raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        out["error"] = "metar not found in response"
        return out

    # Very lightweight METAR parsing for: wind dir/speed/gust, temp/dew, altimeter, obs time token.
    # This is not a full METAR parser; we keep failure modes explicit.
    tokens = raw.split()
    wind_dir = wind_spd = wind_gust = None
    temp_c = dew_c = altim = None
    obs_time = None

    # Obs time token like 271651Z
    for t in tokens:
        if re.fullmatch(r"\d{6}Z", t):
            obs_time = t
            break

    # Wind token: 18012G18KT or 00000KT or VRB05KT
    for t in tokens:
        if t.endswith("KT") and (len(t) >= 5):
            m = re.fullmatch(r"(VRB|\d{3})(\d{2,3})(G(\d{2,3}))?KT", t)
            if m:
                wd = m.group(1)
                wind_dir = None if wd == "VRB" else int(wd)
                wind_spd = int(m.group(2))
                wind_gust = int(m.group(4)) if m.group(4) else None
                break

    # Temp/dew token: 18/12 or M02/M05
    for t in tokens:
        m = re.fullmatch(r"(M?\d{2})/(M?\d{2})", t)
        if m:
            def _parse_td(s: str) -> int:
                return -int(s[1:]) if s.startswith("M") else int(s)
            temp_c = _parse_td(m.group(1))
            dew_c = _parse_td(m.group(2))
            break

    # Altimeter: A2992
    for t in tokens:
        m = re.fullmatch(r"A(\d{4})", t)
        if m:
            altim = round(int(m.group(1)) / 100.0, 2)
            break

    out.update({
        "ok": True,
        "raw": raw,
        "wind_dir_deg": wind_dir,
        "wind_speed_kt": wind_spd,
        "wind_gust_kt": wind_gust,
        "temp_c": temp_c,
        "temp_f": c_to_f(temp_c) if temp_c is not None else None,
        "dewpoint_c": dew_c,
        "dewpoint_f": c_to_f(dew_c) if dew_c is not None else None,
        "altim_in_hg": altim,
        "obs_time": obs_time,
        "fetched_unix": int(time.time()),
    })
    return out


# ---- Open-Meteo winds aloft (component interpolation) ----

def _dirspd_to_uv(dir_deg: float, spd_kt: float) -> Tuple[float, float]:
    # Meteorological direction: direction FROM which wind blows.
    # Convert to u/v (east/north) components (knots).
    # u = -spd * sin(dir), v = -spd * cos(dir)
    ang = math.radians(dir_deg % 360.0)
    u = -spd_kt * math.sin(ang)
    v = -spd_kt * math.cos(ang)
    return u, v


def _uv_to_dirspd(u: float, v: float) -> Tuple[float, float]:
    # Invert above. Return (dir_deg_from, spd)
    spd = math.hypot(u, v)
    if spd <= 1e-9:
        return 0.0, 0.0
    # dir = atan2(-u, -v)
    ang = math.degrees(math.atan2(-u, -v)) % 360.0
    return ang, spd


def fetch_open_meteo_aloft(lat: float, lon: float, field_elevation_ft: float = 0.0) -> Dict[str, Any]:
    """
    Winds/temps 0..15000 ft AGL each 1000 ft.

    We use Open-Meteo pressure-level data with geopotential heights so the altitude mapping
    isn't a hand-wavy "pressure_to_m" guess. We interpolate u/v and temp vs altitude.
    """
    out: Dict[str, Any] = {"source": "Open-Meteo", "ok": False, "status": 0, "error": None, "valid_time_iso": None, "levels": [], "fetched_unix": int(time.time())}

    try:
        lat = float(lat)
        lon = float(lon)
        field_elevation_ft = float(field_elevation_ft)
        if not all(math.isfinite(x) for x in (lat, lon, field_elevation_ft)):
            raise ValueError("non-finite coordinates or elevation")
    except Exception:
        out["error"] = "invalid lat/lon or field elevation"
        return out

    pressure_levels = [1000, 975, 950, 925, 900, 875, 850, 825, 800, 775, 750, 725, 700, 650, 600, 500, 400]
    base_url = "https://api.open-meteo.com/v1/forecast"
    now_utc = _dt.datetime.now(_dt.timezone.utc)

    # Ask for geopotential height and T at pressure levels + 10m winds and 2m temp as surface anchor.
    hourly_fields = ["wind_speed_10m", "wind_direction_10m", "temperature_2m"]
    for p in pressure_levels:
        hourly_fields += [
            f"geopotential_height_{p}hPa",
            f"wind_speed_{p}hPa",
            f"wind_direction_{p}hPa",
            f"temperature_{p}hPa",
        ]

    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": ",".join(hourly_fields),
        "wind_speed_unit": "kn",
        "temperature_unit": "fahrenheit",
        "timezone": "auto",
        "forecast_days": 1,
    }

    status, data = _http_get_json(base_url, timeout=12.0, headers={"User-Agent": "SkydivingDashboard/1.0"}, params=params)
    out["status"] = int(status)

    if status != 200 or not isinstance(data, dict):
        out["error"] = (f"fetch failed (HTTP {status})" if status != 200 else "invalid Open-Meteo JSON response")
        return out

    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    if not isinstance(times, list) or not times:
        out["error"] = "missing hourly.time"
        return out

    # Pick the "current" hour for the DZ location.
    # We request timezone=auto, so Open-Meteo returns hourly.time in local wall-clock time.
    # If utc_offset_seconds is missing, we derive it from the returned timezone name.
    utc_offset = 0
    tz_name = data.get("timezone")
    try:
        utc_offset = int(data.get("utc_offset_seconds") or 0)
    except Exception:
        utc_offset = 0
    if utc_offset == 0 and isinstance(tz_name, str) and tz_name and tz_name.upper() != "UTC":
        try:
            from zoneinfo import ZoneInfo
            utc_offset = int((_dt.datetime.now(ZoneInfo(tz_name)).utcoffset() or _dt.timedelta()).total_seconds())
        except Exception:
            pass

    now_local = (now_utc + _dt.timedelta(seconds=utc_offset)).replace(tzinfo=None)
    target = now_local.replace(minute=0, second=0, microsecond=0)
    parsed: List[Tuple[int, _dt.datetime]] = []
    for i, t in enumerate(times):
        try:
            dt_local = _dt.datetime.fromisoformat(str(t).replace("Z", ""))
            parsed.append((i, dt_local))
        except Exception:
            continue
    if not parsed:
        out["error"] = "unparseable hourly.time"
        return out

    idx = None
    for i, dt_local in parsed:
        if dt_local == target:
            idx = i
            break

    if idx is None:
        past = [(i, dt) for (i, dt) in parsed if dt <= target]
        if past:
            idx = max(past, key=lambda x: x[1])[0]
        else:
            future = [(i, dt) for (i, dt) in parsed if dt > target]
            idx = min(future, key=lambda x: x[1])[0] if future else parsed[0][0]

    out["valid_time_iso"] = str(times[idx])
    out["timezone"] = data.get("timezone")

    def _series(key: str) -> Optional[List[Any]]:
        v = hourly.get(key)
        return v if isinstance(v, list) else None

    def _temperature(series: Optional[List[Any]]) -> float:
        try:
            return float(series[idx]) if series and idx < len(series) else float("nan")
        except (TypeError, ValueError):
            return float("nan")

    # Surface anchor
    ws10 = _series("wind_speed_10m")
    wd10 = _series("wind_direction_10m")
    t2 = _series("temperature_2m")

    points: List[Tuple[float, float, float, float]] = []  # (ft, u, v, tempF)
    if ws10 and wd10 and idx < len(ws10) and idx < len(wd10):
        try:
            spd = float(ws10[idx])
            direc = float(wd10[idx])
            u, v = _dirspd_to_uv(direc, spd)
            tf = _temperature(t2)
            if all(math.isfinite(x) for x in (spd, direc, u, v)) and spd >= 0:
                # Pressure heights are MSL; anchor the surface at the DZ elevation.
                points.append((field_elevation_ft, u, v, tf))
        except Exception:
            pass

    # Pressure-level points (use geopotential heights to map to ft)
    for p in pressure_levels:
        z = _series(f"geopotential_height_{p}hPa")
        ws = _series(f"wind_speed_{p}hPa")
        wd = _series(f"wind_direction_{p}hPa")
        tp = _series(f"temperature_{p}hPa")
        if not (z and ws and wd and idx < len(z) and idx < len(ws) and idx < len(wd)):
            continue
        try:
            z_m = float(z[idx])
            ft = z_m * 3.28084
            spd = float(ws[idx])
            direc = float(wd[idx])
            u, v = _dirspd_to_uv(direc, spd)
            tf = _temperature(tp)
            # Ignore model pressure levels below the actual DZ and invalid winds.
            if ft > field_elevation_ft and spd >= 0 and all(math.isfinite(x) for x in (ft, spd, direc, u, v)):
                points.append((ft, u, v, tf))
        except Exception:
            continue

    if len(points) < 2:
        out["error"] = "no aloft profile returned (blocked or missing data)"
        return out

    points.sort(key=lambda r: r[0])
    # Do not invent winds by extending the highest available pressure level.
    if points[0][0] > field_elevation_ft or points[-1][0] < field_elevation_ft + 15000:
        out["error"] = "incomplete aloft altitude coverage (0–15000 ft AGL)"
        return out

    def _interp(ft_target: float) -> Tuple[float, float, float]:
        # linear interpolate u,v,tempF vs ft
        if ft_target <= points[0][0]:
            return points[0][1], points[0][2], points[0][3]
        if ft_target >= points[-1][0]:
            return points[-1][1], points[-1][2], points[-1][3]
        lo = points[0]
        hi = points[-1]
        for i in range(1, len(points)):
            if points[i][0] >= ft_target:
                lo = points[i - 1]
                hi = points[i]
                break
        ft0, u0, v0, t0 = lo
        ft1, u1, v1, t1 = hi
        if ft1 == ft0:
            return u0, v0, t0
        t = (ft_target - ft0) / (ft1 - ft0)
        u = u0 + t * (u1 - u0)
        v = v0 + t * (v1 - v0)
        tf = t0 + t * (t1 - t0) if (t0 == t0 and t1 == t1) else float("nan")
        return u, v, tf

    levels = []
    for ft_agl in range(0, 15001, 1000):
        ft_msl = ft_agl + field_elevation_ft
        u, v, tf = _interp(ft_msl)
        d, s = _uv_to_dirspd(u, v)
        temp_f = None
        if math.isfinite(tf):
            temp_f = round(tf, 1)
        levels.append({
            "level_ft": int(ft_agl),   # AGL — what matters for jump planning
            "level_ft_msl": int(round(ft_msl)),  # MSL — for reference
            "dir_deg": int(round(d)) % 360,
            "speed_kt": float(round(s, 1)),
            "temp_f": temp_f,
        })

    out["ok"] = True
    out["levels"] = levels
    return out


def _profile_is_complete(p: Dict[str, Any]) -> Tuple[bool, List[str]]:
    missing = []
    if not (p.get("icao") and isinstance(p.get("icao"), str) and p.get("icao").strip()):
        missing.append("icao")
    if p.get("lat") is None or p.get("lon") is None:
        missing.append("lat/lon")
    return (len(missing) == 0), missing


def _load_jump_profiles() -> Dict[str, Any]:
    user = _safe_read_json(JUMP_PROFILES_PATH, default={})
    if not isinstance(user, dict):
        user = {}
    # built-ins first; user can override by id if they really want to
    out = dict(BUILTIN_JUMP_PROFILES)
    for k, v in user.items():
        if isinstance(v, dict):
            out[k] = v
    return out


def _load_app_version() -> str:
    """Read the version string from version.json written by main.js (Electron).
    Falls back to dz_feed_server.py's own __version__ if running standalone."""
    candidates = [
        BASE_DIR / "version.json",           # Electron runtime dir (Windows/Mac)
        BASE_DIR / ".." / "version.json",    # One level up (dev layout)
    ]
    for p in candidates:
        try:
            data = json.loads(p.resolve().read_text(encoding="utf-8"))
            v = data.get("version", "").strip()
            if v:
                return v
        except Exception:
            pass
    return __version__


def _ensure_files() -> None:
    # Ensure minimum files exist so first run doesn't explode.
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not ACTIVE_DZ_PATH.exists():
        _safe_write_json(ACTIVE_DZ_PATH, {"active_code": ""})
    if not JUMP_PROFILES_PATH.exists():
        _safe_write_json(JUMP_PROFILES_PATH, {})

@dataclass
class Store:
    profiles: Dict[str, Dict[str, Any]]
    active: Dict[str, Any]

    @property
    def active_code(self) -> str:
        return (self.active.get("code") or "").strip()

    @property
    def active_profile_id(self) -> str:
        return (self.active.get("active_profile_id") or "a_license").strip() or "a_license"

    def set_active(self, code: str) -> None:
        code = (code or "").strip()
        if not code or code not in self.profiles:
            return
        self.active["code"] = code
        self.active["updated"] = _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")
        _safe_write_json(ACTIVE_DZ_PATH, self.active)

    def set_active_profile(self, profile_id: str) -> None:
        profile_id = (profile_id or "").strip()
        if not profile_id:
            return
        self.active["active_profile_id"] = profile_id
        self.active["updated"] = _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")
        _safe_write_json(ACTIVE_DZ_PATH, self.active)

    def get_limits(self) -> Dict[str, Any]:
        # 1) defaults
        lim = dict(DEFAULT_LIMITS)

        # 2) jump profile limits
        jp = _load_jump_profiles()
        prof = jp.get(self.active_profile_id) if isinstance(jp, dict) else None
        if isinstance(prof, dict) and isinstance(prof.get("limits"), dict):
            lim.update(prof["limits"])

        # 3) per-user overrides in active_dz.json (wins)
        if isinstance(self.active.get("limits_overrides"), dict):
            lim.update(self.active["limits_overrides"])

        return lim


_ensure_files()

STORE = Store(
    profiles=_safe_read_json(DZ_PROFILES_PATH, default={}),
    active=_safe_read_json(ACTIVE_DZ_PATH, default={"code": "", "active_profile_id": "a_license", "limits_overrides": {}}),
)

METAR_TTL_SECONDS = 5 * 60
ALOFT_TTL_SECONDS = 60 * 60
# Three retries after the first attempt; independent of browser polling.
WEATHER_MAX_ATTEMPTS = 4
WEATHER_RETRY_SECONDS = 10
_CACHE_LOCK = threading.Lock()
_METAR_CACHE: Dict[str, Dict[str, Any]] = {}
_ALOFT_CACHE: Dict[str, Dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# CSC Live Weather Client
# Connects to wss://api.skydivecsc.com/graphql via graphql-ws protocol.
# Runs in a daemon thread; latest data is stored in _CSC_LIVE dict.
# Activated only when the active DZ profile has "csc_live": true.
# ---------------------------------------------------------------------------

import base64
import hashlib
import socket
import ssl
import struct

_CSC_LIVE_LOCK = threading.Lock()
_CSC_LIVE: Dict[str, Any] = {
    "connected": False,
    "wind": {},
    "weather": {},
    "astronomy": {},
    "last_updated_unix": None,
}

_CSC_WS_HOST = "api.skydivecsc.com"
_CSC_WS_PATH = "/graphql"
_CSC_WS_PORT = 443

_CSC_SUBSCRIPTIONS = [
    {
        "type": "start",
        "id": "wind",
        "payload": {
            "query": "\nsubscription {\n  wind: windReported {\n    receivedAt\n    speed\n    gustSpeed\n    direction\n    variableDirection\n  }\n}\n",
            "variables": None,
        },
    },
    {
        "type": "start",
        "id": "weather",
        "payload": {
            "query": "\nsubscription {\n  weather: weatherReported {\n    receivedAt\n    metar\n    presentWeather\n    temperature\n    skyCondition {\n      cloudCover\n      altitude\n    }\n  }\n}\n",
            "variables": None,
        },
    },
    {
        "type": "start",
        "id": "astronomy",
        "payload": {
            "query": "\nsubscription {\n  astronomy: astronomyUpdated {\n    civilTwilightStartAt\n    sunriseAt\n    sunsetAt\n    civilTwilightStopAt\n  }\n}\n",
            "variables": None,
        },
    },
]


def _ws_handshake_and_frame(sock: ssl.SSLSocket) -> None:
    """Send HTTP upgrade request and validate 101 response."""
    key_bytes = base64.b64encode(os.urandom(16))
    key = key_bytes.decode("ascii")
    request = (
        f"GET {_CSC_WS_PATH} HTTP/1.1\r\n"
        f"Host: {_CSC_WS_HOST}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "Sec-WebSocket-Protocol: graphql-ws\r\n"
        "Origin: https://wx.skydivecsc.com\r\n"
        "\r\n"
    )
    sock.sendall(request.encode("utf-8"))
    # Read until end of HTTP headers
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Connection closed during WS handshake")
        buf += chunk
    if b"101" not in buf.split(b"\r\n")[0]:
        raise ConnectionError(f"WS upgrade failed: {buf[:200]}")


def _ws_send_text(sock: ssl.SSLSocket, text: str) -> None:
    """Send a masked WebSocket text frame."""
    payload = text.encode("utf-8")
    length = len(payload)
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    header = bytearray([0x81])  # FIN + opcode=1 (text)
    if length <= 125:
        header.append(0x80 | length)
    elif length <= 65535:
        header.append(0x80 | 126)
        header += struct.pack(">H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", length)
    header += mask
    sock.sendall(bytes(header) + masked)


def _ws_recv_frame(sock: ssl.SSLSocket) -> Optional[str]:
    """Read one WebSocket frame and return its text payload, or None for non-text/ping."""
    def _recv_exactly(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Connection closed mid-frame")
            buf += chunk
        return buf

    b0, b1 = _recv_exactly(2)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack(">H", _recv_exactly(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _recv_exactly(8))[0]
    mask_key = _recv_exactly(4) if masked else b""
    payload = _recv_exactly(length)
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    if opcode == 0x8:  # close
        raise ConnectionError("Server sent close frame")
    if opcode == 0x9:  # ping — send pong
        return None
    if opcode in (0x1, 0x0):  # text or continuation
        return payload.decode("utf-8", errors="replace")
    return None


def _csc_live_loop() -> None:
    """Background thread: maintain WS connection and update _CSC_LIVE."""
    retry_delay = 5.0
    while True:
        sock = None
        try:
            raw = socket.create_connection((_CSC_WS_HOST, _CSC_WS_PORT), timeout=15)
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=_CSC_WS_HOST)
            sock.settimeout(60.0)
            _ws_handshake_and_frame(sock)
            # Send connection_init then all subscriptions
            _ws_send_text(sock, json.dumps({"type": "connection_init", "payload": {}}))
            for sub in _CSC_SUBSCRIPTIONS:
                _ws_send_text(sock, json.dumps(sub))
            retry_delay = 5.0  # reset on successful connect
            while True:
                text = _ws_recv_frame(sock)
                if text is None:
                    continue
                try:
                    msg = json.loads(text)
                except Exception:
                    continue
                msg_type = msg.get("type")
                if msg_type == "connection_ack":
                    with _CSC_LIVE_LOCK:
                        _CSC_LIVE["connected"] = True
                elif msg_type == "data":
                    sub_id = msg.get("id")
                    data = (msg.get("payload") or {}).get("data") or {}
                    with _CSC_LIVE_LOCK:
                        if sub_id == "wind" and "wind" in data:
                            _CSC_LIVE["wind"] = data["wind"]
                            _CSC_LIVE["last_updated_unix"] = int(time.time())
                        elif sub_id == "weather" and "weather" in data:
                            _CSC_LIVE["weather"] = data["weather"]
                            _CSC_LIVE["last_updated_unix"] = int(time.time())
                        elif sub_id == "astronomy" and "astronomy" in data:
                            _CSC_LIVE["astronomy"] = data["astronomy"]
        except Exception:
            pass
        finally:
            with _CSC_LIVE_LOCK:
                _CSC_LIVE["connected"] = False
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        time.sleep(retry_delay)
        retry_delay = min(retry_delay * 2, 60.0)


def _start_csc_live_client() -> None:
    t = threading.Thread(target=_csc_live_loop, name="csc-live-ws", daemon=True)
    t.start()


def _get_csc_live_snapshot() -> Dict[str, Any]:
    with _CSC_LIVE_LOCK:
        return {
            "connected": _CSC_LIVE["connected"],
            "wind": dict(_CSC_LIVE["wind"]),
            "weather": dict(_CSC_LIVE["weather"]),
            "astronomy": dict(_CSC_LIVE["astronomy"]),
            "last_updated_unix": _CSC_LIVE["last_updated_unix"],
        }


def _cache_is_fresh(entry: Optional[Dict[str, Any]], ttl_seconds: int) -> bool:
    if not isinstance(entry, dict):
        return False
    fetched_unix = entry.get("fetched_unix")
    if fetched_unix is None:
        return False
    try:
        age = time.time() - float(fetched_unix)
    except Exception:
        return False
    return age >= 0 and age < ttl_seconds


def _weather_cache_get(cache: Dict[str, Dict[str, Any]], key: str, ttl: int,
                       fetch, failure: Dict[str, Any], force: bool,
                       cache_only: bool = False, refresh_id: str = "") -> Dict[str, Any]:
    """Start at most one bounded retry cycle per source/key; never block snapshots.

    Polls report pending or exhausted failures without triggering extra requests.
    Each explicit scheduled/manual refresh may start a new cycle.
    """
    with _CACHE_LOCK:
        entry = cache.get(key)
        if entry and entry.get("retry_pending"):
            return dict(entry)
        if entry and refresh_id and entry.get("refresh_id") == refresh_id:
            return dict(entry)
        if entry and not force and _cache_is_fresh(entry, ttl):
            return dict(entry)
        if cache_only:
            return {**failure, "error": "weather missing or stale", "retry_pending": False,
                    "fetched_unix": int(time.time())}
        pending = {**failure, "error": "refresh in progress", "retry_pending": True,
                   "attempt": 1, "max_attempts": WEATHER_MAX_ATTEMPTS,
                   "refresh_id": refresh_id, "fetched_unix": int(time.time())}
        cache[key] = pending

    def run():
        for attempt in range(1, WEATHER_MAX_ATTEMPTS + 1):
            try:
                fresh = fetch()
                if not isinstance(fresh, dict):
                    raise ValueError("invalid weather payload")
            except Exception as exc:
                fresh = {**failure, "error": str(exc)}
            fresh = dict(fresh)
            fresh["fetched_unix"] = int(time.time())
            fresh["attempt"] = attempt
            fresh["max_attempts"] = WEATHER_MAX_ATTEMPTS
            fresh["refresh_id"] = refresh_id
            fresh["retry_pending"] = not fresh.get("ok") and attempt < WEATHER_MAX_ATTEMPTS
            with _CACHE_LOCK:
                cache[key] = fresh
            if fresh.get("ok"):
                return
            print(f"Weather refresh {key}: attempt {attempt}/{WEATHER_MAX_ATTEMPTS}: {fresh.get('error')}", file=sys.stderr, flush=True)
            if fresh["retry_pending"]:
                time.sleep(WEATHER_RETRY_SECONDS)

    try:
        threading.Thread(target=run, name="weather-refresh", daemon=True).start()
    except Exception as exc:
        with _CACHE_LOCK:
            cache[key] = {**failure, "error": str(exc), "retry_pending": False,
                          "fetched_unix": int(time.time()), "refresh_id": refresh_id}
            return dict(cache[key])
    return dict(pending)


def _cached_metar(icao: str, force: bool = False, cache_only: bool = False,
                  refresh_id: str = "") -> Dict[str, Any]:
    key = (icao or "").strip().upper()
    return _weather_cache_get(
        _METAR_CACHE, key, METAR_TTL_SECONDS,
        lambda: fetch_metar_from_aviationweather(key),
        {"ok": False, "station": key, "error": "METAR unavailable"},
        force, cache_only, refresh_id)


def _cached_aloft(lat: Any, lon: Any, field_elevation_ft: float = 0.0, force: bool = False,
                  cache_only: bool = False, refresh_id: str = "") -> Dict[str, Any]:
    try:
        lat, lon, field_elevation_ft = float(lat), float(lon), float(field_elevation_ft)
        if not all(math.isfinite(x) for x in (lat, lon, field_elevation_ft)):
            raise ValueError("non-finite coordinate or elevation")
        # The same coordinates can produce different AGL profiles at different elevations.
        key = f"{lat:.5f},{lon:.5f},{field_elevation_ft:.2f}"
    except Exception:
        return {"ok": False, "source": "Open-Meteo", "error": "invalid lat/lon or field elevation", "levels": [], "fetched_unix": int(time.time())}
    return _weather_cache_get(
        _ALOFT_CACHE, key, ALOFT_TTL_SECONDS,
        lambda: fetch_open_meteo_aloft(lat, lon, field_elevation_ft=field_elevation_ft),
        {"ok": False, "source": "Open-Meteo", "error": "aloft unavailable", "levels": []},
        force, cache_only, refresh_id)


class Handler(BaseHTTPRequestHandler):
    server_version = _load_app_version()  # set once at class definition time

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj: Any) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _send_cors(self) -> None:
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self) -> None:
        self._send(204, b"", content_type="text/plain; charset=utf-8")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)

        # hot-reload config each request (cheap and prevents "restart to see fixes")
        STORE.profiles = _safe_read_json(DZ_PROFILES_PATH, default={})
        STORE.active = _safe_read_json(ACTIVE_DZ_PATH, default={"code": "", "active_profile_id": "a_license", "limits_overrides": {}})


        # Serve the dashboard from the same origin (avoids file:// + CORS issues)
        if path in ("/", "/index.html", "/dashboard", "/dashboard.html"):
            dash_path = (Path(__file__).resolve().parent / "dashboard.html")
            if dash_path.exists():
                body = dash_path.read_bytes()
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            else:
                self._send_json(404, {"ok": False, "error": "dashboard.html not found next to server"})
                return

        # If someone hits an alternate filename directly, serve it if present.
        if path in ("/dashboard_LOCKED.html", "/dashboard_FINAL.html", "/dashboard_FINAL2.html", "/dashboard_LOCKED.html"):
            alt = (Path(__file__).resolve().parent / path.lstrip("/"))
            if alt.exists():
                body = alt.read_bytes()
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

        if path == "/favicon.ico":
            self._send(204, b"", content_type="text/plain; charset=utf-8")
            return

        if path == "/build_info.json":
            self._send_json(200, {
                "ok": True,
                "version": _load_app_version(),
                "productName": "Skydiving Dashboard",
            })
            return

        if path == "/status.json":
            code = STORE.active_code
            prof = STORE.profiles.get(code) if code else None
            self._send_json(200, {
                "ok": True,
                "active_code": code,
                "active_name": (prof or {}).get("name") if isinstance(prof, dict) else None,
                "profiles_loaded": len(STORE.profiles) if isinstance(STORE.profiles, dict) else 0,
                "server_time_unix": int(time.time()),
                "fetched_at": _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00","Z"),
                "config_dir": str(CONFIG_DIR),
                "dz_profiles_path": str(DZ_PROFILES_PATH),
                "dz_profiles_exists": DZ_PROFILES_PATH.exists(),
                "active_dz_path": str(ACTIVE_DZ_PATH),
                "active_dz_exists": ACTIVE_DZ_PATH.exists(),
                "jump_profiles_path": str(JUMP_PROFILES_PATH),
                "jump_profiles_exists": JUMP_PROFILES_PATH.exists(),
                "server_version": getattr(self, "server_version", None),
            })
            return

        if path == "/config.json":
            self._send_json(200, {
                "ok": True,
                "active": STORE.active,
                "limits": STORE.get_limits(),
            })
            return

        if path == "/dzs.json":
            dzs = []
            counts = {"complete": 0, "incomplete": 0}
            for code, p in sorted((STORE.profiles or {}).items(), key=lambda kv: (kv[1].get("name") or kv[0]).lower()):
                if not isinstance(p, dict):
                    continue
                ok, missing = _profile_is_complete(p)
                if ok:
                    counts["complete"] += 1
                else:
                    counts["incomplete"] += 1

                dzs.append({
                    "code": code,
                    "name": p.get("name") or code,
                    "label": p.get("label") or p.get("name") or code,
                    "state": p.get("state") or "",
                    "city": p.get("city") or "",
                    "country": p.get("country") or "",
                    "lat": p.get("lat"),
                    "lon": p.get("lon"),
                    "icao": p.get("icao") or "",
                    "radar": p.get("radar_station") or p.get("radar") or "",
                    "runway_heading_deg": p.get("runway_heading_deg"),
                    "burble_dz_id": p.get("burble_dz_id"),
                    "burble_public_url": p.get("burble_public_url"),
                    "field_elevation_ft": p.get("field_elevation_ft"),
                    "complete": ok,
                    "missing": missing,
                })

            # Important: we include incomplete DZs so users can see the full list,
            # but the UI and snapshot will make the incompleteness explicit and default NO-GO.
            self._send_json(200, {"ok": True, "dzs": dzs, "counts": counts})
            return

        if path == "/profiles.json":
            jp = _load_jump_profiles()
            # Read the user file directly so we know which IDs have been overridden.
            user_profiles = _safe_read_json(JUMP_PROFILES_PATH, default={})
            if not isinstance(user_profiles, dict):
                user_profiles = {}
            items = []
            for pid, obj in sorted(jp.items(), key=lambda kv: kv[0]):
                if not isinstance(obj, dict):
                    continue
                # A profile is only "built-in" if the user has NOT overridden it.
                is_builtin = pid in BUILTIN_JUMP_PROFILES and pid not in user_profiles
                items.append({
                    "profile_id": pid,
                    "name": obj.get("name") or pid,
                    "limits": obj.get("limits") if isinstance(obj.get("limits"), dict) else {},
                    "builtin": is_builtin,
                })
            self._send_json(200, {"ok": True, "active_profile_id": STORE.active_profile_id, "profiles": items})
            return

        if path == "/set_dz":
            code = ""
            if "code" in q and q["code"]:
                code = q["code"][0]
            if code:
                STORE.set_active(code)
            self._send_json(200, {"ok": True, "active_code": STORE.active_code})
            return

        if path == "/snapshot.json":
            code = STORE.active_code
            prof = STORE.profiles.get(code) if code else None
            if not isinstance(prof, dict):
                self._send_json(200, {"ok": False, "error": "No active DZ set (or not found)", "active_code": code})
                return

            dz_ok, dz_missing = _profile_is_complete(prof)

            lat = prof.get("lat")
            lon = prof.get("lon")
            icao = prof.get("icao")
            radar_station = prof.get("radar_station") or prof.get("radar") or ""
            def _bool_param(name: str) -> bool:
                return bool(q.get(name) and str(q[name][0]).strip().lower() in ("1", "true", "yes", "y", "on"))

            force_all   = _bool_param("force")
            force_metar = force_all or _bool_param("force_metar")
            force_aloft = force_all or _bool_param("force_aloft")

            field_elev_ft = float(prof.get("field_elevation_ft") or 0)
            cache_only = _bool_param("cache_only")
            refresh_id = str(q.get("refresh_id", [""])[0])[:100]
            metar = _cached_metar(str(icao or ""), force=force_metar,
                                  cache_only=cache_only or (force_aloft and not force_metar),
                                  refresh_id=refresh_id if force_metar else "")
            aloft = _cached_aloft(lat, lon, field_elevation_ft=field_elev_ft, force=force_aloft,
                                  cache_only=cache_only or (force_metar and not force_aloft),
                                  refresh_id=refresh_id if force_aloft else "") if (dz_ok and lat is not None and lon is not None) else {
                "ok": False, "source": "Open-Meteo", "error": f"incomplete DZ metadata ({', '.join(dz_missing)})", "levels": [], "fetched_unix": int(time.time())
            }

            # If this DZ has a live station feed, overlay its wind/temp onto the metar block.
            csc_live: Optional[Dict[str, Any]] = None
            if prof.get("csc_live"):
                csc_live = _get_csc_live_snapshot()
                live_wind = csc_live.get("wind") or {}
                live_weather = csc_live.get("weather") or {}
                if csc_live.get("connected") or csc_live.get("last_updated_unix"):
                    # Overlay wind fields if present
                    if live_wind.get("speed") is not None:
                        metar["wind_speed_kt"] = live_wind["speed"]
                        metar["source"] = "csc_live+metar"
                    if live_wind.get("gustSpeed") is not None:
                        metar["wind_gust_kt"] = live_wind["gustSpeed"]
                    if live_wind.get("direction") is not None:
                        metar["wind_dir_deg"] = live_wind["direction"]
                    # Overlay temperature if present (already Fahrenheit from CSC)
                    if live_weather.get("temperature") is not None:
                        metar["temp_f"] = live_weather["temperature"]
                        metar["temp_c"] = round((live_weather["temperature"] - 32) * 5 / 9, 1)

            self._send_json(200, {
                "ok": True,
                "server_time_unix": int(time.time()),
                "fetched_at": _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00","Z"),
                "active_code": code,
                "profile": {
                    "code": code,
                    "name": prof.get("name") or code,
                    "label": prof.get("label") or prof.get("name") or code,
                    "icao": icao,
                    "lat": lat,
                    "lon": lon,
                    "runway_heading_deg": prof.get("runway_heading_deg"),
                    "burble_dz_id": prof.get("burble_dz_id"),
                    "burble_public_url": prof.get("burble_public_url"),
                    "radar_station": radar_station,
                    "field_elevation_ft": prof.get("field_elevation_ft"),
                    "metar_note": prof.get("metar_note") or None,
                },
                "dz_metadata_ok": dz_ok,
                "dz_metadata_missing": dz_missing,
                "limits": STORE.get_limits(),
                "active_profile_id": STORE.active_profile_id,
                "metar": metar,
                "aloft": aloft,
                "radar": {
                    "station": radar_station,
                    "image_url": build_radar_image_url(radar_station, prof.get('state','')),
                },
                "windy": {
                    "iframe_src": build_windy_iframe_src(float(lat), float(lon)) if (lat is not None and lon is not None) else ""
                },
                "csc_live": csc_live,
            })
            return

        # Proxy remote manifest pages to work around X-Frame-Options restrictions.
        # Usage: /proxy_manifest?url=<fully encoded remote URL>
        # Example: /proxy_manifest?url=https%3A%2F%2Fdzm.burblesoft.com%2Fjumper_manifest_public%3Fdz_id%3D14331
        if path == "/proxy_manifest":
            # We reuse the parsed query parameters from above.
            remote_url = None
            if "url" in q and q["url"]:
                remote_url = q["url"][0]
            # As a fallback, allow dz_code or dz_id param to construct the URL.
            if not remote_url:
                dz_code = q.get("dz_code", [None])[0]
                dz_id = q.get("dz_id", [None])[0]
                if dz_code:
                    # Look up the code in profiles to find the burble_public_url or id.
                    code = (dz_code or "").strip()
                    prof = STORE.profiles.get(code) if code else None
                    if isinstance(prof, dict):
                        remote_url = prof.get("burble_public_url")
                        # Construct from burble_dz_id if no URL available.
                        if not remote_url and prof.get("burble_dz_id"):
                            remote_url = f"https://dzm.burblesoft.com/jumper_manifest_public?dz_id={prof.get('burble_dz_id')}"
                elif dz_id:
                    # Construct from provided dz_id
                    remote_url = f"https://dzm.burblesoft.com/jumper_manifest_public?dz_id={dz_id}"
            if not remote_url:
                self._send_json(400, {"ok": False, "error": "missing url/dz_code/dz_id for proxy_manifest"})
                return
            # Fetch the remote content and follow redirects/cookies.  We use a cookie
            # jar to allow Burble's session handshake to complete (many pages set a
            # cookie on the first request and redirect to a clean URL).  Using a
            # full-featured opener with a Firefox-like User-Agent mimics a real
            # browser so the remote server returns a complete HTML page.  After
            # retrieving the final page, we inject a <base> tag to ensure all
            # relative links (scripts, CSS, forms) resolve against the original
            # origin, not our proxy.  Without this, relative references will 404
            # because the browser would try to fetch them from our localhost server.
            try:
                import http.cookiejar
                from urllib.parse import urlsplit
                cj = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(cj),
                    urllib.request.HTTPRedirectHandler()
                )
                opener.addheaders = [
                    ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:117.0) Gecko/20100101 Firefox/117.0"),
                    ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
                ]
                resp = opener.open(remote_url, timeout=15.0)
                status = getattr(resp, "status", 200)
                content = resp.read().decode("utf-8", errors="replace")
                # Determine the final URL after redirects (e.g. Burble may redirect
                # /jumper_manifest_public?dz_id=XXX -> /index.php/jumper_manifest_public?dz_id=XXX)
                final_url = resp.geturl() if hasattr(resp, "geturl") else remote_url
                parts = urlsplit(final_url)
                base_href = f"{parts.scheme}://{parts.netloc}/"
                # Inject a <base> tag into the <head>.  If there's no <head>, create one.
                inject_tag = f"<base href=\"{base_href}\">"
                modified = content
                try:
                    # Only inject if <base> isn't already present
                    if "<base" not in content.lower():
                        if "<head" in content.lower():
                            # Insert after the opening <head> tag
                            import re
                            modified = re.sub(
                                r"(?i)<head([^>]*)>",
                                lambda m: m.group(0) + inject_tag,
                                content,
                                count=1,
                            )
                        else:
                            # No <head>; prepend the base at the top of the document
                            modified = inject_tag + content
                except Exception:
                    # In case of regex failure, fall back to simple prepend
                    modified = inject_tag + content
                # Relay the modified HTML to the client
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, max-age=0")
                self.end_headers()
                self.wfile.write(modified.encode("utf-8"))
                return
            except Exception as e:
                # If any error occurs (including HTTP errors), return JSON error
                err_msg = getattr(e, "reason", None) or str(e)
                try:
                    status = getattr(e, "code", 502)
                except Exception:
                    status = 502
                self._send_json(status, {"ok": False, "error": f"proxy fetch failed ({err_msg})"})
                return

        if path == "/exit":
            self._send_json(200, {"ok": True, "message": "shutting down"})
            def _shutdown():
                time.sleep(0.2)
                # Kill the kiosk browser (Pi/Chromium) before exiting the server.
                # On Electron the process tree is handled by main.js watching os._exit(0).
                import subprocess
                for browser in ("chromium-browser", "chromium", "chrome"):
                    try:
                        subprocess.Popen(["pkill", "-f", browser],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass
                time.sleep(0.3)
                os._exit(0)
            threading.Thread(target=_shutdown, daemon=True).start()
            return

        self._send_json(404, {"ok": False, "error": f"unknown path {path}"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            n = int(self.headers.get("Content-Length", "0"))
        except Exception:
            n = 0
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            payload = {}

        # hot-reload
        STORE.profiles = _safe_read_json(DZ_PROFILES_PATH, default={})
        STORE.active = _safe_read_json(ACTIVE_DZ_PATH, default={"code": "", "active_profile_id": "a_license", "limits_overrides": {}})

        if path == "/set_dz":
            code = (payload.get("code") or "").strip()
            STORE.set_active(code)
            self._send_json(200, {"ok": True, "active_code": STORE.active_code})
            return

        if path == "/set_profile":
            pid = (payload.get("profile_id") or "").strip()
            if not pid:
                self._send_json(400, {"ok": False, "error": "missing profile_id"})
                return
            STORE.set_active_profile(pid)
            self._send_json(200, {"ok": True, "active_profile_id": STORE.active_profile_id})
            return

        if path == "/save_profile":
            pid = (payload.get("profile_id") or "").strip()
            name = (payload.get("name") or "").strip() or pid
            limits = payload.get("limits")
            if not pid:
                self._send_json(400, {"ok": False, "error": "missing profile_id"})
                return
            if not isinstance(limits, dict):
                self._send_json(400, {"ok": False, "error": "limits must be an object"})
                return

            user = _safe_read_json(JUMP_PROFILES_PATH, default={})
            if not isinstance(user, dict):
                user = {}
            # sanitize to numeric ints where expected
            clean_limits = {}
            for k, v in limits.items():
                if k not in DEFAULT_LIMITS:
                    continue
                try:
                    n = float(v)
                    if k in {"min_visibility_sm"}:
                        clean_limits[k] = n
                    else:
                        clean_limits[k] = int(round(n))
                except Exception:
                    pass
            user[pid] = {"name": name, "limits": clean_limits}
            _safe_write_json(JUMP_PROFILES_PATH, user)
            self._send_json(200, {"ok": True, "saved": pid})
            return

        if path == "/delete_profile":
            pid = (payload.get("profile_id") or "").strip()
            if not pid:
                self._send_json(400, {"ok": False, "error": "missing profile_id"})
                return
            if pid in BUILTIN_JUMP_PROFILES:
                self._send_json(400, {"ok": False, "error": "cannot delete builtin profile"})
                return
            user = _safe_read_json(JUMP_PROFILES_PATH, default={})
            if not isinstance(user, dict):
                user = {}
            if pid in user:
                user.pop(pid, None)
                _safe_write_json(JUMP_PROFILES_PATH, user)
            self._send_json(200, {"ok": True, "deleted": pid})
            return

        self._send_json(404, {"ok": False, "error": f"unknown path {path}"})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    _start_csc_live_client()
    print(f"Serving on http://{args.host}:{args.port}  (config: {CONFIG_DIR})")
    httpd.serve_forever()


if __name__ == "__main__":
    main()