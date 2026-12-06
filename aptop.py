#!/usr/bin/env python3
"""APERTURE TOP: a gtop-style dashboard that runs inside a terminal.
Tap the bottom bar, or keys: 1-4 pages, S shell, R refresh, Q quit. Needs: python3-requests."""
import curses, html, json, locale, os, socket, subprocess, textwrap, threading, time
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import requests

# urls and stuff
BOM = "https://www.bom.gov.au/fwo/"
FORECASTS = ["IDV10753.xml", "IDV10450.xml"]
WARNINGS = ["IDZ00060.warnings_vic.xml", "IDZ00054.warnings_vic.xml"]
OBS = "IDV60901/IDV60901.95936.json"
METEO = ("https://api.open-meteo.com/v1/forecast?latitude=-37.8136&longitude=144.9631"
         "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code"
         "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum"
         "&timezone=Australia%2FMelbourne&forecast_days=7")
SBS = "https://www.sbs.com.au/news/"
FEEDS = {"TOP": "feed", "AUS": "topic/australia/feed", "WORLD": "topic/world/feed", "LATEST": "topic/latest/feed"}
CACHE = os.path.expanduser("~/.cache/aperture-terminal")
UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

AMBER, BRIGHT, DIM, ALERT, GOOD = 1, 2, 3, 4, 5  # curses colour pairs
WMO = {0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Rime fog",
       51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle",
       61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain",
       71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Showers", 81: "Showers",
       82: "Violent showers", 85: "Snow showers", 86: "Snow showers", 95: "Thunderstorms",
       96: "Storms with hail", 99: "Storms with hail"}
# Shared data. Workers replace whole values, never edit them in place.
store = {"obs": {}, "days": [], "news": [], "warn": [], "sys": {}, "source": "--", "sync": "--:--:--",
     "OBS": "STANDBY", "WX": "STANDBY", "NEWS": "STANDBY", "ALERTS": "STANDBY"}
logs, busy, force = [], set(), threading.Event()


# keeps the last 250
def log(text, color=AMBER):
    logs.append((f"[{datetime.now():%H:%M:%S}] {text}", color))
    del logs[:-250]


def clean(v):
    return "" if v is None else " ".join(html.unescape(str(v)).split())


def num(v, places=0):
    try:
        return f"{float(str(v).split()[0]):.{places}f}"
    except (ValueError, IndexError):
        return "--"


def day(date):
    try:
        return datetime.strptime(date[:10], "%Y-%m-%d").strftime("%a").upper()
    except ValueError:
        return "--"


# try online, else use the saved copy
def grab(url, name, parse):
    """Return (data, status), falling back to the cached copy."""
    path = os.path.join(CACHE, name)
    try:
        r = requests.get(url, timeout=8, headers={"User-Agent": UA, "Accept-Language": "en-AU,en;q=0.9"})
        r.raise_for_status()
        data = parse(r.text)
        try:
            os.makedirs(CACHE, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(r.text)
        except OSError:
            pass
        return data, "LIVE"
    except Exception:
        try:
            with open(path, encoding="utf-8") as f:
                return parse(f.read()), "CACHE"
        except Exception:
            return None, "NO DATA"


def bom_days(root):
    areas = root.findall(".//area")
    area = next((a for a in areas if a.get("description", "").lower() == "melbourne" and a.findall("forecast-period")),
                next((a for a in areas if len(a.findall("forecast-period")) >= 5), None))
    days = {}
    for p in [] if area is None else area.findall("forecast-period"):
        date = p.get("start-time-local", "")[:10]
        v = {c.get("type"): clean(c.text) for c in p}
        if date:
            days.setdefault(date, {"label": day(date), "min": v.get("air_temperature_minimum"),
                                   "max": v.get("air_temperature_maximum"), "precis": v.get("precis", ""),
                                   "pop": v.get("probability_of_precipitation", ""),
                                   "rain": v.get("precipitation_range", "")})
    return list(days.values())[:7]


def get_obs():
    data, status = grab(BOM + OBS, "bom_obs.json", json.loads)
    try:
        r = data["observations"]["data"][0]
    except (TypeError, KeyError, IndexError):
        return False
    store["obs"] = {"temp": r.get("air_temp"), "feels": r.get("apparent_t"), "hum": r.get("rel_hum"),
                "wind": f"{r.get('wind_dir', '')} {r.get('wind_spd_kmh', '--')} km/h", "rain": r.get("rain_trace"),
                "desc": clean(r.get("weather")).strip("-"), "time": clean(r.get("local_date_time"))[-7:],
                "station": clean(r.get("name", "BOM"))}
    store["OBS"] = status
    return True


def get_weather():
    days = []
    for name in FORECASTS:
        root, status = grab(BOM + name, "bom_" + name, ET.fromstring)
        days = bom_days(root) if root is not None else []
        if days:
            store.update(WX=status, source="BOM")
            break
    got = get_obs()
    if not days or not got:
        data, status = grab(METEO, "open_meteo.json", json.loads)
        d, c = (data or {}).get("daily", {}), (data or {}).get("current", {})
        if not days and d:
            keys = ("time", "weather_code", "temperature_2m_min", "temperature_2m_max",
                    "precipitation_probability_max", "precipitation_sum")
            days = [{"label": day(t), "min": lo, "max": hi, "precis": WMO.get(code, "Forecast"),
                     "pop": f"{pop or 0}%", "rain": f"{mm or 0} mm"}
                    for t, code, lo, hi, pop, mm in zip(*(d.get(k, []) for k in keys))]
            store.update(WX=status, source="OPEN-METEO")
        if not got and c:
            store["obs"] = {"temp": c.get("temperature_2m"), "feels": c.get("apparent_temperature"),
                        "hum": c.get("relative_humidity_2m"), "wind": f"{c.get('wind_speed_10m', '--')} km/h",
                        "desc": WMO.get(c.get("weather_code"), ""), "time": clean(c.get("time"))[11:16],
                        "station": "OPEN-METEO"}
            store["OBS"] = status
    if days:
        store["days"] = days
    else:
        store["WX"] = "NO DATA"


# only say all clear if it actually loaded
def get_warnings():
    found, status = [], "NO DATA"
    for name in WARNINGS:
        root, result = grab(BOM + name, "bom_" + name, ET.fromstring)
        if root is None:
            continue
        status = result
        found = [(clean(i.findtext("title")), clean(i.findtext("description")))
                 for i in root.findall(".//item") if clean(i.findtext("title"))]
        if found:
            break
    # Only claim all clear when a feed was actually read live.
    store.update(warn=found[:6], ALERTS="ALL CLEAR" if status == "LIVE" and not found else status)


def get_news():
    items, statuses = {}, []
    for name, path in FEEDS.items():
        root, status = grab(SBS + path, f"news_{name.lower()}.xml", ET.fromstring)
        statuses.append(status)
        for node in [] if root is None else root.findall(".//item")[:12]:
            title = clean(node.findtext("title"))
            try:
                when = parsedate_to_datetime(node.findtext("pubDate", "")).astimezone()
                ts, stamp = when.timestamp(), f"{when:%H:%M}"
            except (TypeError, ValueError):
                ts, stamp = 0, "--:--"
            if title:
                items.setdefault(title.lower(), (ts, stamp, title, clean(node.findtext("description"))))
    status = "NO DATA" if not items else "LIVE" if "LIVE" in statuses else "CACHE"
    store.update(news=sorted(items.values(), reverse=True)[:30], NEWS=status)


def get_stats():
    info = {}

    def probe(key, func):
        try:
            info[key] = func()
        except Exception:
            pass

    def read(path):
        with open(path) as f:
            return f.read()

    def mem():
        m = {line.split(":")[0]: float(line.split()[1]) for line in read("/proc/meminfo").splitlines()}
        return 100 * (1 - m["MemAvailable"] / m["MemTotal"])

    def disk():
        d = os.statvfs("/")
        used = d.f_blocks - d.f_bfree
        return 100 * used / (used + d.f_bavail)

    probe("temp", lambda: float(read("/sys/class/thermal/thermal_zone0/temp")) / 1000)
    probe("cpu", lambda: min(100, 100 * os.getloadavg()[0] / (os.cpu_count() or 1)))
    probe("mem", mem)
    probe("disk", disk)
    probe("up", lambda: str(timedelta(seconds=int(float(read("/proc/uptime").split()[0])))))
    probe("net", lambda: socket.create_connection(("1.1.1.1", 53), 1.5).close() or True)
    probe("ip", lambda: subprocess.check_output(["hostname", "-I"], text=True, timeout=2).split()[0])
    store["sys"] = info


JOBS = {"sys": (get_stats, 2, None), "obs": (get_obs, 300, "OBS"), "weather": (get_weather, 900, "WX"),
        "warn": (get_warnings, 180, "ALERTS"), "news": (get_news, 300, "NEWS")}


def run(name):
    func, _, key = JOBS[name]
    old = store.get(key)
    try:
        func()
    except Exception as e:
        log(f"{name} failed: {e}", ALERT)
        if key:
            store[key] = "ERROR"
    if key:
        store["sync"] = f"{datetime.now():%H:%M:%S}"
        if store[key] != old:
            color = ALERT if store[key] in ("ERROR", "NO DATA") else GOOD
            log(f"{key} LINK: {old} -> {store[key]}", color)
    busy.discard(name)


# background updates
def loop():
    last = {}
    while True:
        forced = force.is_set()
        force.clear()
        for name, (_, every, _) in JOBS.items():
            due = forced or time.monotonic() - last.get(name, -1e9) >= every
            if due and name not in busy and not (name == "obs" and (forced or "weather" in busy)):
                last[name] = time.monotonic()
                if name == "weather":
                    last["obs"] = last[name]  # weather also fetches observations
                busy.add(name)
                threading.Thread(target=run, args=(name,), daemon=True).start()
        time.sleep(0.25)


MESSAGES = ["NEUROTOXIN LEVELS NOMINAL. PLEASE KEEP BREATHING.", "CAKE STATUS: PENDING APPROVAL.",
            "DO NOT MAKE EYE CONTACT WITH THE TURRETS.", "TESTING IS VOLUNTARY. LEAVING IS NOT.",
            "REPORT ANY COMPANION CUBE THAT SPEAKS."]
cpu_hist, mem_hist = deque(maxlen=500), deque(maxlen=500)


def put(win, y, x, text, color=AMBER, width=None):
    h, w = win.getmaxyx()
    width = w - x if width is None else min(width, w - x)
    if 0 <= y < h and width > 0:
        try:
            win.addstr(y, x, text[:width], curses.color_pair(color))
        except curses.error:
            pass  # writing the bottom-right cell raises after drawing


def box(win, y, x, h, w, title):
    """Draw a titled panel and return its inner (y, x, height, width)."""
    put(win, y, x, "┌" + "─" * (w - 2) + "┐", DIM)
    for row in range(y + 1, y + h - 1):
        put(win, row, x, "│", DIM)
        put(win, row, x + w - 1, "│", DIM)
    put(win, y + h - 1, x, "└" + "─" * (w - 2) + "┘", DIM)
    if title:
        put(win, y, x + 2, f" {title} ", BRIGHT, w - 4)
    return y + 1, x + 1, h - 2, w - 2


def graph(win, area, history, color):
    y, x, h, w = area
    for col, value in enumerate(list(history)[-w:], max(0, w - len(history))):
        level = round(value / 100 * h * 8)
        for row in range(h):
            part = min(8, max(0, level - row * 8))
            put(win, y + h - 1 - row, x + col, " ▁▂▃▄▅▆▇█"[part], color, 1)


def listing(win, area, rows):
    """Fill a panel with (text, colour) rows, wrapping long ones."""
    y, x, h, w = area
    lines = [(part, c) for text, c in rows for part in textwrap.wrap(text, max(1, w))]
    for i, (text, color) in enumerate(lines[:h]):
        put(win, y + i, x, text, color, w)


BUTTONS = ["OVERVIEW", "WEATHER", "NEWS", "SYSTEM", "SHELL", "REFRESH", "QUIT"]
KEYS = dict(zip("1234srq", range(7)))


def render(win, page):
    h, w = win.getmaxyx()
    win.erase()
    if h < 20 or w < 60:
        put(win, 0, 0, f"Terminal is {w}x{h}. Need 60x20: shrink the font.", ALERT)
        return
    s, o, half = store["sys"], store["obs"], w // 2
    put(win, 0, 1, f"APERTURE TOP // {BUTTONS[page]}", BRIGHT)
    put(win, 0, w - 9, f"{datetime.now():%H:%M:%S}", BRIGHT)
    body = h - 4  # title row plus a 3-row touch bar
    upper = body // 2
    lower = body - upper

    now = [(f"{num(o.get('temp'), 1)}C (feels {num(o.get('feels'), 1)}C) {o.get('desc', '')}", BRIGHT),
           (f"HUM {num(o.get('hum'))}%  WIND {o.get('wind', '--')}", AMBER)]
    days = [(f"{d['label']} {num(d['max'])}/{num(d['min'])}C {d['pop']} {d['precis']}", AMBER) for d in store["days"]]
    warns = [("! " + title, ALERT) for title, _ in store["warn"]] or [(store["ALERTS"], GOOD)]
    news = [(f"{stamp} {title}", AMBER) for _, stamp, title, _ in store["news"]] or [("NO DATA", DIM)]

    def weather(y, x, height, width):
        area = box(win, y, x, height, width, f"WEATHER [{store['WX']}]")
        for i, (text, color) in enumerate((now + days)[:area[2]]):
            put(win, area[0] + i, area[1], text, color, area[3])

    def advisories(y, x, height, width):
        listing(win, box(win, y, x, height, width, f"ADVISORIES ({len(store['warn'])})"), warns)

    def facility_log(y, x, height, width):
        area = box(win, y, x, height, width, "FACILITY LOG")
        lines = [(part, c) for text, c in logs for part in textwrap.wrap(text, area[3])]
        for i, (text, color) in enumerate(lines[-area[2]:]):
            put(win, area[0] + i, area[1], text, color, area[3])

    if page == 0:
        weather(1, 0, upper, half)
        advisories(1, half, upper, w - half)
        listing(win, box(win, 1 + upper, 0, lower, half, f"NEWS [{store['NEWS']}]"), news)
        facility_log(1 + upper, half, lower, w - half)
    elif page == 1:
        weather(1, 0, upper, w)
        advisories(1 + upper, 0, lower, w)
    elif page == 2:
        listing(win, box(win, 1, 0, body, w, f"NEWS [{store['NEWS']}]"), news)
    else:
        graph(win, box(win, 1, 0, upper, half, f"CPU {num(s.get('cpu'))}%  {num(s.get('temp'), 1)}C"), cpu_hist, AMBER)
        graph(win, box(win, 1, half, upper, w - half, f"MEM {num(s.get('mem'))}%  DISK {num(s.get('disk'))}%"),
              mem_hist, GOOD)
        area = box(win, 1 + upper, 0, lower, half, "HOST")
        listing(win, area, [(socket.gethostname(), BRIGHT), (f"IP {s.get('ip', '--')}", AMBER),
                            (f"UP {s.get('up', '--')}", AMBER),
                            (f"NET {'ONLINE' if s.get('net') else 'OFFLINE'}", AMBER)])
        facility_log(1 + upper, half, lower, w - half)

    for i, label in enumerate(BUTTONS):
        x1, x2 = i * w // len(BUTTONS), (i + 1) * w // len(BUTTONS)
        color = BRIGHT if i == page else DIM
        box(win, h - 3, x1, 3, x2 - x1, "")
        put(win, h - 2, x1 + 1, label[:x2 - x1 - 2].center(x2 - x1 - 2),
            color, x2 - x1 - 2)
        if i == page:
            win.chgat(h - 2, x1 + 1, x2 - x1 - 2, curses.A_REVERSE | curses.color_pair(color))


def shell():
    """Hand the whole screen to a real shell until the user types exit."""
    curses.def_prog_mode()
    curses.endwin()
    print("\033[2J\033[HAPERTURE SHELL // type 'exit' to return to the dashboard", flush=True)
    subprocess.run([os.environ.get("SHELL", "/bin/bash")])
    curses.reset_prog_mode()
    curses.flushinp()


def main(win):
    curses.curs_set(0)
    curses.use_default_colors()
    amber = 214 if curses.COLORS >= 256 else curses.COLOR_YELLOW
    dim = 136 if curses.COLORS >= 256 else curses.COLOR_YELLOW
    for pair, color in enumerate((amber, 220 if curses.COLORS >= 256 else amber, dim,
                                  curses.COLOR_RED, curses.COLOR_GREEN), 1):
        curses.init_pair(pair, color, -1)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    curses.mouseinterval(0)
    win.timeout(250)
    threading.Thread(target=loop, daemon=True).start()
    sample = message = 0
    count = page = 0
    while True:
        now = time.monotonic()
        if now >= sample and "cpu" in store["sys"]:
            sample = now + 1
            cpu_hist.append(store["sys"]["cpu"])
            mem_hist.append(store["sys"].get("mem", 0))
        if now >= message:
            message = now + 20
            log(MESSAGES[count % len(MESSAGES)], DIM)
            count += 1
        render(win, page)
        key = win.getch()
        action = KEYS.get(chr(key).lower()) if 0 <= key < 256 else None
        if key == curses.KEY_MOUSE:
            try:
                _, x, y, _, state = curses.getmouse()
            except curses.error:
                continue
            h, w = win.getmaxyx()
            if y >= h - 3 and state & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                action = next(i for i in range(len(BUTTONS)) if x < (i + 1) * w // len(BUTTONS))
        if action is None:
            continue
        if action < 4:
            page = action
        elif action == 4:
            shell()
            win.clear()
        elif action == 5:
            force.set()
            log("MANUAL SYNC DISPATCHED", BRIGHT)
        else:
            return


if __name__ == "__main__":
    locale.setlocale(locale.LC_ALL, "")
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
