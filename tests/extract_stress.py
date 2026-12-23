"""Stress test: many short-lived libmpv instances write 30 s PCM windows (ao=pcm)
from one long local file while another instance keeps playing and seeking it.

usage: extract_stress.py <libmpv> <media> control|stress <seconds> <seed>
Exit code 3 = at least one window failed. Nothing is ever sent to an audio device.
"""
import collections
import ctypes as C
import json
import os
import random
import sys
import tempfile
import threading
import time

SETTLE = 6.5  # retired instances are destroyed 5 s late, like the real client does
FULL_WINDOW = 900_000  # 30 s of 16 kHz mono s16 is 960,000 bytes

m = C.CDLL(os.path.abspath(sys.argv[1]))
TMP = tempfile.mkdtemp(prefix="extract-stress-")


class Event(C.Structure):
    _fields_ = [("id", C.c_int), ("error", C.c_int), ("ud", C.c_uint64), ("data", C.c_void_p)]


class Prop(C.Structure):
    _fields_ = [("name", C.c_char_p), ("format", C.c_int), ("data", C.c_void_p)]


class Log(C.Structure):
    _fields_ = [("prefix", C.c_char_p), ("level", C.c_char_p), ("text", C.c_char_p), ("n", C.c_int)]


class Hook(C.Structure):
    _fields_ = [("name", C.c_char_p), ("id", C.c_uint64)]


H, S = C.c_void_p, C.c_char_p
m.mpv_create.restype = H
m.mpv_wait_event.restype = C.POINTER(Event)
for name, args in {
    "mpv_initialize": [H], "mpv_terminate_destroy": [H], "mpv_wait_event": [H, C.c_double],
    "mpv_set_option_string": [H, S, S], "mpv_set_property_string": [H, S, S], "mpv_command": [H, H],
    "mpv_observe_property": [H, C.c_uint64, S, C.c_int], "mpv_request_log_messages": [H, S],
    "mpv_hook_add": [H, C.c_uint64, S, C.c_int], "mpv_hook_continue": [H, C.c_uint64],
}.items():
    getattr(m, name).argtypes = args


class Player:
    BASE = {
        "idle": "yes", "pause": "yes", "keep-open": "yes", "audio-display": "no", "cache": "yes",
        "cache-on-disk": "yes", "hr-seek": "yes", "hr-seek-framedrop": "no", "osd-level": "0",
        "demuxer-max-bytes": "33554432", "demuxer-max-back-bytes": "33554432",
    }

    def __init__(self, vid="no"):
        self.h = m.mpv_create()
        m.mpv_set_option_string(self.h, b"vid", vid.encode())
        # Muted from the start: never open an audio device.
        m.mpv_set_option_string(self.h, b"ao", b"null")
        assert m.mpv_initialize(self.h) >= 0
        self.props, self.logs = {}, collections.deque(maxlen=400)
        self.done, self.stop, self.loaded, self.positions = threading.Event(), False, False, 0
        for k, v in self.BASE.items():
            self.set(k, v)
        for k, f in {"pause": 3, "core-idle": 3, "eof-reached": 3, "time-pos": 5, "duration": 5}.items():
            m.mpv_observe_property(self.h, 1, k.encode(), f)
        m.mpv_request_log_messages(self.h, b"v")
        for hook in (b"on_load", b"on_unload"):
            m.mpv_hook_add(self.h, 0, hook, 0)
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def set(self, k, v):
        r = m.mpv_set_property_string(self.h, k.encode(), str(v).encode())
        if r < 0:
            print(f"set {k}={v} failed: {r}", flush=True)

    def cmd(self, *a):
        return m.mpv_command(self.h, (S * (len(a) + 1))(*[str(x).encode() for x in a], None))

    def loop(self):
        while not self.stop:
            e = m.mpv_wait_event(self.h, 0.05).contents
            if e.id == 22:
                p = C.cast(e.data, C.POINTER(Prop)).contents
                k = p.name.decode()
                v = None
                if p.format == 5:
                    v = C.cast(p.data, C.POINTER(C.c_double))[0]
                elif p.format == 3:
                    v = C.cast(p.data, C.POINTER(C.c_int))[0]
                self.props[k] = v
                self.positions += k == "time-pos" and v is not None
                self.loaded |= bool(k == "duration" and v)
                if k == "eof-reached" and v:
                    self.done.set()
            elif e.id == 2:
                g = C.cast(e.data, C.POINTER(Log)).contents
                self.logs.append(f"{time.time() % 1000:.3f} {g.prefix.decode()} {g.level.decode()} "
                                 f"{g.text.decode(errors='replace').strip()}")
            elif e.id == 25:
                m.mpv_hook_continue(self.h, C.cast(e.data, C.POINTER(Hook)).contents.id)

    def open(self, uri, stay_paused=False):
        for c in (("stop",), ("playlist-clear",), ("playlist-play-index", "none")):
            self.cmd(*c)
        self.set("pause", "yes")
        playlist = os.path.join(TMP, f"list-{time.time_ns()}")
        with open(playlist, "w", encoding="utf-8") as f:
            f.write(uri + "\n")
        self.cmd("loadlist", playlist, "append")
        if not stay_paused:
            self.set("pause", "no")
        self.set("playlist-pos", "0")

    def dispose(self):
        self.cmd("stop")

        def destroy():
            self.stop = True
            self.thread.join()
            m.mpv_terminate_destroy(self.h)

        threading.Timer(5, destroy).start()


def sizes(path):
    """(directory-entry size, size seen through a fresh handle); -1 = missing."""
    try:
        entry = os.stat(path).st_size
        with open(path, "rb") as f:
            return entry, f.seek(0, 2)
    except OSError:
        return -1, -1


def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def extract(uri, start, deadline, cancel=None, mode="normal"):
    p = Player()
    out = os.path.join(TMP, "missing" if mode == "badout" else "", f"{time.time_ns()}.raw")
    for k, v in {
        "vid": "no", "sid": "no", "ao": "pcm", "ao-pcm-file": out, "ao-pcm-waveheader": "no",
        "audio-samplerate": 16000, "audio-channels": "mono", "audio-format": "s16",
        "audio-pitch-correction": "no", "cache": "no", "demuxer": "lavf",
        "start": f"{start:.3f}", "end": f"{start + 30:.3f}",
    }.items():
        p.set(k, v)
    t = time.time()
    p.open(uri, mode == "paused")
    ok = p.done.wait(cancel or deadline)
    ms = round((time.time() - t) * 1000)
    entry, handle = sizes(out)
    r = dict(start=start, done=ok, ms=ms, entry_bytes=entry, handle_bytes=handle, loaded=p.loaded,
             positions=p.positions, props=dict(p.props), logs=list(p.logs))
    p.dispose()
    threading.Timer(SETTLE, remove, [out]).start()
    return r


def show(r, lines):
    print(json.dumps({k: v for k, v in r.items() if k != "logs"}))
    print("   " + "\n   ".join(r["logs"][-lines:]), flush=True)


def finish(code):
    sys.stdout.flush()
    time.sleep(SETTLE)
    os._exit(code)


def control(uri):
    got = {}
    for mode in ("normal", "paused", "badout"):
        print("==", mode)
        r = got[mode] = extract(uri, 30, 10, mode=mode)
        show(r, 25)
    good = got["normal"]["done"] and got["normal"]["handle_bytes"] > FULL_WINDOW
    caught = not got["paused"]["done"] and got["paused"]["loaded"] and got["paused"]["handle_bytes"] <= 0
    print(json.dumps(dict(control_ok=bool(good and caught))))
    finish(0 if good and caught else 2)


def stress(uri, seconds, seed):
    random.seed(seed)
    player = Player("auto")
    player.set("vo", "null")
    player.open(uri)
    begin, bad, ms = time.time(), [], []
    runs = cancelled = stale = window = 0
    while time.time() - begin < seconds and len(bad) < 8:
        if random.random() < 0.15:
            window = random.randrange(240)
            player.cmd("seek", window * 30 + random.random() * 29, "absolute")
        cancel = random.choice([0.005, 0.02, 0.05, 0.1]) if random.random() < 0.15 else None
        r = extract(uri, window * 30, 20, cancel)
        runs += 1
        window = (window + 1) % 240
        if cancel:
            cancelled += 1
            continue
        stale += r["entry_bytes"] < r["handle_bytes"]
        if r["done"] and r["handle_bytes"] > FULL_WINDOW:
            ms.append(r["ms"])
        else:
            bad.append(r)
        time.sleep(random.choice([0, 0, 0.05, 0.2]))
    ms.sort()
    print(json.dumps(dict(seed=seed, runs=runs, cancelled=cancelled, good=len(ms), bad=len(bad),
                          stale_entry_size=stale, p50=ms[len(ms) // 2] if ms else None,
                          max=ms[-1] if ms else None, player_pos=player.props.get("time-pos"))))
    for r in bad:
        show(r, 40)
    finish(3 if bad or not ms else 0)


if __name__ == "__main__":
    media = os.path.abspath(sys.argv[2])
    if sys.argv[3] == "control":
        control(media)
    stress(media, float(sys.argv[4]), int(sys.argv[5]))
