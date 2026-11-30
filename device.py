"""
Single-owner controller for the BlinkStick.

Only ONE thread (the worker) ever talks to the USB device. API handlers
just enqueue commands, so requests can never interleave on the device.

Policy:
  * Commands run strictly one after another (FIFO), bounded queue.
  * /off and /on are "steady state" commands: they cancel the running
    animation and drop queued ones (latest intent wins).
  * blink/pulse always end with the light off (also when cancelled), and
    off becomes the steady state, so the light never gets "stuck" on.
  * morph is an animation that ends in a new steady state.
"""
import logging
import queue
import threading
import time
from concurrent.futures import Future

import webcolors

logger = logging.getLogger(__name__)

RETRY_DELAY_S = 0.05


class Cancelled(Exception):
    pass


class QueueFull(Exception):
    pass


class DeviceController:

    def __init__(self, finder, maxsize=8):
        self._finder = finder               # callable returning device/None
        self._bs = None
        # maxsize <= 0 would make queue.Queue unbounded (no back-pressure)
        self._q = queue.Queue(maxsize=max(1, maxsize))
        self._cancel = threading.Event()
        self._steady = (0, 0, 0)            # what the light should be at rest
        self._thread = None

    # ---- public API (called from the event loop) -------------------------

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="blinkstick-worker", daemon=True)
        self._thread.start()

    def stop(self):
        if self._thread is None:
            return
        self.submit("off", preempt=True)
        self._q.put(None)
        self._thread.join(timeout=5)
        self._thread = None

    def submit(self, cmd, preempt=False, **kwargs) -> Future:
        if preempt:
            # Stays set until the worker picks up THIS preempting job, so a
            # job the worker already dequeued (but has not started) is
            # cancelled too instead of running to completion.
            self._cancel.set()
            self._drain()
        fut = Future()
        try:
            self._q.put_nowait((cmd, kwargs, fut, preempt))
        except queue.Full:
            raise QueueFull()
        return fut

    @property
    def pending(self):
        return self._q.qsize()

    # ---- worker ----------------------------------------------------------

    def _drain(self):
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                return
            if item is None:            # keep shutdown sentinel
                self._q.put_nowait(None)
                return
            item[2].set_exception(Cancelled("superseded"))

    def _device(self):
        if self._bs is None:
            self._bs = self._finder()
            if self._bs is None:
                raise RuntimeError("no device found")
        return self._bs

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            cmd, kwargs, fut, preempt = item
            if not fut.set_running_or_notify_cancel():
                continue
            if preempt:
                self._cancel.clear()
            t0 = time.monotonic()
            logger.info(f"device job start: {cmd} {kwargs}")
            outcome = "ok"
            try:
                fut.set_result(getattr(self, "_do_" + cmd)(**kwargs))
            except Cancelled as e:
                outcome = f"cancelled ({e})"
                fut.set_exception(e)
            except Exception as e:
                outcome = f"error ({e})"
                logger.error(f"{cmd} failed: {e}")
                self._bs = None         # force re-open (unplug, USB error)
                fut.set_exception(e)
            logger.info(f"device job end: {cmd} {outcome} "
                        f"{(time.monotonic() - t0) * 1000:.0f}ms")

    # ---- primitives (worker thread only) ---------------------------------

    def _io(self, fn):
        # The device occasionally fails a single USB transfer with
        # "[Errno 5] Input/Output Error"; the library's immediate retry
        # usually fails too. Pausing briefly, re-opening and retrying once
        # recovers, so a transient glitch doesn't abort an animation.
        try:
            return fn(self._device())
        except Exception as e:
            logger.warning(f"USB call failed ({e}); re-opening and retrying")
            self._bs = None
            time.sleep(RETRY_DELAY_S)
            return fn(self._device())

    def _set(self, rgb):
        r, g, b = rgb
        self._io(lambda bs: bs.set_color(red=r, green=g, blue=b))

    def _wait(self, ms):
        # Interruptible sleep: returns early if a preempting command arrives
        if self._cancel.wait(ms / 1000.0):
            raise Cancelled("preempted")

    def _fade(self, start, end, duration, steps):
        steps = max(1, steps)
        for n in range(1, steps + 1):
            d = n / steps
            self._set(tuple(round(s + (e - s) * d)
                            for s, e in zip(start, end)))
            self._wait(duration / steps)

    def _ends_off(self, fn):
        # blink/pulse finish dark, as the BlinkStick library's own versions
        # do, even when cancelled; off becomes the steady state so a later
        # morph starts from what the light really shows.
        try:
            fn()
        finally:
            self._steady = (0, 0, 0)
            try:
                self._set(self._steady)
            except Exception as e:
                logger.error(f"turning off failed: {e}")

    # ---- commands --------------------------------------------------------

    def _do_color(self):
        hex_ = self._io(lambda bs: bs.get_color(color_format="hex"))
        try:
            name = webcolors.hex_to_name(hex_)
        except ValueError:
            name = None
        return {"name": name, "hex": hex_}

    def _do_on(self, rgb):
        self._steady = rgb
        self._set(rgb)
        return True

    def _do_off(self):
        self._steady = (0, 0, 0)
        self._set(self._steady)
        return True

    def _do_morph(self, rgb, duration, steps):
        # If cancelled, the preempting on/off defines the new steady state.
        self._fade(self._steady, rgb, duration, steps)
        self._steady = rgb
        return True

    def _do_blink(self, rgb, delay, repeats):
        def run():
            for i in range(repeats):
                if i:
                    self._wait(delay)
                self._set(rgb)
                self._wait(delay)
                self._set((0, 0, 0))
        self._ends_off(run)
        return True

    def _do_pulse(self, rgb, duration, steps):
        def run():
            self._set((0, 0, 0))
            self._fade((0, 0, 0), rgb, duration, steps)
            self._fade(rgb, (0, 0, 0), duration, steps)
        self._ends_off(run)
        return True
