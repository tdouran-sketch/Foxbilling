"""FoxESS cloud -> hourly cache -> bill estimate under multiple tariffs.
Run: pip install -r requirements.txt && python app.py  (then open http://localhost:8099)
"""
import datetime as dt
import hashlib
import json
import math
import mimetypes
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import requests
import urllib.parse
from flask import Flask, Response, jsonify, request

import bills

BASE = "https://www.foxesscloud.com"
DIR = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", DIR))  # Home Assistant add-on keeps settings and history in /data
CFG, DB = DATA / "config.json", DATA / "data.db"
DEFAULT = {"api_key": "", "sn": "", "period": {"mode": "preset", "preset": "this_month", "cycle_days": 28, "cycle_anchor": "",
                                                       "cycle_which": "current", "start": "", "end": ""}, "supply": 0, "gst": 0,
           "combine": True, "tariffs": [],
           "postcode": "", "country": "AU", "lat": None, "lon": None, "place": "", "loc_override": False,
           "api_limit": 1440, "api_reset": "00:00",
           "grid_poll_min": 5, "notify_service": "", "notify_events": {}, "alert_webhook": "",
           "recipients": None, "panel_service": "", "ha_persistent": True, "alert_url": "", "pv_kwp": 0, "tilt": 20, "azimuth": 180, "inverter_kw": 0, "battery_kwh": 0, "min_soc": None, "temp_limits": {}, "temp_poll_min": 10,
           "derate_amber": 75, "derate_red": 50}
# Typical FoxESS rated operating ranges (deg C): green between the two inner values, amber out to the outer ones, red beyond.
TEMP_DEFAULT = {"battery": {"cold_red": 0, "cold_amber": 10, "hot_amber": 40, "hot_red": 50},
                "inverter": {"cold_red": -25, "cold_amber": -10, "hot_amber": 50, "hot_red": 60}}
# Things the app can notify about; each one can be ticked on or off in Settings
NOTIFY_EVENTS = {"grid_down": True, "grid_up": True, "temp_warning": True, "temp_clear": False,
                 "load_warning": True, "load_clear": False}
ALERT_EVENTS = ("grid_down", "temp_warning", "load_warning")  # the ones that stay "active" until they clear
app = Flask(__name__, static_folder="static", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = bills.MAX_PDF + 1024 * 1024


# ---------------- time zone ----------------
# The add-on container runs on UTC unless told otherwise, which put every "today", reset time and clock time out by the
# difference to local time. Take the time zone from Home Assistant and apply it to this process.
TZ_OK = [False]


def apply_timezone():
    try:
        token = ha_token()
        if not token:
            return False
        r = requests.get("http://supervisor/core/api/config", headers={"Authorization": f"Bearer {token}"}, timeout=10)
        tz = r.json().get("time_zone")
        if not tz:
            return False
        if os.environ.get("TZ") != tz:
            os.environ["TZ"] = tz
            time.tzset()
        TZ_OK[0] = True
        return True
    except Exception:
        return False


def tz_watch():
    """Keep trying until Home Assistant answers (it may still be starting), then re-check now and then."""
    while True:
        time.sleep(6 * 3600 if apply_timezone() else 20)


def aware(t):
    """An ISO timestamp that carries its UTC offset, so a browser in another time zone still reads it correctly."""
    return t.astimezone().isoformat(timespec="seconds") if t else None


_cfg_lock = threading.Lock()


def save_cfg(c):
    """Write settings in one step, so two saves at once can never leave a half-written file."""
    with _cfg_lock:
        tmp = CFG.with_suffix(".tmp")
        tmp.write_text(json.dumps(c, indent=2))
        os.replace(tmp, CFG)


def load_raw():
    """The settings file in the add-on's own storage. After the move to Home Assistant it is only a fallback copy."""
    if CFG.exists():
        text = CFG.read_text()
        try:
            c = json.loads(text)
        except json.JSONDecodeError:  # a save cut short left junk after the settings: keep the settings, drop the junk
            c = json.JSONDecoder().raw_decode(text.lstrip())[0]
            save_cfg(c)
    else:
        c = json.loads(json.dumps(DEFAULT))
    if "usage" in c:  # earlier layout: separate usage and feed-in lists -> one list of tariffs
        fi = c.pop("feedin", None) or []
        c["tariffs"] = [{"name": u["name"], "usage": u["periods"],
                         "feedin": fi[0]["periods"] if fi else []} for u in c.pop("usage")]
    elif any("periods" in t for t in c.get("tariffs", [])):  # first layout: one flat feed-in rate each
        old = c["tariffs"]
        c["supply"] = old[0].get("supply", 0)
        c["gst"] = old[0].get("gst", 0)
        c["tariffs"] = [{"name": t["name"], "usage": t["periods"], "feedin": [
            {"name": "Feed-in", "start": "00:00", "end": "00:00", "days": "all",
             "rate": t.get("feedin", 0)}]} for t in old]
    b = c.pop("billing", None)  # earlier layout: one fixed date range
    if b and b.get("start") and b.get("end") and "period" not in c:
        c["period"] = {**DEFAULT["period"], "mode": "custom", "start": b["start"], "end": b["end"]}
    c.setdefault("tariffs", [])
    for k, v in DEFAULT.items():
        c.setdefault(k, json.loads(json.dumps(v)))
    if c.get("recipients") is None:  # earlier layout: one phone for everything -> a list of people, each with their own choices
        old = (c.get("notify_service") or "").strip()
        c["recipients"] = [{"name": "Me", "service": old, "events": dict(c.get("notify_events") or {})}] if old else []
    return c


# ---------------- settings live in Home Assistant ----------------
# Every setting is a helper in Home Assistant (All settings > Billing settings). load() lays those helpers over the saved
# file, so the rest of the app reads its settings exactly as it always did. The FoxESS key and serial number live in the
# add-on's Configuration tab, because a key does not belong in a helper.
OPTIONS = Path(os.environ.get("OPTIONS_FILE", "/data/options.json"))
PERIOD_MODES = {"Repeating billing cycle": "cycle", "Common date range": "preset", "Custom dates": "custom"}
CYCLE_SHOWN = {"Current bill": "current", "Previous bill": "previous"}
RANGES = {"Last 7 days": "last_7", "Last 30 days": "last_30", "This week": "this_week", "Last week": "last_week",
          "This month": "this_month", "Last month": "last_month", "This quarter": "this_quarter",
          "Last quarter": "last_quarter", "This calendar year": "this_year", "Last calendar year": "last_year",
          "This financial year": "this_fy", "Last financial year": "last_fy"}
DIRECTIONS = {"North": 180, "North-east": -135, "East": -90, "South-east": -45,
              "South": 0, "South-west": 45, "West": 90, "North-west": 135}
DAY_SETS = {"Every day": "all", "Weekdays": "weekday", "Weekends": "weekend"}
USAGE_SLOTS, FEEDIN_SLOTS = 8, 4
TEMP_KEYS = {"red_below": "cold_red", "amber_below": "cold_amber", "amber_above": "hot_amber", "red_above": "hot_red"}
BAD = (None, "", "unknown", "unavailable")
_ha_cache = {"at": 0.0, "data": None}
# One small request returns every Billing helper: [[entity_id, state], ...]
HELPER_TEMPLATE = ("{% set ns = namespace(o=[]) %}"
                   "{% for s in states if s.entity_id is match('^input_(boolean|datetime|number|select|text)[.]bill_') %}"
                   "{% set ns.o = ns.o + [[s.entity_id, s.state]] %}{% endfor %}{{ ns.o | tojson }}")


def invert(d):
    return {v: k for k, v in d.items()}


def options():
    try:
        return json.loads(OPTIONS.read_text())
    except Exception:
        return {}


def ha_helpers(max_age=3):
    """The Billing helpers and their states, kept for a few seconds. None until Home Assistant has answered once."""
    if _ha_cache["data"] is not None and time.time() - _ha_cache["at"] < max_age:
        return _ha_cache["data"]
    tok = ha_token()
    if not tok:
        return _ha_cache["data"]
    try:
        r = requests.post("http://supervisor/core/api/template", timeout=8,
                          headers={"Authorization": f"Bearer {tok}"}, json={"template": HELPER_TEMPLATE})
        r.raise_for_status()
        _ha_cache.update(at=time.time(), data={k: v for k, v in json.loads(r.text)})
    except Exception:
        _ha_cache["at"] = time.time() - max_age + 15  # keep the last good copy and ask again shortly
    return _ha_cache["data"]


def ha_set(eid, value):
    """Put a value into a helper."""
    dom = eid.split(".")[0]
    if dom == "input_number":
        ha_service(dom, "set_value", {"entity_id": eid, "value": float(value)})
    elif dom == "input_text":
        ha_service(dom, "set_value", {"entity_id": eid, "value": str(value)})
    elif dom == "input_select":
        ha_service(dom, "select_option", {"entity_id": eid, "option": str(value)})
    elif dom == "input_boolean":
        ha_service(dom, "turn_on" if value else "turn_off", {"entity_id": eid})
    elif dom == "input_datetime":
        v = str(value)
        if "-" in v:
            ha_service(dom, "set_datetime", {"entity_id": eid, "date": v[:10]})
        else:
            ha_service(dom, "set_datetime", {"entity_id": eid, "time": v if len(v) >= 8 else v[:5] + ":00"})
    else:
        raise ValueError(f"Not a helper: {eid}")
    _ha_cache["at"] = 0.0  # re-read on the next look


def _num(v):
    try:
        if v in BAD:
            return None
        f = float(v)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return None


def _txt(v):
    return None if v in BAD else v


def overlay(c):
    """Replace the saved settings with what Home Assistant's helpers say. Until the one-off import has run, the saved file stands."""
    h = ha_helpers()
    if not h or h.get("input_boolean.bill_settings_imported") != "on":
        return c

    def num(k):
        return _num(h.get("input_number.bill_" + k))

    def txt(dom, k):
        return _txt(h.get(f"{dom}.bill_" + k))

    def put(d, key, v):
        if v is not None:
            d[key] = v

    p = c.setdefault("period", {})
    put(p, "mode", PERIOD_MODES.get(txt("input_select", "period_type")))
    put(p, "cycle_days", num("cycle_days"))
    put(p, "cycle_anchor", txt("input_datetime", "cycle_start_date"))
    put(p, "cycle_which", CYCLE_SHOWN.get(txt("input_select", "cycle_shown")))
    put(p, "preset", RANGES.get(txt("input_select", "date_range")))
    put(p, "start", txt("input_datetime", "custom_start"))
    put(p, "end", txt("input_datetime", "custom_end"))
    put(c, "supply", num("supply_charge"))
    put(c, "gst", num("gst"))
    put(c, "pv_kwp", num("solar_panel_size"))
    put(c, "tilt", num("panel_tilt"))
    put(c, "azimuth", DIRECTIONS.get(txt("input_select", "panel_direction")))
    put(c, "inverter_kw", num("inverter_size"))
    put(c, "battery_kwh", num("battery_size"))
    put(c, "min_soc", num("battery_minimum_charge"))
    b = _txt(h.get("input_boolean.bill_use_different_location"))
    if b is not None:
        c["loc_override"] = b == "on"
    put(c, "postcode", (txt("input_text", "location_postcode") or "").strip() or None)
    put(c, "country", (txt("input_text", "location_country") or "").strip().upper() or None)
    put(c, "api_limit", num("api_call_limit"))
    t = txt("input_datetime", "api_limit_reset_time")
    put(c, "api_reset", t[:5] if t else None)
    put(c, "grid_poll_min", num("grid_check_minutes"))
    put(c, "temp_poll_min", num("temperature_check_minutes"))
    put(c, "derate_amber", num("output_when_amber"))
    put(c, "derate_red", num("output_when_red"))
    limits = c.setdefault("temp_limits", {})
    for part in ("battery", "inverter"):
        lim = limits.setdefault(part, {})
        for suffix, key in TEMP_KEYS.items():
            put(lim, key, num(f"{part}_{suffix}"))

    def slots(kind, n):
        out = []
        for i in range(1, n + 1):
            k = f"bill_{kind}_{i}_"
            if h.get(f"input_boolean.{k}on") != "on":
                continue
            a, z = _txt(h.get(f"input_datetime.{k}from")), _txt(h.get(f"input_datetime.{k}to"))
            rate = _num(h.get(f"input_number.{k}rate"))
            if a is None or z is None or rate is None:
                continue
            name = (_txt(h.get(f"input_text.{k}name")) or "").strip() or f"{'Usage' if kind == 'usage' else 'Feed-in'} {i}"
            out.append({"name": name, "start": a[:5], "end": z[:5],
                        "days": DAY_SETS.get(_txt(h.get(f"input_select.{k}days")), "all"), "rate": rate})
        return out

    usage, feedin = slots("usage", USAGE_SLOTS), slots("feedin", FEEDIN_SLOTS)
    c["tariffs"] = [{"name": "All tariffs combined", "usage": usage, "feedin": feedin}] if (usage or feedin) else []
    c["combine"] = True
    if (txt("input_select", "data_source") or "").startswith("Home Assistant"):
        c["data_source"] = "ha"
        c["sensors"] = {k: (_txt(h.get("input_text.bill_sensor_" + k)) or "").strip() for k in SENSOR_KEYS}
        c["api_key"] = c["sn"] = "home-assistant"  # no FoxESS key or serial is needed, but the checks that look for them pass
    else:
        c["data_source"] = "cloud"
    return c


def helper_values(c):
    """The reverse of overlay(): what each helper should hold to match a saved settings file. Used once, to move the old settings across."""
    v, p = {}, c.get("period") or {}

    def put(eid, val):
        if val is not None and val != "":
            v[eid] = val

    put("input_select.bill_period_type", invert(PERIOD_MODES).get(p.get("mode"), "Repeating billing cycle"))
    put("input_number.bill_cycle_days", p.get("cycle_days"))
    put("input_datetime.bill_cycle_start_date", p.get("cycle_anchor"))
    put("input_select.bill_cycle_shown", invert(CYCLE_SHOWN).get(p.get("cycle_which"), "Current bill"))
    put("input_select.bill_date_range", invert(RANGES).get(p.get("preset"), "This month"))
    put("input_datetime.bill_custom_start", p.get("start"))
    put("input_datetime.bill_custom_end", p.get("end"))
    put("input_number.bill_supply_charge", c.get("supply"))
    put("input_number.bill_gst", c.get("gst"))
    put("input_number.bill_solar_panel_size", c.get("pv_kwp"))
    put("input_number.bill_panel_tilt", c.get("tilt"))
    put("input_select.bill_panel_direction", invert(DIRECTIONS).get(int(c.get("azimuth", 180)), "North"))
    put("input_number.bill_inverter_size", c.get("inverter_kw"))
    kwh = c.get("battery_kwh") or 0
    put("input_number.bill_battery_size", kwh / 1000 if kwh > 1000 else kwh)
    put("input_number.bill_battery_minimum_charge", c.get("min_soc"))
    v["input_boolean.bill_use_different_location"] = bool(c.get("loc_override"))
    put("input_text.bill_location_postcode", c.get("postcode"))
    put("input_text.bill_location_country", c.get("country"))
    put("input_number.bill_api_call_limit", c.get("api_limit"))
    put("input_datetime.bill_api_limit_reset_time", (c.get("api_reset") or "00:00")[:5] + ":00")
    put("input_number.bill_grid_check_minutes", c.get("grid_poll_min"))
    put("input_number.bill_temperature_check_minutes", c.get("temp_poll_min"))
    put("input_number.bill_output_when_amber", c.get("derate_amber"))
    put("input_number.bill_output_when_red", c.get("derate_red"))
    for part in ("battery", "inverter"):
        have = {**TEMP_DEFAULT[part], **{k: x for k, x in (c.get("temp_limits") or {}).get(part, {}).items() if x is not None}}
        for suffix, key in TEMP_KEYS.items():
            put(f"input_number.bill_{part}_{suffix}", have[key])
    plans = c.get("tariffs") or []
    for kind, n in (("usage", USAGE_SLOTS), ("feedin", FEEDIN_SLOTS)):
        rows = [r for t in plans for r in t.get(kind, [])]
        if len(rows) > n:
            print(f"settings import: {len(rows)} {kind} rates but only {n} slots; the extra ones were not moved", flush=True)
        for i in range(1, n + 1):
            k = f"bill_{kind}_{i}_"
            r = rows[i - 1] if i <= len(rows) else None
            v[f"input_boolean.{k}on"] = r is not None
            v[f"input_text.{k}name"] = r["name"] if r else ""
            v[f"input_datetime.{k}from"] = (r["start"] if r else "00:00")[:5] + ":00"
            v[f"input_datetime.{k}to"] = (r["end"] if r else "00:00")[:5] + ":00"
            v[f"input_select.{k}days"] = invert(DAY_SETS).get(r["days"] if r else "all", "Every day")
            v[f"input_number.{k}rate"] = r["rate"] if r else 0
    return v


def migrate_settings():
    """Once: copy the settings saved in this app into Home Assistant's helpers, then switch the app over to reading them."""
    errors = 0
    for eid, val in helper_values(load_raw()).items():
        try:
            ha_set(eid, val)
        except Exception as e:
            errors += 1
            print(f"settings import: {eid}: {e}", flush=True)
    if errors:
        print(f"settings import: {errors} values could not be set; will try again", flush=True)
        return False
    ha_set("input_boolean.bill_settings_imported", True)
    ha_helpers(0)
    print("settings import: done, settings now come from Home Assistant", flush=True)
    return True


def settings_boot():
    """After a start, wait for Home Assistant and do the one-off import if it has not been done."""
    for _ in range(90):
        try:
            h = ha_helpers(0)
            if h is not None and "input_boolean.bill_settings_imported" in h:
                if h["input_boolean.bill_settings_imported"] != "on" and not migrate_settings():
                    time.sleep(60)
                    continue
                return
        except Exception as e:
            print(f"settings import: {e}", flush=True)
        time.sleep(20)


_geo_try = {}


def ensure_location(c):
    """With 'Use different location' on, turn the postcode into coordinates (once per postcode, and again after 10 minutes if it fails)."""
    if not c.get("loc_override"):
        return
    pc, cc = (c.get("postcode") or "").strip(), (c.get("country") or "AU").strip().upper() or "AU"
    raw = load_raw()
    if not pc or ((raw.get("postcode"), raw.get("country")) == (pc, cc) and raw.get("lat") is not None):
        return
    if time.time() - _geo_try.get((pc, cc), 0) < 600:
        return
    _geo_try[(pc, cc)] = time.time()
    g = geocode_lookup(pc, cc)
    raw.update(postcode=pc, country=cc, lat=g["lat"], lon=g["lon"], place=g["place"])
    save_cfg(raw)


def catch_up(c):
    """The billing period changed: update the sensors now, fetch any days it newly covers, then update them again."""
    publish_bill()
    try:
        run_sync(c)
    except Exception:
        pass
    publish_bill()


def settings_watch():
    """Notice a change to the Billing helpers within a few seconds, and refresh the totals straight away."""
    last = last_period = None
    while True:
        time.sleep(5)
        try:
            c = load()
            try:
                ensure_location(c)
            except Exception:
                pass
            sig = json.dumps({k: c.get(k) for k in ("period", "supply", "gst", "tariffs")}, sort_keys=True)
            ps = json.dumps(c.get("period"), sort_keys=True)
            if last is not None and sig != last:
                threading.Thread(target=catch_up if ps != last_period else publish_bill,
                                 args=(c,) if ps != last_period else (), daemon=True).start()
            last, last_period = sig, ps
        except Exception:
            pass


def load():
    c = load_raw()
    o = options()
    for k in ("api_key", "sn"):
        if o.get(k):
            c[k] = str(o[k]).strip()
    return overlay(c)


def add_months(y, m, k):
    n = y * 12 + (m - 1) + k
    return n // 12, n % 12 + 1


def month_end(y, m):
    ny, nm = add_months(y, m, 1)
    return dt.date(ny, nm, 1) - dt.timedelta(days=1)


def preset_range(name, t):
    mon = t - dt.timedelta(days=t.weekday())
    q = (t.month - 1) // 3 * 3 + 1
    fy = t.year if t.month >= 7 else t.year - 1  # Australian financial year, 1 Jul to 30 Jun
    def months(y, m, count):
        ey, em = add_months(y, m, count - 1)
        return dt.date(y, m, 1), month_end(ey, em)
    table = {
        "last_7": lambda: (t - dt.timedelta(days=6), t),
        "last_30": lambda: (t - dt.timedelta(days=29), t),
        "this_week": lambda: (mon, mon + dt.timedelta(days=6)),
        "last_week": lambda: (mon - dt.timedelta(days=7), mon - dt.timedelta(days=1)),
        "this_month": lambda: months(t.year, t.month, 1),
        "last_month": lambda: months(*add_months(t.year, t.month, -1), 1),
        "this_quarter": lambda: months(t.year, q, 3),
        "last_quarter": lambda: months(*add_months(t.year, q, -3), 3),
        "this_year": lambda: months(t.year, 1, 12),
        "last_year": lambda: months(t.year - 1, 1, 12),
        "this_fy": lambda: months(fy, 7, 12),
        "last_fy": lambda: months(fy - 1, 7, 12),
    }
    if name not in table:
        raise ValueError("Pick a billing period in Home Assistant under All settings, Billing settings")
    return table[name]()


def period(c):
    """The billing period chosen in Settings, as (start, end) ISO dates. Re-worked from today's date each time."""
    p, today = c.get("period") or {}, dt.date.today()
    mode = p.get("mode", "preset")
    if mode == "custom":
        if not (p.get("start") and p.get("end")):
            raise ValueError("Pick a start and end date for the billing period in Home Assistant under All settings, Billing settings")
        a, b = dt.date.fromisoformat(p["start"]), dt.date.fromisoformat(p["end"])
        if b < a:
            raise ValueError("The billing period end date is before the start date")
    elif mode == "cycle":
        n = int(p.get("cycle_days") or 0)
        if n < 1 or not p.get("cycle_anchor"):
            raise ValueError("Enter the days in your billing cycle and the start date of one of your bills in Home Assistant under All settings, Billing settings")
        anchor = dt.date.fromisoformat(p["cycle_anchor"])
        k = (today - anchor).days // n - (1 if p.get("cycle_which") == "previous" else 0)
        a = anchor + dt.timedelta(days=k * n)
        b = a + dt.timedelta(days=n - 1)
    else:
        a, b = preset_range(p.get("preset", "this_month"), today)
    return a, b


def db():
    c = sqlite3.connect(DB, timeout=30)
    try:
        c.execute('pragma journal_mode=wal')
    except Exception:
        pass
    c.execute("create table if not exists hourly(day text, hour int, solar real, load real,"
              " imp real, exp real, pv real, bdis real, bchg real, primary key(day, hour))")
    c.execute("create table if not exists flags(k text primary key)")
    c.execute("create table if not exists api_calls(day text primary key, n int)")
    c.execute("create table if not exists grid_state(id int primary key, up int, since text)")
    c.execute("create table if not exists grid_events(ts text, state text, minutes real)")
    c.execute("create table if not exists kv(k text primary key, v text)")
    c.execute("create table if not exists alerts_active(key text primary key, kind text, part text, level text, title text,"
              " text text, since text, last_sent text, last_value real, peak real, event text, side text)")
    c.execute("create table if not exists alerts_log(ts text, key text, action text, level text, title text, text text)")
    c.execute("create table if not exists temp_log(ts real, part text, value real)")
    c.execute("create table if not exists samples15(ts text primary key, pv real, load real, imp real, exp real,"
              " bchg real, bdis real, soc real, battemp real, invtemp real)")
    have = {r[1] for r in c.execute("pragma table_info(hourly)")}
    for col in ("pv", "bdis", "bchg"):  # older databases
        if col not in have:
            c.execute(f"alter table hourly add column {col} real")
    return c


# solar here is PV panels only; the stored "solar" column is inverter output, which includes battery discharge
ROWS_SQL = ("select day,hour,coalesce(pv,0),load,imp,exp,coalesce(bdis,0),coalesce(bchg,0) from hourly")


def api_period(cfg, now=None):
    """The FoxESS call-limit period containing 'now'. FoxESS doesn't say when it resets, so the start time is a setting."""
    now = now or dt.datetime.now()
    try:
        h, m = (int(x) for x in str(cfg.get("api_reset") or "00:00").split(":"))
    except ValueError:
        h, m = 0, 0
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if now < start:
        start -= dt.timedelta(days=1)
    return start, start + dt.timedelta(days=1)


def kv_get(k, default=None):
    try:
        con = db()
        row = con.execute("select v from kv where k=?", (k,)).fetchone()
        con.close()
        return json.loads(row[0]) if row else default
    except Exception:
        return default


def kv_set(k, v):
    try:
        con = db()
        if v is None:
            con.execute("delete from kv where k=?", (k,))
        else:
            con.execute("insert into kv(k,v) values(?,?) on conflict(k) do update set v=excluded.v", (k, json.dumps(v)))
        con.commit()
        con.close()
    except Exception:
        pass


def count_call(cfg):
    """Tally one request to FoxESS in the current limit period (kept across restarts)."""
    try:
        con = db()
        con.execute("insert into api_calls(day,n) values(?,1) on conflict(day) do update set n=n+1",
                    (api_period(cfg)[0].date().isoformat(),))
        con.commit()
        con.close()
    except Exception:
        pass  # counting must never break a request


class ApiLimit(RuntimeError):
    """FoxESS is not answering because the daily (or per-second) allowance of requests has been used."""
    def __init__(self, msg, until=None, transient=False):
        super().__init__(msg)
        self.until, self.transient = until, transient


def clock_text(t):
    """'10:00 am', or 'tomorrow 10:00 am' when it is not today."""
    when = t.strftime("%I:%M %p").lstrip("0").lower()
    d = (t.date() - dt.date.today()).days
    return when if d == 0 else f"tomorrow {when}" if d == 1 else t.strftime("%a ") + when


def wait_text(seconds):
    m = max(1, round(seconds / 60))
    if m < 90:
        return f"about {m} minute{'s' if m != 1 else ''}"
    h = m / 60
    return f"about {h:.0f} hour{'s' if round(h) != 1 else ''}" if h >= 2 or abs(h - round(h)) < .1 else f"about {h:.1f} hours"


def limit_message(until_epoch, transient=False):
    if transient:
        return "FoxESS asked this app to slow down for a moment. It will try again shortly."
    t = dt.datetime.fromtimestamp(until_epoch)
    return (f"FoxESS only lets this app ask for data a set number of times each day, and today's allowance has been used up. "
            f"New data will start coming in again at {clock_text(t)}, in {wait_text(until_epoch - time.time())}. "
            f"Your stored bill figures are safe, and anything missed in the meantime will be filled in automatically.")


def api_blocked():
    """Epoch seconds until which FoxESS is known to be refusing us, else None. Expired blocks are forgotten."""
    b = kv_get("api_blocked")
    if b and b.get("until", 0) > time.time():
        return b
    if b:
        kv_set("api_blocked", None)
    return None


def mark_limit(cfg, transient):
    """Remember that FoxESS refused for being over the allowance, so nothing keeps asking until it should be back."""
    if transient:
        until = time.time() + 60
    else:
        reset = api_period(cfg)[1].timestamp()
        until = reset if reset > time.time() + 120 else time.time() + 900  # reset time passed and still refused: wait 15 min
        kv_set("catchup", True)  # fill any gap once data is back
    kv_set("api_blocked", {"until": until, "transient": transient, "since": time.time()})
    return until


LIMIT_WORDS = re.compile(r"exceed|too many|too frequent|frequen|quota|call limit|access limit|daily limit|rate limit", re.I)


def is_limit_error(j):
    return j.get("errno") in (40400, 40402) or bool(LIMIT_WORDS.search(str(j.get("msg") or "")))


def fox_cloud(path, body, cfg, method="POST"):
    """Signed POST to the FoxESS Open API. Signature uses a literal backslash-r backslash-n."""
    b = api_blocked()
    if b:  # known to be refused: don't spend more requests (or make the problem last longer)
        raise ApiLimit(limit_message(b["until"], b.get("transient")), b["until"], bool(b.get("transient")))
    ts = str(int(time.time() * 1000))
    key = cfg["api_key"]
    sig = hashlib.md5(f"{path}\\r\\n{key}\\r\\n{ts}".encode()).hexdigest()
    try:
        r = requests.request(method, BASE + path, timeout=20, **({"params": body} if method == "GET" else {"json": body}), headers={
            "token": key, "timestamp": ts, "signature": sig, "lang": "en",
            "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    except requests.RequestException as e:
        raise RuntimeError(f"Could not reach FoxESS: {e}")
    count_call(cfg)  # FoxESS answered, so this request counts toward the daily limit
    try:
        j = r.json()
    except ValueError:
        raise RuntimeError(f"FoxESS sent a non-JSON reply (HTTP {r.status_code}) to {path}: {r.text[:200]!r}")
    if j.get("errno") != 0:
        if is_limit_error(j):
            transient = bool(re.search(r"frequen", str(j.get("msg") or ""), re.I)) and j.get("errno") != 40402
            until = mark_limit(cfg, transient)
            raise ApiLimit(limit_message(until, transient), until, transient)
        raise RuntimeError(f"FoxESS error {j.get('errno')}: {j.get('msg')}")
    return j["result"]


# ---------------- inverter data from Home Assistant sensors (Modbus) instead of the FoxESS cloud ----------------
SENSOR_KEYS = ["solar_power", "house_load_power", "grid_import_power", "grid_export_power", "battery_charge_power",
               "battery_discharge_power", "battery_percent", "battery_temperature", "inverter_temperature",
               "solar_energy_total", "house_load_energy_total", "grid_import_energy_total", "grid_export_energy_total",
               "battery_charge_energy_total", "battery_discharge_energy_total"]
# the FoxESS variable names the rest of the app asks for, and which sensor setting answers each
VAR_SENSOR = {"pvPower": "solar_power", "loadsPower": "house_load_power", "gridConsumptionPower": "grid_import_power",
              "feedinPower": "grid_export_power", "batChargePower": "battery_charge_power",
              "batDischargePower": "battery_discharge_power", "SoC": "battery_percent",
              "batTemperature": "battery_temperature", "invTemperation": "inverter_temperature",
              "PVEnergyTotal": "solar_energy_total", "generation": "solar_energy_total",
              "loads": "house_load_energy_total", "gridConsumption": "grid_import_energy_total",
              "feedin": "grid_export_energy_total", "chargeEnergyToTal": "battery_charge_energy_total",
              "dischargeEnergyToTal": "battery_discharge_energy_total"}
ENERGY_VARS = {"PVEnergyTotal", "generation", "loads", "gridConsumption", "feedin", "chargeEnergyToTal", "dischargeEnergyToTal"}


def ha_get(path, params=None, timeout=30):
    r = requests.get("http://supervisor/core/api" + path, params=params, timeout=timeout,
                     headers={"Authorization": f"Bearer {ha_token() or ''}"})
    r.raise_for_status()
    return r.json()


def sensor_for(var, c):
    return ((c.get("sensors") or {}).get(VAR_SENSOR.get(var, "")) or "").strip()


def ha_scale(var, unit):
    """Factor that turns the sensor's own unit into the kW / kWh the FoxESS figures use."""
    if var.endswith("Power") or var in ENERGY_VARS:
        u = (unit or "").strip()
        return 0.001 if u in ("W", "Wh") else 1000.0 if u in ("MW", "MWh") else 1.0
    return 1.0


def ha_unit(var, unit):
    if var.endswith("Power"):
        return "kW"
    if var in ENERGY_VARS:
        return "kWh"
    return unit or ("%" if var == "SoC" else "℃")


def ha_state_unit(eid):
    st = ha_get("/states/" + urllib.parse.quote(eid))
    return st, (st.get("attributes") or {}).get("unit_of_measurement")


def ha_real(body, c):
    out = []
    for v in body.get("variables") or []:
        eid = sensor_for(v, c)
        if not eid:
            continue
        try:
            st, unit = ha_state_unit(eid)
            val = float(st.get("state")) * ha_scale(v, unit)
        except (requests.RequestException, TypeError, ValueError):
            continue  # unavailable or not a number right now
        out.append({"variable": v, "value": val, "unit": ha_unit(v, unit)})
    if not out:
        raise RuntimeError("No Home Assistant sensors are chosen (or they are unavailable). Pick them in All settings > Billing settings > Inverter data.")
    return [{"datas": out}]


def ha_fetch(eids, begin, end):
    """{sensor: [(local time, number)]} between two moments, starting with the value it held at the start."""
    eids = sorted(set(eids))
    rows = ha_get("/history/period/" + urllib.parse.quote(aware(begin)),
                  {"filter_entity_id": ",".join(eids), "end_time": aware(end), "minimal_response": "", "no_attributes": ""}, 90)
    out = {}
    for rowset in rows:
        if not rowset:
            continue
        eid = rowset[0].get("entity_id")
        pts = []
        for x in rowset:
            try:
                t = dt.datetime.fromisoformat(x["last_changed"]).astimezone().replace(tzinfo=None)
                pts.append((max(t, begin), float(x["state"])))
            except (KeyError, ValueError, TypeError):
                continue
        out[eid] = pts
    return out


def ha_history(body, c):
    names = [v for v in body.get("variables") or [] if sensor_for(v, c)]
    if not names:
        raise RuntimeError("No Home Assistant sensors are chosen. Pick them in All settings > Billing settings > Inverter data.")
    begin = dt.datetime.fromtimestamp(body["begin"] / 1000)
    end = dt.datetime.fromtimestamp(body["end"] / 1000)
    data = ha_fetch([sensor_for(v, c) for v in names], begin, end)
    datas = []
    for v in names:
        eid = sensor_for(v, c)
        k = ha_scale(v, ha_state_unit(eid)[1])
        datas.append({"variable": v, "unit": ha_unit(v, None), "data": [
            {"time": t.strftime("%Y-%m-%d %H:%M:%S"), "value": x * k} for t, x in data.get(eid, [])]})
    return [{"datas": datas}]


def value_at(pts, t):
    """The last reading at or before t (None if there is none)."""
    best = None
    for pt, x in pts:
        if pt > t:
            break
        best = x
    return best


def ha_report(body, c):
    """Hourly (day) or daily (month) kWh worked out from the counters that only ever go up."""
    names = [v for v in body.get("variables") or [] if sensor_for(v, c)]
    if not names:
        raise RuntimeError("No Home Assistant energy sensors are chosen. Pick them in All settings > Billing settings > Inverter data.")
    y, mo = body["year"], body["month"]
    if body.get("dimension") == "day":
        d0 = dt.datetime(y, mo, body["day"])
        edges = [d0 + dt.timedelta(hours=h) for h in range(25)]
    else:
        n = (dt.date(y + (mo == 12), mo % 12 + 1, 1) - dt.date(y, mo, 1)).days
        d0 = dt.datetime(y, mo, 1)
        edges = [d0 + dt.timedelta(days=i) for i in range(n + 1)]
    now = dt.datetime.now()
    data = ha_fetch([sensor_for(v, c) for v in names], edges[0], min(edges[-1], now) + dt.timedelta(seconds=1))
    out = []
    for v in names:
        eid = sensor_for(v, c)
        k = ha_scale(v, ha_state_unit(eid)[1])
        pts, vals = data.get(eid, []), []
        for a, b in zip(edges, edges[1:]):
            if a >= now:
                vals.append(0.0)
                continue
            x0, x1 = value_at(pts, a), value_at(pts, min(b, now))
            vals.append(round(max((x1 - x0) * k, 0), 3) if x0 is not None and x1 is not None else 0.0)
        out.append({"variable": v, "values": vals})
    return out


def ha_fox(path, body, cfg, method="POST"):
    if path.endswith("/device/real/query"):
        return ha_real(body, cfg)
    if path.endswith("/device/history/query"):
        return ha_history(body, cfg)
    if path.endswith("/device/report/query"):
        return ha_report(body, cfg)
    if path.endswith("/device/detail"):
        return {}
    raise RuntimeError("Not available when the data comes from Home Assistant sensors.")


def fox(path, body, cfg, method="POST"):
    """Ask for inverter data from whichever source is chosen in Billing settings."""
    if cfg.get("data_source") == "ha":
        return ha_fox(path, body, cfg, method)
    return fox_cloud(path, body, cfg, method)


def fail(e, status=400):
    """The JSON error reply for an endpoint. A used-up allowance is reported as such, so pages can explain it kindly."""
    if isinstance(e, ApiLimit):
        return jsonify(error=str(e), code="api_limit", until=aware(dt.datetime.fromtimestamp(e.until)) if e.until else None,
                       transient=e.transient), 429
    return jsonify(error=str(e)), status


_month_cache = {}


def month_totals(cfg, d):
    """FoxESS's own daily totals for the month ({variable: [kWh per day]}). These come from the inverter's counters,
    so they are the figures the FoxESS app shows. Kept for 5 minutes to spare the API."""
    key = (cfg["sn"], d.year, d.month)
    hit = _month_cache.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    res = fox("/op/v0/device/report/query", {"sn": cfg["sn"], "year": d.year, "month": d.month, "dimension": "month",
                                             "variables": ["generation", "loads", "gridConsumption", "feedin"]}, cfg)
    val = {x["variable"]: x.get("values") or [] for x in res}
    _month_cache[key] = (time.time(), val)
    return val


def fetch_day(cfg, d):
    """Hourly grid, load and generation for one day. The hourly report is built from sampled readings and comes up a
    few percent short of the inverter's own daily totals, so each variable is scaled to add up to that daily total."""
    res = fox("/op/v0/device/report/query", {
        "sn": cfg["sn"], "year": d.year, "month": d.month, "day": d.day, "dimension": "day",
        "variables": ["generation", "loads", "gridConsumption", "feedin"]}, cfg)
    v = {x["variable"]: x["values"] for x in res}
    g = lambda k, h: float((v.get(k) or [])[h] or 0) if h < len(v.get(k) or []) else 0.0
    hourly = {k: [g(k, h) for h in range(24)] for k in ("generation", "loads", "gridConsumption", "feedin")}
    try:
        tot = month_totals(cfg, d)
        for k, vals in hourly.items():
            day_total = float((tot.get(k) or [])[d.day - 1] or 0) if len(tot.get(k) or []) >= d.day else 0
            have = sum(vals)
            if have > 0 and day_total > have and day_total / have < 1.3:  # sane correction only
                hourly[k] = [x * day_total / have for x in vals]
    except Exception:
        pass  # keep the hourly figures if the daily totals can't be read
    return [(d.isoformat(), h, hourly["generation"][h], hourly["loads"][h], hourly["gridConsumption"][h],
             hourly["feedin"][h]) for h in range(24)]


class NoPvData(Exception):
    pass


_no_pv = set()  # past days FoxESS no longer has panel data for, so we stop asking


def history_pieces(cfg, d, names, only_end=False):
    """One day of FoxESS history as {variable: [(time, value)]}. FoxESS answers a long window with only its newest
    readings, so when the first reading is well after midnight, ask again for the earlier part, working backwards."""
    start = dt.datetime(d.year, d.month, d.day)
    end = min(start + dt.timedelta(days=1) - dt.timedelta(seconds=1), dt.datetime.now())
    if only_end:  # just the last readings of the day
        start = end - dt.timedelta(hours=3)
    series = {}
    for _ in range(8):  # at most 8 calls for one day
        body = {"sn": cfg["sn"], "begin": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000)}
        try:
            res = fox("/op/v0/device/history/query", {**body, "variables": list(names)}, cfg)
        except ApiLimit:
            raise
        except Exception:
            if "PVEnergyTotal" in names:  # an inverter that rejects the counter still gets the power figures
                names = [n for n in names if n != "PVEnergyTotal"]
                continue
            if series:
                break
            raise
        got = {}
        for item in res[0]["datas"]:
            pts = []
            for x in item.get("data", []):
                try:
                    pts.append((dt.datetime.strptime(x["time"][:19], "%Y-%m-%d %H:%M:%S"), float(x["value"] or 0)))
                except (KeyError, ValueError, TypeError):
                    continue
            got[item["variable"]] = pts
            series.setdefault(item["variable"], {}).update(dict(pts))
        pv = got.get("pvPower") or []
        if not pv:
            break
        first = min(t for t, _ in pv)
        if only_end or first - start <= dt.timedelta(minutes=20):
            break
        end = first - dt.timedelta(seconds=1)
    return {k: sorted(v.items()) for k, v in series.items()}


def fetch_pv(cfg, d):
    """Hourly PV, battery discharge and battery charge energy (kWh) for one day from FoxESS history.
    PV uses the inverter's cumulative PV energy counter when it is reported (the same source as the FoxESS app);
    otherwise power readings are integrated over time."""
    names = ("pvPower", "batDischargePower", "batChargePower", "PVEnergyTotal")
    series = history_pieces(cfg, d, names)
    if not series.get("pvPower"):
        raise NoPvData("FoxESS has no panel power history for that day")

    def integrate(pts):
        gaps = sorted((pts[i + 1][0] - pts[i][0]).total_seconds() for i in range(len(pts) - 1))
        step = gaps[len(gaps) // 2] if gaps else 300  # how often the inverter reports
        cap = max(600, step * 1.5) / 3600  # don't bridge long outages, but allow slow reporting
        h = {x: 0.0 for x in range(24)}
        for j, (t, v) in enumerate(pts):
            if t.date() == d:
                gap = (pts[j + 1][0] - t).total_seconds() / 3600 if j + 1 < len(pts) else step / 3600
                h[t.hour] += v * min(gap, cap)
        return h

    out = {h: [0.0, 0.0, 0.0] for h in range(24)}
    for i, name in enumerate(names[:3]):
        for h, v in integrate(series.get(name, [])).items():
            out[h][i] = v
    ctr = series.get("PVEnergyTotal") or []
    if len(ctr) >= 2:  # kWh gained between readings, credited to the hour the reading period started in
        hours, ok = {x: 0.0 for x in range(24)}, True
        for (t0, v0), (t1, v1) in zip(ctr, ctr[1:]):
            delta = v1 - v0
            if delta < 0 or (t1 - t0).total_seconds() > 3600:
                continue  # counter reset or a long gap: skip that step
            if t0.date() == d:
                hours[t0.hour] += delta
        if sum(hours.values()) > 0:
            for h, v in hours.items():
                out[h][0] = v
    # FoxESS sometimes has no history for the early part of a day (the cloud only logged from, say, 10:03). The grid
    # report is complete: the house uses solar first, the rest is exported, and any shortfall comes from the battery,
    # so for those hours solar = export + (home use - battery discharge - import).
    first_t = min([t for t, _ in series.get("pvPower", [])] or [None])
    start = dt.datetime(d.year, d.month, d.day)
    if first_t and first_t - start > dt.timedelta(minutes=30):
        try:
            rep = fox("/op/v0/device/report/query", {"sn": cfg["sn"], "year": d.year, "month": d.month, "day": d.day,
                      "dimension": "day", "variables": ["dischargeEnergyToTal", "chargeEnergyToTal"]}, cfg)
            rv = {x["variable"]: x["values"] for x in rep}
            hv = lambda k, h: float((rv.get(k) or [])[h] or 0) if h < len(rv.get(k) or []) else 0.0
        except Exception:
            hv = lambda k, h: 0.0
        try:
            con = db()
            rows = {h: ((e or 0), (l or 0), (i or 0)) for h, e, l, i in con.execute(
                "select hour, exp, load, imp from hourly where day=?", (d.isoformat(),))}
            for h in range(0, first_t.hour):
                e, l, i = rows.get(h, (0, 0, 0))
                bd, bc = hv("dischargeEnergyToTal", h), hv("chargeEnergyToTal", h)
                if out[h][1] == 0:
                    out[h][1] = bd
                if out[h][2] == 0:
                    out[h][2] = bc
                if out[h][0] == 0:
                    pv = e + max(0.0, l - bd - i) + bc
                    out[h][0] = pv if pv > 0.05 else 0.0
        except Exception:
            pass
    return out


def store_day(con, c, d, report=True):
    """Save a day. Grid and load figures come from the report, panel and battery figures from the history.
    A failure reading panel data never stops the rest being saved; it comes back as a warning."""
    if report:
        con.executemany("insert into hourly(day,hour,solar,load,imp,exp) values(?,?,?,?,?,?) "
                        "on conflict(day,hour) do update set solar=excluded.solar, load=excluded.load, "
                        "imp=excluded.imp, exp=excluded.exp", fetch_day(c, d))
        con.commit()  # the solar step reads these rows from its own connection
    try:
        pv = fetch_pv(c, d)
    except NoPvData as e:
        _no_pv.add(d.isoformat())
        return [f"{d.isoformat()}: {e}, so solar (PV) for that day is unknown."]
    except ApiLimit:
        raise
    except Exception as e:
        return [f"Solar (PV) data for {d.isoformat()} could not be read ({e})."]
    con.executemany("update hourly set pv=?, bdis=?, bchg=? where day=? and hour=?",
                    [(v[0], v[1], v[2], d.isoformat(), h) for h, v in pv.items()])
    return []


@app.get("/api/debug_history")
def debug_history():
    """Shows what FoxESS history returns for one day: points, first and last time per variable."""
    try:
        c = load()
        d = dt.date.fromisoformat(request.args.get("date") or dt.date.today().isoformat())
        start = dt.datetime(d.year, d.month, d.day)
        end = min(start + dt.timedelta(days=1) - dt.timedelta(seconds=1), dt.datetime.now())
        names = ["pvPower", "pv1Power", "pv2Power", "batDischargePower", "PVEnergyTotal", "generationPower"]
        out = {}
        for n in names:
            body = {"sn": c["sn"], "variables": [n],
                    "begin": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000)}
            try:
                r = fox("/op/v0/device/history/query", body, c)
                pts = r[0]["datas"][0].get("data", []) if r and r[0].get("datas") else []
                out[n] = {"n": len(pts), "first": pts[0]["time"] if pts else None, "last": pts[-1]["time"] if pts else None,
                          "unit": (r[0]["datas"][0].get("unit") if r and r[0].get("datas") else None),
                          "sample": [p["value"] for p in pts[:3]]}
            except Exception as e:
                out[n] = {"error": str(e)}
        return jsonify(out)
    except Exception as e:
        return fail(e)


INGRESS_LINKS = re.compile(r"""(["'`])/(api/|status|style\.css|common\.js|theme\.js|(?=["'`]))""")


def serve(name):
    for p in (DIR / "static" / name, DIR / name):
        if p.exists():
            text = p.read_text(encoding="utf-8")
            prefix = request.headers.get("X-Ingress-Path", "").rstrip("/")
            if prefix:  # inside Home Assistant the app lives under /api/hassio_ingress/<token>, so point links there
                text = INGRESS_LINKS.sub(lambda m: m.group(1) + prefix + "/" + m.group(2), text)
            r = Response(text, mimetype=mimetypes.guess_type(name)[0] or "text/html")
            r.headers["Cache-Control"] = "no-store"  # always load the current files after an update
            return r
    return f"{name} not found. Put it in {DIR / 'static'} or next to app.py.", 404


@app.get("/")
def index():
    return serve("index.html")


@app.get("/status")
def status_page():
    return serve("status.html")


@app.get("/style.css")
def css():
    return serve("style.css")


@app.get("/common.js")
def common_js():
    return serve("common.js")


@app.get("/theme.js")
def theme_js():
    return serve("theme.js")


@app.get("/api/config")
def get_config():
    c = load()
    c["has_key"] = bool(c.pop("api_key"))
    c["settings_imported"] = (ha_helpers() or {}).get("input_boolean.bill_settings_imported") == "on"
    h = ha_home()
    c["home"] = {"lat": h[0], "lon": h[1], "place": h[2]} if h else None
    return jsonify(c)


_last_auto = [0.0]
MAX_DAYS_PER_SYNC = 60  # protects the 1,440 calls/day FoxESS limit when a long period is first chosen


_empty_tried = set()


def run_sync(c, auto=False):
    """Bring the stored days up to date: today, yesterday and anything missing in the billing period.
    Safe to repeat. Days already stored are skipped, so after FoxESS has been unavailable it simply fills the gap."""
    if auto and time.time() - _last_auto[0] < 1800:
        return dict(fetched_days=0, remaining=0, warnings=[], skipped=True)
    a, b = period(c)
    if not (c["api_key"] and c["sn"]):
        raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
    today, con, warnings = dt.date.today(), db(), []
    if not con.execute("select 1 from flags where k='pv_pieces'").fetchone():
        # earlier versions could store only the afternoon of a day's solar, so redo the last 60 days
        con.execute("update hourly set pv=null, bdis=null, bchg=null where day>=?",
                    ((today - dt.timedelta(days=60)).isoformat(),))
        con.execute("insert into flags values('pv_pieces')")
        con.commit()
        _no_pv.clear()
    if TZ_OK[0] and not con.execute("select 1 from flags where k='tz_pv_fix'").fetchone():
        # solar and battery figures read while the add-on ran on UTC missed the first part of each day: redo the last 14
        con.execute("update hourly set pv=null, bdis=null, bchg=null where day>=?",
                    ((today - dt.timedelta(days=14)).isoformat(),))
        con.execute("insert into flags values('tz_pv_fix')")
        con.commit()
        _no_pv.clear()
    if a > today:
        raise ValueError("That billing period has not started yet")
    if not con.execute("select 1 from flags where k='scaled_totals'").fetchone():
        # hourly grid figures used to come up ~8% short of FoxESS's daily totals: store this period again
        con.execute("delete from hourly where day between ? and ?",
                    (min(a, today - dt.timedelta(days=14)).isoformat(), min(b, today).isoformat()))
        con.execute("insert into flags values('scaled_totals')")
        con.commit()
        _no_pv.clear()
    last = min(b, today)
    info = {d: (n, npv) for d, n, npv in con.execute(
        "select day,count(*),count(pv) from hourly where day between ? and ? group by day",
        ((min(a, today - dt.timedelta(days=PREDICT_DAYS))).isoformat(), max(last, today).isoformat()))}
    refresh = [d for d in (today, today - dt.timedelta(days=1)) if a <= d <= last]  # refresh the last two days
    back = [last - dt.timedelta(days=i) for i in range((last - a).days + 1)]  # newest first
    back = [d for d in back if d not in refresh]
    full = lambda d: info.get(d.isoformat(), (0, 0))[0] >= 24
    todo = [d for d in back if not full(d)]  # no grid/load data yet
    todo += [d for d in back if full(d) and info[d.isoformat()][1] < 24 and d.isoformat() not in _no_pv]  # PV only
    todo += [d for d in (today - dt.timedelta(days=i) for i in range(1, 15))  # recent days the forecast learns from
             if d not in back and d not in refresh and full(d) and info[d.isoformat()][1] < 24
             and d.isoformat() not in _no_pv]
    if b >= today:  # the prediction learns from the last six weeks, even days before this period started
        todo += [d for d in (today - dt.timedelta(days=i) for i in range(1, PREDICT_DAYS + 1))
                 if d not in back and d not in refresh and not full(d)]
    # days that came back with no grid or load figures at all while the panels did produce power are FoxESS gaps: read them again once
    empty = {r[0] for r in con.execute(
        "select day from hourly where day between ? and ? and day<? group by day "
        "having sum(coalesce(imp,0)+coalesce(exp,0)+coalesce(load,0))<0.01 and sum(coalesce(solar,0)+coalesce(pv,0))>0.5",
        (a.isoformat(), last.isoformat(), today.isoformat()))} - _empty_tried
    todo += [d for d in back if d.isoformat() in empty and d not in todo]
    todo.sort(reverse=True)
    n = 0
    for d in refresh + todo[:MAX_DAYS_PER_SYNC]:
        if d.isoformat() in empty:
            _empty_tried.add(d.isoformat())
        need_report = d in refresh or not full(d) or d.isoformat() in empty
        try:
            warnings += store_day(con, c, d, need_report)
            n += 1
            con.commit()  # don't hold the database locked while waiting on FoxESS
        except ApiLimit:
            con.commit()
            raise  # nothing more can be fetched until FoxESS allows it; the gap is filled automatically afterwards
        except Exception as e:
            if d not in refresh and not full(d):
                raise  # a past day with no data is a real problem
            warnings.append(f"Could not refresh {d.isoformat()} ({e}); using the data already stored.")
    con.commit()
    if auto:
        _last_auto[0] = time.time()
    return dict(fetched_days=n, remaining=max(len(todo) - MAX_DAYS_PER_SYNC, 0), warnings=warnings)


@app.post("/api/sync")
def sync():
    c = load()
    try:
        return jsonify(run_sync(c, request.args.get("auto") == "1"))
    except Exception as e:
        return fail(e)


@app.get("/api/live")
def live():
    c = load()
    try:
        res = fox("/op/v0/device/real/query", {"sn": c["sn"], "variables": [
            "pvPower", "loadsPower", "feedinPower", "gridConsumptionPower", "SoC",
            "batChargePower", "batDischargePower"]}, c)
        return jsonify({x["variable"]: [x["value"], x.get("unit", "")] for x in res[0]["datas"]})
    except Exception as e:
        return fail(e)


def mins(t):
    """Minutes since midnight from 'HH:MM' (older saved configs used whole hours)."""
    if isinstance(t, (int, float)):
        return int(t) * 60
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def spans(p):
    """A period as minute ranges. An end at or before the start runs past midnight,
    so 00:00 to 00:00 is the whole day and 16:00 to 00:00 runs to midnight."""
    s, e = mins(p["start"]), mins(p["end"])
    return [(s, e)] if s < e else [(s, 1440), (0, e)]


def split_hour(periods, d, h):
    """Share one hour between periods (first match wins). Returns [(period, fraction)], uncovered fraction."""
    free, out = [(h * 60, h * 60 + 60)], []
    for p in periods:
        if (p["days"] == "weekday" and d.weekday() >= 5) or (p["days"] == "weekend" and d.weekday() < 5):
            continue
        got = 0
        for a, b in spans(p):
            nxt = []
            for fa, fb in free:
                lo, hi = max(a, fa), min(b, fb)
                if lo < hi:
                    got += hi - lo
                    if fa < lo:
                        nxt.append((fa, lo))
                    if hi < fb:
                        nxt.append((hi, fb))
                else:
                    nxt.append((fa, fb))
            free = nxt
        if got:
            out.append((p, got / 60))
    return out, sum(b - a for a, b in free) / 60


def tariffs_for(c):
    """With 'combine' on, every tariff's rates are added together on one bill."""
    ts = c.get("tariffs", [])
    if c.get("combine", True) and len(ts) > 1:
        def merged(key):
            return [dict(p, name=f"{t['name']}: {p['name']}") for t in ts for p in t.get(key, [])]
        return [{"name": "All tariffs combined", "usage": merged("usage"), "feedin": merged("feedin")}]
    return ts


def compute(c, a, b, rows=None):
    if rows is None:
        rows = db().execute(ROWS_SQL + " where day between ? and ?", (a, b)).fetchall()
    days = (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days + 1
    tot = {"solar": sum(r[2] for r in rows), "bat_out": sum(r[6] for r in rows), "bat_in": sum(r[7] for r in rows),
           "load": sum(r[3] for r in rows),
           "import": sum(r[4] for r in rows), "export": sum(r[5] for r in rows),
           "days": days, "days_with_data": len({r[0] for r in rows})}
    def price(plans, col):
        res = []
        for t in plans:
            per, unc = {}, 0.0
            for r in rows:
                parts, free = split_hour(t["periods"], dt.date.fromisoformat(r[0]), r[1])
                unc += r[col] * free
                for p, f in parts:
                    x = per.setdefault(p["name"], {"kwh": 0.0, "cost": 0.0, "rate": p["rate"]})
                    if x["rate"] != p["rate"]:
                        x["rate"] = None  # same name used with different rates
                    x["kwh"] += r[col] * f
                    x["cost"] += r[col] * f * p["rate"] / 100
            res.append({"name": t["name"], "periods": per, "uncovered_kwh": unc,
                        "cost": sum(x["cost"] for x in per.values())})
        return res

    gst_pct = c.get("gst", 0)
    supply = c.get("supply", 0) * days / 100
    tot.update(supply_rate=c.get("supply", 0), gst_pct=gst_pct)
    plans = []
    for t in tariffs_for(c):
        u = price([{"name": t["name"], "periods": t.get("usage", [])}], 4)[0]
        f = price([{"name": t["name"], "periods": t.get("feedin", [])}], 5)[0]
        gst = (u["cost"] + supply) * gst_pct / 100
        plans.append({"name": t["name"], "usage": u, "feedin": f, "supply_cost": supply, "gst": gst,
                      "total": u["cost"] + supply + gst - f["cost"]})
    return {"totals": tot, "plans": sorted(plans, key=lambda x: x["total"])}


@app.get("/api/period")
def period_info():
    try:
        a, b = period(load())
        t = min(b, dt.date.today())
        return jsonify(start=a.isoformat(), end=b.isoformat(), through=t.isoformat(),
                       full_days=(b - a).days + 1, elapsed_days=max((t - a).days + 1, 0))
    except Exception as e:
        return fail(e)


@app.get("/api/bill")
def bill():
    c = load()
    try:
        a, b = period(c)
        today = dt.date.today()
        if a > today:
            raise ValueError("That billing period has not started yet")
        t = min(b, today)
        out = compute(c, a.isoformat(), t.isoformat())
        out["period"] = {"start": a.isoformat(), "end": b.isoformat(), "through": t.isoformat(),
                         "full_days": (b - a).days + 1, "elapsed_days": (t - a).days + 1}
        return jsonify(out)
    except Exception as e:
        return fail(e)


_today_at = [0.0]
_today_lock = threading.Lock()


@app.get("/api/today")
def today():
    """Refresh today's hourly data, then price just today (full day's supply charge included)."""
    c = load()
    try:
        d = dt.date.today()
        if request.args.get("refresh", "1") != "0":
            if not (c["api_key"] and c["sn"]):
                raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
            # refresh in the background (at most one at a time, at most every 5 minutes) so the page never waits on FoxESS
            if time.time() - _today_at[0] > 300 and _today_lock.acquire(blocking=False):
                def work(c=c, d=d):
                    try:
                        con = db()
                        store_day(con, c, d)
                        con.commit()
                        _today_at[0] = time.time()
                    except Exception:
                        _today_at[0] = time.time() - 240  # try again in a minute
                    finally:
                        _today_lock.release()
                threading.Thread(target=work, daemon=True).start()
        return jsonify(compute(c, d.isoformat(), d.isoformat()))
    except Exception as e:
        return fail(e)


# ---------------- solar forecast, battery runtime, system detection ----------------
_cache = {}


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def weather_series(c):
    """Hourly panel-plane irradiance (W/m2) and cloud cover from Open-Meteo, past 14 days plus 3 ahead.
    Open-Meteo stamps each value at the END of its hour, so shift it back to the hour it describes."""
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=20, params={
        "latitude": c["lat"], "longitude": c["lon"], "hourly": "global_tilted_irradiance,cloud_cover",
        "tilt": c["tilt"], "azimuth": c["azimuth"], "timezone": "auto", "past_days": 14, "forecast_days": 3})
    j = r.json()
    if j.get("error"):
        raise RuntimeError(f"Weather service: {j.get('reason')}")
    t, g, cl = j["hourly"]["time"], j["hourly"]["global_tilted_irradiance"], j["hourly"]["cloud_cover"]
    return {t[i]: (g[i + 1] or 0, cl[i + 1] or 0) for i in range(len(t) - 1)}


def ha_home():
    """The home location set in Home Assistant (Settings > System > General): (lat, lon, name), or None if it can't be read."""
    def get():
        r = requests.get("http://supervisor/core/api/config", headers={"Authorization": f"Bearer {ha_token()}"}, timeout=5)
        r.raise_for_status()
        j = r.json()
        if j.get("latitude") is None or j.get("longitude") is None:
            raise ValueError("Home Assistant has no home location")
        return (float(j["latitude"]), float(j["longitude"]), j.get("location_name") or "Home")
    try:
        return cached(("home_loc",), 3600, get)
    except Exception:
        return None


def apply_location(c):
    """Use the Home Assistant home location, unless 'Use different location' is on in Billing settings.
    The saved postcode and coordinates are left alone, so ticking the box again brings them back."""
    if not c.get("loc_override"):
        h = ha_home()
        if h:
            c["lat"], c["lon"], c["place"] = h
    return c


def pv_model(c):
    """Returns (kwh_for_hour(key), factor, days_used). The factor is learned from your own stored output."""
    c = apply_location(dict(c))
    if c.get("lat") is None or c.get("lon") is None or not c.get("pv_kwp"):
        raise ValueError("Add your solar panel size in Home Assistant under All settings, Billing settings first (and a location, if Home Assistant has no home location set)")
    series = cached(("wx", c["lat"], c["lon"], c["tilt"], c["azimuth"]), 1800, lambda: weather_series(c))
    cap = c.get("inverter_kw") or 1e9
    raw = lambda k: min(series[k][0] / 1000 * c["pv_kwp"], cap) if k in series else 0.0
    today, act, pred, used = dt.date.today(), 0.0, 0.0, 0
    con = db()
    for i in range(1, 15):
        d = (today - dt.timedelta(days=i)).isoformat()
        rows = con.execute("select hour,pv from hourly where day=? and pv is not null", (d,)).fetchall()
        if len(rows) == 24 and all(f"{d}T{h:02d}:00" in series for h, _ in rows):
            act += sum(r[1] for r in rows)
            pred += sum(raw(f"{d}T{h:02d}:00") for h, _ in rows)
            used += 1
    factor = max(0.3, min(1.2, act / pred)) if used >= 3 and pred > 1 else 0.8
    cap_k = lambda k: min(raw(k) * factor, cap)
    return {"kwh": cap_k, "factor": factor, "days_used": used, "series": series}


def geocode_lookup(pc, cc):
    """Turn a postcode into coordinates: {"lat", "lon", "place"}."""
    r = requests.get("https://geocoding-api.open-meteo.com/v1/search", timeout=15,
                     params={"name": pc, "count": 5, "countryCode": cc, "language": "en", "format": "json"})
    res = r.json().get("results") or []
    if not res:
        raise ValueError("No match for that postcode. Check the country code")
    g = res[0]
    return {"lat": g["latitude"], "lon": g["longitude"], "place": ", ".join(x for x in (g.get("name"), g.get("admin1")) if x)}


@app.get("/api/forecast")
def forecast():
    c = load()
    try:
        m = pv_model(c)
        today = dt.date.today()
        days = []
        for i in range(3):
            d = (today + dt.timedelta(days=i)).isoformat()
            hrs = [m["kwh"](f"{d}T{h:02d}:00") for h in range(24)]
            clouds = [m["series"][f"{d}T{h:02d}:00"][1] for h in range(24) if hrs[h] > 0 and f"{d}T{h:02d}:00" in m["series"]]
            days.append({"date": d, "kwh": sum(hrs), "peak_kw": max(hrs), "hours": hrs,
                         "irr": [m["series"].get(f"{d}T{h:02d}:00", (0, 0))[0] for h in range(24)],
                         "clouds": [m["series"].get(f"{d}T{h:02d}:00", (0, 0))[1] for h in range(24)],
                         "cloud": sum(clouds) / len(clouds) if clouds else None})
        act = [0.0] * 24
        for h, sol in db().execute("select hour,coalesce(pv,0) from hourly where day=?", (today.isoformat(),)):
            act[h] = sol
        return jsonify(place=c["place"], factor=m["factor"], days_used=m["days_used"], days=days, actual_today=act)
    except Exception as e:
        return fail(e)


def history_last(c, minutes, variables):
    end = int(time.time() * 1000)
    res = fox("/op/v0/device/history/query", {"sn": c["sn"], "variables": variables,
                                              "begin": end - minutes * 60000, "end": end}, c)
    return {d["variable"]: [x["value"] for x in d["data"] if x.get("value") is not None] for d in res[0]["datas"]}


@app.get("/api/battery")
def battery():
    c = load()
    try:
        if not (c["api_key"] and c["sn"]):
            raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
        if not c.get("battery_kwh"):
            raise ValueError("Enter your battery size in Home Assistant under All settings, Billing settings")
        real = cached(("real", c["sn"]), 60, lambda: fox("/op/v0/device/real/query", {
            "sn": c["sn"], "variables": ["SoC", "loadsPower"]}, c)[0]["datas"])
        vals = {x["variable"]: x.get("value") for x in real}
        if vals.get("SoC") is None:
            raise ValueError("FoxESS did not report a battery charge (SoC). Check a battery is connected to this inverter.")
        soc, load_now = float(vals["SoC"]), float(vals.get("loadsPower") or 0)
        try:  # the last hour's average, if the history is available; otherwise the current reading
            pts = cached(("hist", c["sn"]), 300, lambda: history_last(c, 60, ["loadsPower"])).get("loadsPower") or []
            load_kw = sum(pts) / len(pts) if pts else load_now
        except Exception:
            load_kw = load_now
        min_soc = c["min_soc"] if c.get("min_soc") is not None else 10
        cap = c["battery_kwh"] / 1000 if c["battery_kwh"] > 1000 else c["battery_kwh"]  # tolerate a value in Wh
        usable = max(cap * (soc - min_soc) / 100, 0)
        hours = 0.0 if usable == 0 else (usable / load_kw if load_kw > 0.05 else None)
        return jsonify(soc=soc, min_soc=min_soc, usable_kwh=usable, load_kw=load_kw, hours=hours,
                       until=aware(dt.datetime.now() + dt.timedelta(hours=hours)) if hours is not None else None)
    except Exception as e:
        return fail(e)


@app.get("/api/detect")
def detect():
    """Ask FoxESS what it knows about the system. Anything not found must be entered by hand."""
    c = load()
    found, notes, raw = {}, [], {}
    if not (c["api_key"] and c["sn"]):
        return jsonify(error="Add your API key and inverter serial number first"), 400
    try:
        d = fox("/op/v0/device/detail", {"sn": c["sn"]}, c, "GET")
        raw["detail"] = d
        if isinstance(d, dict):
            if d.get("capacity"):
                v = float(d["capacity"])
                found["inverter_kw"] = v / 1000 if v > 100 else v
            caps = [float(b["capacity"]) for b in d.get("batteryList") or [] if isinstance(b, dict) and b.get("capacity")]
            if caps:
                total = sum(caps)
                found["battery_kwh"] = total / 1000 if total > 1000 else total
                if total > 1000:
                    notes.append(f"Battery capacity was reported as {total:g}, so it was treated as watt-hours "
                                 f"({total / 1000:g} kWh). Check this matches your battery.")
    except Exception as e:
        notes.append(f"Device details: {e}")
    try:
        r = fox("/op/v0/device/battery/soc/get", {"sn": c["sn"]}, c, "GET")
        raw["soc"] = r
        v = r.get("minSocOnGrid", r.get("minSoc")) if isinstance(r, dict) else None
        if v is not None:
            found["min_soc"] = float(v)
    except Exception as e:
        notes.append(f"Minimum SoC: {e}")
    return jsonify(found=found, notes=notes, raw=raw)


@app.post("/api/apply_detected")
def apply_detected():
    """Put what FoxESS reported into the Billing helpers (inverter size, battery size, minimum charge)."""
    found = (request.get_json() or {}).get("found") or {}
    names = {"inverter_kw": "input_number.bill_inverter_size", "battery_kwh": "input_number.bill_battery_size",
             "min_soc": "input_number.bill_battery_minimum_charge"}
    try:
        for k, eid in names.items():
            if k in found:
                ha_set(eid, found[k])
        return jsonify(ok=True)
    except Exception as e:
        return fail(e)


# ---------------- inverter work mode, grid status and outage alerts ----------------
WORK_MODES = {"SelfUse": "Self use", "Feedin": "Feed-in priority", "Backup": "Back-up", "PeakShaving": "Peak shaving",
              "ForceCharge": "Force charge", "ForceDischarge": "Force discharge"}
RUNNING_STATE_UP = {163: True, 167: False}  # only used when grid voltage isn't reported
_mode_cache, _status = {}, {"at": 0.0, "data": None}


def mode_text(v):
    if not v:
        return None
    return WORK_MODES.get(v) or re.sub(r"(?<!^)(?=[A-Z])", " ", str(v)).capitalize()


def get_work_mode(c):
    """The inverter's work mode setting. Cached, and a failure is remembered longer so it isn't retried every refresh."""
    hit = _mode_cache.get(c["sn"])
    if hit and time.time() - hit[0] < (300 if hit[1] else 1800):
        return hit[1], hit[2]
    value, err = None, None
    for method in ("POST", "GET"):  # FoxESS documents this call both ways
        try:
            r = fox("/op/v0/device/setting/get", {"sn": c["sn"], "key": "WorkMode"}, c, method)
            v = r.get("value") if isinstance(r, dict) else r
            if v not in (None, ""):
                value, err = str(v), None
                break
            err = "FoxESS did not return a work mode"
        except ApiLimit as e:
            return None, str(e)
        except Exception as e:
            err = str(e)
    _mode_cache[c["sn"]] = (time.time(), value, err)
    return value, err


def fetch_status(c):
    names = ["RVolt", "RFreq", "runningState", "SoC", "loadsPower"]
    try:
        res = fox("/op/v0/device/real/query", {"sn": c["sn"], "variables": names}, c)
    except Exception:  # some inverters reject variables they don't have, so retry with the essentials
        res = fox("/op/v0/device/real/query", {"sn": c["sn"], "variables": ["RVolt", "SoC"]}, c)
    vals = {x["variable"]: x.get("value") for x in res[0]["datas"]}
    num = lambda k: float(vals[k]) if vals.get(k) not in (None, "") else None
    volt, rs = num("RVolt"), num("runningState")
    rs = int(rs) if rs is not None else None
    up = (volt >= 100) if volt is not None else RUNNING_STATE_UP.get(rs)
    return {"grid_up": up, "voltage": volt, "freq": num("RFreq"), "running_state": rs, "soc": num("SoC"),
            "at": dt.datetime.now().isoformat(timespec="seconds")}


def ha_token():
    """The key Home Assistant gives this add-on. Normally an environment variable; s6 images also keep a copy in a file."""
    for k in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        if os.environ.get(k):
            return os.environ[k]
    for p in ("/run/s6/container_environment/SUPERVISOR_TOKEN", "/var/run/s6/container_environment/SUPERVISOR_TOKEN"):
        try:
            return open(p).read().strip()
        except OSError:
            pass
    return None


CLEAR_OF = {"grid_down": "grid_up", "temp_warning": "temp_clear", "load_warning": "load_clear"}


def recipients(c):
    """Everyone who gets notifications: each person has their own phone (notify service) and their own ticks."""
    out = []
    for r in c.get("recipients") or []:
        svc = (r.get("service") or "").strip()
        if svc:
            out.append({"name": (r.get("name") or "").strip() or svc, "service": svc,
                        "events": {**NOTIFY_EVENTS, **(r.get("events") or {})}})
    return out


def targets_for(c, event):
    """{notify service: who} for one kind of event. The panel gets everything; each person gets what they ticked."""
    out = {}
    panel = (c.get("panel_service") or "").strip()
    if panel:
        out[panel] = "the panel"
    for r in recipients(c):
        if r["events"].get(event):
            out.setdefault(r["service"], r["name"])
    return out


def event_wanted(c, event):
    """True when anyone would be told about this event (so it is worth checking for)."""
    if targets_for(c, event) or (c.get("alert_webhook") or "").strip():
        return True
    return bool(c.get("ha_persistent", True)) and (event in CLEAR_OF or event in CLEAR_OF.values())


def can_notify(c):
    return bool((c.get("panel_service") or "").strip() or recipients(c) or (c.get("alert_webhook") or "").strip())


_slug = [None]


def addon_slug():
    """This add-on's slug as Home Assistant knows it (used to build the link a tapped notification opens)."""
    if _slug[0]:
        return _slug[0]
    try:
        r = requests.get("http://supervisor/addons/self/info", headers={"Authorization": f"Bearer {ha_token()}"}, timeout=5)
        _slug[0] = r.json()["data"]["slug"]
        return _slug[0]
    except Exception:
        return "foxess_billing"


ALERT_PAGE = "/power-bill/alerts"  # the native Home Assistant dashboard that lists the alerts (see publish_state)


def alert_link(c):
    """Where tapping a notification goes: this app's own sidebar page in Home Assistant, which opens on the active alerts.
    Home Assistant gives every add-on panel the address /<add-on slug>. Settings can override it."""
    return (c.get("alert_url") or "").strip() or ALERT_PAGE


def ha_service(domain, service, data):
    token = ha_token()
    if not token:
        raise RuntimeError("Home Assistant access is not available. Update the add-on and restart it.")
    r = requests.post(f"http://supervisor/core/api/services/{domain}/{service}", timeout=10,
                      headers={"Authorization": f"Bearer {token}"}, json=data)
    if r.status_code >= 400:
        raise RuntimeError(f"Home Assistant said {r.status_code}: {r.text[:120]}")


def brief(text, limit=130):
    """The first sentence or two of a message, short enough to read on a lock screen."""
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text.strip())
    out = parts[0]
    if len(parts) > 1 and len(out) + len(parts[1]) < limit:
        out += " " + parts[1]
    return out


def ha_notify(service, title, message, urgent, tag, url=None, level="info"):
    """Push through Home Assistant's notify service (for example the mobile app on a phone).
    Short headline, a brief body, and tapping it (or the Open button) opens the alerts page."""
    data = {"tag": tag or "foxess", "ttl": 0, "priority": "high" if urgent else "normal", "group": "foxess_billing",
            "subtitle": "Power Bill", "color": "#d93025" if level == "red" else "#f9ab00" if level == "amber" else "#188038",
            "channel": "Power Bill alerts" if urgent else "Power Bill"}
    if url:
        data.update(url=url, clickAction=url, actions=[{"action": "URI", "title": "Open", "uri": url}])  # url: iPhone, clickAction: Android
    if urgent:
        data["push"] = {"interruption-level": "time-sensitive"}
    ha_service("notify", service, {"title": title, "message": brief(message), "data": data})


def send_alert(c, title, message, urgent=False, event=None, tag=None, only=None, level="info"):
    """Deliver a notification to the people who ticked this event and to the panel, plus the webhook if there is one.
    With 'only' (a notify service) it goes just there, which is what the test buttons use. Returns (sent to, problems)."""
    sent, errors = [], []
    url = alert_link(c)
    if only:
        targets = {only: only}
    elif event:
        targets = targets_for(c, event)
    else:  # a general test: everyone
        targets = {}
        for r in recipients(c):
            targets.setdefault(r["service"], r["name"])
        if (c.get("panel_service") or "").strip():
            targets[c["panel_service"].strip()] = "the panel"
    for svc, who in targets.items():
        try:
            ha_notify(svc, title, message, urgent, tag or event, url, level)
            sent.append(who)
        except Exception as e:
            errors.append(f"{who}: {e}")
    hook = (c.get("alert_webhook") or "").strip()
    if hook and not only:
        if not hook.startswith(("http://", "https://")):
            errors.append("The webhook address must start with http:// or https://")
        else:
            try:
                requests.post(hook, json={"title": title, "message": message, "urgent": urgent, "event": event, "url": url,
                                          "time": dt.datetime.now().isoformat(timespec="seconds")}, timeout=10).raise_for_status()
                sent.append("webhook")
            except Exception as e:
                errors.append(f"webhook: {e}")
    if not targets and not (hook and not only) and not event:
        errors.append("No notification destination is chosen. Add yourself under Notifications in Settings.")
    return sent, errors


# ---------------- active alerts: shown in the app and as Home Assistant notifications ----------------
def pn_id(key):
    return "foxess_" + re.sub(r"[^a-z0-9_]", "_", key.lower())


def persist_show(c, key, title, text, since=None):
    """Keep an active alert visible in Home Assistant's own notifications list until it clears."""
    if not c.get("ha_persistent", True):
        return
    when = f"\n\n_Since {since[11:16]}, {dt.date.fromisoformat(since[:10]).strftime('%a %-d %b')}_" if since else ""
    try:
        ha_service("persistent_notification", "create", {
            "notification_id": pn_id(key), "title": title,
            "message": f"{text}{when}\n\n[View alerts]({alert_link(c)})"})
    except Exception:
        pass  # a missing Home Assistant must never stop the alert itself


def persist_hide(key):
    try:
        ha_service("persistent_notification", "dismiss", {"notification_id": pn_id(key)})
    except Exception:
        pass


def alert_log(con, key, action, level, title, text, now=None):
    con.execute("insert into alerts_log values(?,?,?,?,?,?)",
                ((now or dt.datetime.now()).isoformat(timespec="seconds"), key, action, level, title, text))
    con.execute("delete from alerts_log where rowid not in (select rowid from alerts_log order by rowid desc limit 200)")


def alert_rows(con=None):
    con = con or db()
    cols = ("key", "kind", "part", "level", "title", "text", "since", "last_sent", "last_value", "peak", "event", "side")
    return {r[0]: dict(zip(cols, r)) for r in con.execute("select " + ",".join(cols) + " from alerts_active")}


def alert_raise(c, key, kind, part, level, title, text, event, urgent=False, value=None, side=None, notify=True, at=None):
    """Make an alert active (or refresh it), tell the people who want to know, and show it in Home Assistant."""
    now = (at or dt.datetime.now()).isoformat(timespec="seconds")
    con = db()
    row = alert_rows(con).get(key)
    since = row["since"] if row else now
    peak = value
    if row and row["peak"] is not None and value is not None:
        peak = max(row["peak"], value) if side != "low" else min(row["peak"], value)
    con.execute("insert or replace into alerts_active(key,kind,part,level,title,text,since,last_sent,last_value,peak,event,side)"
                " values(?,?,?,?,?,?,?,?,?,?,?,?)", (key, kind, part, level, title, text, since,
                                                      now if notify else (row or {}).get("last_sent"), value, peak, event, side))
    if notify:
        alert_log(con, key, "raised" if not row else "updated", level, title, text, at)
    con.commit()
    con.close()
    if notify:
        send_alert(c, title, text, urgent=urgent, event=event, tag=pn_id(key), level=level)
        persist_show(c, key, title, text, since)
        publish_state(c)


def alert_track(key, value, side):
    """Remember the worst reading while an alert stays active (no notification)."""
    con = db()
    row = alert_rows(con).get(key)
    if row and value is not None:
        peak = value if row["peak"] is None else (min(row["peak"], value) if side == "low" else max(row["peak"], value))
        con.execute("update alerts_active set peak=? where key=?", (peak, key))
        con.commit()
    con.close()


def alert_clear(c, key, title, text, event, at=None):
    con = db()
    had = con.execute("delete from alerts_active where key=?", (key,)).rowcount
    alert_log(con, key, "cleared", "ok", title, text, at)
    con.commit()
    con.close()
    send_alert(c, title, text, event=event, tag=pn_id(key), level="ok")
    persist_hide(key)
    publish_state(c)
    return had


def publish_state(c=None):
    """Publish the alerts as sensor.power_bill_alerts so the Power Bill dashboard in Home Assistant can show them."""
    try:
        con = db()
        rows = sorted(alert_rows(con).values(), key=lambda r: r["since"])
        log = con.execute("select ts,action,level,title,text from alerts_log order by rowid desc limit 8").fetchall()
        con.close()
        now = dt.datetime.now()
        icon = {"red": "🔴", "amber": "🟠"}
        md = ""
        for r in rows:
            since = dt.datetime.fromisoformat(r["since"])
            mins = round((now - since).total_seconds() / 60)
            md += (f"### {icon.get(r['level'], '🟠')} {r['title']}\n{r['text']}\n\n"
                   f"<sub>Since {since.strftime('%-I:%M%p').lower()} · {span_text(mins)} ago</sub>\n\n---\n")
        past = ""
        for ts, action, level, title, text in log:
            t = dt.datetime.fromisoformat(ts)
            past += f"- **{t.strftime('%-I:%M%p').lower()}**{'' if t.date() == now.date() else t.strftime(' %a %-d %b')} · {title}\n"
        ha_token_ = ha_token()
        if not ha_token_:
            return
        requests.post("http://supervisor/core/api/states/sensor.power_bill_alerts", timeout=8,
                      headers={"Authorization": f"Bearer {ha_token_}"},
                      json={"state": len(rows), "attributes": {
                          "friendly_name": "Power Bill alerts", "icon": "mdi:bell-alert" if rows else "mdi:bell-check-outline",
                          "unit_of_measurement": "alerts", "active": md.strip(), "recent": past.strip(),
                          "updated": now.strftime("%-I:%M%p").lower()}})
    except Exception:
        pass


_sensor_today_at = [0.0]


def publish_bill():
    """Publish the running total for the current billing period as sensors for the Energy dashboard's Billing tab."""
    try:
        tok = ha_token()
        if not tok:
            return
        c = load()
        a, b = period(c)
        today = dt.date.today()
        if a > today:
            return
        t = min(b, today)
        out = compute(c, a.isoformat(), t.isoformat())
        if not out["plans"]:
            return
        p, tot = out["plans"][0], out["totals"]
        elapsed, full = (t - a).days + 1, (b - a).days + 1
        base = {"start": a.isoformat(), "end": b.isoformat(), "through": t.isoformat(),
                "elapsed_days": elapsed, "full_days": full, "days_left": max(full - elapsed, 0),
                "plan": p["name"], "updated": dt.datetime.now().strftime("%-I:%M%p").lower(),
                "range": f"{a.day} {a.strftime('%b')} to {b.day} {b.strftime('%b')}"}
        usage, feedin = round(p["usage"]["cost"], 2), round(p["feedin"]["cost"], 2)
        free_kwh = sum(x["kwh"] for x in p["usage"]["periods"].values() if x["rate"] == 0)
        paid_kwh = max(tot["import"] - free_kwh, 0)
        supply, gst, total = round(p["supply_cost"], 2), round(p["gst"], 2), round(p["total"], 2)
        sensors = {
            "power_bill_period_total": (total, "Power bill - this period (net)", "mdi:cash-multiple", "AUD",
                                        {"usage_cost": usage, "feedin_credit": feedin, "supply_cost": supply, "gst": gst,
                                         "import_kwh": round(tot["import"], 1), "free_import_kwh": round(free_kwh, 1),
                                         "paid_import_kwh": round(paid_kwh, 1), "export_kwh": round(tot["export"], 1),
                                         "average_per_day": round(total / elapsed, 2) if elapsed else 0}),
            "power_bill_period_usage": (usage, "Power bill - usage cost", "mdi:transmission-tower-import", "AUD", {}),
            "power_bill_period_feedin": (feedin, "Power bill - feed-in credit", "mdi:transmission-tower-export", "AUD", {}),
            "power_bill_period_supply": (supply, "Power bill - supply charges", "mdi:calendar-today", "AUD", {}),
            "power_bill_period_days": (elapsed, "Power bill - days into period", "mdi:calendar-range", "days", {}),
        }
        # today's running net bill (full day's supply charge included), kept fresh by re-reading today from FoxESS at most every 15 minutes
        try:
            if time.time() - _sensor_today_at[0] > 900 and c.get("api_key") and c.get("sn") and not api_blocked():
                _sensor_today_at[0] = time.time()
                con = db()
                store_day(con, c, today)
                con.commit()
                con.close()
        except Exception:
            pass
        td = compute(c, today.isoformat(), today.isoformat())
        if td["plans"]:
            tp = td["plans"][0]
            sensors["power_bill_today_total"] = (round(tp["total"], 2), "Power bill - today so far (net)", "mdi:cash-clock", "AUD",
                                                 {"date": today.isoformat(), "usage_cost": round(tp["usage"]["cost"], 2),
                                                  "feedin_credit": round(tp["feedin"]["cost"], 2),
                                                  "supply_cost": round(tp["supply_cost"], 2), "gst": round(tp["gst"], 2),
                                                  "import_kwh": round(td["totals"]["import"], 1),
                                                  "export_kwh": round(td["totals"]["export"], 1)})
        # the end-of-period prediction, so alerts, dashboards and automations can use it without opening this app
        try:
            pr = predict_data(c)
            pp = pr["plans"][0]
            pt = round(pp["total"], 2)
            pextra = {"status": "owing" if pt > 0 else "credit", "so_far": round(pp.get("so_far_total") or 0, 2),
                      "feedin_credit": round(pp["feedin"]["cost"], 2), "supply_cost": round(pp["supply_cost"], 2),
                      "basis_days": pr["period"]["basis_days"],
                      "low": round(pp["low_total"], 2), "high": round(pp["high_total"], 2),
                      "car_charges_expected": round(pr["car"]["expected"], 1),
                      "car_charge_cost_each": round(pr["car"]["cost_each"], 2)}
            sensors["power_bill_predicted_total"] = (pt, "Power bill - predicted for the period (net)", "mdi:crystal-ball", "AUD", pextra)
        except Exception:
            pass
        sensors["power_bill_days_left"] = (max(full - elapsed, 0), "Power bill - days left in period", "mdi:calendar-end", "days", {})
        sensors["power_bill_period_end"] = (b.isoformat(), "Power bill - period ends", "mdi:calendar-end", None, {"device_class": "date"})
        sensors["power_bill_period_start"] = (a.isoformat(), "Power bill - period started", "mdi:calendar-start", None, {"device_class": "date"})
        for eid, (state, name, icon, unit, extra) in sensors.items():
            attrs = {"friendly_name": name, "icon": icon, **base, **extra}
            if unit:
                attrs["unit_of_measurement"] = unit
            if unit == "AUD":
                attrs["device_class"] = "monetary"
            requests.post(f"http://supervisor/core/api/states/sensor.{eid}", timeout=8,
                          headers={"Authorization": f"Bearer {tok}"}, json={"state": state, "attributes": attrs})
    except Exception:
        pass


def state_watch():
    """Keep sensor.power_bill_alerts and the billing-period sensors fresh (they also disappear when Home Assistant restarts)."""
    while True:
        publish_state()
        publish_bill()
        time.sleep(300)


def alerts_resync(c):
    """After a restart: put every active alert back into Home Assistant's notifications and drop ones that cleared meanwhile."""
    con = db()
    rows = alert_rows(con)
    known = {r[0] for r in con.execute("select distinct key from alerts_log")} | {"grid", "temp:battery", "temp:inverter", "load:inverter"}
    con.close()
    for key, r in rows.items():
        persist_show(c, key, r["title"], r["text"], r["since"])
    for key in known - set(rows):
        persist_hide(key)


def alerts_boot():
    for _ in range(30):  # Home Assistant may still be starting
        try:
            if ha_token():
                requests.get("http://supervisor/core/api/config", headers={"Authorization": f"Bearer {ha_token()}"}, timeout=5).raise_for_status()
                if load().get("ha_persistent", True):
                    alerts_resync(load())
                return
        except Exception:
            pass
        time.sleep(20)


@app.get("/api/whoami")
def whoami():
    """Who is looking at the page, as Home Assistant tells the add-on (used to pre-fill a name)."""
    h = request.headers
    return jsonify(name=h.get("X-Remote-User-Display-Name") or h.get("X-Remote-User-Name") or "")


@app.get("/api/alerts")
def alerts_api():
    con = db()
    rows = sorted(alert_rows(con).values(), key=lambda r: r["since"])
    log = con.execute("select ts,key,action,level,title,text from alerts_log order by rowid desc limit 20").fetchall()
    con.close()
    now = dt.datetime.now()
    active = [{**r, "minutes": round((now - dt.datetime.fromisoformat(r["since"])).total_seconds() / 60)} for r in rows]
    return jsonify(active=active, recent=[dict(zip(("ts", "key", "action", "level", "title", "text"), r)) for r in log])


@app.get("/api/notify_services")
def notify_services():
    """The notify services Home Assistant offers (one per phone running the companion app, and so on)."""
    token = ha_token()
    if not token:
        seen = sorted(k for k in os.environ if any(w in k.upper() for w in ("TOKEN", "SUPERVISOR", "HASSIO", "HOMEASSISTANT")))
        return jsonify(error="Home Assistant access is not available. Update the add-on and restart it. "
                             f"(Variables seen: {', '.join(seen) or 'none'})"), 400
    try:
        r = requests.get("http://supervisor/core/api/services", headers={"Authorization": f"Bearer {token}"}, timeout=10)
        r.raise_for_status()
        names = sorted(n for d in r.json() if d.get("domain") == "notify" for n in (d.get("services") or {})
                       if n not in ("send_message", "persistent_notification", "notify"))
        return jsonify(services=names)
    except Exception as e:
        return jsonify(error=f"Could not list Home Assistant notify services: {e}"), 400


def track_grid(c, s):
    """Record grid up/down changes and alert on them. The very first reading never alerts."""
    up = s["grid_up"]
    if up is None:
        return
    con = db()
    row = con.execute("select up,since from grid_state where id=1").fetchone()
    now = dt.datetime.now()
    if row is None:
        con.execute("insert into grid_state values(1,?,?)", (int(up), now.isoformat(timespec="seconds")))
        con.commit()
        return
    if bool(row[0]) == up:
        return
    mins = (now - dt.datetime.fromisoformat(row[1])).total_seconds() / 60
    con.execute("update grid_state set up=?, since=? where id=1", (int(up), now.isoformat(timespec="seconds")))
    con.execute("insert into grid_events values(?,?,?)", (now.isoformat(timespec="seconds"), "up" if up else "down", mins))
    con.commit()
    clock = now.strftime("%H:%M")
    if up:
        alert_clear(c, "grid", "Grid power restored", f"The grid is back at {clock} after about {mins:.0f} minutes off grid.", "grid_up")
    else:
        extra = f" Battery at {s['soc']:.0f}%." if s.get("soc") is not None else ""
        volt = f" The grid input reads {s['voltage']:.2f} V." if s.get("voltage") is not None else ""
        alert_raise(c, "grid", "grid", "grid", "red", "Grid power lost", f"The inverter went off grid at {clock}.{volt}{extra}",
                    "grid_down", urgent=True)


def get_status(c, max_age=120):
    """Latest grid reading. Whoever fetches a fresh one (dashboard or background check) also tracks changes."""
    if _status["data"] and time.time() - _status["at"] < max_age:
        return _status["data"]
    data = fetch_status(c)
    _status.update(at=time.time(), data=data)
    track_grid(c, data)
    return data


def api_local_used(c):
    row = db().execute("select n from api_calls where day=?", (api_period(c)[0].date().isoformat(),)).fetchone()
    return row[0] if row else 0


def calls_ever():
    return db().execute("select coalesce(sum(n),0) from api_calls").fetchone()[0]


def api_used(c):
    """Requests used in the current period. When FoxESS has told us its own figure since the period began, that figure
    (plus what we have asked since) is used, so it stays right even if FoxESS resets at a different time or other
    tools share the key."""
    q = kv_get("quota")
    if q and q.get("at", 0) >= api_period(c)[0].timestamp():
        return max(q["used"] + (calls_ever() - q["calls"]), 0)
    return api_local_used(c)


def note_quota(c, total, remaining):
    """Remember FoxESS's own count, and notice when it has gone back down (the allowance was reset)."""
    prev, used, now = kv_get("quota"), total - remaining, time.time()
    if prev:
        expected = prev["used"] + (calls_ever() - prev["calls"])
        if used < expected - 30 and used < prev["used"]:
            kv_set("reset_seen", {"from": prev["at"], "to": now})
    kv_set("quota", {"at": now, "total": total, "remaining": remaining, "used": used, "calls": calls_ever()})


def read_quota(c):
    r = fox("/op/v0/user/getAccessCount", {}, c, "GET")
    note_quota(c, r["total"], r["remaining"])
    return r


def has_headroom(c):
    """True when background checks may spend requests: FoxESS is not refusing us and the last 5% of the day is kept spare."""
    return not api_blocked() and api_used(c) < 0.95 * (c.get("api_limit") or 1440)


def alert_active(*kinds):
    """True while an alert of one of these kinds is showing, so it must keep being checked until it clears."""
    con = db()
    try:
        return any(r["kind"] in kinds for r in alert_rows(con).values())
    finally:
        con.close()


def grid_watch():
    """Background loop: take a grid reading every few minutes, even with no page open, while grid alerts are on or a
    "Grid power lost" alert is showing. Without the second part an alert raised by an open page could never clear."""
    nxt = 0.0
    while True:
        time.sleep(20)
        try:
            c = load()
            if not (c.get("api_key") and c.get("sn")) or time.time() < nxt:
                continue
            showing = alert_active("grid")
            if not (showing or event_wanted(c, "grid_down") or event_wanted(c, "grid_up")):
                continue
            every = max(2, int(c.get("grid_poll_min") or 5)) * 60
            nxt = time.time() + every
            if has_headroom(c) or (showing and not api_blocked()):
                get_status(c, max_age=every - 10)
        except Exception:
            pass


def data_watch():
    """Background housekeeping: read FoxESS's own request count every hour, and once FoxESS is answering again after
    a refusal, fetch whatever was missed in the meantime."""
    last_quota = 0.0
    while True:
        time.sleep(30)
        try:
            c = load()
            if not (c.get("api_key") and c.get("sn")) or api_blocked():
                continue
            if time.time() - last_quota > 3600 and c.get("data_source") != "ha":
                last_quota = time.time()
                read_quota(c)
            if kv_get("catchup"):
                kv_set("catchup", None)
                try:
                    run_sync(c, False)
                    day = dt.date.today()
                    for d in (day - dt.timedelta(days=1), day):  # the History graph's recent days too
                        history_fill(c, d)
                except ApiLimit:
                    kv_set("catchup", True)
        except Exception:
            pass


@app.get("/api/status")
def status():
    c = load()
    try:
        if not (c["api_key"] and c["sn"]):
            raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
        out = {}
        try:
            g = get_status(c)
            out.update(grid_up=g["grid_up"], voltage=g["voltage"], freq=g["freq"],
                       grid_error=None if g["grid_up"] is not None else "FoxESS did not report the grid voltage")
        except Exception as e:
            out.update(grid_up=None, voltage=None, freq=None, grid_error=str(e), code="api_limit" if isinstance(e, ApiLimit) else None)
        v, err = get_work_mode(c)
        out.update(work_mode=v, work_mode_text=mode_text(v), mode_error=err)
        return jsonify(out)
    except Exception as e:
        return fail(e)


def temp_limits(c):
    saved = c.get("temp_limits") or {}
    return {k: {**d, **{n: v for n, v in (saved.get(k) or {}).items() if v is not None and n in d}}
            for k, d in TEMP_DEFAULT.items()}


def temp_state(v, l):
    """ok, amber or red for a temperature against its limits (None when there is no reading)."""
    if v is None:
        return None
    if v < l["cold_red"] or v > l["hot_red"]:
        return "red"
    if v < l["cold_amber"] or v > l["hot_amber"]:
        return "amber"
    return "ok"


def temp_read(c):
    """Battery and inverter temperature plus the current home load, in one FoxESS call (with a fallback)."""
    names = {"battery": "batTemperature", "inverter": "invTemperation"}
    want = list(names.values()) + ["loadsPower"]
    got = {}
    try:
        res = fox("/op/v0/device/real/query", {"sn": c["sn"], "variables": want}, c)
        got = {x["variable"]: x for x in res[0]["datas"]}
    except Exception:
        for v in want:  # one unsupported name must not hide the others
            try:
                res = fox("/op/v0/device/real/query", {"sn": c["sn"], "variables": [v]}, c)
                got.update({x["variable"]: x for x in res[0]["datas"]})
            except Exception:
                pass
    num = lambda x: float(x["value"]) if x and x.get("value") not in (None, "") else None
    temps = {k: {"value": num(got.get(v)), "unit": (got.get(v) or {}).get("unit") or "℃"} for k, v in names.items()}
    return temps, num(got.get("loadsPower"))


_rated = {}


def inverter_rated(c):
    """The inverter's maximum output in kW: the value saved in Settings, else the rating FoxESS reports for the device."""
    if float(c.get("inverter_kw") or 0) > 0:
        return float(c["inverter_kw"])
    hit = _rated.get(c["sn"])
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    kw = 0.0
    try:
        v = float(fox("/op/v0/device/detail", {"sn": c["sn"]}, c, "GET").get("capacity") or 0)
        kw = v / 1000 if v > 100 else v
    except Exception:
        pass
    _rated[c["sn"]] = (time.time(), kw)
    return kw


def temp_warnings(c, temps, load_kw, rated_kw=None):
    """Plain-language warnings: a temperature outside its normal range, and home use above what the inverter can deliver.
    The inverter's limit is its rated output, reduced by your own percentages while it (or the battery behind it) is
    outside its normal temperature range."""
    lim, out = temp_limits(c), []
    pct = {"amber": float(c.get("derate_amber") or 75), "red": float(c.get("derate_red") or 50)}
    states = {}
    for k in ("battery", "inverter"):
        v = temps[k]["value"]
        states[k] = temp_state(v, lim[k])
        if states[k] in ("amber", "red"):
            side = "high" if v > lim[k]["hot_amber"] else "low"
            out.append({"part": k, "level": states[k], "kind": "temperature", "value": v, "side": side,
                        "normal": f"{lim[k]['cold_amber']:g} to {lim[k]['hot_amber']:g} °C",
                        "text": f"The {k} is {v:.1f} °C, which is {'too ' if states[k] == 'red' else ''}{side}. Its output may be reduced."})
    if load_kw is not None and rated_kw:
        worst = "red" if "red" in states.values() else "amber" if "amber" in states.values() else None
        allowed = rated_kw * (pct[worst] / 100 if worst else 1)
        if load_kw > allowed:
            why = f" at the current temperature ({pct[worst]:.0f}% of its {rated_kw:g} kW rating)" if worst else f" (its rating is {rated_kw:g} kW)"
            out.append({"part": "inverter", "level": "red", "kind": "load", "value": load_kw, "side": "high",
                        "allowed": allowed, "why": why,
                        "text": f"Home use is {load_kw:.1f} kW but the inverter may only manage about {allowed:.1f} kW{why}. "
                                f"Cut the load or expect a shortfall."})
    return out


@app.get("/api/temps")
def temps():
    """Battery and inverter temperature right now, with the limits used to colour them and any warnings."""
    c = load()
    try:
        if not (c["api_key"] and c["sn"]):
            raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
        t, load_kw = temp_read(c)
        rated = inverter_rated(c)
        return jsonify(temps=t, limits=temp_limits(c), load_kw=load_kw, inverter_kw=rated,
                       warnings=temp_warnings(c, t, load_kw, rated))
    except Exception as e:
        return fail(e)


# ---------------- temperature and load alerts that follow the trend ----------------
TEMP_STEP = 2.0   # a change this big (°C) since the last alert is worth a new alert
LOAD_STEP = 0.5   # same for home use (kW)
REMIND_MIN = 60   # an unchanged problem is repeated this often (minutes)
PART_NAME = {"battery": "battery", "inverter": "inverter"}


def log_reading(con, part, value, ts):
    con.execute("insert into temp_log values(?,?,?)", (ts, part, value))
    con.execute("delete from temp_log where ts<?", (ts - 3 * 3600,))


def reading_ago(con, part, ts, minutes=45):
    """The reading closest to 'minutes' ago (within 20 minutes either side): (value, minutes ago) or None."""
    want = ts - minutes * 60
    row = con.execute("select ts,value from temp_log where part=? and abs(ts-?)<=1200 order by abs(ts-?) limit 1",
                      (part, want, want)).fetchone()
    return (row[1], round((ts - row[0]) / 60)) if row else None


def span_text(minutes):
    minutes = round(minutes)
    return f"{minutes} minutes" if minutes < 90 else f"{minutes / 60:.1f} hours".replace(".0 ", " ")


def compose_alert(w, prev=None, ago=None):
    """The words for a temperature or load alert, taking account of what happened since the last alert.
    w: the warning (part, kind, level, value, side, normal); prev: (value, level, "HH:MM") of the last alert for it;
    ago: (value, minutes ago) from the readings log, used when there was no earlier alert.
    Returns (title, text, urgent)."""
    v, side, level, kind = w["value"], w["side"], w["level"], w["kind"]
    if kind == "load":
        name, unit, step, fmt = "Home use", "kW", LOAD_STEP, "{:.1f}"
        state = "more than the inverter can deliver"
        head = f"Home use is {v:.1f} kW but the inverter may only manage about {w['allowed']:.1f} kW{w['why']}."
    else:
        name, unit, step, fmt = f"{w['part'].capitalize()} temperature", "°C", TEMP_STEP, "{:.1f}"
        state = ("too " if level == "red" else "") + side
        head = f"The {w['part']} is {v:.1f} °C, which is {state} (normal is {w['normal']})."
    if prev is None:
        title = "Power may not cover the load" if kind == "load" else f"{name} {state}"
        tail = " Cut the load or expect a shortfall." if kind == "load" else " Its output may be reduced."
        if ago and abs(v - ago[0]) >= (0.5 if kind == "temperature" else 0.3):
            d = v - ago[0]
            tail += f" It has {'risen' if d > 0 else 'fallen'} {abs(d):.1f} {unit} in the last {span_text(ago[1])}."
        elif ago:
            tail += f" It has been steady for the last {span_text(ago[1])}."
        return title, head + tail, level == "red" or kind == "load"
    pv, plevel, clock = prev
    d = v - pv
    worse = d * (-1 if side == "low" else 1) > 0
    what = "Home use" if kind == "load" else f"The {w['part']}"
    moved = f"{'up' if d > 0 else 'down'} {abs(d):.1f} {unit} since the last alert at {clock} ({pv:.1f} {unit})"
    if abs(d) >= step and worse:
        title = f"{name} still {'rising' if d > 0 else 'falling'}" if kind == "temperature" else "Home use still rising"
        body = f"{what} is now {v:.1f} {unit}, {moved}, and it is still {state}. It is getting worse."
        urgent = True
    elif abs(d) >= step:
        title = f"{name} easing" if kind == "temperature" else "Home use easing"
        body = (f"{what} has eased to {v:.1f} {unit}, {moved}, but it is still {state}"
                + (f" (normal is {w['normal']})." if kind == "temperature" else "."))
        urgent = level == "red"
    else:
        title = f"{name} still {state}" if kind == "temperature" else "Home use still too high"
        body = f"{what} is still {state} at {v:.1f} {unit}, about the same as at {clock} ({pv:.1f} {unit})."
        urgent = level == "red"
    if level != plevel:
        body += (" It has now reached the red level." if level == "red" else
                 " It has improved from red to amber." if plevel == "red" else "")
    return title, body, urgent


def compose_clear(w_part, kind, v, row, now):
    """The 'back to normal' message, saying how bad it got and for how long."""
    mins = (now - dt.datetime.fromisoformat(row["since"])).total_seconds() / 60
    if kind == "load":
        return "Load back within limits", (f"Home use is back within what the inverter can deliver ({v:.1f} kW). "
                                            f"It peaked at {row['peak']:.1f} kW over {span_text(mins)}." if row["peak"] is not None and v is not None
                                            else "Home use is back within what the inverter can deliver.")
    name = w_part.capitalize()
    text = f"The {w_part} temperature is back in its normal range" + (f" at {v:.1f} °C" if v is not None else "")
    if row["peak"] is not None:
        text += f". It {'bottomed out' if row['side'] == 'low' else 'peaked'} at {row['peak']:.1f} °C, and was outside the range for {span_text(mins)}."
    else:
        text += "."
    return f"{name} temperature back to normal", text


def check_alerts(c, temps, load_kw, rated, now=None):
    """Compare the latest readings with the active alerts: raise new ones, send a fresh alert when something got clearly
    better or worse (or stayed the same for an hour), and clear the ones that are over."""
    now = now or dt.datetime.now()
    ts = now.timestamp()
    con = db()
    for part in ("battery", "inverter"):
        if temps[part]["value"] is not None:
            log_reading(con, part, temps[part]["value"], ts)
    if load_kw is not None:
        log_reading(con, "load", load_kw, ts)
    con.commit()
    active = alert_rows(con)
    warns = temp_warnings(c, temps, load_kw, rated)
    seen = set()
    for w in warns:
        key = f"temp:{w['part']}" if w["kind"] == "temperature" else "load:inverter"
        seen.add(key)
        event = "temp_warning" if w["kind"] == "temperature" else "load_warning"
        row = active.get(key)
        ago = reading_ago(con, "load" if w["kind"] == "load" else w["part"], ts)
        if row is None:
            title, text, urgent = compose_alert(w, None, ago)
            alert_raise(c, key, w["kind"], w["part"], w["level"], title, text, event, urgent, w["value"], w["side"], at=now)
            continue
        step = LOAD_STEP if w["kind"] == "load" else TEMP_STEP
        last = dt.datetime.fromisoformat(row["last_sent"]) if row["last_sent"] else now - dt.timedelta(days=1)
        moved = abs(w["value"] - (row["last_value"] if row["last_value"] is not None else w["value"])) >= step
        due = moved or w["level"] != row["level"] or (now - last).total_seconds() >= REMIND_MIN * 60
        if due and (now - last).total_seconds() >= 240:
            prev = (row["last_value"] if row["last_value"] is not None else w["value"], row["level"], last.strftime("%H:%M"))
            title, text, urgent = compose_alert(w, prev, ago)
            alert_raise(c, key, w["kind"], w["part"], w["level"], title, text, event, urgent, w["value"], w["side"], at=now)
        else:
            alert_track(key, w["value"], w["side"])
    for key, row in active.items():
        if row["kind"] in ("temperature", "load") and key not in seen:
            part = row["part"]
            v = None if row["kind"] == "load" else (temps[part]["value"] if part in temps else None)
            if row["kind"] == "load":
                v = load_kw
            title, text = compose_clear(part, row["kind"], v, row, now)
            alert_clear(c, key, title, text, "temp_clear" if row["kind"] == "temperature" else "load_clear", at=now)
    con.close()


def temp_watch():
    """Background loop: while temperature alerts are on, read the temperatures every few minutes. An alert is sent when
    something becomes a problem, again when it gets clearly worse or better, as a reminder if it stays the same for an
    hour, and when it clears. Each message says how things changed since the last alert."""
    nxt = 0.0
    while True:
        time.sleep(20)
        try:
            c = load()
            if not (c.get("api_key") and c.get("sn")) or time.time() < nxt:
                continue
            showing = alert_active("temperature", "load")
            if not (showing or any(event_wanted(c, e) for e in ("temp_warning", "load_warning", "temp_clear", "load_clear"))):
                continue
            nxt = time.time() + max(5, int(c.get("temp_poll_min") or 10)) * 60
            if not (has_headroom(c) or (showing and not api_blocked())):
                continue
            t, load_kw = temp_read(c)
            check_alerts(c, t, load_kw, inverter_rated(c))
        except Exception:
            pass


@app.get("/api/grid/events")
def grid_events():
    con = db()
    rows = con.execute("select ts,state,minutes from grid_events order by ts desc limit 20").fetchall()
    cur = con.execute("select up,since from grid_state where id=1").fetchone()
    return jsonify(events=[{"ts": r[0], "state": r[1], "minutes": r[2]} for r in rows],
                   current={"up": bool(cur[0]), "since": cur[1]} if cur else None)


@app.post("/api/alert/test")
def alert_test():
    """Send a test notification: to one notify service when 'service' is given, otherwise to everyone."""
    svc = ((request.get_json(silent=True) or {}).get("service") or "").strip() or None
    sent, errors = send_alert(load(), "Test notification", "This is a test notification from your power bill app. "
                              "Tap it to open the app.", only=svc)
    return jsonify(sent=sent, errors=errors, error="; ".join(errors) or None), (200 if sent else 400)


@app.get("/api/compare")
def compare():
    """FoxESS's own daily totals for one day next to what this app has stored."""
    c = load()
    try:
        d = dt.date.fromisoformat(request.args.get("date", ""))
        if not (c["api_key"] and c["sn"]):
            raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
        names = ["generation", "feedin", "gridConsumption", "loads", "chargeEnergyToTal", "dischargeEnergyToTal"]
        res = fox("/op/v0/device/report/query", {"sn": c["sn"], "year": d.year, "month": d.month, "dimension": "month",
                                                 "variables": names}, c)
        theirs = {x["variable"]: (x.get("values") or [])[d.day - 1] if len(x.get("values") or []) >= d.day else None for x in res}
        r = db().execute("select sum(solar),sum(coalesce(pv,0)),sum(exp),sum(imp),sum(load),sum(coalesce(bchg,0)),"
                         "sum(coalesce(bdis,0)),count(pv),count(*) from hourly where day=?", (d.isoformat(),)).fetchone()
        if not r or not r[8]:
            raise ValueError("That day isn't stored yet. Fetch it first.")
        rows = [
            ("Solar (PV) produced", r[1], None, "The app uses the inverter's PV energy counter. The FoxESS report has no PV-only total."),
            ("Inverter output (PV plus battery discharge)", r[0], theirs.get("generation"), "FoxESS calls this Generation."),
            ("Exported to grid", r[2], theirs.get("feedin"), "Feed-in"),
            ("Imported from grid", r[3], theirs.get("gridConsumption"), "Grid consumption"),
            ("Home use", r[4], theirs.get("loads"), "Loads"),
            ("Battery charged", r[5], theirs.get("chargeEnergyToTal"), "Charge"),
            ("Battery discharged", r[6], theirs.get("dischargeEnergyToTal"), "Discharge"),
        ]
        return jsonify(date=d.isoformat(), pv_hours=r[7], rows=[{"label": a, "app": b, "fox": f, "note": n} for a, b, f, n in rows])
    except Exception as e:
        return fail(e)


@app.get("/api/usage")
def usage():
    c = load()
    start, nxt = api_period(c)
    con = db()
    hist = [{"day": d, "n": n} for d, n in con.execute("select day,n from api_calls order by day desc limit 7")]
    q, b, rs = kv_get("quota"), api_blocked(), kv_get("reset_seen")
    at = lambda e: aware(dt.datetime.fromtimestamp(e))
    return jsonify(used=api_used(c), counted_here=api_local_used(c), limit=c.get("api_limit") or 1440,
                   start=aware(start), resets_at=aware(nxt), history=hist,
                   fox={"used": q["used"], "remaining": q["remaining"], "total": q["total"], "at": at(q["at"])} if q else None,
                   blocked={"until": at(b["until"]), "transient": bool(b.get("transient")),
                            "message": limit_message(b["until"], bool(b.get("transient")))} if b else None,
                   reset_seen={"from": at(rs["from"]), "to": at(rs["to"])} if rs else None,
                   timezone=os.environ.get("TZ") or time.tzname[0], tz_ok=TZ_OK[0], now=aware(dt.datetime.now()))


@app.get("/api/quota")
def quota():
    try:
        return jsonify(read_quota(load()))
    except Exception as e:
        return fail(e)


# ---------------- bill prediction ----------------
PREDICT_DAYS = 42  # six weeks: long enough that a burst of car charging does not get repeated for the rest of the bill
CAR_KWH = 3.0      # an hour this far above the usual use for that hour, bought from the grid, is counted as car charging


def usual_day(con, today):
    """The average hour-by-hour day from the last six weeks of complete stored days, with car charging from the grid kept
    apart. Returns (profile, number of days, {day: {hour: car kWh bought}}). profile(h, car) gives the average for an
    hour, where car scales the car part: 1 = as often as over the whole six weeks, 0 = no more car charging.

    Tested on 13 Oct to 21 Dec 2026: this beat the earlier 14-day weekday/weekend average at 5, 10, 14 and 19 days ahead
    (11 to 20 percent smaller error). Medians, and waiting a while after a charge, were tried too and did worse."""
    days = [r[0] for r in con.execute("select day from hourly where day<? group by day having count(*)=24 "
                                      "order by day desc limit ?", (today.isoformat(), PREDICT_DAYS))]
    if not days:
        raise ValueError("There is no complete day of stored data to predict from yet. "
                         "Press Update data, or fetch a day from the calendar.")
    rows = con.execute(ROWS_SQL + f" where day in ({','.join('?' * len(days))})", days).fetchall()
    by_hour = {}
    for r in rows:
        by_hour.setdefault(r[1], []).append(r)
    avg, car, car_avg = {}, {}, {}
    for h, rs in by_hour.items():
        avg[h] = [sum(r[i] or 0 for r in rs) / len(days) for i in range(2, 8)]
        loads = sorted(r[3] or 0 for r in rs)
        usual, total = loads[len(loads) // 2], 0.0
        for r in rs:
            kwh = min((r[3] or 0) - usual, r[4] or 0)
            if kwh >= CAR_KWH:
                car.setdefault(r[0], {})[h] = kwh
                total += kwh
        car_avg[h] = total / len(days)

    def profile(h, scale=1.0):
        v, extra = list(avg.get(h, [0.0] * 6)), car_avg.get(h, 0.0) * (scale - 1)
        v[1] = max(v[1] + extra, 0)  # home use
        v[2] = max(v[2] + extra, 0)  # bought from the grid
        return v
    return profile, len(days), car


def car_summary(c, car, n_days, today):
    """How often the car has been charged at a price (free-period charging costs nothing, so it is left out), what one
    charge costs, and how the last two weeks compare with the whole six."""
    rates = (tariffs_for(c) or [{}])[0].get("usage", [])
    cost = {}
    for day, hours in car.items():
        d = dt.date.fromisoformat(day)
        cost[day] = sum(kwh * f * p["rate"] / 100 for h, kwh in hours.items() for p, f in split_hour(rates, d, h)[0])
    paid = {d: x for d, x in cost.items() if x >= 0.5}
    since = (today - dt.timedelta(days=14)).isoformat()
    recent = {d: x for d, x in paid.items() if d >= since}
    usual_rate, recent_rate = sum(paid.values()) / n_days, sum(recent.values()) / min(14, n_days)
    return {"charges": len(paid), "days": n_days, "recent_charges": len(recent),
            "cost_each": sum(paid.values()) / len(paid) if paid else 0,
            "per_day": len(paid) / n_days,
            # the busier pace, for the top of the range: never below the usual pace
            "busy_scale": max(recent_rate / usual_rate, 1.0) if usual_rate else 1.0}


def applicable_days(p, today, b, now):
    """Days left in the period on which a rate period can still happen."""
    n, d, nowm = 0, today, now.hour * 60 + now.minute
    while d <= b:
        wk = d.weekday() < 5
        if not ((p["days"] == "weekday" and not wk) or (p["days"] == "weekend" and wk)):
            if d > today or any(e > nowm for _, e in spans(p)):
                n += 1
        d += dt.timedelta(days=1)
    return n


def suggest(c, tariff, total, today, b, now):
    """How much extra export in the highest feed-in rate would bring the bill to $0 or a small credit."""
    if total <= 0:
        return {"kind": "credit", "credit": -total}
    fe = [p for p in tariff.get("feedin") or [] if p["rate"] > 0]
    if not fe:
        return {"kind": "none", "reason": "This tariff has no feed-in rate above 0c, so extra exports can't earn credit. "
                                          "Add one in Home Assistant under All settings, Billing settings."}
    p = max(fe, key=lambda q: q["rate"])
    n = applicable_days(p, today, b, now)
    if n == 0:
        return {"kind": "none", "reason": f"There are no days left in this period for the {p['name']} feed-in rate to apply."}
    rate = p["rate"] / 100
    x = max(math.ceil(total / (rate * n) * 10) / 10, 0.1)  # rounded up, so the bill lands on a small credit
    hours = sum(e - s for s, e in spans(p)) / 60
    cap = c.get("inverter_kw") or 0
    return {"kind": "export", "name": p["name"], "rate_c": p["rate"], "start": p["start"], "end": p["end"],
            "days": p["days"], "per_day_kwh": x, "applicable_days": n, "after_total": total - x * rate * n,
            "window_hours": hours, "max_kwh": cap * hours if cap else None}


def predict_data(c):
    """The prediction for the end of the billing period (used by the page and by the Home Assistant sensors)."""
    a, b = period(c)
    now = dt.datetime.now()
    today = now.date()
    if a > today:
        raise ValueError("That billing period has not started yet")
    con = db()
    profile, n_days, car = usual_day(con, today)
    car_info = car_summary(c, car, n_days, today)
    through = min(b, today)
    actual = con.execute(ROWS_SQL + " where day between ? and ?", (a.isoformat(), through.isoformat())).fetchall()
    cur = {r[1]: r for r in actual if r[0] == today.isoformat()}
    known = [r for r in actual if not (r[0] == today.isoformat() and r[1] >= now.hour)]

    def project(scale):
        """The whole period priced: what has happened, then usual days with this much of the usual car charging."""
        rows, d = list(known), today
        while d <= b:
            for h in range(now.hour if d == today else 0, 24):
                v = profile(h, scale)
                if d == today and h in cur:  # the hour in progress: never below what already happened
                    v = [max(x, y) for x, y in zip(v, cur[h][2:])]
                rows.append((d.isoformat(), h, *v))
            d += dt.timedelta(days=1)
        return compute(c, a.isoformat(), b.isoformat(), rows)

    proj = project(1.0)
    low = {p["name"]: p["total"] for p in project(0.0)["plans"]}
    high = {p["name"]: p["total"] for p in project(car_info["busy_scale"])["plans"]}
    sofar = {p["name"]: p["total"] for p in compute(c, a.isoformat(), through.isoformat())["plans"]}
    tariffs = {t["name"]: t for t in tariffs_for(c)}
    for p in proj["plans"]:
        p["so_far_total"] = sofar.get(p["name"])
        p["low_total"], p["high_total"] = low.get(p["name"]), high.get(p["name"])
        p["suggestion"] = suggest(c, tariffs[p["name"]], p["total"], today, b, now)
    proj["period"] = {"start": a.isoformat(), "end": b.isoformat(), "full_days": (b - a).days + 1,
                      "elapsed_days": (through - a).days + 1, "basis_days": n_days}
    proj["car"] = {**car_info, "expected": car_info["per_day"] * max((b - today).days, 0)}
    return proj


@app.get("/api/predict")
def predict():
    try:
        return jsonify(predict_data(load()))
    except Exception as e:
        return fail(e)


def day_payload(c, d):
    con = db()
    rows = con.execute("select hour,coalesce(pv,0),load,imp,exp,coalesce(bdis,0),coalesce(bchg,0) from hourly "
                       "where day=? order by hour", (d,)).fetchall()
    missing = con.execute("select count(*) from hourly where day=? and pv is null", (d,)).fetchone()[0] > 0
    return {"date": d, "pv_missing": missing,
            "rows": [dict(zip(("hour", "solar", "load", "imp", "exp", "bdis", "bchg"), r)) for r in rows],
            "bill": compute(c, d, d) if rows else None}


@app.get("/api/calendar")
def calendar():
    c = load()
    month = request.args.get("month") or dt.date.today().strftime("%Y-%m")
    rows = db().execute("select day,sum(coalesce(pv,0)),sum(load),sum(imp),sum(exp) from hourly where day like ? group by day",
                        (month + "-%",)).fetchall()
    days = {}
    for day, sol, ld, imp, exp in rows:
        plans = compute(c, day, day)["plans"]
        days[day] = {"solar": sol, "load": ld, "imp": imp, "exp": exp,
                     "cost": plans[0]["total"] if plans else None}
    return jsonify(days=days)


@app.get("/api/day")
def day():
    try:
        d = dt.date.fromisoformat(request.args.get("date", "")).isoformat()
        return jsonify(day_payload(load(), d))
    except ValueError:
        return jsonify(error="Pick a valid date"), 400


@app.post("/api/day/fetch")
def day_fetch():
    c = load()
    try:
        d = dt.date.fromisoformat((request.get_json() or {}).get("date", ""))
        if not (c["api_key"] and c["sn"]):
            raise ValueError("Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first")
        con = db()
        warns = store_day(con, c, d)
        con.commit()
        out = day_payload(c, d.isoformat())
        out["warnings"] = warns
        return jsonify(out)
    except Exception as e:
        return fail(e)


# ---------------- history graph: everything in 15 minute steps ----------------
HIST_VARS = {"pvPower": "pv", "loadsPower": "load", "gridConsumptionPower": "imp", "feedinPower": "exp",
             "batChargePower": "bchg", "batDischargePower": "bdis", "SoC": "soc",
             "batTemperature": "battemp", "invTemperation": "invtemp"}
_hist_lock = threading.Lock()


def history_collect(c, begin, end, names):
    """{variable: {time: value}} between two moments. FoxESS answers a long window with only its newest readings, so
    when the first one is well after 'begin', ask again for the earlier part, working backwards."""
    series = {}
    for i in range(8):
        res = fox("/op/v0/device/history/query", {"sn": c["sn"], "variables": list(names),
                                                  "begin": int(begin.timestamp() * 1000), "end": int(end.timestamp() * 1000)}, c)
        times = []
        for item in (res[0]["datas"] if res else []):
            for x in item.get("data", []):
                try:
                    t = dt.datetime.strptime(x["time"][:19], "%Y-%m-%d %H:%M:%S")
                    series.setdefault(item["variable"], {})[t] = float(x["value"] if x["value"] not in (None, "") else "nan")
                    times.append(t)
                except (KeyError, ValueError, TypeError):
                    continue
        if not times or min(times) - begin <= dt.timedelta(minutes=20):
            break
        end = min(times) - dt.timedelta(seconds=1)
        time.sleep(1)  # FoxESS also limits how quickly requests may follow each other
    return series


def history_fetch(c, begin, end):
    """All graph variables at once; if FoxESS rejects the lot because one name is unknown, find the ones it accepts."""
    skip = set(kv_get("hist_unsupported") or [])
    names = [n for n in HIST_VARS if n not in skip]
    try:
        return history_collect(c, begin, end, names)
    except ApiLimit:
        raise
    except Exception as first:
        series, bad = {}, []
        for n in names:
            try:
                series.update(history_collect(c, begin, end, [n]))
            except ApiLimit:
                raise
            except Exception as e:
                if str(e).startswith("FoxESS error"):
                    bad.append(n)
        if not series:
            raise first
        if bad:
            kv_set("hist_unsupported", sorted(skip | set(bad)))
        return series


def bucket15(series):
    """Average readings into 15 minute buckets: {'2026-10-13T09:15': {'pv': 1.2, ...}}."""
    acc = {}
    for var, pts in series.items():
        col = HIST_VARS.get(var)
        for t, v in pts.items():
            if col and not math.isnan(v):
                key = t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0).isoformat(timespec="minutes")
                acc.setdefault(key, {}).setdefault(col, []).append(v)
    return {k: {col: sum(v) / len(v) for col, v in cols.items()} for k, cols in acc.items()}


def history_fill(c, d, force=False):
    """Make sure the 15 minute readings for a day are stored. Past days are fetched once; today is topped up at most
    every 5 minutes. Safe to call again: it only asks FoxESS for what is missing."""
    today = dt.date.today()
    if d > today:
        return
    key, now = f"h15:{d.isoformat()}", time.time()
    with _hist_lock:
        st = kv_get(key) or {}
        if not force and ((d < today and st.get("done")) or (d == today and now - st.get("at", 0) < 300)):
            return
        begin = dt.datetime(d.year, d.month, d.day)
        end = min(begin + dt.timedelta(days=1) - dt.timedelta(seconds=1), dt.datetime.now())
        if d == today and st.get("last") and not force:  # only the new part
            begin = max(begin, dt.datetime.fromisoformat(st["last"]) - dt.timedelta(minutes=30))
        buckets = bucket15(history_fetch(c, begin, end))
        con = db()
        for ts, cols in buckets.items():
            con.execute("insert into samples15(ts) values(?) on conflict(ts) do nothing", (ts,))
            con.execute(f"update samples15 set {','.join(k + '=?' for k in cols)} where ts=?", (*cols.values(), ts))
        con.commit()
        con.close()
        kv_set(key, {"at": now, "done": d < today, "last": max(buckets) if buckets else st.get("last"),
                     "n": len(buckets) + (st.get("n", 0) if d == today and not force else 0)})


@app.get("/api/history")
def history_api():
    c = load()
    try:
        d = dt.date.fromisoformat(request.args.get("date") or dt.date.today().isoformat())
    except ValueError:
        return jsonify(error="Pick a valid date"), 400
    paused = note = None
    if c.get("api_key") and c.get("sn"):
        try:
            history_fill(c, d, force=request.args.get("refresh") == "1")
        except ApiLimit as e:
            paused = {"message": str(e), "until": aware(dt.datetime.fromtimestamp(e.until)) if e.until else None}
        except Exception as e:
            note = str(e)
    else:
        note = "Add your FoxESS API key and inverter serial number in the add-on's Configuration tab first"
    cols = ("pv", "load", "imp", "exp", "bchg", "bdis", "soc", "battemp", "invtemp")
    rows = {r[0]: r[1:] for r in db().execute(
        f"select ts,{','.join(cols)} from samples15 where ts>=? and ts<?",
        (d.isoformat() + "T00:00", (d + dt.timedelta(days=1)).isoformat() + "T00:00"))}
    slots = []
    for i in range(96):
        ts = f"{d.isoformat()}T{i // 4:02d}:{i % 4 * 15:02d}"
        slots.append({"t": ts[11:], **dict(zip(cols, rows.get(ts, (None,) * len(cols))))})
    st = kv_get(f"h15:{d.isoformat()}") or {}
    return jsonify(date=d.isoformat(), slots=slots, have=len(rows), paused=paused, note=note,
                   updated=aware(dt.datetime.fromtimestamp(st["at"])) if st.get("at") else None,
                   unsupported=kv_get("hist_unsupported") or [])


# ---------------- checking a real bill: read, compare, forget ----------------
@app.post("/api/bill/read")
def bill_read():
    """Read the figures out of a PDF. It is only ever held in memory: neither the PDF nor the figures are stored."""
    try:
        return jsonify(bills.parse(bills.pdf_text(request.get_data())))
    except bills.BillError as e:
        return fail(e)
    except Exception:
        return jsonify(error="That bill couldn't be read. Type the figures in instead."), 400


def bill_result(b):
    """The checked figures beside the app's own sums at the rates in Billing settings now, and the settings they suggest changing."""
    c = load()
    p, cycle, h = c.get("period") or {}, None, ha_helpers() or {}
    if p.get("mode") == "cycle" and p.get("cycle_days") and p.get("cycle_anchor"):
        cycle = (int(p["cycle_days"]), dt.date.fromisoformat(p["cycle_anchor"]))
    slots = []
    for kind, n in (("usage", USAGE_SLOTS), ("feedin", FEEDIN_SLOTS)):
        for i in range(1, n + 1):
            k = f"bill_{kind}_{i}_"
            if h.get(f"input_boolean.{k}on") == "on":
                slots.append({"kind": kind, "name": (_txt(h.get(f"input_text.{k}name")) or "").strip() or f"{'Usage' if kind == 'usage' else 'Feed-in'} {i}",
                              "rate": _num(h.get(f"input_number.{k}rate")), "eid": f"input_number.{k}rate"})
    live = h.get("input_boolean.bill_settings_imported") == "on"  # otherwise there are no helpers to change
    return {**b, "compare": bills.compare(b, c, compute(c, b["start"], b["end"]), cycle),
            "changes": bills.suggest(b, c, slots, dt.date.today(), cycle) if live else []}


@app.post("/api/bill/check")
def bill_check():
    """Compare the checked figures with the app's own. Nothing is stored or changed."""
    try:
        return jsonify(bill_result(bills.clean(request.get_json(silent=True))))
    except Exception as e:
        return fail(e)


@app.post("/api/bill/apply")
def bill_apply():
    """Make the changes the person ticked. They are worked out again here, and only made if they are still what was shown."""
    try:
        body = request.get_json(silent=True) or {}
        b = bills.clean(body.get("bill"))
        want = {str(x.get("id")): x.get("to") for x in body.get("changes") or [] if isinstance(x, dict)}
        todo = [x for x in bill_result(b)["changes"] if want.get(x["id"]) == x["to"]]
        if not want or len(todo) != len(want):
            raise ValueError("Your settings changed since this was worked out. Compare again and choose the changes you want.")
        for x in todo:
            for eid, v in x["set"]:
                ha_set(eid, v)
        time.sleep(1)
        now = ha_helpers(0) or {}
        same = lambda eid, v: abs((_num(now.get(eid)) or 0) - v) < 0.0006 if isinstance(v, (int, float)) else str(now.get(eid))[:10] == v
        done = [x for x in todo if all(same(eid, v) for eid, v in x["set"])]
        missed = [x["label"] for x in todo if x not in done]
        return jsonify(**bill_result(b), applied=done, missed=missed)
    except Exception as e:
        return fail(e)


def start_background():
    """Start everything that runs by itself: time zone, grid and temperature checks, request counting, catching up."""
    apply_timezone()
    for fn in (tz_watch, grid_watch, temp_watch, data_watch, alerts_boot, state_watch, settings_boot, settings_watch):
        threading.Thread(target=fn, daemon=True).start()


if __name__ == "__main__":
    start_background()
    app.run(host="0.0.0.0", port=8099)
