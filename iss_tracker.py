#!/usr/bin/env python3
"""ISS pass tracker.

Predicts when the International Space Station is above your horizon, marks the
passes you can actually see with your eyes, and pings your phone through
ntfy.sh a few minutes before.

Commands:
    python iss_tracker.py passes     list upcoming passes
    python iss_tracker.py watch      run forever, push before each pass
    python iss_tracker.py schedule   queue pushes for the next block of hours
                                     (made for GitHub Actions cron)
    python iss_tracker.py test-push  send one test notification
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from skyfield.api import EarthSatellite, load, wgs84
from skyfield.framelib import itrs

TLE_URL = "https://celestrak.org/NORAD/elements/gp.php?CATNR=25544&FORMAT=TLE"
NTFY_SERVER = "https://ntfy.sh"
USER_AGENT = "iss-tracker (github giveaway project)"

EARTH_RADIUS_KM = 6378.137
MIN_VISIBLE_ELEVATION = 10.0  # degrees above the horizon
MAX_SUN_ALTITUDE = -6.0  # degrees. Sun this far below the horizon = dark enough
TLE_REFRESH_HOURS = 6  # CelesTrak asks people not to hammer it
TLE_CACHE = Path(__file__).with_name("tle_cache.txt")

COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

_ts = load.timescale()


# ---------------------------------------------------------------- network

def http_get(url: str, timeout: float = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def http_post(url: str, body: bytes, headers: dict, timeout: float = 20) -> int:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


# -------------------------------------------------------------------- TLE

def _checksum_ok(line: str) -> bool:
    total = sum(int(c) if c.isdigit() else (1 if c == "-" else 0) for c in line[:68])
    return line[68:69].isdigit() and total % 10 == int(line[68])


def parse_tle(text: str) -> tuple[str, str, str]:
    """Return (name, line1, line2) from TLE text. Raises ValueError if it looks wrong."""
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) == 2:
        lines = ["ISS (ZARYA)"] + lines
    if len(lines) < 3:
        raise ValueError("TLE text should have 2 or 3 lines, got: %r" % text[:120])
    name, l1, l2 = lines[0].strip(), lines[1], lines[2]
    if not (l1.startswith("1 ") and l2.startswith("2 ")):
        raise ValueError("Not a TLE: lines must start with '1 ' and '2 '")
    if len(l1) < 69 or len(l2) < 69 or not _checksum_ok(l1) or not _checksum_ok(l2):
        raise ValueError("TLE failed its checksum, refusing to use it")
    return name, l1, l2


def fetch_tle(fetch=http_get, url: str = TLE_URL) -> tuple[str, str, str]:
    return parse_tle(fetch(url))


def load_satellite(tle: tuple[str, str, str]) -> EarthSatellite:
    name, l1, l2 = tle
    return EarthSatellite(l1, l2, name, _ts)


def get_tle_cached(fetch=http_get, cache: Path = TLE_CACHE,
                   max_age_hours: float = TLE_REFRESH_HOURS) -> tuple[str, str, str]:
    """Use the cached TLE if it is fresh, else download. Falls back to a stale
    cache if the download fails, because an old TLE beats no TLE for a day or two."""
    fresh = cache.exists() and (time.time() - cache.stat().st_mtime) < max_age_hours * 3600
    if fresh:
        try:
            return parse_tle(cache.read_text())
        except ValueError:
            pass
    try:
        text = fetch(TLE_URL)
        tle = parse_tle(text)
        try:
            cache.write_text(text)
        except OSError:
            pass
        return tle
    except Exception as exc:  # network down, bad response
        if cache.exists():
            print(f"warning: TLE download failed ({exc}), using cached copy", file=sys.stderr)
            return parse_tle(cache.read_text())
        raise


# ------------------------------------------------------------ sun geometry

def sun_direction_itrs(t) -> tuple[float, float, float]:
    """Unit vector from Earth's centre to the Sun in Earth-fixed coordinates.

    Low precision formula from the Astronomical Almanac (good to about 0.01
    degrees), so no big ephemeris file has to be downloaded.
    """
    n = t.ut1 - 2451545.0
    mean_lon = math.radians((280.460 + 0.9856474 * n) % 360)
    g = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = mean_lon + math.radians(1.915) * math.sin(g) + math.radians(0.020) * math.sin(2 * g)
    eps = math.radians(23.439 - 0.0000004 * n)
    x = math.cos(lam)
    y = math.cos(eps) * math.sin(lam)
    z = math.sin(eps) * math.sin(lam)
    theta = math.radians(t.gmst * 15.0)  # Earth's rotation angle
    return (math.cos(theta) * x + math.sin(theta) * y,
            -math.sin(theta) * x + math.cos(theta) * y,
            z)


def sun_altitude_deg(lat: float, lon: float, t) -> float:
    """Altitude of the Sun above the observer's horizon, in degrees."""
    sx, sy, sz = sun_direction_itrs(t)
    la, lo = math.radians(lat), math.radians(lon)
    up = (math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la))
    dot = max(-1.0, min(1.0, sx * up[0] + sy * up[1] + sz * up[2]))
    return math.degrees(math.asin(dot))


def is_sunlit(sat_xyz_km, sun_dir) -> bool:
    """True if the satellite is outside Earth's shadow (simple cylinder shadow)."""
    along = sum(a * b for a, b in zip(sat_xyz_km, sun_dir))
    if along > 0:
        return True  # on the day side
    r2 = sum(a * a for a in sat_xyz_km)
    perp = math.sqrt(max(0.0, r2 - along * along))
    return perp > EARTH_RADIUS_KM


# ------------------------------------------------------------------ passes

@dataclass
class Pass:
    rise: datetime
    peak: datetime
    set: datetime
    max_elevation: float
    rise_az: float
    peak_az: float
    set_az: float
    visible: bool
    visible_seconds: int
    reason: str  # why it is not visible, empty if visible

    @property
    def duration_seconds(self) -> int:
        return int(round((self.set - self.rise).total_seconds()))


def compass(az_deg: float) -> str:
    return COMPASS[int((az_deg % 360) / 22.5 + 0.5) % 16]


def classify_samples(samples) -> tuple[bool, int, str]:
    """samples: list of (elevation_deg, iss_sunlit, sun_altitude_deg, step_seconds).

    A pass is visible if, for at least one sample, the ISS is high enough, lit
    by the Sun, and the sky at the observer is dark.
    """
    high = [s for s in samples if s[0] >= MIN_VISIBLE_ELEVATION]
    if not high:
        return False, 0, "too low"
    dark = [s for s in high if s[2] <= MAX_SUN_ALTITUDE]
    if not dark:
        return False, 0, "sky too bright"
    lit = [s for s in dark if s[1]]
    if not lit:
        return False, 0, "ISS in Earth's shadow"
    return True, int(sum(s[3] for s in lit)), ""


def _dt(t) -> datetime:
    return t.utc_datetime().replace(microsecond=0)


def predict_passes(sat: EarthSatellite, lat: float, lon: float, start: datetime,
                   hours: float = 48, elevation_m: float = 0.0,
                   step_seconds: int = 10) -> list[Pass]:
    """All passes above the horizon between start and start + hours (UTC)."""
    observer = wgs84.latlon(lat, lon, elevation_m=elevation_m)
    # look back a little so a pass already in progress is not lost
    t0 = _ts.from_datetime(start - timedelta(minutes=15))
    t1 = _ts.from_datetime(start + timedelta(hours=hours))
    times, events = sat.find_events(observer, t0, t1, altitude_degrees=0.0)

    passes: list[Pass] = []
    rise_t = None
    for t, ev in zip(times, events):
        if ev == 0:
            rise_t = t
        elif ev == 2 and rise_t is not None:
            p = _build_pass(sat, observer, lat, lon, rise_t, t, step_seconds)
            if p.set > start:
                passes.append(p)
            rise_t = None
    return passes


def _build_pass(sat, observer, lat, lon, rise_t, set_t, step_seconds) -> Pass:
    diff = sat - observer
    span = (set_t.tt - rise_t.tt) * 86400.0
    count = max(2, int(span // step_seconds) + 1)
    samples = []
    best = (-90.0, 0.0, rise_t)
    for i in range(count + 1):
        frac = min(1.0, i * step_seconds / span) if span > 0 else 0.0
        t = _ts.tt_jd(rise_t.tt + frac * span / 86400.0)
        alt, az, _ = diff.at(t).altaz()
        if alt.degrees > best[0]:
            best = (alt.degrees, az.degrees, t)
        xyz = sat.at(t).frame_xyz(itrs).km
        sunlit = is_sunlit(tuple(xyz), sun_direction_itrs(t))
        samples.append((alt.degrees, sunlit, sun_altitude_deg(lat, lon, t), step_seconds))
        if frac >= 1.0:
            break
    visible, vis_seconds, reason = classify_samples(samples)
    _, rise_az, _ = diff.at(rise_t).altaz()
    _, set_az, _ = diff.at(set_t).altaz()
    return Pass(rise=_dt(rise_t), peak=_dt(best[2]), set=_dt(set_t),
                max_elevation=round(best[0], 1), rise_az=rise_az.degrees,
                peak_az=best[1], set_az=set_az.degrees, visible=visible,
                visible_seconds=vis_seconds, reason=reason)


# ---------------------------------------------------------- notifications

def _clock(dt: datetime, tz) -> str:
    return dt.astimezone(tz).strftime("%I:%M %p").lstrip("0")


def format_message(p: Pass, tz, minutes_before: int | None = None) -> tuple[str, str]:
    """Return (title, body) for a push notification. ASCII only (HTTP headers)."""
    if minutes_before:
        title = f"ISS over you in {minutes_before} min"
    else:
        title = "ISS pass coming up"
    mins = max(1, round(p.duration_seconds / 60))
    body = (f"Rises {_clock(p.rise, tz)} in the {compass(p.rise_az)}, "
            f"highest at {_clock(p.peak, tz)} ({round(p.max_elevation)} deg up, "
            f"look {compass(p.peak_az)}), sets {compass(p.set_az)} "
            f"at {_clock(p.set, tz)}. About {mins} min.")
    if p.visible:
        body += " You should be able to see it. Go outside and wave."
    else:
        body += f" You will not see this one ({p.reason})."
    return title, body


def send_ntfy(topic: str, title: str, message: str, *, server: str = NTFY_SERVER,
              priority: str = "high", tags: str = "satellite",
              deliver_at: datetime | None = None, post=http_post) -> int:
    """Publish to ntfy. See https://docs.ntfy.sh/publish/

    POST the message text as the body to <server>/<topic>. Title, priority and
    tags go in headers. deliver_at uses ntfy's scheduled delivery (X-Delay with
    a Unix timestamp), which must be between 10 seconds and 3 days away.
    """
    if not topic or not all(c.isalnum() or c in "_-" for c in topic) or len(topic) > 64:
        raise ValueError("ntfy topic must be 1 to 64 letters, numbers, _ or -")
    headers = {"X-Title": title, "X-Priority": priority, "X-Tags": tags,
               "User-Agent": USER_AGENT}
    if deliver_at is not None:
        headers["X-Delay"] = str(int(deliver_at.timestamp()))
    return post(f"{server.rstrip('/')}/{topic}", message.encode("utf-8"), headers)


def wanted(p: Pass, visible_only: bool) -> bool:
    return p.visible or not visible_only


def due_passes(passes, now: datetime, minutes_before: int, visible_only: bool,
               already_sent: set) -> list[Pass]:
    """Passes whose alert time has arrived and that have not been announced yet."""
    out = []
    for p in passes:
        if not wanted(p, visible_only):
            continue
        # the predicted rise can shift by a second between runs, so match loosely
        if any(abs((p.rise - s).total_seconds()) < 600 for s in already_sent):
            continue
        if p.rise - timedelta(minutes=minutes_before) <= now < p.set:
            out.append(p)
    return out


def block_window(now: datetime, block_hours: int) -> tuple[datetime, datetime]:
    """The next clock-aligned block after the one containing `now`.

    With block_hours=6 the blocks are 00-06, 06-12, 12-18, 18-24 UTC. A run at
    07:40 returns (12:00, 18:00). One run per block covers every alert exactly
    once, even if the run starts late.
    """
    size = block_hours * 3600
    k = int(now.timestamp()) // size
    start = datetime.fromtimestamp((k + 1) * size, tz=timezone.utc)
    return start, start + timedelta(hours=block_hours)


def schedule_block(sat, cfg, now: datetime, send=send_ntfy) -> list[Pass]:
    """Queue one delayed ntfy push for every wanted pass whose alert time falls
    in the next block. ntfy holds the message and delivers it on time."""
    start, end = block_window(now, cfg["block_hours"])
    lead = timedelta(minutes=cfg["minutes_before"])
    hours = (end - now).total_seconds() / 3600 + 1
    queued = []
    for p in predict_passes(sat, cfg["lat"], cfg["lon"], now, hours, cfg["elevation_m"]):
        alert = p.rise - lead
        if not (start <= alert < end) or not wanted(p, cfg["visible_only"]):
            continue
        title, body = format_message(p, cfg["tz"], cfg["minutes_before"])
        # ntfy needs a scheduled time at least 10 seconds away
        when = alert if (alert - now).total_seconds() > 15 else None
        send(cfg["topic"], title, body, server=cfg["server"], deliver_at=when)
        queued.append(p)
    return queued


def watch(cfg, fetch=http_get, send=send_ntfy, sleep=time.sleep,
          now_fn=lambda: datetime.now(timezone.utc), max_loops: int | None = None):
    """Run forever. Wake up every 30 seconds and push when a pass is close."""
    sent: set = set()
    loops = 0
    print("Watching. Leave this running. Ctrl+C to stop.")
    while max_loops is None or loops < max_loops:
        loops += 1
        try:
            sat = load_satellite(get_tle_cached(fetch))
            now = now_fn()
            passes = predict_passes(sat, cfg["lat"], cfg["lon"], now, 3, cfg["elevation_m"])
            for p in due_passes(passes, now, cfg["minutes_before"], cfg["visible_only"], sent):
                left = max(0, round((p.rise - now).total_seconds() / 60))
                title, body = format_message(p, cfg["tz"], left or None)
                send(cfg["topic"], title, body, server=cfg["server"])
                sent.add(p.rise)
                print(f"[{_clock(now, cfg['tz'])}] pushed: {body}")
            sent = {r for r in sent if r > now - timedelta(hours=6)}
        except Exception as exc:  # keep going through network hiccups
            print(f"warning: {exc}", file=sys.stderr)
        sleep(30)


# ----------------------------------------------------------------- config

def load_config(args) -> dict:
    """Flags beat environment variables, which beat config.json."""
    file_cfg = {}
    path = Path(args.config)
    if path.exists():
        file_cfg = json.loads(path.read_text())

    def pick(flag, env, key, default=None):
        if flag is not None:
            return flag
        if os.environ.get(env, "") != "":
            return os.environ[env]
        return file_cfg.get(key, default)

    lat = pick(args.lat, "ISS_LAT", "lat")
    lon = pick(args.lon, "ISS_LON", "lon")
    if lat is None or lon is None:
        sys.exit("Set your location: --lat and --lon, or config.json, or ISS_LAT / ISS_LON.")
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        sys.exit("lat must be -90..90 and lon -180..180 (west is negative).")

    tz_name = pick(args.tz, "ISS_TZ", "timezone")
    tz = ZoneInfo(tz_name) if tz_name else datetime.now().astimezone().tzinfo

    visible_only = file_cfg.get("visible_only", True)
    env_vis = os.environ.get("ISS_VISIBLE_ONLY", "")
    if env_vis != "":
        visible_only = env_vis.strip().lower() not in ("0", "false", "no")
    if args.all:
        visible_only = False
    if args.visible_only:
        visible_only = True

    return {
        "lat": lat, "lon": lon,
        "elevation_m": float(file_cfg.get("elevation_m", 0)),
        "topic": pick(args.topic, "NTFY_TOPIC", "ntfy_topic", ""),
        "server": pick(None, "NTFY_SERVER", "ntfy_server", NTFY_SERVER),
        "minutes_before": int(pick(args.minutes_before, "ISS_MINUTES_BEFORE",
                                   "minutes_before", 5)),
        "visible_only": bool(visible_only),
        "tz": tz,
        "block_hours": int(args.block_hours),
    }


def print_passes(passes, cfg, out=sys.stdout):
    tz = cfg["tz"]
    if not passes:
        print("No passes in that time range.", file=out)
        return
    print(f"{'Date':<11}{'Rise':<10}{'Peak':<10}{'Set':<10}{'Max':>5}  "
          f"{'Look (rise > peak > set)':<26}{'Length':<9}Visible", file=out)
    for p in passes:
        look = f"{compass(p.rise_az)} > {compass(p.peak_az)} > {compass(p.set_az)}"
        m, s = divmod(p.duration_seconds, 60)
        vis = f"YES ({p.visible_seconds}s)" if p.visible else f"no  ({p.reason})"
        print(f"{p.rise.astimezone(tz).strftime('%a %b %d'):<11}"
              f"{_clock(p.rise, tz):<10}{_clock(p.peak, tz):<10}{_clock(p.set, tz):<10}"
              f"{round(p.max_elevation):>4}°  {look:<26}{f'{m}m {s:02d}s':<9}{vis}", file=out)


def main(argv=None, fetch=http_get, post=http_post):
    ap = argparse.ArgumentParser(description="Get pinged when the ISS flies over you.")
    ap.add_argument("command", choices=["passes", "watch", "schedule", "test-push"])
    ap.add_argument("--lat", type=float, help="latitude, north is positive")
    ap.add_argument("--lon", type=float, help="longitude, west is negative")
    ap.add_argument("--topic", help="your ntfy topic name")
    ap.add_argument("--minutes-before", type=int, help="how early to ping (default 5)")
    ap.add_argument("--all", action="store_true", help="include passes you cannot see")
    ap.add_argument("--visible-only", action="store_true",
                    help="only passes you can see (this is the default)")
    ap.add_argument("--hours", type=float, default=48, help="how far ahead to list")
    ap.add_argument("--tz", help="timezone for printed times, like America/Moncton")
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    ap.add_argument("--tle-file", help="read the TLE from a file instead of CelesTrak")
    ap.add_argument("--block-hours", type=int, default=6,
                    help="schedule mode: size of each block, must match the cron")
    args = ap.parse_args(argv)
    cfg = load_config(args)

    def send(topic, title, body, **kw):
        return send_ntfy(topic, title, body, post=post, **kw)

    if args.command != "passes" and not cfg["topic"]:
        sys.exit("Set an ntfy topic: --topic, config.json, or NTFY_TOPIC.")

    if args.command == "test-push":
        send(cfg["topic"], "ISS tracker test", "If you can read this, pushes work.",
             server=cfg["server"])
        print("Sent. Check your phone.")
        return 0

    if args.command == "watch":
        watch(cfg, fetch=fetch, send=send)
        return 0

    if args.tle_file:
        tle = parse_tle(Path(args.tle_file).read_text())
    else:
        tle = fetch_tle(fetch)
    sat = load_satellite(tle)
    now = datetime.now(timezone.utc)

    if args.command == "passes":
        passes = predict_passes(sat, cfg["lat"], cfg["lon"], now, args.hours,
                                cfg["elevation_m"])
        shown = [p for p in passes if wanted(p, cfg["visible_only"])]
        print_passes(shown, cfg)
        hidden = len(passes) - len(shown)
        if hidden:
            print(f"\n{hidden} more passes you cannot see. Add --all to list them.")
        return 0

    if args.command == "schedule":
        start, end = block_window(now, cfg["block_hours"])
        queued = schedule_block(sat, cfg, now, send=send)
        # Only the count is printed. On a public repo the Actions log is public,
        # and pass times would hint at where you live.
        print(f"Block {start:%Y-%m-%d %H:%M} to {end:%H:%M} UTC: "
              f"queued {len(queued)} push(es).")
        return 0


if __name__ == "__main__":
    sys.exit(main())
