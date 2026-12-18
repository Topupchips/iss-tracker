"""Offline tests. No network: the TLE is a saved real one and ntfy is mocked."""
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import iss_tracker as it

FIXTURE = (Path(__file__).parent / "fixtures" / "iss.tle").read_text()
FREDERICTON = (45.96, -66.64)
START = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)  # a few hours after the TLE epoch


@pytest.fixture(scope="module")
def sat():
    return it.load_satellite(it.parse_tle(FIXTURE))


@pytest.fixture(scope="module")
def passes(sat):
    return it.predict_passes(sat, *FREDERICTON, START, hours=48)


def test_parse_tle_and_checksum():
    name, l1, l2 = it.parse_tle(FIXTURE)
    assert name == "ISS" and l1[2:7] == "25544" and l2[2:7] == "25544"
    broken = FIXTURE.replace("51.6312", "51.6313")
    with pytest.raises(ValueError):
        it.parse_tle(broken)
    with pytest.raises(ValueError):
        it.parse_tle("<html>blocked</html>")


def test_fetch_is_injectable():
    seen = []
    tle = it.fetch_tle(fetch=lambda url: seen.append(url) or FIXTURE)
    assert seen == [it.TLE_URL] and tle[1].startswith("1 25544")


def test_orbit_period_and_altitude(sat):
    period_min = 2 * math.pi / sat.model.no_kozai
    assert 92 <= period_min <= 93.5
    heights = [it.wgs84.height_of(sat.at(it._ts.tt_jd(sat.epoch.tt + m / 1440))).km
               for m in range(0, 94, 3)]
    assert 395 <= min(heights) and max(heights) <= 445
    speed = sat.at(sat.epoch).velocity.km_per_s
    kmh = math.sqrt(sum(v * v for v in speed)) * 3600
    assert 27000 <= kmh <= 28200


def test_sun_position():
    # December solstice 2026: Sun over the Tropic of Capricorn, near 0 longitude at 12 UTC
    x, y, z = it.sun_direction_itrs(it._ts.utc(2026, 12, 21, 12))
    assert abs(math.degrees(math.asin(z)) + 23.44) < 0.05
    assert abs(math.degrees(math.atan2(y, x))) < 1.5
    # Local solar noon in Fredericton that week: 90 - 45.96 - 23.4 = about 20.6 degrees
    assert abs(it.sun_altitude_deg(*FREDERICTON, it._ts.utc(2026, 12, 18, 16, 25)) - 20.6) < 0.3
    # Local midnight: Sun far below the horizon
    assert it.sun_altitude_deg(*FREDERICTON, it._ts.utc(2026, 12, 18, 4, 25)) < -60


def test_shadow_geometry():
    sun = (1.0, 0.0, 0.0)
    assert it.is_sunlit((6800.0, 0, 0), sun)        # day side
    assert not it.is_sunlit((-6800.0, 0, 0), sun)   # straight behind Earth
    assert it.is_sunlit((-1000.0, 6790.0, 0), sun)  # behind, but outside the shadow


def test_passes_look_like_iss_passes(passes):
    per_day = len(passes) / 2
    assert 3 <= per_day <= 8
    for p in passes:
        assert p.rise < p.peak < p.set
        assert 30 <= p.duration_seconds <= 12 * 60
        assert 0 <= p.max_elevation <= 90
    assert any(p.max_elevation >= 30 for p in passes)
    gaps = [(b.rise - a.rise).total_seconds() / 60 for a, b in zip(passes, passes[1:])]
    assert all(g > 85 for g in gaps)  # never two passes inside one orbit
    assert any(90 < g < 100 for g in gaps)  # back to back orbits about 93 minutes apart


def test_visibility_rules(passes):
    for p in passes:
        if p.visible:
            assert p.max_elevation >= it.MIN_VISIBLE_ELEVATION and p.visible_seconds > 0
            assert p.reason == ""
            # the sky must be dark at some point in a visible pass
            suns = [it.sun_altitude_deg(*FREDERICTON, it._ts.from_datetime(t))
                    for t in (p.rise, p.peak, p.set)]
            assert min(suns) <= it.MAX_SUN_ALTITUDE
        else:
            assert p.reason in ("too low", "sky too bright", "ISS in Earth's shadow")
    assert any(p.visible for p in passes) and any(not p.visible for p in passes)


def test_classify_samples():
    c = it.classify_samples
    assert c([(40, True, -12, 10), (50, True, -12, 10)]) == (True, 20, "")
    assert c([(5, True, -12, 10)]) == (False, 0, "too low")
    assert c([(40, True, 10, 10)]) == (False, 0, "sky too bright")
    assert c([(40, False, -30, 10)]) == (False, 0, "ISS in Earth's shadow")


def test_compass():
    assert [it.compass(a) for a in (0, 44, 90, 180, 270, 359)] == ["N", "NE", "E", "S", "W", "N"]


def test_ntfy_request_format(passes):
    calls = []

    def fake_post(url, body, headers):
        calls.append((url, body, headers))
        return 200

    p = next(p for p in passes if p.visible)
    title, body = it.format_message(p, timezone.utc, 5)
    when = p.rise - timedelta(minutes=5)
    assert it.send_ntfy("my-topic_1", title, body, deliver_at=when, post=fake_post) == 200
    url, sent_body, headers = calls[0]
    assert url == "https://ntfy.sh/my-topic_1"
    assert sent_body.decode() == body and "wave" in body
    assert headers["X-Title"] == "ISS over you in 5 min"
    assert headers["X-Priority"] == "high" and headers["X-Tags"] == "satellite"
    assert headers["X-Delay"] == str(int(when.timestamp()))
    for value in headers.values():
        value.encode("ascii")  # HTTP headers must be plain ASCII
    it.send_ntfy("t", "a", "b", post=fake_post)
    assert "X-Delay" not in calls[1][2]
    with pytest.raises(ValueError):
        it.send_ntfy("bad topic/../x", "a", "b", post=fake_post)


def test_due_passes(passes):
    p = next(p for p in passes if p.visible)
    sent = set()
    early = p.rise - timedelta(minutes=6)
    on_time = p.rise - timedelta(minutes=4)
    assert p not in it.due_passes(passes, early, 5, True, sent)
    assert p in it.due_passes(passes, on_time, 5, True, sent)
    sent.add(p.rise)
    assert p not in it.due_passes(passes, on_time, 5, True, sent)
    hidden = next(q for q in passes if not q.visible)
    t = hidden.rise - timedelta(minutes=1)
    assert hidden not in it.due_passes(passes, t, 5, True, set())
    assert hidden in it.due_passes(passes, t, 5, False, set())


def _cfg(**over):
    cfg = dict(lat=FREDERICTON[0], lon=FREDERICTON[1], elevation_m=0, topic="t",
               server="https://ntfy.sh", minutes_before=5, visible_only=False,
               tz=timezone.utc, block_hours=6)
    cfg.update(over)
    return cfg


def test_block_window():
    now = datetime(2026, 12, 17, 7, 40, tzinfo=timezone.utc)
    start, end = it.block_window(now, 6)
    assert (start.hour, end.hour) == (12, 18) and start.date() == now.date()


def test_schedule_blocks_cover_each_pass_once(sat, passes):
    """Four runs a day, some of them late: every pass gets exactly one push."""
    sent = []

    def fake_send(topic, title, body, server=None, deliver_at=None):
        sent.append(deliver_at)

    run_times = [START - timedelta(hours=6) + timedelta(hours=6 * i, minutes=17 + 40 * (i % 3))
                 for i in range(8)]  # covers blocks from START to START + 48h
    for now in run_times:
        it.schedule_block(sat, _cfg(), now, send=fake_send)
    expected = sorted(p.rise - timedelta(minutes=5) for p in passes
                      if START <= p.rise - timedelta(minutes=5) < START + timedelta(hours=48))
    assert len(sent) == len(expected) >= 8
    # rise times can differ by a second depending on the search window
    assert all(abs((a - b).total_seconds()) <= 2 for a, b in zip(sorted(sent), expected))


def test_watch_pushes_once(sat, passes, tmp_path, monkeypatch):
    monkeypatch.setattr(it, "TLE_CACHE", tmp_path / "tle.txt")
    monkeypatch.setattr(it.get_tle_cached, "__defaults__", (it.http_get, tmp_path / "tle.txt",
                                                            it.TLE_REFRESH_HOURS))
    p = next(p for p in passes if p.visible)
    clock = [p.rise - timedelta(minutes=5, seconds=40)]
    pushes, fetches = [], []

    def fake_send(topic, title, body, server=None, deliver_at=None):
        pushes.append((title, body))

    def fake_sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    it.watch(_cfg(visible_only=True), fetch=lambda u: fetches.append(u) or FIXTURE,
             send=fake_send, sleep=fake_sleep, now_fn=lambda: clock[0], max_loops=6)
    assert len(pushes) == 1 and "ISS over you in" in pushes[0][0]
    assert len(fetches) == 1  # TLE cached after the first download
