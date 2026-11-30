"""
Live tests against a REAL running server with a REAL BlinkStick attached.

No mocks: every request goes over HTTP to the server, which drives the USB
device. GET /color reads the colour back from the device over USB, so it
is the ground truth for what the LED is showing.

Configuration (all tests are skipped unless BS_SQ_URL is set):
    BS_SQ_URL            e.g. http://<pi-ip>:8000
    BS_SQ_API_USERNAME   basic auth user
    BS_SQ_API_PASSWORD   basic auth password
    BS_SQ_LOG_SSH        optional, e.g. pi@<pi-ip> - enables the
                         server-log check that device jobs never overlap

Run from a workstation (never on the Pi):
    pytest -v tests/test_live.py
"""
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

URL = os.getenv("BS_SQ_URL")
LOG_SSH = os.getenv("BS_SQ_LOG_SSH")
UNIT = os.getenv("BS_SQ_UNIT", "blinkstick")

pytestmark = pytest.mark.skipif(not URL, reason="BS_SQ_URL not set")

BLACK, BLUE, RED, YELLOW = "#000000", "#0000ff", "#ff0000", "#ffff00"


def _ssh(cmd):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", LOG_SSH, cmd],
                          capture_output=True, text=True, timeout=30)


@pytest.fixture(scope="module")
def journal_cursor():
    if not LOG_SSH:
        return None
    out = _ssh(f"journalctl -u {UNIT} -n 0 --show-cursor").stdout
    m = re.search(r"-- cursor: (\S+)", out)
    return m.group(1) if m else None


@pytest.fixture(scope="module")
def client(journal_cursor):
    auth = (os.getenv("BS_SQ_API_USERNAME", "admin"),
            os.getenv("BS_SQ_API_PASSWORD", ""))
    with httpx.Client(base_url=URL, auth=auth, timeout=60) as c:
        c.get("/off")
        yield c
        c.get("/off")


@pytest.fixture(autouse=True)
def light_off_after(client):
    yield
    client.get("/off")


def color(client):
    r = client.get("/color")
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    if result is False:
        # Pre-fix servers return false when the colour has no CSS name
        # (e.g. mid-fade); it is certainly not one of the named targets.
        return "unnamed"
    assert isinstance(result, dict), f"/color failed: {r.text}"
    return result["hex"].lower()


def assert_stays(client, expected, seconds, every=0.25):
    """The device must report `expected` for the whole window."""
    seen = []
    end = time.monotonic() + seconds
    while True:
        seen.append(color(client))
        if time.monotonic() >= end:
            break
        time.sleep(every)
    assert set(seen) == {expected}, f"expected {expected} throughout, saw {seen}"


def test_off_preempts_concurrent_animations(client):
    """The original bug: /off during animations must win, and stay won."""
    with ThreadPoolExecutor(max_workers=3) as pool:
        anims = [
            pool.submit(client.get, "/pulse",
                        params={"color": "blue", "duration": 3000, "steps": 50}),
            pool.submit(client.get, "/blink",
                        params={"color": "red", "delay": 500, "repeats": 10}),
            pool.submit(client.get, "/morph",
                        params={"color": "yellow", "duration": 6000,
                                "steps": 100}),
        ]
        time.sleep(1.0)
        t0 = time.monotonic()
        off = client.get("/off")
        off_ms = (time.monotonic() - t0) * 1000

        assert off.status_code == 200 and off.json()["result"] is True
        assert off_ms < 1500, f"/off took {off_ms:.0f}ms (not preempting)"
        # Immediately and for the next 3 s nothing may turn the light back on
        assert_stays(client, BLACK, 3.0)

        results = [f.result(timeout=30).json() for f in anims]
    assert all(r["result"] == "cancelled" for r in results), results


def test_rapid_animation_then_off(client):
    """Animations queued behind a busy worker, then /off: always ends off."""
    for _ in range(20):
        client.get("/pulse", params={"color": "blue", "duration": 300,
                                     "steps": 10, "wait": "false"})
        client.get("/blink", params={"color": "red", "delay": 200,
                                     "repeats": 3, "wait": "false"})
        assert client.get("/off").json()["result"] is True
        assert_stays(client, BLACK, 0.6, every=0.3)


def test_blink_ends_off(client):
    """Blink ends dark, even over a colour set with /on."""
    assert client.get("/on", params={"color": "blue"}).json()["result"] is True
    assert color(client) == BLUE
    r = client.get("/blink", params={"color": "red", "delay": 200,
                                     "repeats": 2})
    assert r.json()["result"] is True, r.text
    assert_stays(client, BLACK, 1.0)


def test_pulse_ends_off(client):
    """Pulse ends dark, even over a colour set with /on."""
    assert client.get("/on", params={"color": "red"}).json()["result"] is True
    assert color(client) == RED
    r = client.get("/pulse", params={"color": "blue", "duration": 300,
                                     "steps": 10})
    assert r.json()["result"] is True, r.text
    assert_stays(client, BLACK, 1.0)


def test_morph_ends_in_new_color(client):
    t0 = time.monotonic()
    r = client.get("/morph", params={"color": "yellow", "duration": 1000,
                                     "steps": 20})
    elapsed = time.monotonic() - t0
    assert r.json()["result"] is True, r.text
    assert 0.8 <= elapsed <= 5, f"morph took {elapsed:.2f}s"
    assert_stays(client, YELLOW, 1.0)


def test_queue_full_returns_429(client):
    codes = [client.get("/blink", params={"color": "green", "delay": 100,
                                          "repeats": 2, "wait": "false"}
                        ).status_code
             for _ in range(12)]
    assert 429 in codes, codes
    assert set(codes) <= {200, 429}, codes
    assert client.get("/off").json()["result"] is True
    assert_stays(client, BLACK, 1.0)


def test_input_validation(client):
    assert client.get("/on", params={"color": "nope"}).status_code == 400
    assert client.get("/on", params={"color": "#00ff00"}).json()["result"]
    assert color(client) == "#00ff00"
    assert client.get("/pulse", params={"duration": 5}).status_code == 422
    assert client.get("/morph", params={"steps": 0}).status_code == 422
    assert client.get("/blink", params={"repeats": 51}).status_code == 422


@pytest.mark.skipif(not LOG_SSH, reason="BS_SQ_LOG_SSH not set")
def test_server_log_shows_no_overlapping_device_jobs(journal_cursor):
    """Runs last: every device job in this session started only after the
    previous one ended, according to the server's own log."""
    assert journal_cursor, "could not read journal cursor"
    out = _ssh(f"journalctl -u {UNIT} -o cat --no-pager "
               f"--after-cursor '{journal_cursor}'").stdout
    events = re.findall(r"device job (start|end)", out)
    assert events, "no device job lines in the server log"
    running = peak = 0
    for e in events:
        running += 1 if e == "start" else -1
        peak = max(peak, running)
        assert running >= 0
    assert peak == 1, f"{peak} device jobs ran at the same time"
