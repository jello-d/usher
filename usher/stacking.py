"""Stacking order (z-order): read it from the compositor, and put it back.

AN OPTIONAL FACILITY, and the only module that knows it exists. Stock wayfire
can raise a window (wm-actions/bring-to-front) but cannot REPORT the order,
so this needs wayfire-mods' `stacking` plugin. Without that plugin every call
here raises Absent, and the caller says once that it is doing without: usher
then behaves exactly as it did before this module, which is the point of
keeping it apart. A LEAF: it imports nothing from the rest of the package.

WHAT IT IS FOR. A display change re-places windows one at a time, and each
move lands its window on top, so the stack comes out in sweep order (wayfire
itself would keep the order, but preserve-output parks the leaving panel's
windows and usher's sweep is what moves them). The daemon keeps the last
order it read while settled, freezes it when a change begins, and asks for it
back ONCE after the sweep (stacking/set rewrites each layer's child list
once, however many ids; a raise per placement would cost a scene rebuild
each).

WHY NOT FOCUS. Focus recency is no proxy: with focus-follows-mouse it says
where the pointer wandered, not what is on top.

THE PROTOCOL (wayfire-mods, agreed 2026-12-22):

    stacking/get {}  -> {"wsets": [{"index": N, "output-id": M|null,
                                    "output": "eDP-1"|null,
                                    "views": [ids BOTTOM to top]}]}
    stacking/set {"views": [ids bottom to top]}
                     -> {"set": n, "skipped": [ids], "layers": k}

Every workspace set is listed, parked ones too (an undock holds the leaving
panel's windows in a wset with no output). Toplevel roots only. `set` takes a
PARTIAL list: the listed views take the slots the listed views held, in the
given order, and everything unlisted stays put. It never touches focus.

EDGE-TRIGGERED where the plugin can (wayfire-mods, 2026-12-23): an ipc-rules
custom event, one per workspace set whose order changed (a raise, a map or
unmap, a move between sets), carrying that set's entry exactly as `get` does:

    {"event": "stacking-changed#", "index": N, "output-id": M|null,
     "output": name|null, "views": [ids bottom to top]}

A set that vanished is sent once with views [] and output null. A plugin that
sends the event says so in `get` ("events": ["stacking-changed#"]); one that
does not is read by polling. NEVER A TOP-LEVEL "event" KEY IN A REPLY:
pywayfire files any message carrying one as an event and goes on waiting, so
the first build that said it that way timed out on every `get` (live,
2026-12-23). ipc-rules accepts any `#` name in a watch list,
so subscribing is harmless when no plugin is there to send it.
"""

GET = "stacking/get"
SET = "stacking/set"
EVENT = "stacking-changed#"


class Absent(Exception):
    """The compositor has no stacking facility (the plugin is not loaded)."""


def is_absent(e):
    """True when `e` says the method does not exist. PURE. pywayfire turns
    wayfire's "No such method found!" into its own sentence naming the
    method ("Method stacking/get is not available. ..."), so both are read;
    any other error is a real failure and is not this."""
    m = str(e)
    return "No such method found" in m or (
        "is not available" in m and "stacking/" in m)


def _call(sock, method, data):
    if sock is None:
        raise Absent("no compositor connection")
    try:
        return sock.send_json({"method": method, "data": data})
    except Exception as e:                                 # noqa: BLE001
        if is_absent(e):
            # pywayfire's first sentence, without its read-error prefix
            m = str(e).split(".")[0]
            raise Absent(m.split("message: ", 1)[-1]) from None
        raise


def _ids(seq):
    """The integer ids in `seq`, in order, each once. A bool is not an id."""
    out, seen = [], set()
    for v in seq if isinstance(seq, list) else ():
        if isinstance(v, int) and not isinstance(v, bool) and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _entry(w):
    """One set's entry, {"index", "output", "views"}, or None when `w` is
    not one. The index is the set's identity; a set without one cannot be
    matched by a later event, so it is not an entry."""
    if not isinstance(w, dict):
        return None
    i, name = w.get("index"), w.get("output")
    if not isinstance(i, int) or isinstance(i, bool):
        return None
    return {"index": i, "output": name if isinstance(name, str) else None,
            "views": _ids(w.get("views"))}


def parse_get(reply):
    """A stacking/get reply as [{"index", "output": name|None, "views":
    [ids]}], bottom to top within each set. PURE. A malformed set is dropped
    and a reply that is not the shape at all raises ValueError, so a caller
    never takes another request's answer for an empty desk."""
    ws = reply.get("wsets") if isinstance(reply, dict) else None
    if not isinstance(ws, list):
        raise ValueError(f"not a stacking reply: {str(reply)[:80]}")
    return [e for e in map(_entry, ws) if e is not None]


def sends_events(reply):
    """True when the plugin that answered `get` also sends EVENT. PURE."""
    ev = reply.get("events") if isinstance(reply, dict) else None
    return isinstance(ev, list) and EVENT in ev


def read(sock):
    """The compositor's stacking order now, as (parse_get's list, whether
    it is also sent as events). Raises Absent without the facility,
    ValueError on a reply of the wrong shape, and whatever the socket raises
    otherwise."""
    r = _call(sock, GET, {})
    return parse_get(r), sends_events(r)


def parse_event(msg):
    """An EVENT message as one set's entry, or None when it is not one.
    PURE."""
    if not isinstance(msg, dict) or msg.get("event") != EVENT:
        return None
    return _entry(msg)


def merge(wsets, entry):
    """`wsets` with one set's new entry applied, as a new list. PURE. The
    set of the same index is replaced where it stands (the list's order is
    the block order restore_list keeps), a new one is added at the end, and
    a vanished one (no views, no output) is dropped."""
    gone = not entry["views"] and entry["output"] is None
    out, seen = [], False
    for w in wsets or ():
        if w.get("index") == entry["index"]:
            seen = True
            if not gone:
                out.append(entry)
        else:
            out.append(w)
    if not seen and not gone:
        out.append(entry)
    return out


def restore_list(wsets, top_view=None):
    """One bottom-to-top list of every view in `wsets`, for stacking/set.
    PURE.

    WITHIN A SET the order is the set's own. BETWEEN SETS there is none to
    keep (they were on different panels, which never overlap), and that only
    matters when an undock collapses several onto one panel: then each set
    stays a block, in the order the compositor listed them, and the block
    holding `top_view` (where focus was when the change began) goes on top.
    A view listed twice keeps its first place."""
    blocks = [list(w.get("views") or ()) for w in wsets or ()]
    top = [b for b in blocks if top_view is not None and top_view in b]
    rest = [b for b in blocks if not (top_view is not None
                                      and top_view in b)]
    return _ids([v for b in rest + top for v in b])


def ranks(wsets):
    """{view id: place in its set}, 0 the bottom and 1 the top, so places
    in sets of different sizes compare. PURE."""
    out = {}
    for w in wsets:
        vs = w["views"]
        for i, v in enumerate(vs):
            out[v] = round(i / (len(vs) - 1), 4) if len(vs) > 1 else 0.5
    return out


def login_order(saved, live):
    """The live windows in their SAVED order, bottom to top, for one set
    call at login. PURE.

    `saved` is [(key, place)] from the snapshot taken before the login,
    `live` [(view id, key, live place)]. Matched by key; windows that share
    a key (twins an identity cannot tell apart) are paired in order, so
    they keep their order among themselves and the group takes its saved
    places. A live window with no saved place is left out, which the set
    leaves where it is."""
    want = {}
    for k, place in saved:
        want.setdefault(k, []).append(place)
    have = {}
    for vid, k, place in live:
        have.setdefault(k, []).append((place, vid))
    pairs = []
    for k, places in want.items():
        for s, (r, vid) in zip(sorted(places), sorted(have.get(k, []))):
            pairs.append((s, r, vid))
    return [vid for _s, _r, vid in sorted(pairs)]


def apply(sock, views):
    """Ask for `views` (bottom to top) to be stacked in that order. Returns
    (set, skipped, layers). Raises Absent without the facility and
    ValueError on a reply of the wrong shape."""
    r = _call(sock, SET, {"views": _ids(views)})
    if not isinstance(r, dict) or not isinstance(r.get("set"), int):
        raise ValueError(f"not a stacking/set reply: {str(r)[:80]}")
    skipped = r.get("skipped")
    layers = r.get("layers")
    return (r["set"], len(skipped) if isinstance(skipped, list) else 0,
            layers if isinstance(layers, int) else 0)


def describe(wsets):
    """`N window(s) over K set(s)`, for a log line or doctor. PURE."""
    n = sum(len(w.get("views") or ()) for w in wsets or ())
    return f"{n} window(s) over {len(wsets or ())} set(s)"
