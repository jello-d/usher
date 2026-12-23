"""usher-indicator - an SNI tray icon for usher's window-placement mode,
drawn in the same owned-glyph language as mux-indicator / comms-indicator (a
near-black rounded tile, frame colour = state) so the tray reads as one system.

It is a thin PRESENTER: the state machine lives in the usher daemon, which
publishes {mode, seconds_left, arc, transposed_at, fixing_until,
recording} each tick. This
reads that to draw. A left-click shells `usher toggle` (settled <-> place), a
middle-click `usher transpose`. Nothing here duplicates the placement logic.

TWO INDEPENDENT CHANNELS, because they carry two independent facts and either
may be true while the other is:

  the FRAME (and its ring)   the MODE, a standing disposition
    settled   green: a window that maps stays where it opens
    place     red: a window that maps goes to its slot; a depleting ring
              counts the seconds until it settles (arc drains clockwise)
    down      grey: usher not running (STATUS_FILE absent or stale)

  the GLYPH                  a TRANSPOSE is happening
    still        the top-left window lit: nothing recent
    moving       the lit window walks the 2x2 grid, a little brighter, one
                 step every TRANSPOSE_STEP, while a sweep landed within DWELL
                 seconds OR usher is still settling it (fixing_until: a
                 read-back or late watch the sweep started can still act).
                 Only then back to still.

Keeping them apart is the whole design: a transpose arriving inside a place
window must not disturb the countdown, and dropping the ring to show the
transpose would destroy a live fact to report one that is already over.

THE DWELL IS OURS, NOT THE DAEMON'S. A sweep is a blip, so the daemon
publishes the INSTANT it happened and this decides how long to look back. A
state field could be missed entirely between two polls; a timestamp cannot.

Deps: dbus-next (pure-Python D-Bus) + Pillow. Drawn per size, ARGB32 in network
byte order per the StatusNotifierItem spec. `usher-indicator render-test
DIR` dumps preview PNGs (dev aid, no D-Bus).
"""
import asyncio
import json
import math
import os
import sys
import time

from PIL import Image, ImageDraw

_BASE = (0x14, 0x15, 0x19)      # near-black screen
_TINT = 0.14                    # state hue bleed into the screen
# Border colour per state. `place` is a loud RED, because it wants the eye
# AND must read distinct from the ORANGE gadgets beside it (mux, comms/dnd),
# so a
# clearly red (not amber/orange) hue; settled is a MUTED grey-green, quiet so
# the louder gadgets win the glance; down is neutral grey. _DULL is what the
# place border leaves behind as it recedes: the "not working" grey.
FRAME = {
    "settled": (0x54, 0x86, 0x50),   # muted green: at rest, quiet
    "place":   (0xF2, 0x3A, 0x2C),   # red: actively placing; stands out
    "down":    (0x84, 0x84, 0x8A),   # neutral grey: daemon off
}
_DULL = FRAME["down"]                   # the receded (elapsed) border grey

# TRANSPOSE: the lit window WALKS the 2x2 grid, windows being moved.
#
# A SEPARATE CHANNEL FROM THE RING, deliberately. The ring is the place
# countdown, so a transpose landing inside a place window must not disturb it:
# two independent facts get two independent channels and neither costs the
# other any information. (Dropping the ring during a dwell was considered and
# is worse: it destroys a live countdown to show an event that has passed.)
#
# NOT A SCREEN COLOUR, which is what this was first: the screen went a DARK
# royal blue, kept dark so the lifted glyphs stayed lighter than it, and at
# 22px in a dark bar that was indistinguishable from near-black (measured:
# RGB 27,34,85 against 28,36,32). Motion reads at any size.
#
# THE ORDER is (column, row) per step: TL, BR, TR, BL, then TL again. It
# starts and ends on the top-left, where the still glyph is lit, so the walk
# leaves from and returns to the resting picture; the crossings read as
# windows being moved rather than a spinner.
TRANSPOSE_ORDER = ((0, 0), (1, 1), (1, 0), (0, 1))
TRANSPOSE_STEP = 0.5            # seconds the lit window holds each position
_HI, _HI_MOVING = 0.64, 0.80    # the lit window's lift: still, moving


def next_look(transposing, now):
    """Seconds until the tray should look again. PURE. Once a second at
    rest; while transposing, just past the next step boundary, so each
    position is drawn on time rather than up to a second late."""
    if not transposing:
        return 1.0
    return TRANSPOSE_STEP - (now % TRANSPOSE_STEP) + 0.02


def transpose_phase(now):
    """Which step of TRANSPOSE_ORDER the walk is on at `now`. PURE. Off the
    wall clock, so the walk never jumps when a refresh runs late."""
    return int(now / TRANSPOSE_STEP) % len(TRANSPOSE_ORDER)

# HOW LONG THE TRAY DWELLS on a transpose. The daemon publishes the INSTANT
# and nothing else: a sweep is a blip, so a state field could be missed
# entirely by a one-second poll, where a timestamp cannot. How long to look
# back is presentation, so it lives here, and the status file never claims a
# transpose is happening when one is not.
#
# NO COUNTDOWN AND NO FADE. This is a flash saying "that just happened"; a
# timer on it would make it look load-bearing, and the sweep is already over.
DWELL = 10.0
# The longest settling the tray will believe: usher's late watch is capped
# at a minute, so anything far beyond that is a bad clock or a bad value.
_FIXING_MAX = 600.0


def _lift(base, f):
    # A colour lifted toward white by fraction f (0 = base, 1 = white).
    return tuple(int(base[i] * (1 - f) + 0xFF * f) for i in range(3)) + (0xFF,)


# The window glyph is STATE-INDEPENDENT (identity mark): the frame carries the
# state, per the design. Windows are lifted off a neutral near-black, so they
# read identically on every state's (faintly tinted) screen.
# (the window fills are computed per-screen in _grid, since the base moves)


def _screen(state, base=_BASE):
    col = FRAME.get(state, FRAME["down"])
    mix = tuple(int(base[i] * (1 - _TINT) + col[i] * _TINT) for i in range(3))
    return mix + (0xFF,)


def _grid(d, s, base=_BASE, lit=(0, 0), moving=False):
    # A 2x2 grid of window-rects; one is focused (brighter): the top-left at
    # rest, the walking one during a transpose (see TRANSPOSE_ORDER).
    # LIFTED OFF THE SCREEN'S OWN BASE, not off a constant, so the glyphs keep
    # their contrast whatever the screen colour becomes.
    win = _lift(base, 0.34)
    win_hi = _lift(base, _HI_MOVING if moving else _HI)
    g0, g1 = s * 0.28, s * 0.72         # glyph bounding box, inset from frame
    gap = s * 0.08
    cw = (g1 - g0 - gap) / 2
    rad = max(1, int(cw * 0.20))
    for cx, cy in ((0, 0), (1, 0), (0, 1), (1, 1)):
        x0 = g0 + cx * (cw + gap)
        y0 = g0 + cy * (cw + gap)
        fill = win_hi if (cx, cy) == lit else win
        d.rounded_rectangle([x0, y0, x0 + cw, y0 + cw], rad, fill=fill)


def _perimeter(m, side, r):
    # Points tracing the rounded-square border centreline, starting at the
    # UPPER-LEFT corner and walking COUNTER-CLOCKWISE (down the left edge
    # first), so a leading fraction can be drawn from that corner. Edges are
    # sampled too (not just endpoints) so the amber/grey boundary can land
    # mid-edge, not only at the corners.
    L, T, R, B = m, m, m + side, m + side
    pts = []

    def arc(cx, cy, a0, a1):
        n = max(2, int(abs(a1 - a0) / 12))
        for i in range(n + 1):
            a = math.radians(a0 + (a1 - a0) * i / n)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))

    def edge(p0, p1):
        n = max(1, int(math.hypot(p1[0] - p0[0], p1[1] - p0[1]) / 3))
        for i in range(1, n + 1):
            pts.append((p0[0] + (p1[0] - p0[0]) * i / n,
                        p0[1] + (p1[1] - p0[1]) * i / n))

    arc(L + r, T + r, 225, 180)          # UL corner: apex -> left-edge top
    edge((L, T + r), (L, B - r))         # left edge, downward
    arc(L + r, B - r, 180, 90)           # LL corner
    edge((L + r, B), (R - r, B))         # bottom edge, rightward
    arc(R - r, B - r, 90, 0)             # LR corner
    edge((R, B - r), (R, T + r))         # right edge, upward
    arc(R - r, T + r, 360, 270)          # UR corner
    edge((R - r, T), (L + r, T))         # top edge, leftward
    arc(L + r, T + r, 270, 225)          # back to the UL apex
    return pts


def _border(img, s, arc_frac):
    # The border IS the cooldown bar: full amber at a kick, receding from the
    # upper-left corner counter-clockwise and leaving DULL grey behind. `arc` is
    # the fraction still amber; grey covers the elapsed (1-arc) from the start
    # point, amber holds the remainder up to the corner.
    fw = max(1, s // 11)
    inset = fw / 2.0
    pts = _perimeter(inset, s - 1 - fw, max(1.0, s // 7 - inset))
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + math.hypot(pts[i][0] - pts[i - 1][0],
                                        pts[i][1] - pts[i - 1][1]))
    total = cum[-1] or 1.0
    d = ImageDraw.Draw(img)
    d.line(pts, fill=_DULL + (0xFF,), width=fw, joint="curve")   # grey track
    a = max(0.0, min(1.0, arc_frac))
    if a <= 0:
        return
    thresh = (1.0 - a) * total
    amber = [p for p, c in zip(pts, cum) if c >= thresh]
    if len(amber) >= 2:
        d.line(amber, fill=FRAME["place"] + (0xFF,), width=fw,
               joint="curve")


# THE NETWORK HOLD: a warning triangle IN PLACE OF the window glyph, so the
# frame still carries the mode and the glyph says "your windows are waiting".
_WARN = (0xF2, 0xC0, 0x2C)


def _triangle(d, s, base=_BASE):
    # A rounded-ish amber-yellow triangle with a dark "!" cut into it,
    # inside the same box the window glyph uses.
    g0, g1 = s * 0.24, s * 0.76
    cx = s / 2.0
    d.polygon([(cx, g0), (g1, g1), (g0, g1)], fill=_WARN + (0xFF,))
    ink = tuple(base[:3]) + (0xFF,)
    w = max(1.0, s * 0.07)
    d.rectangle([cx - w / 2, g0 + (g1 - g0) * 0.34,
                 cx + w / 2, g0 + (g1 - g0) * 0.70], fill=ink)
    d.rectangle([cx - w / 2, g0 + (g1 - g0) * 0.78,
                 cx + w / 2, g0 + (g1 - g0) * 0.78 + w], fill=ink)


def _hourglass(d, s):
    # AN ACCOUNT WAITING FOR ITS SESSION: an amber hourglass, so it reads
    # as "on its way" where the triangle reads as "needs you".
    g0, g1 = s * 0.24, s * 0.76
    cx, cy = s / 2.0, s / 2.0
    fill = _WARN + (0xFF,)
    d.polygon([(g0, g0), (g1, g0), (cx, cy)], fill=fill)
    d.polygon([(cx, cy), (g1, g1), (g0, g1)], fill=fill)


def _tile(state, arc, size, transposing=False, phase=0, held=None):
    s = size
    base = _BASE
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    r = max(2, s // 7)
    fw = max(1, s // 11)
    if state == "place":
        d.rounded_rectangle([0, 0, s - 1, s - 1], r,
                            fill=_screen(state, base))
        _border(img, s, arc)            # the border draws the cooldown itself
    else:
        frame = FRAME.get(state, FRAME["down"]) + (0xFF,)
        d.rounded_rectangle([0, 0, s - 1, s - 1], r,
                            fill=_screen(state, base), outline=frame,
                            width=fw)
    if held == "waiting":
        _hourglass(d, s)
        return img
    if held:
        _triangle(d, s, base)
        return img
    lit = TRANSPOSE_ORDER[phase % len(TRANSPOSE_ORDER)] if transposing \
        else (0, 0)
    _grid(d, s, base, lit, transposing)  # glyph on top
    return img


def _to_argb(img):
    rgba = img.tobytes("raw", "RGBA")
    out = bytearray(len(rgba))
    for i in range(0, len(rgba), 4):
        out[i] = rgba[i + 3]
        out[i + 1] = rgba[i]
        out[i + 2] = rgba[i + 1]
        out[i + 3] = rgba[i + 2]
    return bytes(out)


def icon_pixmap(state, arc, sizes=(22, 32, 48), transposing=False,
                phase=0, held=None):
    out = []
    for s in sizes:
        t = _tile(state, arc, s, transposing, phase, held)
        # Match the sibling gadgets' bounding box so the tray places us level:
        # mux's badge reaches the top edge, so stamp one invisible (alpha=1)
        # pixel at the top-right corner (see comms-indicator for the rationale).
        t.putpixel((s - 1, 0), (0, 0, 0, 1))
        out.append([s, s, _to_argb(t)])
    return out


# --- state feed: read what the daemon publishes; act through the CLI ----------
#
# TWO NAMES, ONE SPLIT. usher-mgr WRITES the status file and `usher` is what we
# shell to change the mode, because toggling is an interaction and the daemon is
# a service. The file name must match engine.STATUS_FILE exactly; it is runtime
# state under XDG_RUNTIME_DIR, so the rename needed no migration, only that both
# sides move in the same commit.
STATUS_FILE = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "usher.status")
USHER = os.environ.get("USHER_BIN", "usher")   # resolved on PATH
_STALE = 5.0   # the daemon writes every 1s; older than this => not running


def read_status():
    """(state, arc, seconds_left, transposing). 'down' when the file is absent
    or stale.

    `transposing` is computed HERE from the daemon's `transposed_at` instant,
    because the dwell is ours: the daemon says WHEN a sweep happened and this
    decides how long to show it. An older daemon simply has no such field and
    the answer is False, which is why it was added as a field rather than as a
    third `mode` value: a value outside the whitelist below reads as `down`,
    so a new mode value would have blanked the tray."""
    try:
        age = time.time() - os.stat(STATUS_FILE).st_mtime
        s = json.load(open(STATUS_FILE))
    except (OSError, ValueError):
        return ("down", 0.0, None, False)
    # VALID JSON IS NOT A STATUS, and this reader's whole contract is that
    # everything it cannot understand is `down`. The guard above catches an
    # unparseable file and NOT `null`, a list, a string or a number: each of
    # those raised an AttributeError out of the one function the draw loop
    # cannot afford to lose. The twelve-cell table added for this reader
    # covered "unparseable" and not "parsed into the wrong type".
    #
    # NOT engine.json_object, deliberately: this package imports nothing
    # from usher, which is what lets the tray be installed per user while
    # the core is machine-wide.
    if not isinstance(s, dict):
        return ("down", 0.0, None, False)
    mode = s.get("mode")
    if age > _STALE or mode not in ("place", "settled"):
        return ("down", 0.0, None, False)
    now = time.time()
    try:
        since = now - float(s.get("transposed_at") or 0)
    except (TypeError, ValueError):
        since = DWELL + 1
    # STILL SETTLING holds the transpose until the daemon's own timers are
    # done, so the screen never reads settled while usher is correcting.
    # BOUNDED, as the dwell's `0 <=` is: a clock step or a garbage value
    # must not pin the walk on, and no settling runs anywhere near an hour.
    try:
        left = float(s.get("fixing_until") or 0) - now
    except (TypeError, ValueError):
        left = 0.0
    return (mode, float(s.get("arc", 0.0)), s.get("seconds_left"),
            0 <= since < DWELL or 0 < left < _FIXING_MAX)


def read_held():
    """What the glyph should warn of, or None: "held" (apps wait for the
    network), "blocked" (an account's resume could not start its apps),
    "early" (an account's apps started before its session was ready) or
    "waiting" (an account waits for its session), in that order, since the
    first three need the person and the last does not. From the same status
    file, judged by the same staleness: a stale file is a daemon that is not
    running, and a hold nobody can release is not shown as one somebody
    can."""
    try:
        if time.time() - os.stat(STATUS_FILE).st_mtime > _STALE:
            return None
        s = json.load(open(STATUS_FILE))
    except (OSError, ValueError):
        return None
    if not isinstance(s, dict):
        return None
    for kind in ("held", "blocked", "early", "waiting"):
        v = s.get(kind)
        if isinstance(v, list) and v:
            return kind
    return None


def _render_test(outdir):
    os.makedirs(outdir, exist_ok=True)
    # One row per step of the transpose walk, so the moving glyph is
    # checkable by eye at 22px beside the still one.
    rows = [("settled", 0.0, False, 0)]
    rows += [("settled", 0.0, True, i) for i in range(len(TRANSPOSE_ORDER))]
    rows += [("place", 1.0, False, 0), ("place", 0.33, False, 0),
             ("place", 0.33, True, 2), ("down", 0.0, False, 0)]
    rows = [r + (False,) for r in rows]
    # AND THE NETWORK HOLD, over both modes.
    rows += [("settled", 0.0, False, 0, True), ("place", 0.6, False, 0, True)]
    sizes = (22, 32, 48, 96)
    gap = 8
    w = sum(sizes) + gap * (len(sizes) + 1)
    h = len(rows) * (96 + gap) + gap
    sheet = Image.new("RGBA", (w, h), (30, 30, 34, 255))
    for r, (st, arc, tp, ph, hd) in enumerate(rows):
        x = gap
        y = gap + r * (96 + gap)
        for z in sizes:
            off = (96 - z) // 2
            sheet.paste(_tile(st, arc, z, tp, ph, hd), (x + off, y + off))
            x += z + gap
    p = os.path.join(outdir, "usher-indicator.png")
    sheet.save(p)
    print(p)


def _status_test():
    """`read_status`'s whole table, which nothing tested.

    IT IS THE ONE CONTRACT THIS PACKAGE HAS WITH THE DAEMON, and it decides
    whether the tray draws at all: everything it cannot understand reads as
    `down`, which is deliberately forgiving and therefore deliberately
    QUIET. `test/indicator.t` tested only the install (the venv, the links,
    the unit, the read-only source), and usher's own suite now holds the
    FIELD NAMES from both sides; this is the reader's own logic.

    HERE RATHER THAN IN A NEW FILE, beside `render-test`, because the module
    imports Pillow at top so any test of it needs this venv anyway, and a
    verb costs no new glob wiring.

    THE GLOBAL IS THE SEAM: `read_status` reads STATUS_FILE, so pointing it
    at a planted file is the whole fixture and no monkeypatching of json or
    os is needed."""
    import tempfile
    global STATUS_FILE
    real, fails, ran = STATUS_FILE, [], 0

    def ck(name, cond):
        nonlocal ran
        ran += 1
        if not cond:
            fails.append(name)

    def plant(doc, age=0.0):
        """Write a status file and backdate it by `age` seconds."""
        with open(STATUS_FILE, "w") as f:
            if isinstance(doc, str):
                f.write(doc)
            else:
                json.dump(doc, f)
        if age:
            t = time.time() - age
            os.utime(STATUS_FILE, (t, t))

    live = {"mode": "place", "seconds_left": 7, "arc": 0.5,
            "transposed_at": 0, "recording": True}
    try:
        with tempfile.TemporaryDirectory() as d:
            STATUS_FILE = os.path.join(d, "usher.status")
            # NO FILE AT ALL: the daemon is not running.
            ck("absent-is-down", read_status() == ("down", 0.0, None, False))
            # UNPARSEABLE, which a half-written file really is: the daemon
            # writes to a .tmp and renames, so this is the belt rather than
            # the braces, and it must not raise into the draw loop.
            plant("{not json")
            ck("unparseable-is-down",
               read_status() == ("down", 0.0, None, False))
            # AND VALID JSON THAT IS NOT AN OBJECT, which the cell above
            # does NOT cover and which this table missed when it was
            # written: `null`, a list, a string and a number all PARSE, so
            # each slipped past the except and raised an AttributeError out
            # of the one function the draw loop cannot afford to lose. Four
            # rows rather than one, because they fail on different types.
            for _shape in ("null", "[1,2]", '"x"', "42"):
                plant(_shape)
                # GUARDED, because the fault IS a raise: an unguarded call
                # here takes the whole status-test down with a traceback
                # instead of naming the cell that found it.
                try:
                    _got = read_status()
                except Exception as _e:                    # noqa: BLE001
                    _got = "RAISED %s" % type(_e).__name__
                ck(f"a-status-that-is-{_shape[:4]}-is-down",
                   _got == ("down", 0.0, None, False))
            # A MODE OUTSIDE THE WHITELIST. This is why `transposed_at` was
            # added as a FIELD and not as a third `mode` value: a new value
            # would have BLANKED the tray against an older reader, and this
            # is the cell that says so.
            plant(dict(live, mode="transpose"))
            ck("an-unknown-mode-is-down",
               read_status() == ("down", 0.0, None, False))
            plant(dict(live, mode=None))
            ck("a-missing-mode-is-down",
               read_status() == ("down", 0.0, None, False))
            # STALE: the daemon writes every second, so an old file means it
            # is gone, whatever the file says.
            plant(live, age=_STALE + 1)
            ck("a-stale-file-is-down",
               read_status() == ("down", 0.0, None, False))
            # AND THE SAME CONTENT FRESH IS NOT DOWN, which is the control:
            # without it the five cells above would pass over a `read_status`
            # that answered `down` unconditionally.
            plant(live)
            ck("a-fresh-file-is-read",
               read_status() == ("place", 0.5, 7, False))
            ck("settled-is-read", (plant(dict(live, mode="settled")) or
                                   read_status()[0]) == "settled")
            # THE DWELL IS OURS, computed from the daemon's INSTANT.
            plant(dict(live, transposed_at=time.time()))
            ck("a-recent-transpose-reads-as-transposing",
               read_status()[3] is True)
            plant(dict(live, transposed_at=time.time() - DWELL - 1))
            ck("an-old-transpose-does-not", read_status()[3] is False)
            # A FUTURE INSTANT IS NOT A TRANSPOSE, which is what the `0 <=`
            # half of the window is for: a clock step must not pin the
            # transpose on for ever.
            plant(dict(live, transposed_at=time.time() + 3600))
            ck("a-future-transpose-does-not", read_status()[3] is False)
            plant(dict(live, transposed_at="nonsense"))
            ck("a-garbage-transpose-does-not", read_status()[3] is False)
            # STILL SETTLING KEEPS IT: an old sweep whose timers are still
            # running reads as transposing until they end, and not after.
            _old = time.time() - DWELL - 1
            plant(dict(live, transposed_at=_old,
                       fixing_until=time.time() + 20))
            ck("a-transpose-still-settling-stays", read_status()[3] is True)
            plant(dict(live, transposed_at=_old,
                       fixing_until=time.time() - 1))
            ck("a-transpose-done-settling-ends", read_status()[3] is False)
            plant(dict(live, transposed_at=_old,
                       fixing_until=time.time() + 86400))
            ck("a-far-future-settling-does-not-pin", read_status()[3] is False)
            plant(dict(live, transposed_at=_old, fixing_until="nonsense"))
            ck("a-garbage-settling-does-not", read_status()[3] is False)
            # THE WALK: it starts on the resting top-left, visits every window
            # once per cycle, one step per TRANSPOSE_STEP, and comes back
            _st = TRANSPOSE_STEP
            _walk = [TRANSPOSE_ORDER[transpose_phase(1000 * _st + i * _st
                                                     + _st / 2)]
                     for i in range(len(TRANSPOSE_ORDER) + 1)]
            ck("the-walk-starts-and-ends-on-the-resting-window",
               _walk[0] == (0, 0) and _walk[-1] == (0, 0))
            ck("the-walk-visits-every-window-once",
               sorted(_walk[:-1]) == [(0, 0), (0, 1), (1, 0), (1, 1)])
            ck("the-walk-is-tl-br-tr-bl",
               _walk[:-1] == [(0, 0), (1, 1), (1, 0), (0, 1)])
            # AND THE LOOP WAKES FOR EACH STEP while transposing, once a
            # second at rest, or the walk stutters at the poll's rate
            ck("a-transpose-wakes-for-each-step",
               0 < next_look(True, 1000 * _st + 0.1) <= _st)
            ck("at-rest-the-tray-looks-once-a-second",
               next_look(False, 1000 * _st + 0.1) == 1.0)
            # AND THE PICTURES DIFFER: the walk is invisible otherwise, which
            # is how the blue screen this replaced shipped (it differed by a
            # few levels of navy and read as the resting icon at 22px)
            _pix = [icon_pixmap("settled", 0.0, (22,), True, i)[0][2]
                    for i in range(len(TRANSPOSE_ORDER))]
            ck("each-step-of-the-walk-is-a-different-picture",
               len(set(_pix)) == len(TRANSPOSE_ORDER)
               and icon_pixmap("settled", 0.0, (22,))[0][2] not in _pix)
            # AND A DAEMON WITH NO SUCH FIELD AT ALL (an older one) is read,
            # not refused: the field was added additively.
            plant({"mode": "place", "seconds_left": 1, "arc": 0.1})
            ck("an-older-daemon-without-the-field-is-read",
               read_status() == ("place", 0.1, 1, False))
            # THE NETWORK HOLD: a non-empty `held` is the triangle; an
            # empty one, none, garbage or a STALE file is not, since a hold
            # nobody is running cannot be released by a click.
            plant(dict(live, held=["google-chrome"]))
            ck("a-hold-is-read", read_held() == "held")
            plant(dict(live, held=[]))
            ck("an-empty-hold-is-not", read_held() is None)
            plant(dict(live, waiting=["titan"]))
            ck("a-wait-is-read", read_held() == "waiting")
            plant(dict(live, waiting=["titan"], blocked=["titan"]))
            ck("a-blocked-resume-outranks-a-wait",
               read_held() == "blocked")
            plant(dict(live, held=["x"], blocked=["titan"]))
            ck("a-network-hold-outranks-a-blocked-resume",
               read_held() == "held")
            plant(dict(live, waiting=["titan"], early=["titan"]))
            ck("an-early-start-outranks-a-wait", read_held() == "early")
            plant(dict(live, early=["titan"], blocked=["titan"]))
            ck("a-blocked-resume-outranks-an-early-start",
               read_held() == "blocked")
            plant(live)
            ck("no-hold-field-is-not", read_held() is None)
            plant(dict(live, held="google-chrome"))
            ck("a-garbage-hold-is-not", read_held() is None)
            plant(dict(live, held=["x"]), age=_STALE + 1)
            ck("a-stale-hold-is-not", read_held() is None)
            # AND THE TRIANGLE IS A DIFFERENT PICTURE from every mode's glyph
            _hp = icon_pixmap("settled", 0.0, (22,), held="held")[0][2]
            ck("the-hold-is-a-different-picture",
               _hp != icon_pixmap("settled", 0.0, (22,))[0][2]
               and _hp != icon_pixmap("place", 0.0, (22,))[0][2])
            _wp = icon_pixmap("settled", 0.0, (22,), held="waiting")[0][2]
            ck("a-wait-is-its-own-picture",
               _wp != _hp and _wp != icon_pixmap("settled", 0.0,
                                                 (22,))[0][2])
    finally:
        STATUS_FILE = real
    if fails:
        print("status-test FAIL: " + ", ".join(fails), file=sys.stderr)
        return 1
    print(f"status-test OK ({ran} checks)")
    return 0


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "render-test":
        _render_test(sys.argv[2] if len(sys.argv) > 2 else "/tmp/smi-test")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "status-test":
        sys.exit(_status_test())
    asyncio.run(_run())


# --- SNI service (scaffolding mirrors comms-indicator) -----------------------
def _run():
    from dbus_next import BusType, PropertyAccess
    from dbus_next.aio import MessageBus
    from dbus_next.service import (ServiceInterface, dbus_property, method,
                                   signal)

    WATCHER = "org.kde.StatusNotifierWatcher"
    WATCHER_PATH = "/StatusNotifierWatcher"
    ITEM_PATH = "/StatusNotifierItem"

    def _tip(state, sec, transposing=False, held=None):
        # The middle-click is invisible otherwise, so the tooltip is the only
        # place it can be discovered.
        if held == "held" and state != "down":
            return ("Window placement: apps are WAITING FOR THE NETWORK, "
                    "click to start them now")
        if held == "blocked" and state != "down":
            return ("Window placement: an account's apps COULD NOT START "
                    "(its session was not ready; `usher doctor` says why), "
                    "click to ask again")
        if held == "early" and state != "down":
            return ("Window placement: an account's apps STARTED BEFORE ITS "
                    "SESSION WAS READY (`usher doctor` names any to "
                    "restart), click to ask again and clear this")
        if held == "waiting" and state != "down":
            return ("Window placement: an account is WAITING FOR ITS "
                    "SESSION; its apps start, and are placed, once it is "
                    "ready")
        kick = "; middle-click to transpose"
        if transposing:
            kick = " (just transposed)" + kick
        if state == "place":
            return (f"Window placement: PLACE ({sec}s to settled)"
                    f", click to settle now{kick}")
        if state == "settled":
            return f"Window placement: SETTLED, click to kick place{kick}"
        return "usher not running"

    def _sig(state, arc, transposing=False, phase=0, held=None):
        # Redraw signature: state + a coarse arc bucket, so the depleting ring
        # advances (~24 steps over the window) without a redraw every second.
        # The transpose and its STEP are in it so the walk arrives, moves and
        # leaves on its own edges rather than waiting for the ring to move,
        # which in `settled` never does.
        return (state, round(arc * 24), transposing,
                phase if transposing else 0, held)

    class Indicator(ServiceInterface):
        def __init__(self):
            super().__init__("org.kde.StatusNotifierItem")
            (self._state, self._arc, self._sec,
             self._tp) = read_status()
            self._held = read_held()
            ph = transpose_phase(time.time())
            self._key = _sig(self._state, self._arc, self._tp, ph,
                             self._held)
            self._pixmap = icon_pixmap(self._state, self._arc,
                                       transposing=self._tp, phase=ph,
                                       held=self._held)

        def refresh(self):
            state, arc, sec, tp = read_status()
            held = read_held()
            self._sec = sec
            ph = transpose_phase(time.time())
            key = _sig(state, arc, tp, ph, held)
            if key != self._key:
                self._state, self._arc, self._key = state, arc, key
                self._tp, self._held = tp, held
                self._pixmap = icon_pixmap(state, arc, transposing=tp,
                                           phase=ph, held=held)
                self.NewIcon()

        @dbus_property(access=PropertyAccess.READ)
        def Category(self) -> "s":
            return "ApplicationStatus"

        @dbus_property(access=PropertyAccess.READ)
        def Id(self) -> "s":
            return "usher-indicator"

        @dbus_property(access=PropertyAccess.READ)
        def Title(self) -> "s":
            return "window placement"

        @dbus_property(access=PropertyAccess.READ)
        def Status(self) -> "s":
            return "Active"

        @dbus_property(access=PropertyAccess.READ)
        def IconName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def IconPixmap(self) -> "a(iiay)":
            return self._pixmap

        @dbus_property(access=PropertyAccess.READ)
        def OverlayIconName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def AttentionIconName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def AttentionIconPixmap(self) -> "a(iiay)":
            return self._pixmap

        @dbus_property(access=PropertyAccess.READ)
        def ToolTip(self) -> "(sa(iiay)ss)":
            return ["", [], "window placement",
                    _tip(self._state, self._sec, self._tp, self._held)]

        @dbus_property(access=PropertyAccess.READ)
        def ItemIsMenu(self) -> "b":
            return False

        @method()
        def Activate(self, x: "i", y: "i"):
            asyncio.get_event_loop().create_task(self._toggle())

        @method()
        def SecondaryActivate(self, x: "i", y: "i"):
            # MIDDLE-CLICK: ask for a transpose. Deliberately NOT the left
            # click, which flips a MODE: a transpose is an action on the
            # windows that exist and is not a place to be, so cycling through
            # it to get back would be wrong.
            #
            # AND IT PAINTS NOTHING OPTIMISTICALLY. The transpose comes from
            # the daemon's own `transposed_at`, so a kick nothing heard shows
            # nothing: usher's mode verbs once printed success with no daemon
            # listening, and latching on our own click would reinvent exactly
            # that. With no daemon the status goes stale and this reads `down`.
            asyncio.get_event_loop().create_task(self._kick())

        @method()
        def Scroll(self, delta: "i", orientation: "s"):
            pass

        async def _kick(self):
            try:
                p = await asyncio.create_subprocess_exec(
                    USHER, "transpose",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE)
                _, err = await p.communicate()
                if p.returncode:
                    print("usher-indicator: transpose refused: "
                          + err.decode().strip(), flush=True)
            except Exception as e:
                print(f"usher-indicator: transpose failed: {e}", flush=True)

        async def _toggle(self):
            try:
                p = await asyncio.create_subprocess_exec(
                    USHER, "toggle",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                await p.communicate()
            except OSError as e:
                print(f"usher-indicator: toggle failed: {e}", flush=True)
            self.refresh()

        @signal()
        def NewIcon(self):
            pass

    async def watch(item):
        while True:
            item.refresh()
            await asyncio.sleep(next_look(item._tp, time.time()))

    async def go():
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
        item = Indicator()
        bus.export(ITEM_PATH, item)
        name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        await bus.request_name(name)

        async def register():
            try:
                intro = await bus.introspect(WATCHER, WATCHER_PATH)
                obj = bus.get_proxy_object(WATCHER, WATCHER_PATH, intro)
                w = obj.get_interface(WATCHER)
                await w.call_register_status_notifier_item(name)
                print(f"usher-indicator: registered {name}", flush=True)
            except Exception as e:
                msg = f"usher-indicator: register failed: {e}"
                print(msg, flush=True)

        # (Re)register whenever the tray watcher (waybar) appears, so a
        # `wb restart` or a late-starting bar never leaves us invisible.
        di = await bus.introspect("org.freedesktop.DBus",
                                  "/org/freedesktop/DBus")
        dobj = bus.get_proxy_object("org.freedesktop.DBus",
                                    "/org/freedesktop/DBus", di)
        dbus = dobj.get_interface("org.freedesktop.DBus")

        def on_owner(n, old, new):
            if n == WATCHER and new:
                asyncio.get_event_loop().create_task(register())
        dbus.on_name_owner_changed(on_owner)

        try:
            owner = await dbus.call_get_name_owner(WATCHER)
        except Exception:
            owner = ""
        if owner:
            await register()
        else:
            print("usher-indicator: waiting for the tray watcher",
                  flush=True)
        asyncio.create_task(watch(item))
        await asyncio.get_event_loop().create_future()

    return go()


if __name__ == "__main__":
    main()
