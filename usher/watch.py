"""The daemon: the supervisor, and the worker it keeps alive.

`usher-mgr watch` runs both halves. Supervisor holds the single-instance
lock, spawns the worker and respawns it with backoff; Watcher IS the worker,
placing each window onto its known spot as it appears and recording the layout
into the knowledge base as it changes.

This is the only part of usher that runs continuously, and it is a LEAF: it
uses the engine and nothing in the engine uses it. cli enters both.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

# THE ENGINE NAMES THIS MODULE USES, listed rather than star-imported, so the
# daemon's whole dependency on the engine is one readable block.
#
# Three engine globals are REBOUND at runtime: EXCLUDE_RULES/EXCLUDE_ERRORS by
# reload_exclude, ANCHOR_RULES/ANCHOR_ERRORS by reload_anchor, _PLUGINS by
# reload_plugins, and importing one of those BY VALUE here would freeze
# whatever it held at import time and then go silently stale on the next reload.
# So the one this module reads is reached through the MODULE instead
# (engine.EXCLUDE_ERRORS). Everything imported by name below is a constant or a
# function, which a rebind never touches.
from . import chrome, engine, ready, stacking
from .engine import (PLACE_CAP, ARM_FILE, CAPTURE_FILE, EXCLUDE_FILE,
                     FORGET_FILE, UNDO_FILE,
                     IDLE_SETTLE,
                     INCLUDE_FILE, INVERT_STORE, LAUNCHED, REDISPLAY_FILE,
                     SWEEP_FILE,
                     SKIP_TITLE,
                     START_FLOOR, STATE, STATUS_FILE, _signal_watcher,
                     acquire_singleton, app_of, apply_fullscreen,
                     apply_invert, connect, do_capture, identity, is_anchored,
                     is_desync_error,
                     entry_output, is_transient, kb_for_profile, kkey,
                     learn, live_holder,
                     load_knowledge, logline, persist, place, placement_landed,
                     plugins_sig,
                     reload_anchor, reload_exclude, reload_plugins,
                     runtime_dir,
                     rekey_chrome, save_knowledge, snapshot,
                     store_mtime, take_mode, target_geometry, unidentified)


# Layout-significant events: re-snapshot AND roll the history/milestone ring.
LAYOUT_TRIGGERS = {
    "view-geometry-changed", "view-workspace-changed", "view-tiled",
    "view-set-output", "view-wset-changed", "view-mapped", "view-unmapped",
    "view-fullscreen", "view-sticky", "output-added", "output-removed",
    "wset-workspace-changed",
}

# A MONITOR ARRIVING OR LEAVING, which is a different kind of event from
# anything a view does: every slot on the affected output is about to become
# unanswerable and every window on it is about to be moved by somebody else.
OUTPUT_EVENTS = {"output-added", "output-removed"}
# A title/app-id change (a tab switch) also feeds the knowledge base (it adds
# a title to the window's group) but must NOT roll history, or the ring
# floods with tab-flips. So the knowledge trigger set is broader than layout.
KNOWLEDGE_TRIGGERS = LAYOUT_TRIGGERS | {
    "view-title-changed", "view-app-id-changed"}
# THE USER PLACING A WINDOW, which is what a PIN records (engine.pin_record).
# The compositor announces its interactive `move` and `resize` plugins when
# they start and stop, and a geometry change on the FOCUSED window while one
# is active is that window being dragged or resized. `grid` announces
# nothing, but a snap fires `view-tiled` on the window. Other plugins are
# deliberately absent: switching workspaces activates `vswitch` and shifts
# every window's coordinates at once, which is nobody placing anything.
USER_PLACE_PLUGINS = {"move", "resize"}
PIN_EVENTS = {"plugin-activation-state-changed", "view-focused"}
# Events that mean "a window appeared or renamed": try to place it.
PLACE_EVENTS = {"view-mapped", "view-title-changed", "view-app-id-changed"}
DEBOUNCE = 2.0        # seconds of quiet before a capture is written
PLACE_GRACE = 120.0   # place a window only within this long of it appearing,
#                       then it is "settled" and left alone (a window you moved
#                       is never yanked back). Generous because on login Chrome
#                       opens every window and only sets each title once its
#                       content loads, and under CPU/network spikes that whole
#                       storm can take a minute or two.
TITLE_QUIET = 1.5    # BROWSER windows: seconds the title must be QUIET before
#                       we place. A browser churns its title through a session-
#                       restore as tabs load, and reconfiguring it mid-restore
# can make it DROP the window, since a heavy tab-group window
#                       was lost exactly this way. A PLACE_EVENT only re-arms
#                       the timer; the move waits for the churn to stop. Well
#                       under PLACE_GRACE.
TITLE_QUIET_FAST = 0.15  # everything else: the title is already stable at map
#                           and nothing restores tabs, so place almost at once
#                           (one placer tick). No reason to make normal apps sit
#                           out the browser's title churn, the
#                           common case.

# WHEN TO READ A PLACEMENT BACK, one delay per attempt, so the length of this
# tuple is how many times a window may be re-placed per map.
#
# A BACKOFF RATHER THAN A FIXED INTERVAL, because the thing being raced is an
# app finishing its own startup, and that takes as long as it takes: wayfire's
# cascade placer assigns the losing position when the client's first real
# commit arrives, which on a relaunched calibre was about four seconds after
# the map. Three tries spanning 5.1s cover that without a window being dragged
# around for the whole 120s grace. The first delay must also be long enough
# for the compositor to have APPLIED the request we are checking, or every
# placement reads as failed; 0.6s against a measured sub-second apply.
PLACE_VERIFY = (0.6, 1.5, 3.0)
# AND LATE LOOKS at a placement that landed: a Chrome window moved to
# another monitor takes the size it is given and then PUTS BACK the size it
# had before, about four to six seconds later, past every read-back above
# (dragonfly 2026-11-13: right at 14:47:59, back to its docked size at
# 14:48:03, twice in one undock). For PLACE_LATE seconds after it landed
# the size is looked at every LATE_EVERY: these follow a desk change or a
# login, which are rare, so settling fast is worth the queries (the user,
# 2026-11-13). The geometry event (SIZE_SETTLE) is usually faster still.
PLACE_LATE = 10.0
LATE_EVERY = 1.0
# AND THE WINDOW EXTENDS ITSELF WHILE THE WINDOW IS BUSY, the way place mode
# does (START_FLOOR, IDLE_SETTLE, PLACE_CAP): PLACE_LATE is only the floor,
# any size change pushes the end out to LATE_QUIET after it, and LATE_CAP
# bounds it whatever happens (the user, 2026-11-13).
LATE_QUIET = 5.0
LATE_CAP = 60.0
# THE LATE WATCH'S OWN BUDGET of corrections, separate from the placement
# retries (PLACE_VERIFY): Chrome put a size back twice in one undock, the
# first correction and a position miss spent the shared budget, and the
# second put-back stood (dragonfly 2026-11-13 19:52).
LATE_FIXES = 3
# THE PUT-BACK GUARD: after a re-place, an app may restore the size it had
# on the desk it left MINUTES later, long past every watch above. Measured
# on dragonfly 2026-11-13 20:44: a Chrome window landed at its laptop width
# and about two minutes later went back to its exact docked width, which
# the capture then learned. Until the next desk change, a resize that lands
# within SIZE_MATCH of the window's size before the re-place is taken as the
# app's and corrected, at most GUARD_FIXES times per window.
#
# A HEURISTIC, so it is ISOLATED AND LOUD (the user, 2026-11-14): `0` turns
# the correction off and every match is still logged, with when the window
# was placed, when it settled, how long after each it happened, and the
# signals that might explain it (focus), so how often it happens and what
# else it correlates with can be read off watch.log.
PUTBACK_GUARD = os.environ.get("USHER_PUTBACK_GUARD", "1") != "0"
GUARD_FIXES = 3
# HOW LONG LEARNING WAITS after re-placing everything (a desk change, a map
# edit, an undo): past every read-back, the late look included, or the
# capture records a size an app has just put back.
LEARN_HOLD = sum(PLACE_VERIFY) + PLACE_LATE + 1.0
# THE LATE LOOK IS BROUGHT FORWARD by the put-back itself: the compositor
# reports the app's resize as a geometry event, so a window with a late look
# pending whose size changes away from the one it was given is looked at
# this soon, not at PLACE_LATE. Long enough for a burst of configures.
SIZE_SETTLE = 0.3
# A SWEEP THAT CANNOT LIST THE WINDOWS retries this many times, this far
# apart: mid-undock a listing raised on a half-removed view, and one try
# re-placed nothing (dragonfly 2026-11-13 17:14:42).
SWEEP_LIST_TRIES = 6
SWEEP_LIST_PAUSE = 0.5
# The visibility guarantee (Watcher._ensure_visible): how often it looks,
# and how many times one window is rescued before usher says so and stops.
VISIBLE_EVERY = 5.0
RESCUE_TRIES = 3

# HOW MANY TIMES A FAILED CHROME RE-KEY IS RETRIED before its session
# signature is adopted anyway. The measured failure is a session file
# vanishing between being listed and being read, which is a race and so
# needs one more look rather than persistence; the bound is what stops a
# deterministic failure from re-reading those files every second for ever.
REKEY_TRIES = 2


# HOW LONG AN OUTPUT CHANGE SUPPRESSES LEARNING.
#
# A dock coming out makes the compositor move every window that was on the
# vanished monitor, and the capture loop runs every SECOND, so with no hold
# the collapse is simply what gets learned. Measured in a nested rehearsal:
# wayfire remaps each position proportionally into the surviving output
# (140/1080 becomes 248.9/1920) and keeps the absolute workspace, so the
# result is plausible, wrong, and indistinguishable from the human having
# rearranged everything.
#
# TWO SIGNALS, EACH FOR WHAT IT KNOWS. The compositor's own output-added /
# output-removed events are instant and say THAT the displays changed; hwdp's
# hook says WHAT the new profile is, and arrives later because it runs after
# kanshi has applied the new arrangement. So the compositor event starts this
# hold and the hook does the placement, which is the same reason usher's hook
# is numbered 40 and runs last.
#
# BOUNDED, because what ENDS a transition properly is that hook arriving, and
# a hook that never comes (a box with no hwdp) must not suppress learning for
# the rest of the session. It cannot be tiny either: a re-place issued at the
# end of a transition still needs its PLACE_VERIFY read-backs to land before
# anything it did is believed. A tunable because the honest value depends on
# one real dock's kanshi-plus-hook latency, which no amount of rehearsal here
# can tell us.
# DEFINED IN engine, which the no-daemon path of `display-changed` bounds
# its grid wait by too (hwdp U12); one value, read once.
DOCK_HOLD = engine.DOCK_HOLD
# FOCUS IS GIVEN BACK ONCE, at the END of a display-change re-place (hwdp
# U8): moving windows refocuses them (six times in one measured undock,
# dragonfly 2026-12-10), so the window the person was on is focused again
# as soon as the re-place has issued its placements, not per window (U9).
# Bounded: past this many seconds after the re-place it is done whatever is
# pending, and for this long after it our own cross-output moves keep it.
FOCUS_BACK_CAP = 30.0
# STACKING (z-order), when the compositor can report it (usher/stacking.py).
# A plugin that sends stacking events is read in full only this often, as a
# safety net for a missed event; one that does not is read every capture
# tick. Without the facility it is asked again this often too, so a plugin
# loaded later is found. Each change of answer is logged once.
STACK_RETRY = 60.0
# An account's resume that waited at least this long for its session arms
# place mode when the wait ends (Watcher._source_resumed).
READY_ARMS_AFTER = 1.0
STACK_SAFETY = 60.0
# While a display change is in force the capture loop looks for hwdp's
# request (and the grid a waiting re-place needs) this often, not once a
# second (_nap).
NAP_STEP = 0.1
# How long a desk change waits for hwdp's answers it asked for in parallel
# (_adopt_profile). Above the slowest one's own subprocess timeout (5s).
ADOPT_ASK_WAIT = 6.0
# How long the outputs' sizes must hold before a surface map that changed
# is read as an edit rather than as a monitor still being laid out.
SURFACE_SETTLE = 3.0
# How long after an output was last seen powered off (DPMS) a changed
# surface map is still not judged: hwdp may answer from just before the
# wake, and that answer must not read as an edit.
POWER_SETTLE = 3.0
# How often a network hold asks NetworkManager whether the network is full.
# One bounded subprocess per tick, and only while something is held.
NET_POLL = 2.0


# THE WORKER RESPAWN BOUNDS. Named because they govern how the daemon
# recovers from a crash, which is a thing a reader needs to reason about and
# nobody gets to choose: a worker dying in a loop is the case these decide,
# and the cap is what keeps a persistently broken one from spinning.
RESPAWN_BACKOFF_MIN = 2    # first retry, and what a healthy run resets to
RESPAWN_BACKOFF_MAX = 30   # so a worker that cannot start is retried twice a
#                            minute rather than as fast as it can fail
WORKER_HEALTHY_S = 60      # ran at least this long -> it was working, so the
#                            next crash starts the backoff over


def is_browser(app):
    # Chrome/Chromium/Firefox: restore-heavy, title-churning clients that can
    # drop a window if it is moved mid-restore. ONLY these wait TITLE_QUIET;
    # the (chrome-<ext>-Profile_N) app-mode ids match too, via the substring.
    a = (app or "").lower()
    return ("chrom" in a) or ("firefox" in a)


# Consecutive failing captures before the worker exits for a clean supervisor
# respawn. capture_loop reconnects on every error, so a transient stall self-
# heals far below this; only a genuinely wedged compositor sustains a streak
# this long, where a full respawn (fresh sockets + connect() retry) is the
# correct recovery, not limping on a dead thread.
CAPTURE_FAIL_LIMIT = 15


def subscribe(sock, events, connect_one=None):
    """Subscribe to as many of `events` as this compositor HAS. Returns the
    ones it accepted.

    A MISSING EVENT IS A CAPABILITY GAP, NOT A FATAL ERROR, and before this it
    was fatal: wayfire refuses the whole call on the first name it does not
    know, the worker died rc 1, and `_respawn_forever` then did exactly what
    it is written to do, settling at one dead worker every 30s FOREVER with
    `rc 1` and no cause in the log. Reported by tackup (T8) from the distro's
    wayfire 0.10.0, which has no `output-added`; reachable on a CURRENT box
    with any name the compositor has retired or renamed.

    THE FALLBACK NEEDS NO ERROR PARSING, which is what makes it safe to keep.
    Measured on wayfire 0.11.0: a REJECTED `watch` leaves the connection
    USABLE (the same socket accepted a good list straight afterwards), so the
    retry happens on the socket we already have, and wayfire's wording is
    never read. tackup rightly warned off parsing it: the release that renames
    an event is exactly the one that rewords the error.

    AND ONE CONNECTION WATCHES ONCE. A second `watch` on a subscribed socket
    is refused outright (`Client is already watching events!`), so the probe
    cannot share this socket and per-event subscribing is not available at
    all. Each name is tried on a THROWAWAY connection, which costs 14 connects
    ONLY on the failure path: a healthy box makes exactly one call, as before.

    WHAT IS LOST IS NAMED, both in the log and to `doctor`, because a silently
    reduced daemon is the thing this repo keeps finding. Losing
    `output-added` costs dock DETECTION, which `_poll_outputs` and
    `_profile_drift` already cover, so the degradation is real rather than
    theoretical.
    """
    try:
        sock.watch(list(events))
        return list(events)
    except Exception as e:                                     # noqa: BLE001
        logline(f"event subscription refused ({e}); asking name by name")
    one = connect_one or connect
    ok, bad = [], []
    for ev in events:
        try:
            probe = one()
            probe.watch([ev])
            ok.append(ev)
        except Exception:                                      # noqa: BLE001
            bad.append(ev)
    if not ok:
        # Nothing at all: let the caller die rather than pretend to watch.
        raise RuntimeError(
            f"this compositor accepted none of {len(events)} events")
    logline(f"compositor has no {', '.join(bad)}: that capability is "
            f"DEGRADED, the daemon is not")
    sock.watch(ok)
    return ok


WORKER_ERR = "usher.worker-err"   # the worker's stderr, re-made per spawn
WORKER_ERR_LINES = 6              # how much of it reaches watch.log
WORKER_ERR_WIDTH = 200            # per line, so one long row cannot flood
LOOP_SHOUT_AT = 4                 # consecutive early deaths before saying so


def respawn_report(streak, shout_at=LOOP_SHOUT_AT):
    """What to put in the log after `streak` consecutive early worker deaths:
    one of "quiet", "detail", "shout".

    IT NEVER GIVES UP, which is where this parts company with the shape
    tackup suggested ("stop respawning and say so loudly"). The premise that
    N early deaths mean the next one will too is FALSE here, and this repo has
    the counter-example written down: the compositor IPC dropped five seconds
    into a session on manifold and the supervisor respawned correctly, which
    was that machinery working under load. A slow or storm-bound login
    produces exactly this streak and then recovers, so a supervisor that quit
    would turn a transient into a dead session, on the one path where the user
    is least able to see why.

    SO IT STOPS SHOUTING INSTEAD OF STOPPING WORKING. Up to `shout_at` the
    stderr tail is logged, because the first deaths are where the cause is;
    AT the threshold it says once that this looks deterministic; after that it
    goes quiet, which is the actual complaint (the same line twice a minute
    for the life of the session, indistinguishable from a transient).

    THE TAIL IS RATE-LIMITED BY THE SAME COUNTER, and it has to be: logging
    six lines of traceback on every respawn made the spam SEVEN TIMES worse
    than the bare `rc 1` tackup was complaining about. A fix that multiplies
    the thing it was asked to fix is worth catching before it ships.
    """
    if streak < shout_at:
        return "detail"
    return "shout" if streak == shout_at else "quiet"


def worker_error_tail(path, keep=WORKER_ERR_LINES, width=WORKER_ERR_WIDTH):
    """The last few lines a dead worker wrote to stderr, for watch.log.

    PURE OVER A PATH so the bounds are checkable without spawning anything,
    and BOUNDED BOTH WAYS because this runs on every respawn: a worker that
    crash-loops on a bad event subscription would otherwise write its
    traceback into watch.log every two seconds, which is the log turning into
    the problem. Six lines keeps the exception and its last frame, which is
    the part that names the cause.

    MISSING OR EMPTY IS SILENT, not an error: a worker told to stop exits
    cleanly and writes nothing, and that is the overwhelmingly common case.
    """
    try:
        with open(path, errors="replace") as f:
            lines = [ln.rstrip() for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return []
    return [ln[:width] for ln in lines[-keep:]]


class Supervisor:
    """Hold the single-instance lock, spawn a worker, and respawn it with
    backoff if it dies. The worker is this same script RE-EXEC'd (the `_worker`
    verb), not a fork, so it reloads its code from disk on every respawn
    (kill the worker to pick up an edit), and only the supervisor holds the
    lock (the worker no longer inherits the fd, so an orphan can never block a
    restart). If a watcher is ALREADY running, run() reloads it in place
    (SIGHUP re-exec, picking up a code edit and the armed mode) instead of
    exiting, so re-running watch/resume IS the reload. Two paths in one
    script, self-contained (contrast kanshi/kanshi-mgr).

    NEITHER PROCESS DETECTS SESSION END, deliberately: whatever owns the
    cgroup the autostart lands in reaps both when the session goes. That is
    the session scope today and will be the compositor's own unit once tackup
    makes it one, so the PROPERTY is what this relies on and not the owner.
    IT WANTS A CGROUP KILL AND NOT A MAIN-PROCESS ONE: under systemd's default
    `KillMode=control-group` the whole group goes, but a unit configured
    `KillMode=process` would leave this supervisor orphaned into a dead
    session, respawning a worker that can never connect, for ever."""

    def __init__(self, launch=True):
        self.launch = launch
        self.script = os.path.abspath(sys.argv[0])
        self.lock = None     # None until run(); an fd, or "unlocked"
        self.proc = None     # the live worker, for the signal handlers

    def run(self):
        self.lock = acquire_singleton()
        if self.lock is None:
            # ALREADY RUNNING -> signal it instead of starting a second one.
            # This is the SERVICE being idempotent, which the autostart relies
            # on: a second login must not produce two supervisors.
            #
            # IT IS NOT THE CLIENT'S RELOAD PATH, and `usher reload` borrowing
            # it was a real confusion: this function DAEMONISES when the lock
            # is free, so a command-line reload on a box with no daemon became
            # one, in the foreground, with the command shell's environment.
            # `engine.do_reload` signals and never runs anything.
            _signal_watcher(signal.SIGHUP, "reload", "reloaded")
            return
        if self.lock == "unlocked":
            logline("singleton lock unavailable; supervising unlocked")
        elif isinstance(self.lock, int):
            try:                # record our pid so a re-run/stop can signal us
                os.ftruncate(self.lock, 0)
                os.write(self.lock, f"{os.getpid()}\n".encode())
            except OSError:
                pass
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        signal.signal(signal.SIGHUP, self._reload)
        # A fresh supervisor (login or a re-run) starts un-launched: drop a
        # stale marker so this generation relaunches. (A reload is safe, because
        # the
        # open terminals are live, so launch_missing skips them.)
        try:
            os.makedirs(STATE, exist_ok=True)
            os.remove(LAUNCHED)
        except OSError:
            pass
        self._respawn_forever()

    def _stop(self, signum, _frame):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        logline(f"supervisor stopping (signal {signum})")
        os._exit(0)

    def _reload(self, signum, _frame):
        # Signal-handler context: the main loop is blocked in proc.wait(), so
        # do NOT call Popen.wait() here, because it re-enters the same lock and
        # deadlocks. Just SIGTERM the worker (it holds no lock and dies on its
        # own; execv abandons the wait anyway) and release the lock fd so the
        # re-exec'd self can re-acquire it.
        if self.proc:
            try:
                os.kill(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass
        if isinstance(self.lock, int):
            try:
                os.close(self.lock)
            except OSError:
                pass
        logline("reload (SIGHUP): re-exec supervisor")
        # Re-exec via the internal _super verb, NOT the original watch/resume
        # argv: a re-exec must supervise WITHOUT re-arming/clearing the adopt
        # flag, so a `usher-mgr resume` that triggered this reload is
        # honoured by the next worker instead of clobbered by a re-run of
        # arm_mode.
        keep = ["--no-launch"] if "--no-launch" in sys.argv[1:] else []
        os.execv(sys.executable,
                 [sys.executable, self.script, "_super"] + keep)

    def _respawn_forever(self):
        """Respawn the worker forever, with backoff."""
        base = [sys.executable, self.script, "_worker"]
        backoff = RESPAWN_BACKOFF_MIN
        # CONSECUTIVE deaths inside WORKER_HEALTHY_S. See respawn_report: this
        # decides how LOUD to be, never whether to carry on.
        streak = 0
        while True:
            # Relaunch missing mux terminals on the first worker that actually
            # REACHES launch_missing (which drops LAUNCHED), NOT merely the
            # first spawned. The first worker often dies to the compositor-
            # startup race before it can launch; welding launch to it lost the
            # relaunch entirely. While the marker is absent, every spawn keeps
            # launch on, so a crashed-early worker just hands the launch to its
            # successor. launch_missing is idempotent (it skips sessions a live
            # window already shows), so at worst a rare double-pass is
            # harmless.
            argv = base if (self.launch and not os.path.exists(LAUNCHED)) \
                else base + ["--no-launch"]
            errlog = os.path.join(runtime_dir(), WORKER_ERR)
            try:
                # STDERR TO A FILE WE READ ON EXIT, because the autostart's
                # stderr goes NOWHERE and watch.log is the one place a reader
                # looks. A worker that dies before it can log (a bad event
                # subscription, an import error, any traceback) otherwise
                # leaves `rc 1` with no cause: tackup lost a VM run to exactly
                # that, over a compositor with no `output-added` event, and
                # had to re-run `_worker` by hand in the session's environment
                # to see the traceback at all.
                #
                # A FILE AND NOT `subprocess.PIPE`: this loop calls `wait()`,
                # and a PIPE nobody drains deadlocks the moment a worker that
                # runs for weeks fills the buffer. A file never blocks, and a
                # fixed name in the runtime dir cannot accumulate.
                with open(errlog, "wb") as ef:
                    self.proc = subprocess.Popen(argv, stderr=ef)
            except OSError as e:
                logline(f"spawn failed: {e}; retry in {backoff}s")
                time.sleep(backoff)
                backoff = min(backoff * 2, RESPAWN_BACKOFF_MAX)
                continue
            started = time.time()
            try:
                rc = self.proc.wait()
            except Exception as e:
                logline(f"wait: {e}")
                rc = -1
            self.proc = None
            ran = int(time.time() - started)
            if ran >= WORKER_HEALTHY_S:
                backoff = RESPAWN_BACKOFF_MIN
                if streak >= LOOP_SHOUT_AT:
                    logline(f"worker is healthy again after {streak} early "
                            f"death(s)")
                streak = 0
            else:
                streak += 1
            say = respawn_report(streak)
            if say != "quiet":
                logline(f"worker exited (rc {rc}, ran {ran}s); "
                        f"respawn in {backoff}s")
                for line in worker_error_tail(errlog):
                    logline(f"  worker stderr: {line}")
            if say == "shout":
                logline(f"WORKER HAS DIED {streak} TIMES IN A ROW inside "
                        f"{WORKER_HEALTHY_S:.0f}s: this looks deterministic "
                        f"rather than transient. Still respawning every "
                        f"{RESPAWN_BACKOFF_MAX}s, and going QUIET about it "
                        f"from here. The cause is in the stderr above.")
            time.sleep(backoff)
            backoff = min(backoff * 2, RESPAWN_BACKOFF_MAX)


def do_watch(launch=True):
    """Start supervising, or reload the supervisor already running."""
    Supervisor(launch).run()


def _slot_peer(v, src):
    """A live view as engine.slot_hints wants it: (vid, app, src, ident,
    size), the size being the one the compositor reports NOW, which for a
    window that has just mapped is the size its app restored."""
    g = v.get("geometry") or {}
    size = (g.get("width"), g.get("height")) if g.get("width") else None
    return (v.get("id"), app_of(v), src, identity(v) or "", size)


class Watcher:
    """The daemon proper: place windows to their known spot as they appear
    (react), and continuously record the layout into the knowledge base
    (capture). Runs as a child of do_watch's supervisor; an uncaught crash
    here is caught there and the worker respawned. On startup, unless launch
    is False, it also relaunches personal mux terminals that have no window.
    Placement and capture each get their own IPC socket so neither blocks the
    events.

    WHY A CLASS. Three threads share one pile of mutable placement state:
    what is already placed, what is pending a settle, each window's grace
    deadline, the place-mode clock, the knowledge base. That sharing is
    inherent to the design, so the state is `self` rather than a pile of
    captured locals no method could be extracted from.

    If a `usher-mgr resume` armed the adopt flag, the FIRST worker to reach
    init consumes it and LEARNS the current hand-arranged layout as the
    baseline instead of restoring the remembered one, for use after killing
    session and fixing windows by hand, so it does not undo the good state.
    Then it watches normally; respawns (flag gone) restore as usual."""

    def __init__(self, launch=True):
        os.makedirs(STATE, exist_ok=True)
        self.launch = launch
        self.mode = None
        self.login_stack = False
        # THE STORE AND THE PROFILE IT CAME FROM, as one pair. save_knowledge
        # takes the profile because resolving it per write bound the in-memory
        # store to one desk and the file it landed in to another, so a single
        # capture after a display change overwrote the other desk's store.
        self.kb, self.kb_profile = kb_for_profile()
        engine.publish_desk_clock(self.kb_profile)
        # The live grid _poll_surfaces last saw, per output, or None.
        self.surface_grid = None
        # WHEN THE DISPLAY TRANSITION ENDS. Nothing is learned before then:
        # see DOCK_HOLD.
        self.transition_until = 0.0
        # WHEN A DISPLAY CHANGE'S HOLD ENDS IF NO RE-PLACE COMES FIRST, or 0.
        # The part of a transition BEFORE its sweep, which the tray shows as
        # transposing (see _fixing_until); the sweep clears it.
        self.changing_until = 0.0
        # A RE-PLACE WAITING FOR THE GRID hwdp declared (see
        # _adopt_profile): {vids, want, until, was, prof, why}, or None.
        self.sweep_wait = None
        # WHEN THE LAST PERIODIC SNAPSHOT LOOK WAS (see _poll_files).
        self.snap_at = 0.0
        # WINDOWS OWED ONE PLACEMENT BECAUSE THE DISPLAYS CHANGED under them.
        # Distinct from late_ok: see _adopt_profile.
        self.redisplay_ok = set()
        # When the live profile started disagreeing with the loaded store, or
        # 0.0 when they agree. See _profile_drift.
        self.profile_drift_at = 0.0
        self.lock = threading.Lock()
        # dirty: knowledge needs a capture. layout: roll history too (not on a
        # tab-flip).
        self.st = {"dirty": True, "layout": True, "last": time.time(),
                   "armed_at": time.time(),  # place clock (reset by kick)
                   "last_map": time.time()}  # last new toplevel map, which
        #                                      feeds IDLE_SETTLE
        self.placed = set()
        # WHICH LIVE WINDOW HOLDS EACH SLOT: store key -> vid. A slot holds
        # ONE window at a time, the same rule match() has always had (it POPS
        # the entry it used). Without it, N windows sharing a key are all
        # seated at the identical geometry and stack perfectly, which with no
        # taskbar is invisible. Worst for an app_id-keyed app, where
        # kkey(app, "") matches EVERY window of that app whatever its title.
        self.slot_held = {}
        # WHICH KEY EACH LIVE WINDOW WAS LAST LEARNED UNDER on the loaded
        # desk (vid -> store key, filled by learn), and that same map for the
        # desk we LEFT at the last desk change, with its profile. A window
        # whose identity it shares with siblings (two shells in one
        # directory) has an indexed key of its own on that desk, and only
        # this says which: other_profile_entries sees slot 0 of the family
        # for every member.
        self.learned = {}
        self.left_keys, self.left_from = {}, None
        # WHAT THE CURRENT SWEEP HAS PLACED, (output, cell) -> [{"rect":
        # (x, y, w, h), "vid": the window if it was SEEDED, so a later seed
        # may move it (lay_out_seed), else None, "e": what it was placed
        # from}], so a SEED goes beside them rather than on top.
        # Cleared by each sweep: outside one, nothing is being laid out.
        self.sweep_rects = {}
        # WHAT THE SURFACE MAP SAID at the last look, and for which desk:
        # an edit to the map is acted on like a desk change (_poll_surfaces)
        self.surface_sig, self.surface_sig_for = None, None
        # the outputs' sizes as _poll_surfaces last saw them, and since when;
        # a map is only judged once they have held (SURFACE_SETTLE).
        self.surface_geo, self.surface_geo_at = None, 0.0
        self.surface_fresh_owed = False
        # when an output was last seen powered off, and whether the dark
        # hold has been said (_surface_dark)
        self.dark_seen_at, self.dark_said = 0.0, None
        self.power_why_said = None
        # pins not yet followed to a map edited while no worker was up
        self.start_follow_due = True
        # (vid, slot key) pairs we have already SAID were refused, so the
        # standing condition is reported once per window instead of on every
        # rename. Discarded with the rest of a view's state on unmap.
        self.slot_said = set()
        # VIEWS WE HAVE ALREADY SAID ARE OFF THIS DESK'S GRID. Its own set
        # rather than slot_said's, because that one keys on the slot a rival
        # window holds and this is a property of the desk; one set would make
        # either message suppress the other.
        self.cell_said = set()
        # The visibility guarantee: when it next runs, and how often each
        # window has been rescued (bounded, so a window something keeps
        # pushing off-screen cannot become a placement loop).
        self.visible_due = 0.0
        self.rescued = {}
        self.unseen = set()   # vids invisible on the last pass (see above)
        # The unique-size pass: each window's size on the last pass (only a
        # size that has HELD is nudged) and the (vid, size) pairs already
        # nudged from, so an app refusing a size is asked once.
        self.size_prev = {}
        self.size_tried = set()
        # THE RESIZE-AND-WATCH in flight (_probe_chrome_frame), and every
        # view it has resized: one probe per window, ever
        self.frame_probe = None
        self.probe_tried = set()
        # THE USER'S OWN PLACEMENTS since the last learn: view ids whose next
        # learned entry is PINNED. Fed by _note_user_placement from the
        # active plugins and the focused view, both tracked from events.
        self.user_placed = set()
        self.grabbing = set()
        # WHEN EACH TOPLEVEL MAPPED, so a pin's log line can say how old the
        # window was: an app tiling its own new window reads as the user.
        self.mapped_at = {}
        self.focused = None
        # WHERE FOCUS HAS BEEN, as [(time, (connector, fx, fy))], and the
        # outputs' sizes it is measured against: frozen into FOCUS_FILE when
        # a display change starts (see _freeze_focus).
        self.focus_log = []
        self.out_sizes = {}
        # THE VIEW FOCUSED BEFORE THE LATEST CHANGE, (vid, at), and the
        # focus-back the re-place owes: {"vid", "until"} (_give_focus_back).
        self.focus_frozen = None
        self.focus_owed = None
        # until when focus given back is kept across our own cross-output
        # moves (_seat_view); 0 when no re-place has given it back.
        self.focus_kept = 0.0
        # STACKING: the last order read while settled, (time, wsets); the
        # one frozen when a change began; the restore the re-place owes,
        # {"order", "until"}; and whether the facility answered last time
        # (None until asked), with when to ask again if it did not.
        self.stack_last = None
        self.stack_frozen = None
        self.stack_owed = None
        self.stack_have = None
        self.stack_retry = 0.0
        # whether the plugin sends stacking events, and when the next full
        # read is due (0: at the next tick)
        self.stack_edge = False
        self.stack_due = 0.0
        # THE WINDOW A DRAG HOLDS: the focused view at the moment `move` or
        # `resize` switched on. Focus itself cannot answer during the drag,
        # since the grab CLEARS it (a `view-focused` with no view follows the
        # activation, measured on dragonfly 2026-11-15) and only returns it
        # on release, so every geometry change of the drag arrives with
        # nothing focused.
        self.grab_vid = None
        # VIEWS WE HAVE ALREADY SAID ARE STICKY and so never moved. A third
        # set for the same reason as the one above: it is a property of the
        # window, and a browser renames constantly.
        # (vid, kind) PAIRS WHOSE REFUSAL TO REMEMBER WE HAVE ALREADY SAID.
        # The capture loop runs every second and a refused window stays
        # refused, so this is per window rather than per pass. Discarded with
        # the rest of a view's state on unmap. See _note_refusals.
        self.refused_said = set()
        # HOW MANY WINDOWS WERE PARKED AT THE LAST REPORT. Not per window:
        # during an undock EVERY external-monitor window is parked at once, so
        # a line each would bury the one fact a reader wants, which is the
        # count and that it is deliberate.
        #
        # ZERO RATHER THAN A "NOT YET ASKED" SENTINEL, which is the baseline
        # trap this daemon's polls have hit four times: a sentinel makes the
        # FIRST pass a change, so an ordinary start would log that nothing is
        # parked. Starting with nothing parked is not news; starting DURING an
        # undock is, and 0 reports that correctly.
        self.parked_said = 0
        # THE OUTPUT SET AS OF THE LAST POLL, or None before the first one.
        # None is not the empty set: the first poll must not read "everything
        # arrived" as a display change. See _poll_outputs.
        self.outputs_seen = None
        # ISSUED PLACEMENTS AWAITING A READ-BACK: vid -> {"e", "o", "due"}.
        # `placed` on its own cannot tell a request that worked from one the
        # compositor overwrote, and it DEDUPS, so a lost race was locked in
        # for the life of the window. See placement_landed().
        # WINDOWS ENTITLED TO ONE LATE PLACEMENT: vids that MAPPED while
        # place was in force. Such a window was part of the session being
        # restored, and if usher could not identify it in time that is usher's
        # problem, not a reason to leave it adrift. Distinct from a window
        # OPENED mid-session, which the settled mode deliberately leaves alone.
        self.late_ok = set()
        # vid -> the identity a window had when usher GUESSED for it: placed
        # from a SEED (the surface map), or placed or refused under its
        # account's SHARED fallback (engine.shared_ident). When it later
        # resolves to an identity the store knows, the guess must give way:
        # see _renamed_from_seed.
        self.seeded_as = {}
        # seeded while their identity had no slot at all (_renamed_from_seed)
        self.seed_blind = set()
        # THE NETWORK HOLD: when to ask NetworkManager next, and whether a
        # release is running (it launches apps, which can take seconds, so it
        # runs on its own thread and must not start twice).
        self.net_next = 0.0
        self.releasing = False
        self.verify = {}
        # vid -> the slot of a late watch that has CLOSED, kept until
        # LATE_CAP from the landing, so a put-back after the watch went quiet
        # reopens it (_size_changed) instead of waiting for a 5s pass.
        self.watched = {}
        # THE PUT-BACK GUARD's record per window a sweep re-placed: the slot,
        # its size before the re-place, when it was placed and settled, and
        # the fixes spent (see PUTBACK_GUARD). Until the next sweep.
        self.guard = {}
        # vids the last sweep entitled: their read-backs and late watches are
        # the transpose's own settling, published as `fixing_until`.
        self.transpose_vids = set()
        # the outputs the last visibility pass read (name -> output), so a
        # geometry event can ask "is this now larger than its panel" cheaply
        self.vis_outs = {}
        self.place_tries = {}  # vid -> placements ISSUED for it this map, so
        #                        the retry budget survives the re-place that
        #                        clears it from `placed`
        self.pending = {}      # vid -> {"v": latest view, "due": place-after
        #                        time}: the settle-debounce queue, drained by
        #                        _placer_loop
        self.deadline = {}     # vid -> time after which we no longer place it
        self.identified = set()   # vids we have ever been able to RECOGNISE
        #                           (see _recognise: the grace runs from that
        #                           moment, not from the map, so a slow login
        #                           sequence still lands)
        self.groups = {}       # fed to learn() and read by nothing: the
        #                        in-session title groups went with the title
        #                        keyspace, and the parameter is retired on
        #                        its own rather than inside that change
        self.seen_terms = set()   # terminal identities this generation has
        #                           actually OBSERVED alive. The terminal purge
        #                           may only drop what is in here, because a
        #                           window absent from a snapshot has either
        #                           closed or not mapped yet and nothing else
        #                           tells the two apart. Empty at startup, which
        #                           is exactly when the windows we just launched
        #                           have not arrived.
        self.hold_until = 0    # when the earliest HELD window is released, so
        #                        a quiet session still comes back to learn it
        self.saved = None      # the snapshot the RELAUNCH works from, read in
        #                        run() before the capture loop can overwrite it
        # when each source was last asked to identify its windows, so the ask
        # is rate limited and a never-identifiable window cannot make a loop
        self.src_asked = {}
        # {source: (its app set, when that set last changed)}: the ask waits
        # for a login to stop bringing windows up, since a capture REPLACES
        # that account's roster with what is live
        self.src_seen = {}
        # (source, identifier) -> how many times that account answered `-`
        self.src_dashed = {}
        # source -> when usher last resized one of its windows (a nudge or a
        # seed given a size of its own): the plan asks again `settle` after
        self.src_resized = {}
        # the rows the last source plan was made from (_sources_due)
        self.src_rows = []
        # consecutive failed chrome re-keys, so the session signature is
        # held back and retried rather than adopted over a lost pass
        self.rekey_tries = 0
        self.place_sock = None

    def run(self):
        """Connect, start the capture thread, act once on the start mode, then
        watch events forever. The ORDER is the same one the function had: the
        capture loop is running before the mode is consumed, and the relaunch
        happens only after we are watching, so the windows it spawns produce
        map events we catch."""
        self.place_sock = connect()
        engine.SOURCE_WAIT_HOOK = self._source_resumed
        logline("usher-mgr: starting")
        # THE DAEMON'S STDERR IS DISCARDED by the compositor autostart, so the
        # warning engine prints for a CLI caller reaches nobody here. An
        # unclean SESSION environment is the more serious of the two cases
        # (every child of the session inherits it), so it goes in the log where
        # a reader of watch.log will meet it.
        if engine.SOCKET_HUNTED:
            logline("WAYFIRE_SOCKET was unset: found the socket by searching "
                    f"{engine.SOCKET_HUNTED}. The session should export it; "
                    "something that starts usher does not.")
        for _n, _text, _msg in engine.EXCLUDE_ERRORS:
            logline(f"exclude rule error (line {_n}): {_msg}: {_text!r}")
        # BEFORE anything reads or writes the store. If Chrome restarted while
        # no worker was up, every chrome slot in the store is already keyed to
        # the dead ids and must be moved across before the first placement or
        # the first capture.
        self._rekey_chrome()
        # A MAP EDITED WHILE NO WORKER WAS UP has moved surfaces out from
        # under their pins: followed by _poll_surfaces once the outputs have
        # settled, never here, since a worker can start before the dock is
        # laid out and a passing layout would rewrite the pins.
        # READ THE SAVED LAYOUT BEFORE ANYTHING CAN OVERWRITE IT. The relaunch
        # is driven by the last snapshot, and it does not run until _init_launch
        # below, eleven lines and a socket connect later. The capture loop
        # starting on the next line writes current.json within a second, and at
        # session start it writes ZERO WINDOWS, because none have mapped yet. So
        # whether anything is relaunched would otherwise come down to a race
        # between two threads, and losing it means the login brings back
        # nothing at all. A fast run wins that race and a slow one does not,
        # which is exactly why it hid.
        self.saved = engine.load_snapshot()
        threading.Thread(target=self._capture_loop, daemon=True).start()
        # Consume the one-shot adopt flag (armed by `usher-mgr resume`): the
        # first worker to reach here adopts; a respawn sees it gone and
        # restores.
        self.mode = take_mode()
        # THE SAVED STACKING ORDER IS OWED ONLY TO A LOGIN'S RELAUNCH: a
        # respawned worker or a reload finds the order already right.
        self.login_stack = self.launch and self.mode not in ("quiet",
                                                             "adopt")
        # LOCK FIRST, BEFORE ANY PLACEMENT, if this session was summoned. The
        # exposure is the gap between the console being logged in and being
        # locked, so nothing should widen it, and nothing is lost by closing
        # it early: placement works under a lock, both a window move and a
        # full relaunch chain having been measured landing while swaylock held
        # the output. A no-op unless USHER_SUMMONED=1, and once per session.
        engine.lock_summoned_session()
        self._init_layout()
        watch = connect()
        subscribe(watch, sorted(KNOWLEDGE_TRIGGERS | PLACE_EVENTS
                                | PIN_EVENTS | {stacking.EVENT}))
        print(f"usher-mgr: {len(self.kb)} known windows; watching",
              flush=True)
        logline(f"watching, {len(self.kb)} known windows")
        # THE RELAUNCH RUNS BESIDE THE EVENT LOOP, NEVER BEFORE IT. Once
        # subscribed, wayfire writes every event to this socket non-blocking
        # and HANGS UP on a client whose buffer fills (ipc.cpp: "Error
        # sending json to client!", then shutdown). The relaunch takes
        # seconds (spawns, the Chrome stagger, another account's sudo
        # resume) during the biggest event burst a session has, so run
        # inline it left the socket unread and the worker died 5s into two
        # logins in a row (dragonfly 2026-11-14 20:43 and 21:00).
        threading.Thread(target=self._init_launch, daemon=True).start()
        threading.Thread(target=self._placer_loop, daemon=True).start()
        self._event_loop(watch)

    # --- startup: the one-shot decisions -------------------------------------

    def _init_layout(self):
        """Act on the start MODE, once. quiet touches nothing, adopt takes the
        current layout as the new truth, restore (the default) places what is
        already open."""
        if self.mode == "quiet":
            # A code reload: express NO opinion about the layout. No
            # init-place, no capture, no grace deadlines. The windows keep
            # their positions AND the store keeps its memory of where they
            # belong, so a reload can never be the reason the two silently
            # converge on the wrong answer.
            #
            # AND IT STARTS SETTLED, which is the other half of "touch
            # nothing" and was missing: a fresh worker stamps armed_at with
            # NOW, so every reload re-armed PLACE for START_FLOOR and any
            # window mapping in those five minutes was snapped to its
            # remembered slot. A deploy must not change placement behaviour,
            # and this is what lets `setup.sh install` reload unconditionally.
            # Expiring the CAP is what settles it whatever last_map holds,
            # since _settled_at takes min(armed + PLACE_CAP, ...). A later
            # `usher place` kick re-stamps armed_at and works normally.
            with self.lock:
                self.st["armed_at"] = time.time() - PLACE_CAP
            logline("reload: neither restoring nor re-baselining")
            logline("reload: starting SETTLED, so a deploy places nothing")
        elif self.mode == "adopt":
            # Capture-and-resume: adopt the CURRENT layout as the baseline and
            # do NOT restore. No init-place and no grace deadlines for open
            # windows, so they stay exactly where they are; the refreshed
            # knowledge means new windows FROM HERE are maintained against the
            # good state, not the stale pre-kill one. _capture_loop keeps it
            # current after this.
            try:
                do_capture()
                self.kb = load_knowledge()   # so _place_view sees the fresh KB
                logline("adopt: captured current layout as baseline; "
                        "not restoring")
            except Exception as e:
                logline(f"adopt capture error: {e}")
        else:
            self._await_login_grid()
            self._init_place()

    def _await_login_grid(self, sleep=time.sleep, clock=time.time):
        """Hold the LOGIN restore until the grid is the one this desk declares.

        A SESSION STARTS ON THE COMPOSITOR'S DEFAULT GRID and the integrator
        sets the desk's own a few seconds later (tackup's runtime hook, from
        hwdp's declaration). On a desk whose grid differs, a restore that runs
        first places windows on cells the real grid lacks or re-maps. That
        used to be repaired by ACCIDENT: hwdp's first display event of a boot
        has no marker to compare against, so it asked for a full desk-change
        sweep of the very desk being restored, the tray read transposing at
        every login, and the ledgers were voided mid-restore (dragonfly
        2026-11-14). With this wait that request is a no-op (_take_redisplay).

        Learning is held for the wait, so the default grid is never taught to
        the store, and the place clock starts when the wait ends, so a slow
        grid does not eat the window a login restore is given. BOUNDED by
        DOCK_HOLD, the same bound a dock's sweep waits under: a grid that never
        arrives costs a restore against the one there is, never no restore.
        Returns the seconds waited."""
        want = engine.desk_grid()
        if not want:
            return 0.0
        t0 = clock()
        with self.lock:
            self.transition_until = t0 + DOCK_HOLD
        ok = False
        while True:
            try:
                outs = self.place_sock.list_outputs()
            except Exception:                              # noqa: BLE001
                outs = []
            ok = engine.grid_settled(outs, want)
            if ok or clock() - t0 >= DOCK_HOLD:
                break
            sleep(0.25)
        waited = clock() - t0
        with self.lock:
            # Only OUR hold: an output change that began during the wait has
            # extended it, and that one is not ours to end.
            if self.transition_until == t0 + DOCK_HOLD:
                self.transition_until = 0.0
            if waited > 0:
                self.st["armed_at"] = clock()
        if waited > 0:
            logline(f"login: waited {waited:.1f}s for the {want[0]}x{want[1]}"
                    f" grid" + ("" if ok else
                                ", which never arrived; restoring against "
                                "the one there is"))
        return waited

    def _init_place(self):
        """Place anything already open when we start (the event loop handles
        the rest). These get a grace window from NOW, so init-place lands but
        later stray title changes on them do not."""
        now = time.time()
        n_placed = 0
        for v in self.place_sock.list_views(filter_mapped_toplevel=True):
            if v.get("id") is not None:
                self.deadline[v["id"]] = now + PLACE_GRACE
            try:
                if self._try_place(v):
                    n_placed += 1
            except Exception as e:
                logline(f"init place error: {e}")
        logline(f"init-placed {n_placed} window(s)")

    def _init_launch(self):
        """Relaunch missing terminals, once we are watching, so their map
        events are caught and placed by the event loop. Chrome restores itself.
        Drop the LAUNCHED marker only after launch_missing RETURNS, so the
        supervisor keeps launch on for a successor if this worker dies first.

        `quiet` (usher reload) suppresses the relaunch too, and MUST do
        so here rather than through the `launch` argument. A reload signals the
        running supervisor, which re-execs with its OWN original argv, so the
        launch flag the reload was invoked with never reaches the worker,
        while a fresh supervisor generation deletes the LAUNCHED marker,
        re-arming the relaunch. A deploy therefore spawned a terminal every
        time. The mode travels in the flag file, which the worker DOES read, so
        that is the only place the suppression can actually take effect."""
        if self.launch and self.mode != "quiet":
            try:
                # GATED ON THIS SESSION BEING READY (engine.own_login_launch),
                # on this thread only: placement, capture and the event loop
                # run on without it.
                engine.own_login_launch(self.saved)
                open(LAUNCHED, "w").close()
            except Exception as e:
                logline(f"launch_missing error: {e}")
            return
        if self.mode == "quiet":
            logline("reload: relaunch suppressed")
        self._resume_orphans()

    def _resume_orphans(self):
        """Ask again for an account resume a previous worker was waiting on
        when it died (a reload, a crash). Its waiter in that account ended
        with its pipe and started nothing, so this cannot start anything
        twice; without it, that account's apps would never come back."""
        orph = engine.orphaned_waits()
        if engine.OWN_KEY in orph:
            # OUR OWN WAIT is not asked of anyone: a worker that died in it
            # never dropped LAUNCHED, so its successor's login relaunch (and
            # its wait) runs again by itself.
            engine.mark_waiting(engine.OWN_KEY, None)
            orph = [s for s in orph if s != engine.OWN_KEY]
        if not orph:
            return
        logline(f"resume: asking {', '.join(orph)} again; the worker that "
                f"was waiting on it is gone")
        for src in orph:
            engine.mark_waiting(src, None)
        try:
            live = self.place_sock.list_views(filter_mapped_toplevel=True)
            engine.source_trigger(orph, "resume", views=live)
        except Exception as e:                             # noqa: BLE001
            logline(f"resume (again) error: {e}")

    def _source_resumed(self, src, outcome):
        """How an account's resume wait ended (engine.SOURCE_WAIT_HOOK), or
        with None, that the wait after an early start ended (the status the
        tray reads has changed).
        A LAUNCH AFTER A REAL WAIT arms place mode, as a network release
        does: that account's windows map now, and the place window may have
        closed while it waited. One at once needs nothing: the caller's own
        place window, if any, is still the right one."""
        if outcome is None:
            self._write_status()
            return
        if outcome[0] not in ready.LAUNCH or outcome[1] < READY_ARMS_AFTER:
            return
        with self.lock:
            self.st["armed_at"] = time.time()
        logline(f"{src}: its resume waited {outcome[1]:.0f}s "
                f"({outcome[0]}); placing what it starts")

    # --- the place/settled clock, and what it publishes -------------------

    def _settled_at(self):
        # settled when (FLOOR passed AND quiet for SETTLE) OR past CAP; the kick
        # resets armed_at and a new map pushes last_map, and both extend
        # place.
        with self.lock:
            armed = self.st["armed_at"]
            last_map = self.st["last_map"]
        return min(armed + PLACE_CAP,
                   max(armed + START_FLOOR, last_map + IDLE_SETTLE))

    def _placing_now(self):
        return time.time() < self._settled_at()

    def _write_status(self):
        # Publish {mode, seconds_left} for `usher status` + the tray. The
        # settled-at estimate assumes no more windows arrive; a map or a kick
        # moves it out. Atomic replace so a reader never sees a half file.
        now = time.time()
        settled_at = self._settled_at()
        # arc = fraction of the place window still to run, for the tray's
        # depleting ring; ~1.0 right after a kick, 0.0 once settled.
        arc = max(0.0, min(1.0, (settled_at - now) / START_FLOOR))
        try:
            tmp = STATUS_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(
                    {"mode": "place" if now < settled_at else "settled",
                     "seconds_left": max(0, round(settled_at - now)),
                     "arc": round(arc, 3),
                     # TWO MORE FACTS, each on its own axis, so a reader never
                     # has to infer one from the other.
                     #
                     # `transposed_at` IS AN INSTANT, NOT A STATE. A sweep is
                     # a blip, so a state field could be missed entirely by a
                     # one-second poller; a timestamp cannot. How long to
                     # DWELL on it is presentation and belongs to the tray,
                     # which also keeps this file honest for every other
                     # reader: at no point does it claim a transpose is
                     # happening when one is not.
                     "transposed_at": round(self.st.get("transposed_at", 0), 3),
                     # AND WHEN ITS SETTLING ENDS, also an instant: the
                     # latest a read-back, late watch or grid wait the sweep
                     # started can still act. The tray stays on the
                     # transpose until this has passed, so it never shows
                     # settled while usher is still correcting windows.
                     "fixing_until": round(self._fixing_until(), 3),
                     # RECORDING IS THE CONSTANT, with exactly one exception:
                     # a display change in flux, where believing the geometry
                     # would teach the store a collapse. Published because the
                     # exception is worth seeing, not because it is a mode.
                     "recording": not (self._in_transition()
                                       or bool(self.profile_drift_at)),
                     # WHAT IS WAITING FOR THE NETWORK: the owner's app-ids
                     # and each other account by name. Non-empty is the
                     # tray's warning triangle; see engine.hold_for_network.
                     "held": engine.held_names(engine.load_held()),
                     # AND THE ACCOUNTS WHOSE RESUME WAITS for their session
                     # (usher/ready.py), those whose last resume could
                     # not start their apps, and those whose apps started
                     # before the session was ready: each its own warning.
                     "waiting": engine.waiting_names(),
                     "blocked": engine.blocked_names(),
                     "early": engine.early_names()}, f)
            os.replace(tmp, STATUS_FILE)
        except OSError:
            pass

    def _fixing_until(self):
        """The latest instant the last transpose's settling can still act,
        or 0. A read-back counts to PLACE_LATE past its due (a late watch
        follows a placement that lands), a late watch to its `until`, and a
        sweep waiting for the grid to its own bound. Only items the SWEEP
        started (`tp`), so ordinary placements at a login do not read as a
        transpose. A DISPLAY CHANGE COUNTS FROM ITS FIRST OUTPUT EVENT
        (`changing_until`), before any sweep exists, so the tray is blue for
        the whole transition rather than only from the re-place on."""
        end = 0.0
        with self.lock:
            for it in self.verify.values():
                if it.get("tp"):
                    end = max(end, it.get("until", 0) if it.get("late")
                              else it.get("due", 0) + PLACE_LATE)
            if self.sweep_wait:
                end = max(end, self.sweep_wait.get("until", 0))
            end = max(end, self.changing_until)
        return end

    # --- placement -----------------------------------------------------------

    def _try_place(self, v):
        """_place_view under the placer thread's IPC error policy."""
        return self._guarded("place", self._place_view, v)

    def _guarded(self, what, fn, *a):
        """Run one placer-thread step under the IPC error policy. A desync-
        class error (timeout / off-by-one) poisons place_sock the same way it
        poisons the capture socket, and would then silently fail EVERY
        placement for the rest of the session, so rebuild it on one. A benign
        server error-response (e.g. "view is not toplevel" for a popup) leaves
        the socket in sync: log it and move on, never reconnect.

        SHARED RATHER THAN COPIED, because _placer_loop now drives two kinds
        of step. The verify read-back was added calling _verify_one DIRECTLY
        from the loop, which has no guard of its own, so one raise would have
        killed the placer thread and placement would stop for the session with
        nothing in the log. Two copies of this policy is also how they drift."""
        try:
            return fn(*a)
        except Exception as e:
            if is_desync_error(e):
                # `what` is "place" for the placement path, so those three
                # lines come out exactly as they always have.
                logline(f"{what} desync: {e}; reconnecting place socket")
                try:
                    self.place_sock.close()
                except Exception:
                    pass
                try:
                    self.place_sock = connect()
                except Exception as e2:
                    logline(f"{what} reconnect failed: {e2}")
            else:
                logline(f"{what} error: {e}")
            return None

    def _place_view(self, v):
        """Decide whether this view may be placed right now, and where. Returns
        True only if it was actually moved.

        IN PHASES, each its own method, in the order the decision is made:
        may this view be considered at all (_place_gate), which slot is its
        (_pick_slot), may it be placed NOW (_place_allowed), which entry it
        goes to (_choose_entry), is that slot free (_claim_slot), and the
        placement itself (_seat_and_record). A phase answering None stops."""
        g = self._place_gate(v)
        if g is None:
            return None
        vid, app, title, renamed = g
        # THE SOURCE GATES WHICH KEYS THIS WINDOW MAY MATCH. Without it a
        # window from another account would be offered `kkey(app, "")`, the
        # app_id-only key, which is the OWNER's and matches every window of
        # that app: a work Slack would be placed onto the owner's Slack slot
        # and the owner's onto the work one. match_keys is the one definition.
        _src = engine.window_origin(v.get("pid"))[0] or ""
        skey, e, _views, _live = self._pick_slot(v, vid, app, _src)
        # A STICKY WINDOW IS PLACED BY MONITOR AND POSITION, never onto a
        # workspace (see engine.sticky_entry): the slot is marked sticky when
        # the live window is, so the arithmetic and the read-back both skip
        # the workspace and `place()` keeps it sticky.
        # A PIN IS WHERE THE USER PUT IT and is placed exactly; anything
        # else is only where the window was last seen, which the layout
        # below may improve on (engine.placement_entry, pin_of).
        pinned = engine.pin_of(e) is not None
        if e is not None:
            e = engine.placement_entry(e)
        e = engine.sticky_entry(v, e)
        dock_chance = self._place_allowed(vid, app, title, e, renamed)
        if dock_chance is None:
            return None
        ch = self._choose_entry(v, vid, app, title, _src, e, skey, _views)
        if ch is None:
            return None
        e, skey, seeded, _mine, _ident = ch
        c = self._claim_slot(v, vid, app, title, _src, e, skey, seeded,
                             _mine, _ident, _live)
        if c is None:
            return None
        e, skey, seeded = c
        return self._seat_and_record(v, vid, app, title, e, skey, seeded,
                                     pinned, dock_chance, _ident, _src)

    def _place_gate(self, v):
        """_place_view's first phase: may this view be considered at all?
        (vid, app, title, renamed), or None."""
        vid = v.get("id")
        if vid is None:
            return None
        # A GUESS AWAITING ITS NAME, placed OR refused: see seeded_as.
        renamed = vid in self.seeded_as and self._renamed_from_seed(v)
        if vid in self.placed and not renamed:
            return None
        if v.get("parent", -1) != -1:
            return   # a dialog / child view (a file picker, a "Save As" sheet):
            # it MUST stay on its parent's output. Issuing an output
            # move for it aborts the whole compositor, because wayfire's
            # move_view_to_output dassert("Cannot move a dialog to a
            # different output than its parent"). The event path is not
            # toplevel-filtered like the init path, so dialogs reach
            # here; the parent field (-1 == none) is the reliable tell,
            # where is_transient's title match is not (a portal file
            # chooser has a null/foreign title).
        # NOTHING IS PLACED WHILE A DISPLAY CHANGE WAITS FOR ITS GRID: a
        # window event in that interval (a browser renames constantly) would
        # be placed against the OLD grid, which is the pile-up the wait
        # exists for. Re-queued rather than dropped, so a window that MAPPED
        # in the interval, and is therefore not in the waiting sweep, still
        # gets its look once the grid has arrived.
        if self.sweep_wait:
            with self.lock:
                self.pending[vid] = {"v": v, "refetch": True,
                                     "due": time.time() + TITLE_QUIET}
            return None
        app = app_of(v)
        # REDACTED FOR ANOTHER ACCOUNT. Every log line below renders
        # this value, and watch.log is the session user's readable
        # state, so the derivation is the one place to ask.
        title = engine.log_title(v)
        if SKIP_TITLE.search(title) or is_transient(v):
            return   # work / scratch / transient-chrome: leave where it opened
        # A CHROME WINDOW IS NAMED BY ITS SIZE BEFORE ITS TITLE, and only
        # the whole set can say a size is unique (chrome.claim_by_size).
        if chrome.is_chrome(app) and not chrome.resolved(vid):
            engine.note_chrome_sizes(self._live_views())
        if unidentified(v):
            # Its plugin cannot say which window this is, so the only key we
            # could look it up under is one the store is deliberately never
            # written under. Matching on the title anyway is how "revisit an
            # old page, watch the window jump to another desktop" worked, and
            # the same predicate governs learning and placing so they cannot
            # drift apart.
            #
            # NOT YET is the common case, so RE-QUEUE rather than drop, and
            # RE-READ THE VIEW when the retry comes due. A plugin reads live
            # state that lags the map: measured, a kitty window's identity
            # resolves 0.25s after mapping while the placer first looks at
            # 0.15s, and the event payload we were handed is a snapshot of
            # that moment, so retrying it asks the same question forever. The
            # grace bounds the retrying, which is the same "stay willing until
            # the window has had one real chance" rule the grace exists for.
            if time.time() <= self.deadline.get(vid, 0):
                with self.lock:
                    self.pending[vid] = {"v": v, "refetch": True,
                                         "due": time.time() + TITLE_QUIET}
            return None
        return vid, app, title, renamed

    def _pick_slot(self, v, vid, app, _src):
        """_place_view's slot pick: (slot key, entry, live views, live
        ids)."""
        # ONE SLOT PER WINDOW, so this asks for a FREE one rather than for
        # the identity's only one. N windows sharing an identity now have N
        # entries (see next_slot_key), and `free_slot` is the one definition
        # that picks among them: the base keys in `match_keys` order, then
        # the indexed siblings, skipping any a LIVE window already holds.
        # Resolved once here and reused for the ledger below, or the entry
        # placed and the slot recorded could be two different slots.
        _views = self._live_views()
        _live = {w.get("id") for w in _views}
        with self.lock:
            # A WINDOW ALREADY AT A SLOT'S RECT HOLDS IT (see slot_squatters),
            # recorded before the pick so this window is offered the NEXT one
            # and not a stack on top of the occupant.
            try:
                _outs0 = {o["name"]: o for o in
                          self.place_sock.list_outputs()}
                _ids = {w.get("id"): identity(w) for w in _views
                        if app_of(w) == app and w.get("id") != vid}
                for _k, _id in engine.slot_squatters(
                        self.kb, self.slot_held, app, identity(v),
                        _src or "", vid, _views, _outs0,
                        engine.panel_map(), idents=_ids).items():
                    self.slot_held[_k] = _id
            except Exception as _e:                      # noqa: BLE001
                logline(f"slot occupancy: {_e}")
            skey, e = engine.free_slot(
                self.kb, self.slot_held, app, identity(v), _src or "", vid,
                _live, **engine.slot_hints(
                    self.kb, _slot_peer(v, _src or ""),
                    [_slot_peer(w, engine.source_of(w) or "")
                     for w in _views if app_of(w) == app]))
        return skey, e, _views, _live

    def _place_allowed(self, vid, app, title, e, renamed):
        """_place_view's timing gate: may this window be placed NOW? Its dock
        entitlement (a bool) if so, else None."""
        # CAPTURED BEFORE _recognise, which is what records the identification:
        # read it afterwards and this is always False.
        first_look = e is not None and vid not in self.identified
        if first_look:
            self._recognise(vid, app, title)
        # ONE CHANCE BECAUSE THE DISPLAYS MOVED, consumed on sight whether or
        # not we go on to place: the entitlement is for this dock, not a
        # standing licence.
        #
        # NOT TESTED AGAINST THE GRACE BELOW, deliberately. _adopt_profile
        # re-graces every window it entitles, in the same locked block, so a
        # `not dock_chance` guard there could never change the outcome: a
        # planted regression removing it was uncatchable, which is how a dead
        # condition announces itself. The re-grace owns the grace gate and the
        # entitlement owns the settled gate, one mechanism each.
        dock_chance = vid in self.redisplay_ok or renamed
        if renamed:
            logline(f"named after a guessed placement, re-placing: "
                    f"{app[:18]} | {title[:30]}")
            # A NEW DECISION, so a new retry budget: the guess spent one.
            with self.lock:
                self.place_tries.pop(vid, None)
        elif dock_chance:
            with self.lock:
                self.redisplay_ok.discard(vid)
        if time.time() > self.deadline.get(vid, 0):
            return   # past the grace window: the window is settled, hands off
        # ONE LATE CHANCE FOR A WINDOW THAT WAS ALWAYS HERE. _recognise
        # re-graces a window the instant it becomes identifiable and says it
        # is "still bounded, since the place check still governs", and
        # that check is what defeated it: _settled_at takes
        # min(armed + PLACE_CAP, ...), so once the cap has passed NOTHING can
        # re-enter place, and feeding last_map cannot help. Measured on
        # manifold: a Chrome window became identifiable 2.5 hours after login,
        # logged `recognised late, re-graced`, and was then refused here, so
        # the re-grace was spent on nothing.
        #
        # SETTLED WAS CONFLATING TWO WINDOWS. One you OPENED mid-session should
        # stay where it opens; one that was PRESENT at login and merely
        # unidentifiable until now should go to its remembered slot. `late_ok`
        # is the ones that mapped while place was in force, i.e. the
        # session being restored, and this is their single chance: `placed`
        # dedups, and first_look is true exactly once per view.
        late_chance = first_look and vid in self.late_ok
        if (not self._placing_now() and not is_anchored(app, title)
                and not late_chance and not dock_chance):
            if first_look:
                # SAID ONCE, at first identification: the one refusal that
                # left no line (dragonfly 2026-12-11 20:02, an account's
                # terminal named after place mode and never placed).
                logline(f"identified when settled, left where it opened: "
                        f"{app[:18]} | {title[:30]}")
            return   # settled state: only usher/include anchors are (re)placed
        if dock_chance and not renamed and not self._placing_now():
            logline(f"display changed, re-placing: {app[:18]} | "
                    f"{title[:30]}")
        if late_chance and not self._placing_now():
            logline(f"late chance (present at login, identifiable only now): "
                    f"{app[:18]} | {title[:30]}")
        return dock_chance

    def _choose_entry(self, v, vid, app, title, _src, e, skey, _views):
        """_place_view's choice of entry: this desk's slot, the surface's
        placement, or a seed. (entry, slot key, seeded, its entry on the desk
        it came from, identity); the entry is None when there is nothing."""
        # A PER-WINDOW IDENTITY THIS DESK NEVER LEARNED is not the same as
        # "nothing learned": free_slot then answers the account's SHARED
        # source-alone fallback, which describes some other window of that
        # account, and the window's own learned home at another desk is a
        # better answer. Measured on dragonfly 2026-11-12: two work Chrome
        # windows with per-window keys only in the laptop store took the
        # fallback, found it held, and were left stacked where Chrome opened
        # them, while their laptop slots named a surface this desk has.
        _ident = identity(v)
        own_unlearned = bool(
            _src and engine.source_ident(_src, _ident)
            and skey == engine.kkey(app, _src))
        seeded = False
        # THE SURFACE DECIDES, THIS DESK'S SLOT ONLY TUNES IT (see
        # engine.surface_dictates): a slot here that disagrees with the
        # surface the window has held on another desk since this one was
        # last used is drift, and is replaced by the surface's placement.
        # Same gate as the seed below, so it acts only where usher was going
        # to place anyway. A sticky window keeps its slot: it has no
        # workspace, so a surface cannot name its place.
        dictate = False
        # ASKED ONLY WHEN THIS DESK'S LAST USE IS KNOWN: the other stores
        # are read from disk, and with no `left_at` the answer is no anyway.
        _left = engine.desk_left_at(self.kb_profile)
        # THIS WINDOW'S OWN ENTRY ON THE DESK IT CAME FROM, when known. With
        # it the question is about THIS window, so a family is no longer a
        # reason to skip the surface (`shared` is 1): each member goes to the
        # surface it held, not slot 0's.
        _mine = self._left_entry(vid, app, _ident)
        _fkey = None
        if not _mine:
            _fkey, _mine = self._family_guess(
                vid, app, _ident, _src, e, skey, own_unlearned, _left,
                _views)
        if (e and not own_unlearned and not e.get("sticky")
                and _left is not None):
            _shared = 1 if _mine else sum(
                1 for w in _views if app_of(w) == app
                and identity(w) == _ident)
            dictate = engine.surface_dictates(
                e, [_mine] if _mine else engine.other_profile_entries(
                    app, _ident, self.kb_profile, _src or ""),
                _left, _shared,
                engine.desk_loaded_at(self.kb_profile))
        if dictate:
            s = self._seed(app, v, _src or "", _mine)
            if s:
                logline(f"surface over this desk's slot: {app[:18]} | "
                        f"{title[:30]}")
                e, seeded = s, True
        # A SLOT THE MAP HAS MOVED OUT FROM UNDER (engine.slot_drifted): its
        # surface is somewhere else now, so the window goes there, laid out
        # from its OWN entry (its name and where in the surface it sat).
        # Trusting the rect would send it back where the surface used to be.
        if (e and not seeded and not own_unlearned and not e.get("sticky")
                and engine.slot_drifted(e, engine.surface_map()[0],
                                        self._resolved_output(e))):
            s = self._seed(app, v, _src or "", e)
            if s:
                logline(f"surface moved since this slot was learned: "
                        f"{app[:18]} | {title[:30]}")
                e, seeded = s, True
        if not e or own_unlearned:
            # NOTHING LEARNED HERE, so ask the surface map whether this window
            # has a named home at another desk. Deliberately AFTER the settled
            # gate above: a seed is a guess, so it may only happen where usher
            # was going to place anyway, which is place, an anchor, a
            # late chance, or a dock. A dock is exactly when it is wanted.
            s = self._seed(app, v, _src or "", _mine)
            if s:
                # A NEW SIBLING SEEDED FROM ITS FAMILY holds that sibling's
                # key, or the second member would be refused the base key
                # the first one holds ("slot taken").
                _sib = (_fkey if _mine and _fkey
                        and _fkey != engine.slot_base(_fkey) else None)
                e, skey, seeded = s, _sib, True
        if not e:
            return   # never seen this identity -> we don't know where it goes
        return e, skey, seeded, _mine, _ident

    def _claim_slot(self, v, vid, app, title, _src, e, skey, seeded, _mine,
                    _ident, _live):
        """_place_view's slot ledger: is the slot free for this window?
        (entry, slot key, seeded), or None when another window holds it."""
        # ONE WINDOW PER SLOT. Whoever got here first owns it until it
        # unmaps; a second window with the same key is LEFT WHERE IT OPENED,
        # which is the same answer place-vs-settled already gives a window
        # opened mid-session, and it refuses to invent geometry rather than
        # guessing an offset. Stacking is never what anyone wanted.
        # THE LEDGER KEY IS THE ONE `free_slot` CHOSE, which is also the one
        # the entry above came from: picking it again here is what let the
        # two drift, and with several slots per identity they would be
        # different keys rather than the same one twice.
        if skey is None:
            # A SEED has no slot key of its own: the entry came from another
            # desk's store, so there is nothing in THIS store to hold. The
            # identity's own key is the right ledger entry, since that is
            # what the next capture will write it under. For another
            # account's per-window identity that is ITS key and never the
            # shared fallback, which matched_key would answer when nothing
            # is stored and which another window may already hold.
            skey = (engine.kkey(app, _ident)
                    if seeded and _src and engine.source_ident(_src, _ident)
                    else engine.matched_key(self.kb, app, _ident, _src or ""))
        with self.lock:
            holder = self.slot_held.get(skey)
        own = live_holder(holder, vid, _live)
        if own == "held" and _mine:
            # A FAMILY MEMBER THIS DESK HAS NO FREE SLOT FOR, AT A DESK
            # CHANGE. Left in place it keeps the old desk's coordinates on a
            # grid that may be smaller, i.e. some arbitrary workspace: a work
            # terminal landed on `personal-overflow` that way (dragonfly
            # 2026-11-13). Its own entry on the desk it came from names its
            # surface, so it goes there, under a NEW sibling key the next
            # capture will learn it into.
            with self.lock:
                _new = engine.next_slot_key(
                    app, _ident, set(self.slot_held) | set(self.kb))
            # ITS OWN entry there, when known; else the family member that
            # pairs with the NEW key, not the held one's (that is the
            # window holding it, already placed from it), so a seed made
            # from the held key's pair is made again.
            _own = self._left_entry(vid, app, _ident)
            _m = _own or self._family_entry(app, _ident, _src or "", _new,
                                            _live)
            if seeded and _own:
                s = e
            else:
                s = self._seed(app, v, _src or "", _m) if _m else None
            if s:
                skey = _new
                e, seeded, own = s, True, None
        if own == "held":
            # ONCE PER WINDOW, NOT PER EVENT. This runs from every map and
            # every rename, and a browser renames constantly, so logging it
            # here unconditionally turns one standing condition into a line a
            # second: measured on manifold 2026-11-03, 126 rows in one hour
            # from seven windows sharing one key, which is most of what the
            # log said all day. watch.log's whole value is being readable
            # afterwards, so a repeating line costs more than it reports.
            with self.lock:
                _first = (vid, skey) not in self.slot_said
                if _first:
                    self.slot_said.add((vid, skey))
            if _first:
                logline(f"slot taken, left in place: {app} | {title[:34]}")
            # REFUSED UNDER ITS ACCOUNT'S SHARED FALLBACK is a guess too: the
            # window is not named YET, and the slot it was refused is some
            # other window's. Owed one placement once it is named, exactly as
            # a seed is (dragonfly 2026-12-07: four work Chrome windows were
            # refused at 13:47:24, named 24s later after place mode had
            # ended, and left stacked at the cascade).
            if engine.shared_ident(app, _ident, _src or ""):
                with self.lock:
                    self.seeded_as[vid] = _ident
            return None
        if own == "stale":
            # The holder is GONE and its unmap never reached us. Drop it only
            # if it is still the holder we just read, so a concurrent seating
            # cannot be evicted by this.
            with self.lock:
                if self.slot_held.get(skey) == holder:
                    del self.slot_held[skey]
            logline(f"slot holder {holder} is gone, releasing: {app} | "
                    f"{title[:30]}")
        return e, skey, seeded

    def _seat_and_record(self, v, vid, app, title, e, skey, seeded, pinned,
                         dock_chance, _ident, _src=""):
        """_place_view's last phase: lay the window out among the others if
        windows are being laid out together, seat it, and record the slot."""
        outs = {o["name"]: o for o in self.place_sock.list_outputs()}
        o = entry_output(e, outs)
        if not o:
            return None
        # ONLY WHILE WINDOWS ARE BEING LAID OUT TOGETHER: a desk change's
        # sweep, or place mode (a login). Outside those nothing is placed
        # beside anything, and a window opened mid-session stays where it
        # opens.
        laying = dock_chance or self._placing_now()
        # USHER ARRANGES WHAT NOBODY PINNED: a seed, and a learned slot the
        # user never placed by hand, are laid out around what is already in
        # their surface (gap, repack, cascade). A pinned slot is exact, and
        # is an obstacle the others move round.
        movable = seeded or not pinned
        if movable and laying and not e.get("sticky"):
            e = self._beside(e, o, app, title, vid)
        if seeded and not e.get("sticky"):
            e = self._seed_apart(v, e, o, app, title)
        moved = self._seat_view(v, e, o)
        if vid in self.placed:
            with self.lock:
                if seeded or engine.shared_ident(app, _ident, _src or ""):
                    self.seeded_as[vid] = _ident
                    # SEEDED WHILE ITS OWN NAME HAD NO SLOT: a slot arriving
                    # under that name later is still news (_renamed_from_seed)
                    if seeded and not any(k in self.kb for k in
                                          engine.slot_keys(
                                              self.kb, app, _ident,
                                              _src or "")):
                        self.seed_blind.add(vid)
                else:
                    self.seeded_as.pop(vid, None)
                    self.seed_blind.discard(vid)
        if moved:
            with self.lock:
                self.slot_held[skey] = vid
                if laying:
                    # ONE RECORD PER WINDOW: a re-seat replaces its own.
                    for _c, _ts in self.sweep_rects.items():
                        _ts[:] = [t for t in _ts if t.get("vid") != vid]
                    self.sweep_rects.setdefault(
                        (o["name"], tuple(e.get("workspace") or ())),
                        []).append({"rect": tuple(e["pos"])
                                    + tuple(e["size"]),
                                    "vid": vid, "seed": movable,
                                    "e": e})
        return moved

    def _user_grab(self):
        """Is the user moving or resizing a window right now, on any
        output?"""
        return any(n in USER_PLACE_PLUGINS for n, _o in self.grabbing)

    def _pin_now(self):
        """The windows whose next learned entry is PINNED: what the user
        placed, LESS a window they are still dragging. Call with the lock
        held.

        A DRAG DOES NOT MOVE THE WINDOW: wayfire translates it with a
        transformer and leaves its geometry where the drag began until the
        drop (the move plugin says so in as many words). So a capture during
        a drag sees the rect the window LEFT, and pinning that pinned every
        cross-monitor drag at its starting place (dragonfly 2026-12-07: five
        windows dragged to DP-9 pinned back on eDP-1)."""
        pin = set(self.user_placed)
        if self.grab_vid is not None and self._user_grab():
            pin.discard(self.grab_vid)
        return pin

    def _placement_cause(self, v, snapped, msg):
        """WHY this reads as the user's placement, for the log line: the
        two paths into _note_user_placement are not equally certain. A drag
        is a grab the user holds; a tile event is anything that changed the
        window's tiled edges, a key binding or THE APP ITSELF (suspected of
        Slack's second window, 2026-12-31). So the line names the path, the
        edges, whether it was focused, and the window's age since its map."""
        m = msg or {}
        vid = v.get("id")
        if snapped:
            parts = [f"edges {v.get('tiled-edges', '?')}"]
            if "old-edges" in m or "new-edges" in m:
                parts = [f"edges {m.get('old-edges', '?')}"
                         f"->{m.get('new-edges', '?')}"]
            parts.append("focused" if vid == self.focused else "unfocused")
            if self._user_grab():
                parts.append("during a grab")
            how = "tile event, " + ", ".join(parts)
        else:
            how = "+".join(sorted({n for n, _o in self.grabbing
                                   if n in USER_PLACE_PLUGINS})) + " drag"
        at = self.mapped_at.get(vid)
        if at is not None:
            how += f", {time.time() - at:.1f}s after it mapped"
        g = v.get("geometry") or {}
        if all(k in g for k in ("x", "y", "width", "height")):
            how += (f", {int(g['width'])}x{int(g['height'])}"
                    f"+{int(g['x'])}+{int(g['y'])}")
        return how

    def _note_user_placement(self, v, snapped=False, msg=None):
        """The user moved, resized or snapped this window: PIN it at the
        next learn, and stop every placement of ours that could still act
        on it (a read-back retry, a late look, a queued placement), or usher
        would drag it back to the rect it chose while the user is still
        holding it.

        A `view-tiled` that OUR OWN placement caused is not the user: such a
        window has a read-back pending, and is skipped. A drag is never ours,
        so it is not."""
        vid = v["id"]
        with self.lock:
            if snapped and vid in self.verify:
                return
            first = vid not in self.user_placed
            self.user_placed.add(vid)
            self.seeded_as.pop(vid, None)
            self.seed_blind.discard(vid)
            self.verify.pop(vid, None)
            self.watched.pop(vid, None)
            self.pending.pop(vid, None)
            self.placed.add(vid)
        # EVERY TILE EVENT IS SAID, not only the first: they are rare, and
        # one the app made itself is exactly what this line must expose.
        if first or snapped:
            logline(f"you placed it ({self._placement_cause(v, snapped, msg)})"
                    f", pinning at the next capture: "
                    f"{app_of(v)[:18]} | {engine.log_title(v)[:30]}")

    def _renamed_from_seed(self, v):
        """Was this window placed from a SEED under an identity it no longer
        has, and does the store know the new one? Then the seed was a guess
        made before the window could be named, and its own slot wins.

        MEASURED on dragonfly 2026-11-14: another account's Chrome window
        mapped before Chrome had written its session file, so its account
        answered `-`; it was seeded into a surface by the shared fallback,
        named 62s later, and never re-placed because `placed` dedups. The
        capture then learned the seed's rect over the slot the same pass had
        re-keyed onto its new name, so its real home was lost too.

        Consumes the record and releases the seed's ledger key, so this is
        ONE re-placement per seed and never a standing licence."""
        vid = v.get("id")
        with self.lock:
            was = self.seeded_as.get(vid)
        if was is None:
            return False
        now = identity(v)
        _src = engine.source_of(v) or ""
        app = app_of(v)
        with self.lock:
            mine = self.learned.get(vid)
            blind = vid in self.seed_blind
        # A SLOT THAT ARRIVED UNDER THE SAME NAME counts too: a window
        # seeded because its identity had no slot YET, and then given one by
        # a re-key (dragonfly 2026-12-11 20:57:32: a Chrome window seeded
        # from its surface in the same second Chrome's restart re-key moved
        # its slot onto that very id, and left on the seed). Never a slot
        # learned FROM this window, which is the seed itself.
        if now == was and not blind:
            return False
        known = any(k in self.kb and k != mine for k in engine.slot_keys(
            self.kb, app, now, _src))
        if now == was and not known:
            return False
        with self.lock:
            self.seeded_as.pop(vid, None)
            self.seed_blind.discard(vid)
            if not known:
                return False
            for _k in [k for k, _v in self.slot_held.items() if _v == vid]:
                self.slot_held.pop(_k, None)
            self.placed.discard(vid)
            self.deadline[vid] = time.time() + PLACE_GRACE
        return True

    def _beside(self, e, o, app, title, vid=None):
        """A SEED laid out around the windows already placed in its cell in
        this pass (engine.lay_out_seed: beside them, else a repack, else a
        cascade), or `e` unchanged. The region is the surface it was seeded
        from, or the whole output for the default.

        WHERE EACH RECORDED WINDOW IS NOW, not where it was placed: at a
        login windows arrive over seconds and you may move one in between,
        so each is read back live, and one that has closed or left this
        cell is dropped.

        NEVER AROUND ITSELF: a window placed twice in one pass (a read-back
        retry, a put-back) has its own earlier record here, and laying it
        out around that moved it off its slot (dragonfly 2026-12-07: a
        retry "cascaded over 2 window(s)", both of them itself, 48px
        down)."""
        cell = (o["name"], tuple(e.get("workspace") or ()))
        with self.lock:
            here = [t for t in self.sweep_rects.get(cell, ())
                    if vid is None or t.get("vid") != vid]
        if not here:
            return e
        try:
            outs = {x["name"]: x for x in self.place_sock.list_outputs()}
            live = {w.get("id"): w for w in self._live_views()}
        except Exception:                                  # noqa: BLE001
            outs, live = {}, {}
        now = []
        for t in here:
            w = live.get(t["vid"])
            if w is None or not outs:
                continue
            p = engine.place_of(w, outs)
            if (p.get("output") or w.get("output-name")) != o["name"] or \
                    tuple(p["workspace"]) != tuple(cell[1]):
                continue
            now.append(dict(t, rect=tuple(p["pos"]) + tuple(p["size"])))
        with self.lock:
            self.sweep_rects[cell] = now
        if not now:
            return e
        here = now
        taken = [t["rect"] for t in here]
        name = e.get("seeded_from") or e.get("surface") or ""
        s = (engine.surface_default() if e.get("seeded_default")
             else engine.surface_map()[0].get(name))
        if s and s.get("output") == o["name"]:
            region = tuple(s["pos"]) + tuple(s["size"])
        else:
            g = o["geometry"]
            region = (0, 0, g["width"], g["height"])
        # ONLY THE PART NOT UNDER A BAR: a repack stacks from the region's
        # start, and a surface starting at the panel's edge would put the
        # first window under the top bar.
        region = engine.clip_rect(region, engine.workarea(o)) or region
        # AND CLEAR OF A FRAME DRAWN OUTSIDE ANOTHER ACCOUNT'S WINDOW, so a
        # stack or a cascade does not push one onto the panel's edge
        if e.get("source"):
            _l, _t, _r, _b = engine.frame_inset()
            _in = (region[0] + _l, region[1] + _t,
                   region[2] - _l - _r, region[3] - _t - _b)
            if _in[2] >= float(e["size"][0]) and \
                    _in[3] >= float(e["size"][1]):
                region = _in
        else:
            # ...and any other window may overhang by its invisible shadow,
            # so a stack or a cascade sits snug, visible edge on the edge
            _s = self._overhang("")
            region = (region[0] - _s, region[1] - _s,
                      region[2] + 2 * _s, region[3] + 2 * _s)
        mine = tuple(float(n) for n in tuple(e["pos"]) + tuple(e["size"]))
        r, moves = engine.lay_out_seed(
            mine, region, taken,
            {i for i, t in enumerate(here) if t.get("seed")})
        if r == mine and not moves:
            return e
        how = ("cascaded over" if not moves and (r[2], r[3]) == mine[2:]
               and engine.fit_beside(mine, region, taken) is None
               else "seeded beside")
        logline(f"{how} {len(taken)} window(s) already in "
                f"`{name}`: {app[:18]} | {title[:30]}"
                + (f" (moving {len(moves)} up)" if moves else ""))
        for i, nr in moves.items():
            t = here[i]
            e2 = dict(t["e"], pos=[nr[0], nr[1]], size=[nr[2], nr[3]])
            try:
                v2 = self.place_sock.get_view(t["vid"])
            except Exception:                              # noqa: BLE001
                continue
            if v2 and self._seat_view(v2, e2, o):
                with self.lock:
                    t["rect"], t["e"] = nr, e2
        return dict(e, pos=[r[0], r[1]], size=[r[2], r[3]])

    def _seed_apart(self, v, e, o, app, title):
        """A seeded entry at a size no other window of `app` has
        (engine.size_apart), so the guess does not make this window the twin
        of one already on that panel. The size is the one `_seat_view` will
        give it, fitted to the work area first."""
        f = engine.fit_entry(e, o, over=self._overhang(e.get("source")))
        size = (int(round(float(f["size"][0]))),
                int(round(float(f["size"][1]))))
        new = engine.size_apart(size, v.get("id"), app, self._live_views())
        if not new or new == size:
            return e
        logline(f"seeded at a size of its own, {size[0]}x{size[1]} -> "
                f"{new[0]}x{new[1]}: {app[:18]} | {title[:30]}")
        self._resized_for_source(v)
        return dict(f, size=[new[0], new[1]])

    def _resolved_output(self, e):
        """The name of the output slot `e` resolves to now (entry_output,
        which follows the panel), or None when it cannot be asked."""
        try:
            o = entry_output(e, {x["name"]: x for x in
                                 self.place_sock.list_outputs()})
        except Exception:                                  # noqa: BLE001
            return None
        return o["name"] if o else None

    def _overhang(self, source):
        """How far a window's geometry may overhang an edge: its invisible
        decoration shadow (engine.deco_shadow), or 0 for another account's
        window, whose frame is drawn outside it and must stay visible."""
        return 0 if source else engine.deco_shadow()

    def _left_entry(self, vid, app, ident):
        """This window's OWN entry on the desk left at the last desk change,
        by the key it was learned under there, or None. Only while that key
        is still this identity's (its family base), so a window whose
        identity changed since is asked about by identity instead."""
        with self.lock:
            k, was = self.left_keys.get(vid), self.left_from
        if not k or engine.slot_base(k) != engine.kkey(app, ident):
            return None
        return engine.left_entry(was, k)

    def _family_guess(self, vid, app, ident, src, e, skey, own_unlearned,
                      left, views):
        """(key, entry) when it is NOT KNOWN WHICH SLOT A WINDOW HELD on
        the desk it came from (a login, not a desk change): its FAMILY's
        member there, paired as a set (engine.family_pairing), is the next
        best answer, since family members are interchangeable. A window
        with nothing here asks for the sibling key it would take.
        (None, None) when nothing will ask: no map, or neither a seed nor a
        dictate to come (_choose_entry's own gates)."""
        asks = (not e or own_unlearned
                or (not e.get("sticky") and left is not None))
        if not asks or not engine.surface_map()[0]:
            return None, None
        key = (skey if e and not own_unlearned
               else self._new_sibling(app, ident, vid, views))
        return key, self._family_entry(app, ident, src or "", key,
                                       {w.get("id") for w in views or ()})

    def _new_sibling(self, app, ident, vid, views):
        """The key this window would hold in its family here: one it holds
        already, else the first a LIVE window does not (engine.next_slot_key
        over the store and the live holders)."""
        base = engine.kkey(app, ident)
        live = {w.get("id") for w in views or ()}
        with self.lock:
            for k, h in self.slot_held.items():
                if h == vid and engine.slot_base(k) == base:
                    return k
            used = {k for k, h in self.slot_held.items() if h in live}
            return engine.next_slot_key(app, ident, used | set(self.kb))

    def _family_entry(self, app, ident, src, key, live):
        """The other desk's family member paired with this desk's slot
        `key` (engine.paired_other), or None. The other stores are read
        outside the lock; the pairing is made under it. A held key counts
        as a member when a `live` window (a set of ids) holds it."""
        if not key:
            return None
        there = engine.other_family(app, ident, self.kb_profile, src)
        if not there:
            return None
        base = engine.slot_base(key)
        with self.lock:
            taken = [k for k, h in self.slot_held.items()
                     if engine.slot_base(k) == base and h in live]
            return engine.paired_other(self.kb, key, there, taken)

    def _seed(self, app, v, src="", mine=None):
        """A starting slot from the SURFACE this window occupies at another
        desk, or None. engine.surface_target decides, the same definition
        `restore` uses. Logged, because silently placing from a guess is as
        bad as silently not placing: watch.log is what settles "usher or the
        human", so a seeded placement has to be distinguishable from a
        learned one in it."""
        # ONE TEST, because surface_map guarantees an empty map whenever it
        # sets `why` and a check in engine pins that. Asked before the output
        # list so a desk with no map costs one cached call and no IPC.
        if not engine.surface_map()[0]:
            return None
        try:
            outs = {o["name"]: o for o in self.place_sock.list_outputs()}
        except Exception:
            return None
        seed, why = engine.surface_target(
            app, identity(v), src, self.kb_profile, outs,
            [mine] if mine else None)
        if not seed:
            if why:
                logline(f"{why}: not seeding {app[:18]}")
            return None
        logline(f"seeded from surface `{seed['seeded_from']}`"
                + (" (the default)" if seed.get("seeded_default") else "")
                + f": {app[:18]} -> {seed['output']} "
                f"ws{tuple(seed['workspace'])}")
        return seed

    def _recognise(self, vid, app, title):
        """THE GRACE RUNS FROM RECOGNITION, NOT FROM THE MAP. A window can be
        unidentifiable for a long time after it appears: a terminal that has to
        wait for a keyring to be unlocked before its ssh connects and the
        remote tmux paints a banner is a bare shell until then, and its real
        title can arrive minutes later. Measuring the grace from the map meant
        that window was already past it, so it was never placed and the human
        had to do it by hand.

        So the FIRST time a window can be recognised, restart its grace and
        feed the settle clock, exactly as if it had just mapped, because from
        usher's point of view it just has. This needs no model of the sequence,
        no knowledge of keyrings or agents, and no new persistent state: it
        simply stays willing to place a window until it has had one real
        chance. Still bounded, since the place check still governs."""
        self.identified.add(vid)
        late = time.time() > self.deadline.get(vid, 0)
        self.deadline[vid] = time.time() + PLACE_GRACE
        with self.lock:
            self.st["last_map"] = time.time()
        if late:
            logline(f"recognised late, re-graced: {app[:16]} | {title[:34]}")

    def _seat_view(self, v, e, o):
        """Move the view onto its remembered slot (unless it is already exactly
        there), carry the invert with it, and say so in the log."""
        vid = v["id"]
        app, title = app_of(v), engine.log_title(v)
        # A CELL THIS DESK DOES NOT HAVE IS NOT A PLACEMENT, it is a window
        # put where no workspace navigation reaches it. Measured live: wayfire
        # accepts a geometry past the edge of the virtual desktop exactly as
        # asked, and the read-back then CONFIRMS it, so nothing downstream can
        # catch this. Left where it opened instead, which is what every other
        # slot usher cannot honour already gets.
        # ONCE PER WINDOW, NOT PER EVENT, and for the slot ledger's reason: a
        # browser renames constantly, so logging a standing condition here
        # unconditionally turns it into a line a second.
        if not engine.cell_fits(e, {o["name"]: o}):
            with self.lock:
                _first = vid not in self.cell_said
                if _first:
                    self.cell_said.add(vid)
            if _first:
                _ws = o.get("workspace") or {}
                logline(f"slot is off this desk's grid, left in place: "
                        f"{app} ws{tuple(e['workspace'])} outside "
                        f"{_ws.get('grid_width')}x{_ws.get('grid_height')}")
            return
        # FITTED TO THE WORK AREA, so a slot learned off its panel or under
        # thinner bars still lands where it can be seen (engine.fit_entry).
        # Before everything below, so the "already there" test, the request
        # and the read-back all mean the same rect.
        e = engine.fit_entry(e, o, over=self._overhang(e.get("source")))
        # Skip if already exactly there (init-place over an in-place session
        # would otherwise re-issue every window). The event view carries
        # geometry for init (list_views); a freshly-mapped view may not, and
        # then we place unconditionally, which is what a new window wants.
        g = v.get("geometry")
        if g:
            t = target_geometry(e, o)
            if (g.get("x") == t["x"] and g.get("y") == t["y"] and
                    g.get("width") == t["width"] and
                    g.get("height") == t["height"] and
                    v.get("output-name") == o["name"]):
                self.placed.add(vid)
                # Invert and fullscreen follow the WINDOW, not the move, so
                # they are re-applied even when nothing needed moving. placed
                # dedups, so each fires once per map and never fights a later
                # Super+N or F11.
                self._restate(vid, e)
                return
        self._guard_record(vid, g, e, o)
        # A MOVE ONTO ANOTHER OUTPUT TAKES FOCUS (wayfire focuses a view
        # moved to the active output). Once a re-place has given focus back,
        # it stays where the person had it: see _give_focus_back.
        crossing = bool(v.get("output-name")) and \
            v.get("output-name") != o["name"]
        prior = self.focused
        place(self.place_sock, vid, e, o)
        # THE LAST PLACEMENT'S CLOSED WATCH IS FOR ANOTHER SLOT. Kept, a size
        # change during THIS move reads as a put-back against it and seats
        # the window back where it was (dragonfly 2026-12-11 20:20: two work
        # browser windows placed by a guess, named, re-placed onto their
        # surfaces, and put straight back onto the guess).
        with self.lock:
            self.watched.pop(vid, None)
        if crossing and prior not in (None, vid) and \
                time.time() < self.focus_kept:
            self.place_sock.set_focus(prior)
            logline(f"focus kept on view {prior} across the move of view "
                    f"{vid} to {o['name']}")
        self.placed.add(vid)
        self._restate(vid, e)
        msg = (f"placed  {app[:18]:18} {e['output']} "
               f"ws{tuple(e['workspace'])} | {title[:32]}"
               f"{' [inv]' if e.get('inverted') else ''}"
               f"{' [full]' if e.get('fullscreen') else ''}")
        print(msg, flush=True)
        # ALSO to the log. The autostart discards the worker's stdout, so a
        # per-window placement left no trace anywhere, and the only record of
        # placement was the init-placed COUNT. Reconstructing why one window
        # was not placed then depends entirely on the history ring, which
        # samples on capture and cannot say whether usher acted or the human
        # did. This is the line that answers that next time.
        logline(msg)
        # ...and `placed` still only means ASKED, which is why the read-back
        # below exists. The word is deliberately NOT reworded: this repo's
        # notes quote it verbatim in a dozen places, and the failure gets its
        # own lines rather than making every existing quotation false.
        with self.lock:
            n = self.place_tries.get(vid, 0)
            self.place_tries[vid] = n + 1
        self._verify_later(vid, e, o, n)
        return True

    def _verify_later(self, vid, e, o, n):
        """Arm a read-back of the placement just issued for vid, n having been
        issued before it. Past the retry budget, nothing is armed and the last
        attempt simply stands."""
        if vid is None or n >= len(PLACE_VERIFY):
            return
        with self.lock:
            self.verify[vid] = {"e": e, "o": o,
                                "due": time.time() + PLACE_VERIFY[n],
                                "tp": vid in self.transpose_vids}

    def _verify_one(self, vid, item):
        """Read one issued placement back, and re-place it if it did not land.

        Runs on the placer thread, so the re-read uses place_sock's one
        writer, and it RE-READS rather than trusting the view dict it was
        handed, for the same reason the identity retry does: the payload
        describes the instant it fired and the whole question here is what
        happened AFTERWARDS."""
        v = self._fresh_view(vid)
        if v is None:
            return             # the window is gone: nothing left to verify
        e, o = item["e"], item["o"]
        if item.get("late"):
            # AGAIN EVERY LATE_EVERY while the watch is open, counting the
            # corrections against the watch's own budget (LATE_FIXES); a
            # re-seat that armed its own read-back keeps that slot instead
            fixes = item.get("fixes", 0) + (1 if self._late_look(v, e, o)
                                            else 0)
            with self.lock:
                if fixes < LATE_FIXES and \
                        time.time() + LATE_EVERY <= item.get("until", 0):
                    self.verify.setdefault(vid, dict(
                        item, fixes=fixes, due=time.time() + LATE_EVERY))
                elif vid not in self.verify:
                    # THE WATCH CLOSES, but its slot is kept until LATE_CAP
                    # from the landing: a put-back that comes after it went
                    # quiet reopens it (_size_changed). Measured on dragonfly
                    # 2026-11-13 20:16: three Chrome windows put back their
                    # laptop widths after the 10s floor and were corrected
                    # only by the next 5s visibility pass, 21s on.
                    self.watched[vid] = dict(item, fixes=fixes)
                    self.transpose_vids.discard(vid)
                    if vid in self.guard and \
                            not self.guard[vid]["settled_at"]:
                        self.guard[vid]["settled_at"] = time.time()
            return
        if placement_landed(v, e, o):
            # IT STUCK, which is the overwhelmingly common case and says
            # nothing worth logging. LATE LOOKS follow (_late_look).
            now = time.time()
            with self.lock:
                self.verify[vid] = dict(item, late=True,
                                        due=now + LATE_EVERY,
                                        until=now + PLACE_LATE,
                                        cap=now + LATE_CAP)
            return
        app, title = app_of(v), engine.log_title(v)
        with self.lock:
            n = self.place_tries.get(vid, 0)
        if n >= len(PLACE_VERIFY):
            # GIVING UP IS SAID OUT LOUD. The window is left where it is
            # rather than fought over, and the one thing that must not happen
            # is this passing for success, which is the whole bug.
            logline(f"place did not take after {n} tries, left where it is: "
                    f"{app[:18]} | {title[:28]}")
            with self.lock:
                self.transpose_vids.discard(vid)
            return
        # ONLY THE SIZE MISSED: the window is where we put it and kept a
        # larger size of its own (a Chrome window moved to another monitor
        # takes the size it last had there). The decision is made, so the
        # same placement is RE-ISSUED here rather than sent back through the
        # gates, which a dock's one-time entitlement has already passed and
        # would now refuse. On the same monitor the size is honoured.
        if placement_landed(v, e, o, size=False):
            logline(f"size did not take (try {n}), re-sizing: "
                    f"{app[:18]} | {title[:34]}")
            self._seat_view(v, e, o)
            return
        logline(f"place did not take (try {n}), re-placing: "
                f"{app[:18]} | {title[:34]}")
        with self.lock:
            # Clearing `placed` is what lets _place_view consider it again;
            # it re-runs every gate (grace, place, the slot ledger), so
            # a retry can never place something a first attempt may not.
            self.placed.discard(vid)
            self.pending[vid] = {"v": v, "refetch": True, "due": time.time()}

    def _size_changed(self, v):
        """A window's geometry changed. If it was just placed (its late look
        is pending) and its size is no longer the one it was given, bring
        the late look forward to SIZE_SETTLE from now.

        THE PUT-BACK IS ITSELF AN EVENT, so waiting PLACE_LATE for it is
        only the fallback. Measured on dragonfly 2026-11-13: a Chrome window
        moved to DP-7 at 16:08:04 put back its old size within seconds and
        was not corrected until 16:08:30; with this the correction follows
        the put-back by about SIZE_SETTLE. Cheap enough for every geometry
        event: one dict lookup unless a late look is pending."""
        vid = v.get("id")
        now = time.time()
        self._oversize_soon(v, now)
        said = None
        with self.lock:
            item = self.verify.get(vid)
            if not item:
                # A CLOSED WATCH REOPENS on a put-back within LATE_CAP of the
                # landing, with its fixes so far, so the budget still bounds
                # a window that keeps putting its size back.
                rec = self.watched.get(vid)
                if (rec and now < rec.get("cap", 0)
                        and rec.get("fixes", 0) < LATE_FIXES
                        and engine.size_put_back(v, rec["e"])):
                    self.watched.pop(vid, None)
                    if rec.get("tp"):
                        self.transpose_vids.add(vid)
                    self.verify[vid] = dict(
                        rec, late=True, due=now + SIZE_SETTLE,
                        until=min(rec["cap"], now + LATE_QUIET))
                    return
                # PAST EVERY WATCH: the put-back guard (PUTBACK_GUARD)
                said = self._guard_check(v, now)
        if not item:
            if said:
                logline(said)
            return
        with self.lock:
            if not item.get("late"):
                return
            # ANY change keeps the watch open until LATE_QUIET after it,
            # within LATE_CAP of the landing
            item["until"] = min(item.get("cap", now),
                                max(item.get("until", 0), now + LATE_QUIET))
            if engine.size_put_back(v, item["e"]):
                item["due"] = min(item["due"], now + SIZE_SETTLE)

    def _guard_record(self, vid, g, e, o):
        """A SWEEP is re-placing `vid` from geometry `g` onto slot `e`:
        remember the size it had (its size on the desk it left) for the
        put-back guard. Only for a sweep's windows, only the first time in
        that sweep, and only when the two sizes differ by more than
        SIZE_BACK, since otherwise nothing could tell a put-back apart."""
        if not g or "width" not in g or "height" not in g:
            return
        prev = (g["width"], g["height"])
        if not engine.size_put_back({"geometry": g}, e):
            return
        with self.lock:
            if vid in self.transpose_vids and vid not in self.guard:
                self.guard[vid] = {"e": e, "o": o, "prev": prev,
                                   "placed_at": time.time(),
                                   "settled_at": 0.0, "fixes": 0}

    def _guard_check(self, v, now):
        """THE PUT-BACK GUARD, called with the lock held for a size change
        no watch covers. If `v` went back to its size from before the
        sweep, hand it to the late watch to restore its slot's size (or,
        with the guard off, only say so), and return the LOUD line to log;
        None when the guard has nothing to say."""
        vid = v.get("id")
        rec = self.guard.get(vid)
        if not rec or rec["fixes"] >= GUARD_FIXES:
            return None
        if not engine.size_returned_to(v, rec["prev"], rec["e"]):
            return None
        rec["fixes"] += 1
        if PUTBACK_GUARD:
            self.verify[vid] = {"e": rec["e"], "o": rec["o"], "late": True,
                                "due": now + SIZE_SETTLE,
                                "until": now + LATE_QUIET,
                                "cap": now + LATE_CAP, "fixes": 0,
                                "tp": False}
        return engine.guard_line(v, rec, now, PUTBACK_GUARD, GUARD_FIXES)

    def _oversize_soon(self, v, now):
        """A GEOMETRY EVENT that leaves a window larger than its panel's
        work area brings the visibility pass forward to SIZE_SETTLE, so the
        refit follows the growth rather than the next VISIBLE_EVERY tick.
        Against the outputs the last pass read, so it costs no IPC here
        (this runs on the event thread; place_sock is the placer's)."""
        outs = self.vis_outs
        if not outs:
            return
        try:
            fit = engine.oversize_fit(v, outs, shadow=self._overhang(
                "marked" if v.get("security-context") else ""))
        except Exception:                                  # noqa: BLE001
            fit = None
        if fit:
            self.visible_due = min(self.visible_due, now + SIZE_SETTLE)

    def _late_look(self, v, e, o):
        """PLACE_LATE after a placement landed: has the app PUT BACK an old
        size? If so the size is given again, which a second time sticks,
        bounded by the same budget as every retry, since re-seating counts.

        IT ASKS ONLY ABOUT SIZE, and that is the whole difference from the
        read-backs above. Those run within seconds, before anyone could have
        switched workspace; ten seconds later they may have. Measured on
        dragonfly 2026-11-13: the first version judged position too, against
        the output AS IT WAS when placed, and after a workspace switch read
        every window on the desk as not having landed and re-placed all 21.

        BUT A PUT-BACK SIZE COMES WITH A PUT-BACK POSITION, so the window
        goes back onto its SLOT, size and position, against fresh outputs.
        The second version resized it where it was, which was where the app
        had just moved it: three windows read as not landed a second later
        and took a further round (dragonfly 2026-11-13 17:05:40). A window
        now on another output is still left alone."""
        if v.get("output-name") != o.get("name") or \
                not engine.size_put_back(v, e):
            return False
        try:
            outs = {x["name"]: x for x in self.place_sock.list_outputs()}
        except Exception:                                  # noqa: BLE001
            return False
        o2 = outs.get(o.get("name"))
        if not o2:
            return False
        logline(f"size put back after it took, re-placing: "
                f"{app_of(v)[:18]} | {engine.log_title(v)[:34]}")
        self._seat_view(v, e, o2)
        return True

    def _restate(self, vid, e):
        """Re-apply the window STATE a geometry move does not carry: the
        colour-invert shader, and fullscreen. Both are only ever set, never
        cleared (see apply_fullscreen), and both belong here rather than inside
        the move branch: a window an app already restored at its target
        position is matched-but-not-moved and must still get its state back,
        which is exactly the bug that made invert "forget some"."""
        if e.get("inverted"):
            apply_invert(self.place_sock, vid)
        if e.get("fullscreen"):
            apply_fullscreen(self.place_sock, vid)

    def _placer_loop(self):
        """Settle-debounce placer. Moves a window only once its title has been
        QUIET for TITLE_QUIET: a restoring client churns its title as tabs
        load, and reconfiguring it mid-restore can make it drop the window. The
        event loop only records the latest view + a due time in `pending`; this
        thread does the actual place when the churn stops, reusing place_sock
        (nothing else touches it once init is done, so it has one writer)."""
        streak = 0
        while True:
            time.sleep(0.1)
            try:
                self._placer_step()
            except Exception as e:                         # noqa: BLE001
                streak += 1
                self._loop_failed("placer", e, streak)
            else:
                streak = 0

    def _placer_step(self):
        """One placer tick. Separate from the loop so the loop can guard the
        WHOLE of it: see _loop_failed."""
        now = time.time()
        ready = []
        with self.lock:
            for vid in list(self.pending):
                if vid in self.placed:
                    self.pending.pop(vid, None)
                elif now >= self.pending[vid]["due"]:
                    ready.append(self.pending.pop(vid))
        for item in ready:
            v = item["v"]
            if item.get("refetch"):
                v = self._fresh_view(v.get("id")) or v
            self._try_place(v)
        # Read back placements already issued. AFTER the places above, so
        # one issued on this very tick is never verified before the
        # compositor has had its delay to apply it.
        checks = []
        with self.lock:
            for vid in list(self.verify):
                if now >= self.verify[vid]["due"]:
                    checks.append((vid, self.verify.pop(vid)))
        for vid, item in checks:
            self._guarded("verify", self._verify_one, vid, item)
        with self.lock:
            again = self.st.pop("recheck", False)
        if again:
            self._recheck_all()
        self._guarded("focus", self._give_focus_back)
        self._guarded("stacking", self._give_stacking_back)
        self._guarded("stacking", self._give_login_stacking)
        if now >= self.visible_due:
            self.visible_due = now + VISIBLE_EVERY
            self._guarded("visible", self._ensure_visible)
            # BEFORE the nudge: it compares sizes with the last pass, which
            # the nudge then overwrites with this one's
            self._guarded("probe", self._probe_chrome_frame)
            self._guarded("unique", self._ensure_unique_sizes)

    def _ensure_unique_sizes(self):
        """No two windows that size must tell apart keep the same size
        (engine.nudge_scope, engine.size_nudges).

        NOT DURING A DISPLAY CHANGE, when windows are parked and being
        swept. WHILE PLACING, ONLY A WINDOW NOBODY CAN NAME YET moves: one
        still waiting on its identity, on its account's shared fallback, or
        placed by a guess. Those are the ones a tie keeps unnamed, and a
        login is when ties appear: Chrome fits each restored window to one
        screen, so two windows larger than it come back as twins (dragonfly
        2026-12-17: 2666x1652 and 2618x1633 both restored at 2604x1511,
        and one waited 105s to be named because this pass waited for the
        place clock to settle). A window about to be placed, or already
        named, keeps its size and claims it, so the unnamed twin gives
        way."""
        if self._in_transition():
            self.size_prev = {}
            return
        placing = self._placing_now()
        with self.lock:
            due = set(self.pending)
        sock = self.place_sock
        views = [v for v in self._live_views() if not is_transient(v)]
        if not views:
            return
        scope = set(engine.nudge_scope(views, identity))
        within = [v for v in views if v.get("id") in scope]
        fixed = {v.get("id") for v in within
                 if v.get("id") in due
                 or (placing and not self._unnamed(v))}
        plan = engine.size_nudges(within, self.size_prev, self.size_tried,
                                  fixed)
        self.size_prev = {
            v.get("id"): (int(round(v["geometry"]["width"])),
                          int(round(v["geometry"]["height"])))
            for v in views if (v.get("geometry") or {}).get("width")}
        byid = {v.get("id"): v for v in views}
        for vid, (w, h) in plan:
            v = byid[vid]
            g = v["geometry"]
            self.size_tried.add((vid, self.size_prev[vid]))
            sock.send_json({
                "method": "window-rules/configure-view",
                "data": {"id": vid, "output_id": v.get("output-id"),
                         "geometry": {"x": g["x"], "y": g["y"],
                                      "width": w, "height": h}}})
            logline(f"nudged to a size of its own, "
                    f"{int(g['width'])}x{int(g['height'])} -> {w}x{h}: "
                    f"{app_of(v)[:18]} | {engine.log_title(v)[:30]}")
            self._resized_for_source(v)

    def _probe_chrome_frame(self):
        """RESIZE AND WATCH (engine.frame_probe_start/check): an unnamed
        Chrome window of ours whose profile's title-bar style has no frame
        is shrunk a few pixels, once, and the one recorded window Chrome
        then records as changed by exactly that names it and gives its
        style's frame. One at a time; never during a display change; the
        size nudge leaves a probed window alone."""
        if self._in_transition():
            self.frame_probe = None
            return
        views = [v for v in self._live_views() if not is_transient(v)]
        p = self.frame_probe
        if p:
            v = next((x for x in views if x.get("id") == p["vid"]), None)
            g = (v or {}).get("geometry") or {}
            got = engine.frame_probe_check(
                p, (g["width"], g["height"]) if v and g.get("width")
                else None, chrome.chrome_session_sizes(), time.time())
            if got[0] == "wait":
                return
            self.frame_probe = None
            what = (f"named it, and learned the frame for title-bar style "
                    f"`{got[1]}`" if got[0] == "named" else
                    {"moved": "it is not at the size it was given, so "
                              "nothing is learned",
                     "gone": "it closed first",
                     "timeout": f"Chrome recorded no matching resize in "
                                f"{engine.PROBE_WAIT:.0f}s"}[got[0]])
            _who = (f"{app_of(v)[:18]} | {engine.log_title(v)[:30]}"
                    if v else f"view {p['vid']}")
            logline(f"chrome: resize-and-watch {what}: {_who}")
            if got[0] == "named":
                with self.lock:
                    self.st["recheck"] = True
            return
        p = engine.frame_probe_start(views, self.size_prev,
                                     self.probe_tried, time.time())
        if not p:
            return
        v = next(x for x in views if x.get("id") == p["vid"])
        g = v["geometry"]
        self.probe_tried.add(p["vid"])
        # THE NUDGE MUST NOT ALSO RESIZE IT, or the delta is not ours
        self.size_tried.add((p["vid"], (int(round(g["width"])),
                                        int(round(g["height"])))))
        self.place_sock.send_json({
            "method": "window-rules/configure-view",
            "data": {"id": p["vid"], "output_id": v.get("output-id"),
                     "geometry": {"x": g["x"], "y": g["y"],
                                  "width": p["size"][0],
                                  "height": p["size"][1]}}})
        self.frame_probe = p
        logline(f"chrome: resized an unnamed window by "
                f"{p['delta'][0]},{p['delta'][1]} to learn its profile's "
                f"frame: {app_of(v)[:18]} | {engine.log_title(v)[:30]}")

    def _unnamed(self, v):
        """Can nobody say which window this is yet? Pending (no identity),
        on its account's shared fallback, or placed from a guess."""
        if engine.unidentified(v):
            return True
        if engine.shared_ident(app_of(v), identity(v), engine.source_of(v)):
            return True
        with self.lock:
            return v.get("id") in self.seeded_as

    def _resized_for_source(self, v):
        """Usher changed the size of `v`: if it is another account's window,
        that account's answer about it may change, so it is asked again
        once Chrome has saved the size (engine.source_refresh_plan), and its
        earlier `-` answers stop counting against it."""
        src = engine.source_of(v)
        if not src:
            return
        self.src_resized[src] = time.time()
        tl = engine.toplevel_identifier_of(v)
        if tl:
            self.src_dashed.pop((src, tl), None)

    def _ensure_visible(self):
        """NO WINDOW IS LEFT WHERE IT CANNOT BE SEEN, whatever put it there.

        Every path that leaves a window alone (a refused slot, an off-grid
        slot, a desk with no map) used to leave it wherever it was, and three
        of those were invisible on one desk in one day: a parked window that
        lost a shared slot sat on the null output, a slot learned mostly off
        its panel restored Signal off-screen, and a grid shrank under windows.
        So the RESULT is checked (engine.visibility) and a window failing it
        is put on this desk (engine.rescue_slot): its surface, its cell's
        surface, the default, else its own cell or the built-in panel.

        NOT DURING A DISPLAY CHANGE, when windows are legitimately parked
        and the layout is not yet true. BOUNDED PER WINDOW, so something that
        keeps pushing a window away is reported rather than fought."""
        if self._in_transition():
            return
        sock = self.place_sock
        _outs, _views, stable = engine.stable_views(sock)
        if not stable:
            return        # the viewport moved while we looked; next pass
        outs = {o["name"]: o for o in _outs}
        self.vis_outs = outs
        surfaces, _why = engine.surface_map()
        dflt = engine.surface_default()
        # SEEN TWICE BEFORE IT IS MOVED: a window genuinely out of sight stays
        # out of sight, and one a single read got wrong does not, so a rescue
        # needs the same verdict on two passes VISIBLE_EVERY apart. Cheap
        # against a stray read moving every window on the desk.
        suspect, self.unseen = self.unseen, set()
        for v in _views:
            # A MINIMIZED window is hidden on purpose, and one the user's
            # exclude rules name is one usher never places.
            if ((v.get("parent", -1) or -1) != -1 or v.get("minimized")
                    or is_transient(v)):
                continue
            why = engine.visibility(v, outs)
            vid = v.get("id")
            # VISIBLE BUT LARGER THAN ITS PANEL is the other half of the
            # invariant: refit in place (engine.oversize_fit), under the
            # same seen-twice and per-window bound as a rescue
            fit = None if why else engine.oversize_fit(
                v, outs, shadow=self._overhang(
                    "marked" if v.get("security-context") else ""))
            if not why and not fit:
                continue
            why = why or "larger than its panel's work area"
            # ASKED AGAIN PER WINDOW, not once above: the IPC this loop just
            # made can stall for seconds while outputs come and go, and on
            # dragonfly 2026-11-12 a rescue that passed the check before an
            # undock ran two seconds INTO it, moving windows parked on the
            # null output onto the old desk's map and grid.
            if self._in_transition():
                return
            self.unseen.add(vid)
            # SEEN TWICE only for a window that cannot be SEEN: a position
            # read during a workspace switch can be wrong, a size cannot,
            # so a window larger than its panel is refit on first sight
            if vid not in suspect and not fit:
                continue
            n = self.rescued.get(vid, 0)
            if n >= RESCUE_TRIES:
                if n == RESCUE_TRIES:
                    logline(f"still not "
                            f"{'fitting' if fit else 'visible'} after {n} "
                            f"rescue(s), giving "
                            f"up: {app_of(v)[:18]} | "
                            f"{engine.log_title(v)[:30]} ({why})")
                    self.rescued[vid] = n + 1
                continue
            app = app_of(v)
            if fit:
                o = outs[fit["output"]]
                place(sock, vid, fit, o)
                self.rescued[vid] = n + 1
                _g = v.get("geometry") or {}
                logline(f"refit to {o['name']}'s work area, it was larger: "
                        f"{app[:18]} {int(_g.get('width', 0))}x"
                        f"{int(_g.get('height', 0))} -> "
                        f"{int(fit['size'][0])}x{int(fit['size'][1])} | "
                        f"{engine.log_title(v)[:30]}")
                continue
            try:
                others = engine.other_profile_entries(
                    app, identity(v) or "", self.kb_profile,
                    engine.window_origin(v.get("pid"))[0] or "")
            except Exception:                              # noqa: BLE001
                others = []
            tgt = engine.rescue_slot(v, outs, others, surfaces, dflt)
            if not tgt:
                continue
            o = outs[tgt["output"]]
            place(sock, vid, tgt, o)
            self.rescued[vid] = n + 1
            logline(f"rescued, it could not be seen ({why}): {app[:18]} -> "
                    f"{o['name']} ws{tuple(int(x) for x in tgt['workspace'])}"
                    + (f" surface `{tgt['seeded_from']}`"
                       if tgt.get("seeded_from") else "")
                    + f" | {engine.log_title(v)[:30]}")

    def _fresh_view(self, vid):
        """The compositor's CURRENT view dict for vid, or None if it is gone.
        A retry has to re-read: the payload an event handed us describes the
        instant it fired, and the whole reason for retrying is that something
        about the window was not readable yet. Runs on the placer thread, which
        is the one writer place_sock has."""
        if vid is None:
            return None
        try:
            for v in self.place_sock.list_views(filter_mapped_toplevel=True):
                if v.get("id") == vid:
                    return v
        except Exception as e:
            logline(f"refetch view {vid}: {e}")
        return None

    def _live_views(self):
        """Every mapped toplevel right now, or [] if the list could not be
        read (the no-evidence answer, see _live_ids)."""
        try:
            return list(self.place_sock.list_views(
                filter_mapped_toplevel=True))
        except Exception as e:
            logline(f"live view list: {e}")
            return []

    def _live_ids(self):
        """The ids of every mapped toplevel right now, or an EMPTY set if the
        list could not be read. Empty is the no-evidence answer `live_holder`
        refuses on, so a failure here costs a placement rather than handing a
        held slot away. Runs on the placer thread, place_sock's one writer."""
        try:
            return {v.get("id") for v in
                    self.place_sock.list_views(filter_mapped_toplevel=True)}
        except Exception as e:
            logline(f"live view list: {e}")
            return set()

    def _recheck_all(self):
        """Give every live window another chance at placement, because what
        usher KNOWS just changed rather than what the windows are doing.

        AN EVENT-DRIVEN DECISION HAS TO BE RE-RUN WHEN ITS INPUTS CHANGE, not
        only when its subject moves. A window is considered when it maps or
        renames, which is right while the store is fixed and WRONG the moment
        the store changes underneath it: a Chrome window becomes identifiable
        when its session file catches up or its slot is re-keyed, and nothing
        tells us, because the window is not doing anything. One whose title has
        settled emits no further events at all.

        Cheap and bounded: `placed` already dedups, so anything that landed is
        a set lookup, and the grace still governs the rest. Runs on the placer
        thread because place_sock has exactly one writer."""
        try:
            views = self.place_sock.list_views(filter_mapped_toplevel=True)
        except Exception as e:
            logline(f"recheck: {e}")
            return
        # THE SIZE NEEDS THE WHOLE SET, which is why it runs here and not in
        # the plugin: a plugin is handed ONE view and cannot see which sizes
        # the others share. Done before the placement loop so a view it names
        # is placeable on this very pass.
        engine.note_chrome_sizes(views)
        n = 0
        for v in views:
            try:
                if self._try_place(v):
                    n += 1
            except Exception as e:
                logline(f"recheck place error: {e}")
        if n:
            logline(f"re-checked after a store change: placed {n} window(s)")

    # --- capture -------------------------------------------------------------

    def _capture_loop(self):
        """Every second: pick up config edits, publish status, and write a
        snapshot once the layout has been quiet for DEBOUNCE."""
        cap = connect()
        seen = {"inv": store_mtime(INVERT_STORE),
                "exc": store_mtime(EXCLUDE_FILE),
                "inc": store_mtime(INCLUDE_FILE),
                "arm": store_mtime(ARM_FILE),
                "forget": store_mtime(FORGET_FILE),
                "undo": store_mtime(UNDO_FILE),
                "capture": store_mtime(CAPTURE_FILE),
                "redisplay": store_mtime(REDISPLAY_FILE),
                "sweep": store_mtime(SWEEP_FILE),
                "plugins": plugins_sig(),
                "chrome": chrome.session_sig()}
        errstreak = pollstreak = 0
        while True:
            # UNDER ITS OWN GUARD, since a stat or the lock failing must not
            # end the thread; the plain second is the fallback.
            try:
                self._nap(seen)
            except Exception:                              # noqa: BLE001
                time.sleep(1)
            # THESE THREE SAT OUTSIDE THE GUARD BELOW, so anything they
            # failed to catch internally killed the capture thread and
            # snapshots simply stopped. The tick still proceeds to the
            # capture step afterwards: that work is independent of the polls,
            # and it is the half whose loss costs the layout.
            try:
                self._poll_files(seen)
                self._poll_held()
                self._poll_sweep_wait(cap)
                cap = self._poll_outputs(cap)
                # AND THE PROFILE, not just the output NAMES that poll
                # compares. A desk change that keeps the names is invisible to
                # it: same connector, same resolution, a DIFFERENT monitor,
                # which is two docks reached through one port. `hwdp id` is
                # EDID-derived so it differs, nothing moves, so nothing
                # dirties the store, so `_capture_once` (the drift detector's
                # only other caller) is never due: the wrong desk's store
                # stays loaded AND goes on being written, which is the
                # cross-contamination the profile binding cannot see because
                # it only guarantees we write where we LOADED from.
                #
                # PRECEDENCE IS THE CAPTURE STEP'S, ordered exactly as it
                # orders them, so an arriving monitor is laid out before
                # anything adopts. Costs at most one subprocess per
                # PROFILE_TTL, which the id cache bounds.
                if not self._in_transition():
                    self._profile_drift()
                if not self._in_transition():
                    self._poll_surfaces(cap)
                if not self._in_transition():
                    self._sources_due()
                self._seed_focus(cap)
                self._write_status()
                if not self._in_transition():
                    self._poll_stacking(cap)
                pollstreak = 0
            except Exception as e:                         # noqa: BLE001
                pollstreak += 1
                self._loop_failed("poll", e, pollstreak)
            with self.lock:
                due = (self.st["dirty"]
                       and time.time() - self.st["last"] >= DEBOUNCE)
            if not due:
                continue
            # A transient IPC timeout (the compositor stalls under a slow
            # login) must not kill this thread: leave st["dirty"] set and the
            # next tick retries. Without the guard the capture thread died
            # silently and snapshots simply stopped.
            try:
                self._capture_once(cap)
                errstreak = 0
            except Exception as e:
                errstreak += 1
                cap = self._capture_failed(e, cap, errstreak)

    def _nap(self, seen):
        """The capture loop's one-second tick, cut short by hwdp's request
        to re-place, or while a re-place waits on the grid. hwdp U9: the
        loop's 1s sleep was most of the time between hwdp telling usher and
        usher placing anything (up to a second, on a path the person is
        waiting on).

        A REQUEST CUTS IT SHORT WHETHER OR NOT A CHANGE IS IN FORCE (hwdp
        U12). It used to need one, which held while hwdp's hook ran after
        the integrator's: by then this loop had polled the outputs. Started
        ALONGSIDE, the hook can arrive first, since an arriving monitor is
        seen only by that one-second poll (wayfire sends no output-added),
        and the request then sat out the rest of the second. A stat per
        0.1s is the whole cost."""
        end = time.time() + 1.0
        while True:
            step = min(NAP_STEP, end - time.time())
            if step <= 0:
                return
            time.sleep(step)
            with self.lock:
                waiting = self.sweep_wait is not None
            if waiting or (store_mtime(REDISPLAY_FILE)
                           != seen["redisplay"]):
                return

    def _follow_pins(self, why):
        """Move the loaded store's pins to where their surfaces are now
        (engine.follow_pins), and say so. Call with the lock held. A map
        that cannot be read moves nothing."""
        try:
            m, bad = engine.surface_map()
        except Exception:                                  # noqa: BLE001
            return 0
        if bad or not m:
            return 0
        n = engine.follow_pins(self.kb, m, engine.panel_map())
        if n:
            self.st["dirty"] = True
            logline(f"{why}: {n} pin(s) moved with their surface")
        return n

    def _poll_surfaces(self, sock=None):
        """Act on an edit to THIS desk's surface map like a desk change:
        hold learning and re-place every window, so each goes to its
        surface where the map now puts it (slot_drifted, in _place_view).

        THE HOLD IS THE POINT, and it has to come first: the capture
        re-records which surface each window sits in under the CURRENT map,
        so after an edit the first capture would re-label windows still at
        their old positions with whatever surface now covers that spot, and
        the intent ("this window belongs in `product`") would be gone before
        anything acted on it. This runs before the capture step in the same
        pass, and the map is cached, so the capture cannot see a newer map
        than this did.

        ONLY THE LOADED DESK'S OWN MAP. hwdp answers for the desk it sees, so
        across a desk change the map changes too; that is the adoption's to
        handle, and here the new map only becomes the baseline. A map that
        could not be read concludes nothing."""
        # AND THE GRID, because a map and its grid arrive separately: a map
        # naming a cell the grid lacks cannot be honoured until the grid
        # has it, and nothing else re-places when the grid arrives with the
        # map unchanged (dragonfly 2026-11-18: the 4x3 map at 20:02, the
        # grid minutes later, and only a hand repair put the windows in).
        grid = geo = None
        if sock is not None:
            try:
                outs = sock.list_outputs()
                grid = tuple(sorted(
                    (o["name"], (o.get("workspace") or {}).get("grid_width"),
                     (o.get("workspace") or {}).get("grid_height"))
                    for o in outs))
                geo = tuple(sorted(
                    (o["name"], round((o.get("geometry") or {}).get(
                        "width", 0)), round((o.get("geometry") or {}).get(
                            "height", 0))) for o in outs))
            except Exception:                              # noqa: BLE001
                grid = geo = None
        # A MAP THAT CHANGED BECAUSE THE OUTPUTS DID IS NOT AN EDIT. hwdp
        # resolves surfaces against the outputs switched on now, so while a
        # monitor is still being rotated or resized the map moves with it.
        # Read as an edit, the pins were rewritten by a passing layout, which
        # loses them (dragonfly 2026-12-11 20:01: usher started before
        # kanshi rotated DP-7, read it as a 3840x2160 landscape, moved four
        # pins into it, then swept the desk mid-login when the real map
        # "changed"). So the map is only judged once the outputs' sizes have
        # held for SURFACE_SETTLE; until then it is only the baseline.
        now = time.time()
        with self.lock:
            if geo is not None and geo != self.surface_geo:
                self.surface_geo, self.surface_geo_at = geo, now
            unsettled = (geo is not None
                         and now - self.surface_geo_at < SURFACE_SETTLE)
            fresh = self.surface_fresh_owed and not unsettled
            if unsettled:
                self.surface_fresh_owed = True
            elif fresh:
                self.surface_fresh_owed = False
        try:
            m, why = engine.surface_map(fresh=fresh)
            if why:
                return
            sig = engine.surface_sig(m, engine.surface_default())
            prof = engine.profile_id()
        except Exception:                                  # noqa: BLE001
            return
        # A MAP THAT DESCRIBES ANOTHER DESK IS NOT AN EDIT EITHER. hwdp reads
        # the connectors itself, so its map can change before the
        # compositor's outputs do (dragonfly 2026-12-11 20:30, a dock: the
        # map named the new monitors a second before wayfire had them, and
        # was swept as an edit). So a changed map counts only when every
        # output it names is one the compositor has, and when hwdp, asked
        # afresh, still names the loaded desk.
        if not unsettled and geo is not None:
            names = {g[0] for g in geo}
            if any(sl.get("output") not in names for sl in m.values()):
                unsettled = True
        if not unsettled and sig != self.surface_sig \
                and self.surface_sig is not None:
            try:
                if engine.profile_id(fresh=True) != self.kb_profile:
                    unsettled = True
            except Exception:                              # noqa: BLE001
                unsettled = True
        # A MAP THAT CHANGED BECAUSE A SCREEN WENT DARK IS NOT AN EDIT, and
        # it is not even a new baseline: the map comes back when the screen
        # wakes, and only a comparison with the map from before the sleep
        # tells an edit made in the dark from none (_surface_dark).
        if sig == self.surface_sig:
            self.dark_said = None
        elif self._surface_dark(
                now, None if geo is None else {g[0] for g in geo}):
            return
        with self.lock:
            if unsettled:
                self.surface_sig, self.surface_sig_for = sig, prof
                if grid is not None:
                    self.surface_grid = grid
                return
            start = self.start_follow_due and prof == self.kb_profile
            if start:
                self.start_follow_due = False
        if start:
            # A MAP EDITED WHILE NO WORKER WAS UP moves surfaces out from
            # under their pins. Asked HERE, once the outputs have settled,
            # and not at worker start, which can be before the dock is laid
            # out (see above).
            with self.lock:
                n = self._follow_pins("start")
                if n:
                    self.transition_until = time.time() + LEARN_HOLD
            if n:
                logline(f"start: re-placing {self._sweep()} window(s) "
                        f"after the pins moved")
        with self.lock:
            was, was_for = self.surface_sig, self.surface_sig_for
            self.surface_sig, self.surface_sig_for = sig, prof
            ours = prof == self.kb_profile
            gwas = self.surface_grid
            if grid is not None:
                self.surface_grid = grid
        if was is None or was_for != prof or not ours:
            return
        if was == sig and (grid is None or gwas is None or gwas == grid):
            return
        what = ("surface map changed" if was != sig
                else "grid changed under the surface map")
        with self.lock:
            self.transition_until = time.time() + LEARN_HOLD
            self._follow_pins(what)
        n = self._sweep()
        logline(f"{what}: re-placing {n} window(s)")

    def _surface_dark(self, now, names=None):
        """True while a surface map that changed must not be judged,
        because an output the compositor still has (`names`, None for any)
        is powered off, or was within POWER_SETTLE.

        DPMS IS NOT A DISPLAY CHANGE. hwdp resolves surfaces against the
        outputs reported switched on, and a powered-off output reports
        `Enabled: no`, so its surfaces vanish at every sleep and return at
        every wake while wayfire keeps the output at its size and nothing
        else changes (dragonfly 2026-12-30: four sleeps and wakes, four
        desk sweeps, each within 4s of vigilance's crossing). Asked only
        when the map differs from the baseline, so one wlopm per poll while
        dark and none otherwise. Power that cannot be read is said once,
        and the map is judged as before."""
        try:
            power, why = engine.output_power()
        except Exception as e:                             # noqa: BLE001
            power, why = {}, f"could not read output power: {e}"
        if why:
            if self.power_why_said != why:
                self.power_why_said = why
                logline(f"output power unknown ({why}): a screen put to "
                        f"sleep will read as a surface map edit")
            return False
        dark = sorted(n for n, on in power.items()
                      if not on and (names is None or n in names))
        self.power_why_said = None
        if dark:
            # ONE LINE A SLEEP: a dark spell is asked about every poll, so a
            # line is owed only when the set of dark outputs changes; a map
            # back at its baseline, or nothing dark, ends the spell.
            if self.dark_said != dark:
                logline(f"{', '.join(dark)} powered off: the surface map is "
                        f"not judged until it wakes")
            self.dark_said, self.dark_seen_at = dark, now
            return True
        self.dark_said = None
        return now - self.dark_seen_at < POWER_SETTLE

    def _poll_outputs(self, cap):
        """Notice an output arriving or leaving, because the COMPOSITOR DOES
        NOT TELL US ABOUT ARRIVALS.

        MEASURED on wayfire 0.11.0-d3990237, subscribing to usher's own
        fourteen events in a nested compositor: creating an output emits
        ZERO events and destroying the same output emits `output-removed`.
        So half of `OUTPUT_EVENTS` has never fired, and the half that never
        fires is the DOCK, which is the direction a laptop user meets every
        morning.

        WHAT THAT COST, and it is not merely the missing log line: with no
        event nothing calls `_begin_transition`, so there is no HOLD while an
        arriving monitor is being laid out, and a capture triggered by any
        view event in that window teaches the new desk's store a layout taken
        mid-transition. `_profile_drift` is the backstop and could not reach
        it either, because CAPTURE IS EVENT-DRIVEN: on an idle session nothing
        dirtied the store, so no snapshot was taken, so the derived profile
        never changed and the drift was never noticed. tackup measured
        exactly that in a guest, 40 seconds of total silence on an addition
        against the full cascade on the matching removal.

        SO THE SET IS POLLED, in the one loop that runs whether or not
        anything happens. This is the file's own rule about an event-driven
        decision needing to be re-run when its INPUTS change, in the case
        where the input changes with no event at all.

        BOTH DIRECTIONS GO THROUGH HERE rather than only arrivals, so the
        behaviour no longer depends on which half a compositor implements.
        `output-removed` still fires `_begin_transition` from `_on_event`
        first, and that is harmless: it extends the hold rather than
        restarting it.

        NO EVIDENCE CHANGES NOTHING. An IPC failure leaves the remembered set
        alone and reconnects, because reading a failure as "every output went
        away" would start a transition on every blip.
        """
        try:
            _outs = cap.list_outputs()
            now = frozenset(o.get("name") for o in _outs)
            self.out_sizes = {
                o.get("name"): ((o.get("geometry") or {}).get("width") or 0,
                                (o.get("geometry") or {}).get("height") or 0)
                for o in _outs}
        except Exception as e:                                 # noqa: BLE001
            return self._capture_failed(e, cap, 1)
        was, self.outputs_seen = self.outputs_seen, now
        if was is None or was == now:
            return cap
        gone, came = sorted(was - now), sorted(now - was)
        what = ", ".join(filter(None, [
            "+" + "/".join(came) if came else "",
            "-" + "/".join(gone) if gone else ""]))
        self._begin_transition(f"outputs polled: {what}")
        return cap

    def _poll_held(self, now=None, state_fn=None, start=None):
        """Release the network hold once the network is full, or at once when
        `usher release` (or the tray click) asks. Returns whether it did.

        ASKED OF A FILE, NOT OF MEMORY, so a hold survives a reload: the
        worker that held the apps need not be the one that releases them."""
        held = os.path.exists(engine.HELD_FILE)
        asked = os.path.exists(engine.RELEASE_FILE)
        if asked:
            try:
                os.remove(engine.RELEASE_FILE)
            except OSError:
                pass
        if asked and not held and not self.releasing \
                and engine.attention_names():
            # NOTHING HELD, BUT AN ACCOUNT'S RESUME COULD NOT START: the
            # same request asks it again (engine.release_blocked).
            self.releasing = True
            threading.Thread(target=self._release_blocked_go,
                             daemon=True).start()
            return True
        if not held or self.releasing:
            return False        # a request with nothing held is spent
        now = time.time() if now is None else now
        if not asked:
            if now < self.net_next:
                return False
            self.net_next = now + NET_POLL
            if not engine.network_ready(
                    (state_fn or engine.connectivity)()):
                return False
        self._release_hold("on request" if asked else "the network is full",
                           start)
        return True

    def _release_hold(self, why, start=None):
        """Arm place mode, then start what was held, on a thread of its own.

        PLACE MODE FIRST, so the windows that arrive are placed: a held app
        maps long after the login's own place window has closed, and in
        settled mode it would be left wherever it opened."""
        self.releasing = True
        with self.lock:
            self.st["armed_at"] = time.time()
        logline(f"network hold released ({why}): placing what it starts")
        if start is None:
            threading.Thread(target=self._release_go, daemon=True).start()
        else:
            start(self._release_go)

    def _release_blocked_go(self):
        """The blocked-resume release's own thread."""
        try:
            logline(f"release: asking "
                    f"{', '.join(engine.attention_names())} again")
            engine.release_blocked(own=lambda: engine.own_login_launch(
                self.saved, sources=False))
        except Exception as e:                           # noqa: BLE001
            logline(f"blocked resume release error: {e}")
        finally:
            self.releasing = False

    def _release_go(self):
        """The release's own thread: start what was held, and say so."""
        try:
            n = engine.release_held()
            logline(f"network hold: started {n} app(s)")
        except Exception as e:                           # noqa: BLE001
            logline(f"network hold release error: {e}")
        finally:
            self.releasing = False

    def _poll_files(self, seen):
        """Adopt edits to the files that steer us, by mtime. Auto-incorporating
        usher/exclude + usher/include means a new never-place or anchor
        rule applies on save; ARM_FILE is the one seam place/settle/toggle
        drive; and a change to the invert store is the only signal a Super+N
        toggle gives us, since inversion has no view event of its own."""
        e = store_mtime(EXCLUDE_FILE)
        if e != seen["exc"]:
            seen["exc"] = e
            reload_exclude()
        i = store_mtime(INCLUDE_FILE)
        if i != seen["inc"]:
            seen["inc"] = i
            reload_anchor()
        # A USER PLUGIN is the same class of config as those two files and now
        # reloads the same way. Identity may change for the app it claims, so
        # its windows relearn; that is what editing a plugin asks for.
        pl = plugins_sig()
        if pl != seen["plugins"]:
            seen["plugins"] = pl
            reload_plugins()
        # place/settle/toggle all write a timestamp to ARM_FILE; adopt it
        # as the new armed_at (now = kick, a past ts = settle to settled).
        a = store_mtime(ARM_FILE)
        if a != seen["arm"]:
            seen["arm"] = a
            try:
                with self.lock:
                    self.st["armed_at"] = float(
                        open(ARM_FILE).read().strip())
                logline("place re-armed (kick)"
                        if self._placing_now() else "settled to settled")
                # a new placing pass lays its windows out afresh
                with self.lock:
                    self.sweep_rects = {}
            except (OSError, ValueError):
                pass
        # Treat a change to the invert store as a capture trigger, so
        # invert/un-invert persists on its own without waiting for a move.
        # (apply_invert also writes it during restore, which is harmless, just a
        # redundant capture of state we set ourselves.)
        m = store_mtime(INVERT_STORE)
        if m != seen["inv"]:
            seen["inv"] = m
            with self.lock:
                self.st["dirty"] = True
                self.st["last"] = time.time()
        if store_mtime(FORGET_FILE) != seen["forget"]:
            self._take_forget()
            seen["forget"] = store_mtime(FORGET_FILE)
        if store_mtime(UNDO_FILE) != seen["undo"]:
            self._take_undo()
            seen["undo"] = store_mtime(UNDO_FILE)
        # A PERIODIC LOOK, which writes nothing unless a slot changed
        # (engine.take_snapshot), and never while the displays are in flux:
        # the in-between layout is exactly what an undo must not hold.
        if (time.time() - self.snap_at >= engine.SNAPSHOT_EVERY
                and not self._in_transition()):
            self.snap_at = time.time()
            with self.lock:
                kb, prof = dict(self.kb), self.kb_profile
            engine.take_snapshot(kb, prof)
        if store_mtime(CAPTURE_FILE) != seen["capture"]:
            self._take_capture()
            seen["capture"] = store_mtime(CAPTURE_FILE)
        if store_mtime(REDISPLAY_FILE) != seen["redisplay"]:
            self._take_redisplay()
            seen["redisplay"] = store_mtime(REDISPLAY_FILE)
        if store_mtime(SWEEP_FILE) != seen["sweep"]:
            self._take_sweep()
            seen["sweep"] = store_mtime(SWEEP_FILE)
        # A BROWSER RESTART IS VISIBLE RIGHT HERE and nowhere else. Chrome
        # mints fresh SessionIDs for every restored window, so the store's
        # chrome slots go dead the instant it rotates its session file, and
        # that rotation is exactly this signature changing. It is also the one
        # moment the PREVIOUS file is still on disk to bind against, so this
        # cannot be deferred to something slower.
        if self.hold_until and time.time() > self.hold_until:
            self.hold_until = 0
            with self.lock:
                self.st["dirty"] = True
                self.st["last"] = 0      # due at once, no debounce wait
        c = chrome.session_sig()
        if c != seen["chrome"]:
            # THE BASELINE IS ADOPTED ON SUCCESS, which is the baseline trap
            # this package records three times over, met in the one loop
            # where losing a pass costs a login. Adopting first meant a
            # re-key that RAISED was never retried: the next poll saw no
            # change and the pass was simply gone, so every chrome window
            # keyed fresh and landed at the browser's own cascade.
            #
            # BOUNDED, because a deterministic failure must not re-read the
            # session files every second for ever. The failure is a race, so
            # one more look is almost always enough; the budget is the same
            # shape as PLACE_VERIFY's and giving up adopts the sig so the
            # loop goes quiet until Chrome next writes.
            if self._rekey_chrome() or self.rekey_tries >= REKEY_TRIES:
                seen["chrome"] = c
                self.rekey_tries = 0
            else:
                self.rekey_tries += 1
            with self.lock:
                self.st["recheck"] = True

    def _take_forget(self):
        """Apply a `usher forget --apply` request and remove it.

        WE MAKE THE EDIT BECAUSE WE OWN THE STORE while we run: the capture
        loop rewrites the whole thing from memory, so a client editing the
        file would simply lose it at the next capture. Handing us the
        selectors is what makes the whole operation race-free without
        stopping anything.

        CONSUMED LIKE ADOPT_FLAG, and removed even when it holds nothing
        usable, or an unparsable request would be retried on every poll."""
        try:
            with open(FORGET_FILE) as f:
                sel = [ln.strip() for ln in f if ln.strip()]
        except OSError:
            sel = []
        purge = "!purge" in sel
        unpin = "!unpin" in sel
        app = next((x[5:].strip() for x in sel if x.startswith("!app ")),
                   None)
        sel = [x for x in sel if not x.startswith("!")]
        if sel:
            with self.lock:
                gone = engine.forget_apply(self.kb, sel, self.kb_profile,
                                           purge=purge, app=app, unpin=unpin)
            logline(f"{'unpin' if unpin else 'forget'}: "
                    f"{'unpinned' if unpin else 'dropped'} {len(gone)}"
                    " on request")
        try:
            os.remove(FORGET_FILE)
        except OSError:
            pass
        return sel

    def _take_undo(self):
        """Apply a `usher undo --apply` request: snapshot the store as it is
        (so the undo is itself undoable), merge the named snapshot in, save,
        and RE-PLACE, holding learning for the verify budget. Without the
        hold the capture loop relearns each window from where it still sits
        before the placer has moved it, and the merge is undone by itself.
        Consumed and removed like the forget request."""
        try:
            with open(UNDO_FILE) as f:
                req = json.load(f)
        except (OSError, ValueError):
            req = None
        try:
            os.remove(UNDO_FILE)
        except OSError:
            pass
        if not isinstance(req, dict) or not req.get("from"):
            return None
        with self.lock:
            prof = self.kb_profile
        path = engine.snapshot_find(prof, str(req["from"]))
        snap = engine.json_object(path) if path else None
        if snap is None:
            logline(f"undo: no snapshot `{req['from']}` of {prof}")
            return None
        # THE IDS IT NAMES MAY BE A BROWSER RUN OR TWO OLD; follow them.
        snap, _moved = engine.translate_snapshot(
            snap, engine.read_rekey_log(), engine.snapshot_time(path) or 0)
        with self.lock:
            engine.take_snapshot(dict(self.kb), prof, tag="undo")
            merged, restored = engine.snapshot_merge(
                self.kb, snap, req.get("sel") or None)
            self.kb = merged
            self._follow_pins("undo")
            save_knowledge(self.kb, prof)
            self.transition_until = time.time() + LEARN_HOLD
        n = self._sweep()
        logline(f"undo: restored {len(restored)} entr(ies) from "
                f"{req['from']}"
                + (f" ({_moved} carried through browser restarts)"
                   if _moved else "") + f"; re-placing {n}")
        return restored

    def _take_capture(self):
        """Apply a `usher save` request and remove it.

        WE DO IT BECAUSE WE CAN SEE, which is the whole reason the verb hands
        it over: a one-shot client resolves another account's windows to the
        source alone, where this process holds the per-window map the refresh
        filled. See engine.capture_plan.

        `last = 0` SO IT IS DUE AT ONCE, with no debounce wait, because the
        caller asked for a capture rather than for one eventually: the same
        pair the dock hold's expiry uses.

        Consumed and removed like the forget request, so a request we cannot
        act on is not retried on every poll."""
        try:
            os.remove(CAPTURE_FILE)
        except OSError:
            pass
        with self.lock:
            self.st["dirty"] = True
            self.st["last"] = 0
        logline("capture on request")

    def _rekey_chrome(self):
        """Move the chrome slots onto the current session's window ids, and
        say so in the log. Silent and cheap when nothing is stale, which is
        every call but the ones just after a browser restart.

        TRUE WHEN THE PASS COMPLETED, so the caller can hold its baseline and
        try again. The measured failure is a session file VANISHING mid-read,
        which is transient by nature and likeliest at a browser restart,
        i.e. exactly when the re-key is the thing that saves every chrome
        window's slot."""
        try:
            # ONE BINDING FOR THE PASS, over the session files AND the tab
            # record (engine.chrome_restart_binding), so every store, the log
            # and the record agree on it.
            cur, bound, rec = engine.chrome_restart_binding()
            # THE WHOLE BINDING INTO THE LOG FIRST, so a snapshot naming a
            # window this store has forgotten can still be carried forward.
            engine.record_rekeys(
                [(engine.chrome_slot(o), engine.chrome_slot(n))
                 for o, n in bound.items()])
            with self.lock:
                moved = rekey_chrome(self.kb, bound, cur)
                if moved:
                    save_knowledge(self.kb, self.kb_profile)
                other = engine.rekey_other_stores(
                    lambda kb: rekey_chrome(kb, bound, cur), self.kb_profile)
            misses = engine.chrome_bind_misses(cur, rec)
            # THE RECORD IS COMMITTED LAST, once the binding has been applied,
            # so a pass that raised above is simply repeated next time.
            engine.save_chrome_tabs(rec)
        except Exception as e:
            logline(f"chrome re-key error: {e}")
            return False
        # SAID AFTER THE PASS, NOT AFTER THE RETURN. This line sat below a
        # `return True` and was unreachable, so a re-key that saved every
        # chrome window's slot left nothing in watch.log to say it had run.
        for m in misses:
            logline("chrome: could not follow window "
                    + engine.chrome_bind_miss_text(m))
        if moved:
            logline(f"chrome: re-keyed {moved} window slot(s) onto the"
                    f" restarted browser's session ids")
        if other:
            logline(f"chrome: re-keyed {other} slot(s) in other desks' "
                    f"stores too")
        return True

    def _adopt_unheard(self, windows, now=None):
        """A window the capture can see and the placer never heard map.

        THE HOLD BELOW AND THE PLACER BOTH START FROM `view-mapped`: it is
        what sets a window's grace deadline and queues its first look. The
        capture reads its own socket, so when the EVENT stream stalls the
        capture still sees every window and the placer sees none, and
        nothing holds them. Measured on dragonfly's 2026-11-14 20:43 login:
        the compositor was busy, the event socket delivered nothing for the
        worker's 5s life ("Failed to read anything from the socket"), and the
        capture at 20:43:52 learned all seven of the owner's relaunched
        windows at the apps' cascade. The respawned worker then found each
        one already "at its slot" and placed nothing.

        So while placing, a window with no deadline that is not placed is
        treated as the map we missed: graced, owed its late chance, fed to
        the settle clock and queued for a fresh look, exactly what
        `_on_event` does for a map it does hear. Settled, a missed map is a
        window opened mid-session, which stays where it opens anyway.
        Windows present at a worker's start are _init_place's, which sets
        their deadlines, so this only ever catches a map after it. Returns
        the ids adopted."""
        if not self._placing_now():
            return []
        now = time.time() if now is None else now
        got = []
        for w in windows:
            vid = w.get("id")
            if (vid is None or vid in self.deadline or vid in self.placed
                    or w.get("parent", -1) != -1):
                continue
            self.deadline[vid] = now + PLACE_GRACE
            self.late_ok.add(vid)
            got.append(vid)
        if got:
            with self.lock:
                self.st["last_map"] = now
                for vid in got:
                    self.pending.setdefault(vid, {"v": {"id": vid},
                                                  "refetch": True,
                                                  "due": now})
            logline(f"never heard {len(got)} window(s) map; graced and "
                    f"queued for placement")
        return got

    def _held(self, windows):
        """The view ids whose CURRENT position must not be believed yet.

        While placement is PLACE, a window the placer has not reached is
        sitting wherever its app dropped it, and learning that OVERWRITES the
        remembered slot the placer is about to aim at. The capture loop runs
        every second and would otherwise win that race, teaching the store
        that the app's cascade position IS the window's home.

        A window is released the moment it is placed, or when its grace runs
        out and usher is no longer going to act on it. In settled state only a
        window still owed its late chance is held (below)."""
        now = time.time()
        held = set()
        if self._placing_now():
            held |= {w["id"] for w in windows
                     if w.get("id") is not None
                     and w["id"] not in self.placed
                     and now <= self.deadline.get(w["id"], 0)}
        # AND A WINDOW STILL OWED ITS LATE CHANCE, in ANY mode. One that
        # mapped while placing and could not be identified until after the
        # place window closed is exactly the window `late_ok` exists for, and
        # the capture that identifies it runs BEFORE the placer looks.
        # Measured on dragonfly's 2026-11-13 login: another account's seven
        # Chrome windows were named at 00:05:30, two seconds after place
        # ended; that capture learned all seven at Chrome's cascade, over the
        # slots the same pass had just re-keyed, and the late chance at
        # 00:05:32 then had nothing left to aim at. `identified` is what the
        # placer's first look records, so the hold ends there whether it
        # placed the window, found it taken, or found nothing remembered.
        held |= {w["id"] for w in windows
                 if w.get("id") is not None
                 and w["id"] in self.late_ok
                 and w["id"] not in self.identified
                 and w["id"] not in self.placed
                 and now <= self.deadline.get(w["id"], 0)}
        # AND A WINDOW PLACED FROM A SEED THAT HAS SINCE BEEN NAMED, until
        # the placer has given it its own slot (_renamed_from_seed). Its rect
        # is a guess made under its OLD identity, and learning it under the
        # NEW one overwrites exactly the slot it is about to be placed into.
        with self.lock:
            _seeded = dict(self.seeded_as)
        held |= {w["id"] for w in windows
                 if w.get("id") in _seeded
                 and (w.get("key") or "") != _seeded[w["id"]]}
        # A WINDOW THE LEDGER REFUSED IS NOT HELD ANY MORE. It was, because
        # learning it wrote its cascade into the holder's key (measured on
        # manifold 2026-11-06, one slot for ten windows). With a slot per
        # window the learner reserves every key a live window holds and gives
        # a refused one a NEW sibling, so nothing is overwritten; holding it
        # instead meant it was never remembered at all while its siblings
        # were open (see _learn_stamp).
        return frozenset(held)

    def _in_transition(self):
        return time.time() < self.transition_until

    def _begin_transition(self, why):
        """The displays are changing: believe nothing about where windows are.

        Started by the compositor's own output-added / output-removed, which is
        the instant signal, and ended by hwdp's hook arriving with the new
        profile (or by DOCK_HOLD expiring, so a box with no hwdp recovers).

        IT SUPPRESSES THE WHOLE CAPTURE, not just the learn. The snapshot is
        the relaunch's input and the seed for a profile's first store, so a
        `current.json` written mid-collapse would teach a brand-new desk the
        collapse as its starting layout, which is the one state that cannot be
        relearned by waiting."""
        # A CHANGE ALREADY IN FORCE is a display change (`changing_until`),
        # not any hold: a hold from a surface-map sweep or a quiet start is
        # not a dock, and reading it as one swallowed this beginning whole,
        # with no line and no focus snapshot (hwdp U10, dragonfly 2026-12-11
        # 20:30: hwdp's map changed a second before the outputs did).
        with self.lock:
            now = time.time()
            changing = self.changing_until > now
            self.changing_until = now + DOCK_HOLD
        if changing:
            self.transition_until = max(self.transition_until,
                                        now + DOCK_HOLD)
            return
        self.transition_until = time.time() + DOCK_HOLD
        logline(f"displays changing ({why}): holding capture for "
                f"{DOCK_HOLD:.0f}s")
        self._freeze_focus(time.time())
        self._freeze_stacking()

    def _seed_focus(self, sock):
        """Record where focus is when NOTHING has been recorded yet, by
        asking the compositor. Never during a display change, when the
        answer is the focus the change moved.

        FOCUS WAS ONLY EVER RECORDED FROM EVENTS, so a window focused before
        the worker could place it on an output (out_sizes empty) or before it
        subscribed left no record at all, and the first undock had nothing to
        give focus back to (hwdp U11, dragonfly 2026-12-11 21:19: the user's
        window focused since login, no focus event, "none recorded")."""
        with self.lock:
            if self.focus_log or self.changing_until > time.time():
                return
        if not self.out_sizes:
            return
        try:
            v = sock.get_focused_view()
        except Exception:                                  # noqa: BLE001
            return
        if not isinstance(v, dict) or v.get("id") is None:
            return
        with self.lock:
            if self.focused is None:
                self.focused = v.get("id")
        self._note_focus(v)

    def _note_focus(self, v):
        """Record where the focused view is. A view with no known output (a
        parked one) records nothing."""
        p = engine.focus_point(v, self.out_sizes)
        if p is None:
            return
        with self.lock:
            self.focus_log.append((time.time(), p))
            del self.focus_log[:-engine.FOCUS_KEEP]

    def _freeze_focus(self, at):
        """Publish where focus was just before the display change first seen
        at `at`, for whoever follows the person across it (tackup T14). Only
        when a change STARTS: a burst of output events is one change, and the
        answer must not be replaced by focus the compositor assigned while
        it settled. It stands until the next change."""
        with self.lock:
            recs = list(self.focus_log)
        p = engine.focus_before(recs, at)
        engine.publish_focus(p, int(at * 1000))
        # SEEN, EVEN WITH NOTHING TO RECORD: (None, at) says this change
        # began and no focus was known before it, which is different from a
        # change nobody saw begin (focus_frozen None). Read as the second,
        # the re-place recorded the focus wayfire had ALREADY moved and gave
        # it "back" (hwdp U11, dragonfly 2026-12-11 21:19, Signal).
        with self.lock:
            self.focus_frozen = (p[3] if p is not None else None, at)
        if p is not None:
            logline(f"focus before the change: {p[0]} "
                    f"{p[1]:.2f},{p[2]:.2f} view {p[3]}")
        else:
            logline(f"focus before the change: none recorded ({len(recs)} "
                    f"focus record(s), none before it); focus will be "
                    f"left alone")

    def _owe_focus(self):
        """Arm the focus-back for the re-place just started. The view is the
        one frozen when this change started; failing that (a change with no
        output event, such as the drift backstop), the one focused NOW,
        which no re-place has moved yet. Consumed by _give_focus_back."""
        now = time.time()
        with self.lock:
            fr, self.focus_frozen = self.focus_frozen, None
            self.focus_kept = 0.0
            # A CHANGE SEEN BEGINNING WITH NO FOCUS BEFORE IT owes nothing:
            # the focus now is the one the change moved (an undock hands it
            # to a surviving output), never the person's.
            vid = (fr[0] if fr and fr[1] >= now - 600 else self.focused)
            self.focus_owed = ({"vid": vid, "until": now + FOCUS_BACK_CAP}
                               if vid is not None else None)
        self._owe_stacking(vid, now)

    def _poll_stacking(self, sock):
        """Read the compositor's stacking order, so a display change has
        the one from just before it (_freeze_stacking). Capture thread, and
        never during a change: the order then is the one the change and the
        re-place are making.

        WITHOUT THE FACILITY (stock wayfire) this says so once and asks again
        every STACK_RETRY. ANY OTHER FAILURE drops the last reading rather
        than keep an order that may be stale, and is logged once until the
        facility answers again."""
        now = time.time()
        if self.stack_have is False and now < self.stack_retry:
            return
        with self.lock:
            if self.stack_have and self.stack_edge and now < self.stack_due:
                return
        try:
            w, edge = stacking.read(sock)
        except Exception as e:                             # noqa: BLE001
            if self.stack_have is not False:
                if isinstance(e, stacking.Absent):
                    logline("stacking: the compositor cannot report the "
                            "window stacking order (wayfire-mods' `stacking`"
                            " plugin is not loaded); a display change "
                            "leaves windows in the order it re-placed them")
                else:
                    logline(f"stacking: could not read the order ({e})")
            self.stack_have = False
            self.stack_retry = now + STACK_RETRY
            with self.lock:
                self.stack_last = None
            return
        if self.stack_have is not True or self.stack_edge != edge:
            how = ("as it changes" if edge else
                   "polled each second: the plugin sends no events")
            logline(f"stacking: the compositor reports it "
                    f"({stacking.describe(w)}, {how}); a display change "
                    f"puts it back")
        self.stack_have = True
        with self.lock:
            self.stack_edge = edge
            self.stack_due = now + STACK_SAFETY
            self.stack_last = (now, w)

    def _stacking_changed(self, msg):
        """One workspace set's new order, from the plugin's event: folded
        into the last reading, so the order a change freezes is never older
        than the last restack. Event thread.

        NOT DURING A DISPLAY CHANGE: the events then report the collapse as
        it happens (windows landing on the surviving panel), which is the
        order the re-place means to undo. They are dropped, and a full read
        is asked for once the change is over, since the sets have moved.
        Nor before the first full read: there is nothing to fold it into,
        so that read is asked for instead."""
        e = stacking.parse_event(msg)
        if e is None:
            return
        with self.lock:
            if self._in_transition() or self.stack_last is None:
                self.stack_due = 0.0
                return
            self.stack_last = (time.time(),
                               stacking.merge(self.stack_last[1], e))

    def _freeze_stacking(self):
        """Keep the stacking order from before the display change now
        beginning, for the re-place to put back. The last reading is from
        before it, because _poll_stacking stops while a change is in force.
        It stands until the re-place consumes it (_owe_stacking)."""
        with self.lock:
            last = self.stack_last
            self.stack_frozen = last
            # the sets move in a change: read them whole once it is over
            self.stack_due = 0.0
        if last is not None:
            logline(f"stacking before the change: "
                    f"{stacking.describe(last[1])}, read "
                    f"{time.time() - last[0]:.1f}s before")

    def _owe_stacking(self, top_view, now):
        """Arm the stacking restore for the re-place just started, from
        the order frozen when the change began. `top_view` is the window
        focus goes back to: its set goes on top when an undock collapses
        several onto one panel (stacking.restore_list). Consumed by
        _give_stacking_back. Says why when there is nothing to put back."""
        with self.lock:
            fr, self.stack_frozen = self.stack_frozen, None
            # A CHANGE NOT SEEN BEGINNING (the drift backstop), or a freeze
            # left by an older one that never re-placed: the last reading,
            # which no re-place has disturbed yet, as _owe_focus does.
            if fr is None or fr[0] < now - 600:
                fr = self.stack_last
            order = (stacking.restore_list(fr[1], top_view)
                     if fr is not None else [])
            self.stack_owed = ({"order": order, "until": now
                                + FOCUS_BACK_CAP} if order else None)
        if order:
            return
        if self.stack_have is True:
            logline("stacking back: no order was read before the change; "
                    "leaving the re-place's")
        else:
            logline("stacking back: skipped: no stacking facility")

    def _give_login_stacking(self):
        """Put the stacking order saved before this login back, ONCE, when
        the login's place window has closed: everything the relaunch brings
        has mapped and been placed by then, each landing on top. Only the
        windows matched to the saved layout are listed; the rest stay put.
        Chrome's saved keys name the previous browser run, so they are
        carried through the re-key log first. Runs on the placer thread."""
        if not self.login_stack:
            return
        with self.lock:
            busy = bool(self.pending) or bool(self.st.get("recheck"))
        if busy or self._placing_now() or self._in_transition():
            return
        self.login_stack = False
        snap = self.saved or {}
        log, since = engine.read_rekey_log(), snap.get("time", 0)
        saved = [(engine.carry_identity(w["key"], log, since)[0],
                  w["stack"]) for w in snap.get("windows", [])
                 if w.get("key") and isinstance(w.get("stack"),
                                                (int, float))]
        if not saved:
            logline("stacking at login: the saved layout has no order "
                    "(taken before usher kept one, or with no stacking "
                    "facility); leaving the order the windows mapped in")
            return
        try:
            rk = stacking.ranks(stacking.read(self.place_sock)[0])
            live = [(v["id"], engine.identity(v), rk[v["id"]])
                    for v in self.place_sock.list_views(
                        filter_mapped_toplevel=True)
                    if v.get("id") in rk]
            order = stacking.login_order(saved, live)
            if not order:
                logline("stacking at login: none of the saved windows is "
                        "open; nothing to order")
                return
            n, gone, layers = stacking.apply(self.place_sock, order)
        except stacking.Absent as e:
            logline(f"stacking at login: skipped: no stacking facility "
                    f"({e})")
            return
        logline(f"stacking at login: {n} window(s) put back in their saved "
                f"order ({layers} layer(s), {gone} gone)")

    def _give_stacking_back(self):
        """Put the frozen stacking order back, ONCE, after the re-place
        has issued its placements and focus has been given back: each move
        put its window on top, and this is the one call that undoes that
        (one rewrite per layer, however many windows). AFTER focus-back, so
        nothing that follows it raises a window out of order; it never
        moves focus itself. Like the focus-back it does not wait for the
        read-backs, so a rare cross-output retry can still raise its window.
        Windows that went away are skipped by the compositor and counted.
        Runs on the placer thread, place_sock's writer."""
        now = time.time()
        with self.lock:
            so = self.stack_owed
            if not so:
                return
            busy = (self.focus_owed is not None or bool(self.pending)
                    or bool(self.st.get("recheck"))
                    or self.sweep_wait is not None)
            if busy and now < so["until"]:
                return
            self.stack_owed = None
        late = " (the re-place had not settled)" if busy else ""
        try:
            n, gone, layers = stacking.apply(self.place_sock, so["order"])
        except stacking.Absent as e:
            logline(f"stacking back: skipped: no stacking facility ({e})")
            return
        logline(f"stacking back: {n} window(s) in {layers} layer(s), "
                f"{gone} gone{late}")

    def _give_focus_back(self):
        """Focus the window the person was on, ONCE, as soon as the
        re-place has ISSUED its placements: nothing pending, no re-check
        asked for, no grid still awaited. Its read-backs are NOT waited for
        (hwdp U9: they held focus elsewhere for 2.2s after the windows were
        in place). That is safe because only one thing a read-back can do
        moves focus: a placement onto ANOTHER output, which wayfire's
        move_view_to_output follows with focus_view when that output is the
        active one. A same-output re-size or re-seat does not. So the rare
        cross-output retry puts focus back where it was itself (_seat_view,
        while `focus_kept`). Leaves focus alone, and says why,
        when that window is gone or is not on a workspace on show: giving it
        focus would switch the person's workspace, which is the integrator's
        call (hwdp H10). Runs on the placer thread, place_sock's writer."""
        now = time.time()
        with self.lock:
            fo = self.focus_owed
            if not fo:
                return
            busy = (bool(self.pending) or bool(self.st.get("recheck"))
                    or self.sweep_wait is not None)
            if busy and now < fo["until"]:
                return
            self.focus_owed = None
            focused = self.focused
            # KEPT for the rest of the pass: a later read-back retry that
            # moves a window onto another output must not take it away
            # (_seat_view).
            self.focus_kept = now + FOCUS_BACK_CAP
        vid = fo["vid"]
        late = " (the re-place had not settled)" if busy else ""
        v = self._fresh_view(vid)
        if v is None:
            logline(f"focus back: view {vid} is gone; leaving focus alone")
            return
        if not engine.focus_shown(v, self.out_sizes):
            logline(f"focus back: view {vid} is not on a workspace on show "
                    f"({v.get('output-name')}); leaving focus alone")
            return
        if focused == vid:
            logline(f"focus back: view {vid} still has it{late}")
            return
        self.place_sock.set_focus(vid)
        logline(f"focus back: view {vid}{late}")

    def _take_redisplay(self):
        """Adopt a new display profile on hwdp's request, and re-place.

        THE STORE IS RELOADED, NOT MIGRATED. A slot is pixels on a named
        output, so the entries learned at the other desk describe geometry
        that is not attached; the new profile's own store is the only thing
        that can answer here, even when it is empty.

        EVERY PLACEMENT LEDGER IS VOID, which is the part that is easy to
        miss: `placed` would dedup a window out of being re-placed, and
        `slot_held` records which window owns a slot on outputs that may no
        longer exist. Clearing them is what makes the sweep a real one.

        Consumed and removed like the forget request, so an unparsable one is
        not retried on every poll."""
        try:
            with open(REDISPLAY_FILE) as f:
                prof = f.read().strip()
        except OSError:
            prof = ""
        try:
            os.remove(REDISPLAY_FILE)
        except OSError:
            pass
        if not prof:
            return ""
        # THE DESK ALREADY LOADED, WITH NOTHING CHANGING, IS NOT A DESK
        # CHANGE. hwdp's first display event of a boot has no marker to
        # compare against, so it asks for the desk the daemon loaded at
        # start, five seconds into the login restore (dragonfly 2026-11-14:
        # `6b8aa67c86e9 -> 6b8aa67c86e9 (on request) ... re-placing 14`, the
        # tray blue at every login). The login restore waits for the grid
        # itself now (_await_login_grid). An output change in force still
        # sweeps: an undock and a redock that land back on the loaded desk
        # moved windows nobody has put back.
        with self.lock:
            changing = self.changing_until > time.time()
        if (prof == self.kb_profile and not self._in_transition()
                and not changing):
            logline(f"display profile {prof} is the one loaded and nothing "
                    "is changing: nothing to re-place")
            return ""
        # hwdp's REQUEST IS A BEGINNING TOO (hwdp U12). Run alongside the
        # integrator's hook it can arrive before this loop has polled the
        # outputs (an arriving monitor sends no event), and the change then
        # had not begun here: the adoption recorded focus as "not seen
        # beginning", and the output poll a moment later began the change
        # over the top, freezing focus AFTER the re-place had moved it. So
        # the change begins here, and the poll finds it in force and only
        # extends the hold.
        if not changing and prof != self.kb_profile:
            self._begin_transition("hwdp")
        self._adopt_profile(prof, "on request")
        return prof

    def _adopt_profile(self, prof, why):
        """Switch to a display profile's store and re-place everything once.

        Shared by the hook's request and by the drift detector below, because
        two copies of this is how they drift.

        EVERY LIVE WINDOW IS RE-GRACED AND ENTITLED TO ONE PLACEMENT, which
        the first version of this got wrong: it voided `placed` and asked for
        a sweep, and the sweep placed NOTHING. A window that mapped hours ago
        is long past its PLACE_GRACE deadline, and `late_ok`'s one-late-chance
        needs `first_look`, which is false for a window already identified. So
        both gates refused every window the dock was meant to move, and the log
        said "re-placing" over a sweep that could not act.

        A DISPLAY CHANGE IS THE THIRD KIND OF ENTITLEMENT, named rather than
        folded into `late_ok`: that set means "mapped while place, owed a
        placement at first identification", where this means "the display
        changed under a window that was already settled, so its slot is new
        information". Overloading the first would have made its own meaning
        unreadable."""
        # A CHANGE NOT SEEN BEGINNING still gets its own focus record, so
        # the one from an EARLIER change is never read as this one's (hwdp
        # U10). Taken now, from focus at least FOCUS_SETTLE old, which is
        # the best evidence left once the beginning was missed.
        with self.lock:
            missed = self.focus_frozen is None
        if missed:
            logline("this display change was not seen beginning; "
                    "recording focus now")
            self._freeze_focus(time.time())
            self._freeze_stacking()
        # THE THREE QUESTIONS FOR hwdp, ASKED AT ONCE. Each is a subprocess
        # (70, 125 and 160ms measured on dragonfly) and none needs another's
        # answer, so serially they were a third of a second of a dock the
        # person waits through (hwdp U9).
        # THE SURFACE MAP IS ASKED FRESH, which it was not: _poll_surfaces
        # does not run during a display change, so the cache could still
        # hold the desk being LEFT (TTL 5s, the request arriving ~4.5s into
        # the change), and _follow_pins below would then move this desk's
        # pins by the other desk's surfaces.
        pre = {}

        def _ask(k, f):
            try:
                pre[k] = f()
            except Exception:                              # noqa: BLE001
                pre[k] = None
        asks = [threading.Thread(target=_ask, args=a, daemon=True) for a in
                (("grid", engine.desk_grid),
                 ("surf", lambda: engine.surface_map(fresh=True)))]
        for t in asks:
            t.start()
        # THE PANEL MAP IS CERTAINLY STALE NOW, and it is cached, so re-ask
        # before anything resolves a slot against it. This is the one moment a
        # connector can have changed what monitor it names.
        engine.panel_map(fresh=True)
        try:
            vids = [v.get("id") for v in
                    self.place_sock.list_views(filter_mapped_toplevel=True)]
        except Exception as e:
            # NOT "no windows": the sweep lists them itself when it runs
            # (vids=None), by which time the outputs have usually settled.
            # An empty list here re-placed nothing at all (dragonfly
            # 2026-11-13 17:14:42, "re-placing 0", 17 of 21 left as the
            # undock put them).
            logline(f"redisplay: cannot list views yet ({e}); the sweep "
                    f"will list them")
            vids = None
        if not vids:
            # AN EMPTY LISTING AT A DESK CHANGE IS NOT EVIDENCE OF AN EMPTY
            # DESK: let the sweep list again once the outputs have settled.
            # Reading it as "no windows" re-placed nothing twice (dragonfly
            # 2026-11-13 17:14 and 2026-11-17 12:01).
            vids = None
        for t in asks:
            t.join(ADOPT_ASK_WAIT)
        now = time.time()
        with self.lock:
            # THE STORE BEING LEFT, as it stood: a desk change is the riskiest
            # moment this daemon has, so it is an undo point.
            engine.take_snapshot(dict(self.kb), self.kb_profile,
                                 tag="desk")
            was, self.kb_profile = self.kb_profile, prof
            # WHERE EACH WINDOW LIVED ON THE DESK BEING LEFT, by its own key,
            # for the re-place (see _left_entry). Learning has been held
            # since the displays started changing, so this is the map of the
            # desk as it was, not of the collapse.
            self.left_keys, self.left_from = dict(self.learned), was
            self.learned = {}
            self.kb = load_knowledge(prof)
            self._follow_pins("desk change")
            engine.publish_desk_clock(prof)
            self.profile_drift_at = 0.0
            self.st["dirty"] = True
            self.st["layout"] = True
            # END THE HOLD, but not before the re-place has had its verify
            # budget: learning the instant we issue placements would record
            # the positions we are still correcting. THE HOLD IS NOT THE
            # SWEEP: see _sweep, which is a blip and carries no hold at all.
            self.transition_until = now + LEARN_HOLD
        # NOT UNTIL THE GRID IS THE NEW DESK'S. hwdp's request arrives with
        # the PROFILE, and the grid is a separate step (the integrator's,
        # from hwdp's declaration) that a sweep must not run ahead of: a slot
        # on a cell the old grid lacks is clamped into it, so every window
        # owed a cell the new grid adds lands on the same few the old one
        # had. Measured on dragonfly 2026-11-12, an undock from 2x2 to 3x3.
        # The hold stays in force while it waits, so nothing is learned from
        # the in-between layout, and it is BOUNDED, so a grid that never
        # arrives costs a late sweep rather than none.
        want = pre.get("grid")
        try:
            outs = self.place_sock.list_outputs()
        except Exception:                                  # noqa: BLE001
            outs = []
        # THE OUTPUT POLL'S BASELINE IS THIS DESK'S OUTPUTS NOW (hwdp U12).
        # A request that arrives before the poll has seen the outputs move
        # began the change itself (_take_redisplay); left alone, the poll
        # would then see the same move and stretch the learning hold a whole
        # DOCK_HOLD past this re-place. Taken from the same listing, on the
        # same (capture) thread the poll runs on. A later change, a flap
        # included, still differs from it.
        if outs:
            self.outputs_seen = frozenset(o.get("name") for o in outs)
        if not engine.grid_settled(outs, want):
            with self.lock:
                self.sweep_wait = {"vids": vids, "want": want,
                                   "until": now + DOCK_HOLD, "was": was,
                                   "prof": prof, "why": why}
                self.transition_until = now + DOCK_HOLD + sum(PLACE_VERIFY)
            logline(f"display profile {was} -> {prof} ({why}): waiting for "
                    f"the {want[0]}x{want[1]} grid before re-placing")
            return
        with self.lock:
            self.sweep_wait = None
        self._finish_adopt(vids, was, prof, why)

    def _finish_adopt(self, vids, was, prof, why, late=False):
        """The re-place that ends a display change. Its own step because it
        runs either at once or when the grid arrives (_poll_sweep_wait)."""
        with self.lock:
            self.transition_until = time.time() + LEARN_HOLD
        n = self._sweep(vids)
        self._owe_focus()
        logline(f"display profile {was} -> {prof} ({why}): {len(self.kb)} "
                f"known window(s) here; re-placing {n}"
                + ("; the grid never arrived, so against the one there is"
                   if late else ""))

    def _poll_sweep_wait(self, sock):
        """Run a waiting re-place once the grid has arrived, or once the
        bound has passed. Cheap and silent while nothing waits. `sock` is the
        CAPTURE thread's own connection, which is where this runs."""
        with self.lock:
            sw = self.sweep_wait
        if not sw:
            return
        try:
            outs = sock.list_outputs()
        except Exception:                                  # noqa: BLE001
            outs = []
        ok = engine.grid_settled(outs, sw["want"])
        late = not ok and time.time() >= sw["until"]
        if not ok and not late:
            return
        with self.lock:
            if self.sweep_wait is not sw:
                return
            self.sweep_wait = None
        self._finish_adopt(sw["vids"], sw["was"], sw["prof"], sw["why"],
                           late=late)

    def _sweep(self, vids=None):
        """TRANSPOSE: put the windows that ALREADY EXIST where they belong
        NOW. Returns how many were entitled.

        A BLIP, AND THAT IS THE WHOLE POINT. It issues placements and returns;
        it holds nothing, waits for nothing and has no duration of its own.
        The read-backs that follow are PLACE_VERIFY, which is the placer's
        standing behaviour for ANY placement and is not charged to this.

        SEPARATE FROM THE HOLD it used to be welded to. The hold suppresses
        LEARNING while the displays are in flux and has to outlive the sweep,
        because it spans the interval in which we do not yet know which store
        to write. A sweep asked for by hand needs no hold at all: nothing is
        in flux.

        EVERY PLACEMENT LEDGER IS VOID, which is the part that is easy to
        miss: `placed` would dedup a window out of being re-placed, and
        `slot_held` records which window owns a slot on outputs that may no
        longer exist. Clearing them is what makes the sweep a real one.

        AND EVERY LIVE WINDOW IS RE-GRACED AND ENTITLED TO ONE PLACEMENT. A
        window that mapped hours ago is long past its PLACE_GRACE deadline,
        and `late_ok`'s one-late-chance needs `first_look`, false for a window
        already identified, so without this both gates refuse every window the
        sweep exists to move. Measured when it shipped that way: the log said
        "re-placing" over a sweep that could not act."""
        if vids is None:
            # A LISTING THAT FAILS DURING A DISPLAY CHANGE IS USUALLY A
            # MOMENT'S TEARDOWN, so it is retried briefly before giving up;
            # giving up still voids the ledgers and asks for a re-check
            # below, rather than returning with nothing done.
            # AN EMPTY ANSWER IS RETRIED TOO: a desk with windows on it
            # listing none is the compositor mid-change or a reply out of
            # step, and believing it re-placed nothing (dragonfly
            # 2026-11-18 15:26:34). A desk that really is empty costs
            # SWEEP_LIST_TRIES pauses and then the same empty sweep.
            for _try in range(SWEEP_LIST_TRIES):
                last = _try + 1 == SWEEP_LIST_TRIES
                try:
                    vids = [v.get("id") for v in self.place_sock.list_views(
                        filter_mapped_toplevel=True)]
                    if vids or last:
                        break
                except Exception as e:                     # noqa: BLE001
                    if last:
                        logline(f"sweep: cannot list views after "
                                f"{SWEEP_LIST_TRIES} tries: {e}")
                        vids = []
                        break
                time.sleep(SWEEP_LIST_PAUSE)
        now = time.time()
        with self.lock:
            self.placed.clear()
            self.slot_held.clear()
            self.sweep_rects = {}
            self.verify.clear()
            self.watched.clear()
            self.guard.clear()
            self.place_tries.clear()
            self.late_ok.clear()
            self.redisplay_ok = {i for i in vids if i is not None}
            self.transpose_vids = set(self.redisplay_ok)
            self.changing_until = 0.0
            for i in self.redisplay_ok:
                self.deadline[i] = now + PLACE_GRACE
            # Runs on the PLACER thread, which is place_sock's one writer, so
            # it is REQUESTED here rather than done here: the same seam a
            # store change already uses.
            self.st["recheck"] = True
            # THE EVENT, published as a FACT rather than as a state. A tray
            # dwelling on it for a few seconds is presentation and belongs in
            # the tray; a timestamp cannot be missed by a one-second poller,
            # where a sub-second state can.
            self.st["transposed_at"] = now
        return len(self.redisplay_ok)

    def _take_sweep(self):
        """Apply a `usher transpose` request and remove it. A sweep ONLY: no
        store reload and no hold, because a hand-asked transpose happens when
        nothing is in flux."""
        try:
            os.remove(SWEEP_FILE)
        except OSError:
            pass
        n = self._sweep()
        logline(f"transpose on request: re-placing {n} window(s)")
        return n

    def _profile_drift(self):
        """Notice a display profile that changed with nobody telling us.

        The hook is the PROMPT and correctly-ordered path, not the only one. A
        box with no hwdp has no hook at all, and a hook slower than DOCK_HOLD
        would let the hold expire and a capture write the collapsed layout into
        the store of the desk we are leaving: the binding fix stops that
        reaching the OTHER desk's store, and nothing stopped it corrupting
        this one.

        So while the current profile disagrees with the loaded one, capture is
        suppressed; and once it has disagreed for longer than DOCK_HOLD we
        ADOPT it ourselves rather than refusing forever, which is what makes
        the hook an optimisation rather than a dependency."""
        try:
            cur = engine.profile_id()
        except Exception:
            return False
        if cur == self.kb_profile:
            self.profile_drift_at = 0.0
            return False
        now = time.time()
        if not self.profile_drift_at:
            self.profile_drift_at = now
            logline(f"display profile is now {cur}, store is {self.kb_profile}"
                    f": holding capture for up to {DOCK_HOLD:.0f}s")
            return True
        if now - self.profile_drift_at < DOCK_HOLD:
            return True
        self._adopt_profile(cur, "noticed, no hook")
        return False

    def _sources_due(self, now=None):
        """Is an ask of a source due, by the clock, since the last capture?
        Then the store is marked dirty, so a capture runs and asks.

        THE ASK RIDES ON A CAPTURE, and a capture runs only when something
        changed. A desk that went quiet after a login therefore never made
        the re-asks the plan had scheduled: two work browser windows the
        account could not name yet (`-`, Chrome not having written them)
        were asked about three times in 26s and then not again, and sat
        unnamed and unplaced until something else happened (dragonfly
        2026-12-11 20:58). Asked here with the plan's own rows and state,
        neither of which it changes, so the schedule is the plan's."""
        rows = self.src_rows
        if not rows:
            return False
        try:
            plan, _ = engine.source_refresh_plan(
                rows, self.src_asked, time.time() if now is None else now,
                self.src_seen, answered=engine._SOURCE_WINDOWS,
                dashed=self.src_dashed,
                resized=self.src_resized)
        except Exception:                                  # noqa: BLE001
            return False
        if not plan:
            return False
        with self.lock:
            self.st["dirty"] = True
        return True

    def _poll_sources(self, snap):
        """Ask a source to identify its own windows when we cannot, and apply
        what it says about its restarted browser. Returns whether anything
        it reported CHANGED what a snapshot would now stamp, so the caller
        knows to take one again.

        THE PLAN DECIDES, and it is pure and checked: demand-driven, rate
        limited, and only where a capture cannot shrink that account's
        roster. See `engine.source_refresh_plan`.

        IT WAITS FOR THE WINDOW SET TO SETTLE rather than for the owner's
        expectation to be met. The first version compared against
        `self.saved` and required every app saved for that source to be
        live, and it NEVER FIRED at a login: that account's saved set names
        installers and dialogs that do not come back. See
        `engine.source_refresh_plan`.

        NEVER FATAL. This is a sudo subprocess on the capture thread, and
        every outcome of it is optional: without it the windows keep the
        source-alone key, which is where they were before any of this.
        """
        # KEPT FOR _sources_due, which asks the same plan between captures
        self.src_rows = snap["windows"]
        try:
            plan, self.src_seen = engine.source_refresh_plan(
                snap["windows"], self.src_asked, time.time(),
                self.src_seen, answered=engine._SOURCE_WINDOWS,
                dashed=self.src_dashed,
                resized=self.src_resized)
        except Exception as e:                             # noqa: BLE001
            logline(f"could not plan a source refresh: {e}")
            return False
        changed = False
        for src in plan:
            self.src_asked[src] = time.time()
            before = dict(engine._SOURCE_WINDOWS.get(src) or {})
            try:
                # THE PIDS GO WITH THE QUESTION. The snapshot rows carry
                # both halves (`pid` and `identifier`), which is the only
                # reason the refresh can send them from the capture thread
                # without a second round trip to the compositor.
                engine.source_trigger([src], "capture",
                                      views=snap["windows"])
            except Exception as e:                         # noqa: BLE001
                logline(f"could not ask {src} to identify its windows: {e}")
                continue
            if (engine._SOURCE_WINDOWS.get(src) or {}) != before:
                changed = True
            # COUNT EACH `-`, so a chrome window that stays unidentifiable is
            # asked about a bounded number of times (SOURCE_DASH_TRIES).
            for _tl, _d in (engine._SOURCE_WINDOWS.get(src) or {}).items():
                if _d == "":
                    self.src_dashed[(src, _tl)] = \
                        self.src_dashed.get((src, _tl), 0) + 1
            _bind = engine.take_source_rekey(src)
            if _bind:
                engine.record_rekeys([(f"{src}:{o}", f"{src}:{n}")
                                      for o, n in _bind.items()])
            with self.lock:
                n = engine.rekey_source(self.kb, src, _bind)
                # EVERY DESK'S STORE, or the slots another desk learned for
                # these same windows stay under ids nothing carries again.
                n_other = engine.rekey_other_stores(
                    lambda kb, _s=src, _b=_bind:
                        engine.rekey_source(kb, _s, _b),
                    self.kb_profile) if _bind else 0
            if n:
                changed = True
                logline(f"{src}: re-keyed {n} window slot(s) onto that "
                        f"account's restarted browser")
            if n_other:
                logline(f"{src}: re-keyed {n_other} slot(s) in other desks' "
                        f"stores too")
            # AND THE APP WINDOWS ITS BROWSER TOOK DOWN (engine.roster_carry):
            # a restarted Chrome reopens only its browser windows, so the
            # account is asked to start what its roster owes. Once per
            # carry: the resume marks them offered and the account stops
            # reporting them.
            _owed = engine.take_source_owed(src)
            if _owed:
                logline(f"{src}: its restarted browser left {_owed} app "
                        f"window(s) closed; asking it to reopen them")
                try:
                    engine.source_trigger([src], "resume",
                                          views=snap["windows"])
                except Exception as e:                     # noqa: BLE001
                    logline(f"could not ask {src} to resume: {e}")
        # PUBLISHED FOR EVERY ONE-SHOT VERB, because the map is per process:
        # without this `restore`, `restore --dry-run`, `predict` and `verify`
        # all read another account's windows as the source ALONE, and
        # measured on manifold a blind verb matched ZERO of eleven
        # per-window slots. The daemon is the only thing that has the map, so
        # it is the only thing that can publish it.
        #
        # NEVER FATAL AND CONTENT-COMPARED, so a poll that changed nothing
        # neither writes nor can fail the refresh.
        try:
            if engine.publish_sources():
                logline("published the per-window map for %d source(s)"
                        % len(engine._SOURCE_WINDOWS))
        except Exception as e:                             # noqa: BLE001
            logline(f"could not publish the per-window map: {e}")
        return changed

    def _capture_once(self, cap):
        """One snapshot: learn from it, save the knowledge, roll the history if
        this was a layout change rather than a tab flip. The SNAPSHOT is always
        whole: only what we LEARN from it is held back."""
        if self._in_transition() or self._profile_drift():
            return        # st["dirty"] stays set, so the next tick retries
        snap = snapshot(cap)
        # AND RE-TAKE IT IF THE REFRESH LEARNED ANYTHING, which is not an
        # optimisation: `snapshot` STAMPS each window's key, so the rows above
        # were stamped before the refresh could fill the cache they read.
        # Learning from them records the source-alone key and the per-window
        # identities arrive one capture LATE, which in a quiet session is the
        # event-driven-capture trap this file already records twice: nothing
        # dirties the store, so "next capture" can be never.
        #
        # ONE EXTRA SNAPSHOT, and only on the pass where a refresh actually
        # changed something, which the rate limit bounds to once a minute.
        if self._poll_sources(snap):
            snap = snapshot(cap)
            # AND LOOK AGAIN: a window the account has just NAMED does
            # nothing itself, so nothing else would bring the placer back to
            # it, and one placed or refused under the shared fallback is
            # owed its own slot (_renamed_from_seed).
            with self.lock:
                self.st["recheck"] = True
        # A SNAPSHOT TAKEN ACROSS A WORKSPACE SWITCH IS NOT LEARNED: its
        # workspaces may be a whole screen off (engine.stable_views), and
        # learning that is how a flip of the desk becomes a wrong slot. The
        # store stays dirty, so the next tick takes another.
        if snap.get("unstable"):
            return
        self._adopt_unheard(snap["windows"])
        hold = self._held(snap["windows"])
        # WHEN THE HOLD LIFTS, COME BACK. Capture is event-driven, so a window
        # held through the pass that recorded it gets no second look until
        # something else happens to dirty the store. In a busy session that is
        # immediate and invisible; in a quiet one the window sits in the
        # snapshot with no learned slot indefinitely, so it comes back at the
        # next login and has nowhere to be put.
        #
        # Only the "grace expired, never placed" release needs this. A window
        # that gets PLACED leaves the hold too, but placing it moves it, and a
        # geometry change is already a capture trigger.
        self.hold_until = min((self.deadline.get(i, 0) for i in hold),
                              default=0)
        refused = []
        with self.lock:
            roll = self.st["layout"]
            assigned = {}
            pin = self._pin_now()
            learn(self.kb, self.groups, snap["windows"], snap["time"], hold,
                  seen=self.seen_terms, outputs=snap["outputs"],
                  refused=refused, ledger=dict(self.slot_held),
                  assigned=assigned, pin=pin)
            # PINNED ONLY ONCE WRITTEN: a held window, or one still being
            # dragged, keeps its claim on the pin until a pass pins it.
            # AND NOT INTO A SHARED SLOT, which takes no pin (engine.pin_of):
            # the claim waits until the window's account names it.
            self.user_placed -= {
                vid for vid, k in assigned.items()
                if vid in pin and not engine.shared_slot(self.kb.get(k))}
            # MERGED, NOT REPLACED: a window held out of this pass keeps the
            # key it was learned under before. Dropped only on unmap and at a
            # desk change, which is when the map is handed to left_keys.
            self.learned.update(assigned)
            self.st["dirty"] = False
            self.st["layout"] = False
            save_knowledge(self.kb, self.kb_profile)
        self._note_refusals(refused)
        persist(snap, roll=roll)
        # A WINDOW STILL WAITING FOR ITS ACCOUNT KEEPS THE LOOP COMING BACK.
        # The ask in `_poll_sources` runs only inside a capture, and a capture
        # is due only when something dirties the store, so a window that is
        # pending and then goes quiet would never be asked about and would sit
        # unplaced until the fallback bound: found in the enclave VM rig, where
        # a pending window was still unplaced 45 seconds after login. BOUNDED,
        # because a pending window falls back to the source-alone key after
        # SOURCE_PENDING_S and so stops being pending, and the pause is the
        # debounce, so this is one snapshot every couple of seconds for at
        # most that long.
        if any(w.get("source") and w.get("app_id") and not w.get("key")
               for w in snap["windows"]):
            with self.lock:
                self.st["dirty"] = True
                self.st["last"] = time.time()

    def _note_refusals(self, refused):
        """Say why a live window is not being remembered. ONCE.

        THE DESIGN RULE IS TWO HALVES: never write an entry that cannot
        round-trip, and LOG the ones refused. The write path had enforced the
        first half for a month and said nothing at all, which is the silent
        refusal this package keeps rediscovering in other clothes.

        WHICH KINDS REACH THE LOG IS THE WHOLE JUDGEMENT, and the rest of this
        is bookkeeping. watch.log is the forensic record these notes quote
        verbatim, so a line that fires on a normal desk every second, or per
        window per session, costs more than it buys:

            never   ONE line per window. Decided and final, so it will not
                    resolve by waiting, and a reader who sees it knows that
                    window is not coming back. This is the class the rule is
                    about.
            parked  ONE line per CHANGE in the count, because an undock parks
                    every external window at once and the useful fact is the
                    number plus that it is deliberate. It self-clears on
                    redock, and says so.
            pending NOTHING. Sub-second and retried every capture (a terminal
                    at 0.25s, chrome until its session file catches up), so a
                    line here would be two per window per session describing a
                    state that was already over. `doctor` reports it per
                    window, which is where a question about one window goes."""
        now = [r for r in refused if r[3] == "never"]
        with self.lock:
            fresh = [r for r in now if (r[0], r[3]) not in self.refused_said]
            self.refused_said |= {(r[0], r[3]) for r in now}
            parked = len([r for r in refused if r[3] == "parked"])
            say_parked = parked != self.parked_said
            self.parked_said = parked
        for _vid, app, label, kind, why in fresh:
            logline(engine.refusal_note(app, label, kind, why))
        if say_parked and parked:
            logline(f"{parked} window(s) parked on an output that is not"
                    f" attached: not learning where they are until it is back")
        elif say_parked:
            logline("no windows are parked now: learning positions again")

    def _loop_failed(self, what, e, streak):
        """Report an error that escaped a daemon thread's loop BODY, and
        escalate rather than limp.

        **A THREAD WHOSE TARGET RAISES EXITS THAT THREAD ALONE.** The process
        lives, the status file may keep ticking, and whatever the thread was
        for stops dead: for the placer that is NOTHING IS EVER PLACED AGAIN
        this session, with no line anywhere. That is this package's "restore
        works, mostly" shape with the diagnostic removed.

        AND THE THREAD'S SURVIVAL MUST NOT DEPEND ON EVERY CALLEE HOLDING,
        which is the reason this is a BODY guard rather than more per-call
        ones. Measured by classifying each loop statement: the capture
        thread's `_poll_files`, `_poll_outputs` and `_write_status` all sat
        OUTSIDE its try, and the placer's `_recheck_all` guards its own
        `list_views` and its own place loop and not the step between them
        (an elimination pass, since retired). Auditing every raise path of
        every callee is an invariant nobody can hold, and the sweep says it
        was not held.

        THE POLICY IS THE CAPTURE STEP'S, deliberately, rather than a second
        one: log with the streak, and at the limit EXIT so the supervisor
        does a clean full respawn with fresh sockets. A guard that merely
        continued for ever would turn a dead thread into a silent one, which
        trades a loud failure for a quiet one. See respawn_report, which
        bounds the log when the respawn itself keeps failing."""
        logline(f"{what} loop error: {e} (streak {streak})")
        if streak >= CAPTURE_FAIL_LIMIT:
            logline(f"{what} loop failing {streak}x; exit for respawn")
            os._exit(1)

    def _capture_failed(self, e, cap, errstreak):
        """Handle a failed capture and return the socket to keep using. A
        request timeout leaves its response unread in cap's buffer, desyncing
        it off-by-one: every later call then reads the PREVIOUS call's response
        (the name/mapped KeyError storm). Reusing it never resyncs, so on a
        desync-class error drop the socket and reconnect; st["dirty"] stays
        set, so the next tick retries on the fresh socket. A benign error would
        not desync, so it is left alone: the streak backstop still covers a
        persistent one."""
        logline(f"capture error: {e} (streak {errstreak})")
        if is_desync_error(e):
            try:
                cap.close()
            except Exception:
                pass
            try:
                cap = connect()
            except Exception as e2:
                logline(f"cap reconnect failed: {e2}")
        # Fail loud: a sustained streak means the error is not clearing
        # (compositor wedged, or a class reconnect cannot fix). Exit so the
        # supervisor does a clean full respawn instead of limping on a broken
        # capture thread.
        if errstreak >= CAPTURE_FAIL_LIMIT:
            logline(f"capture failing {errstreak}x; exit for respawn")
            os._exit(1)
        return cap

    # --- events --------------------------------------------------------------

    def _event_loop(self, watch):
        """Read compositor events until the compositor goes away. Guard the
        WHOLE event body: a stalled-compositor IPC timeout, or any unforeseen
        error, on one event must skip that event, never fall out of the loop
        and end the daemon. The login-storm crash that piled Chrome up came in
        through exactly this path (a placement call)."""
        while True:
            try:
                msg = watch.read_next_event()
            except Exception as e:
                logline(f"watch loop exit: {e}")   # compositor gone: teardown
                break
            try:
                self._on_event(msg)
            except Exception as e:
                logline(f"event error ({msg.get('event', '?')}): {e}")

    def _on_event(self, msg):
        ev = msg.get("event", "")
        if ev == stacking.EVENT:
            self._stacking_changed(msg)
            return
        v = msg.get("view", {}) or {}
        if ev == "plugin-activation-state-changed":
            # PER OUTPUT, NOT PER NAME: `move` is one instance per output,
            # and a drag across monitors activates the target's instance
            # while the origin's is still active. Each then switches off at
            # the drop in no promised order, so tracking the name alone ended
            # the grab BEFORE the drop's geometry arrived and the user's drop
            # was never pinned (dragonfly 2026-12-07, every cross-monitor
            # drag of the morning).
            g = (msg.get("plugin") or "", msg.get("output"))
            if msg.get("state"):
                if g[0] in USER_PLACE_PLUGINS and not self._user_grab():
                    self.grab_vid = self.focused
                self.grabbing.add(g)
            else:
                self.grabbing.discard(g)
                if not self._user_grab():
                    # THE DROP IS WHAT IS PINNED, so a capture must follow
                    # it: the capture that ran during the drag pinned
                    # nothing (see _pin_now).
                    if self.grab_vid in self.user_placed:
                        self.st["dirty"] = True
                    self.grab_vid = None
        if ev == "view-focused":
            self.focused = v.get("id")
            self._note_focus(v)
        elif (ev == "view-geometry-changed" and v.get("id") is not None
              and v.get("id") == self.focused):
            self._note_focus(v)
        if v.get("id") is not None and (
                (ev == "view-geometry-changed"
                 and self._user_grab()
                 and v["id"] == self.grab_vid)
                or ev == "view-tiled"):
            self._note_user_placement(v, snapped=(ev == "view-tiled"),
                                      msg=msg)
        if ev in OUTPUT_EVENTS:
            # THE COMPOSITOR IS THE FIRST TO KNOW, and it is the only signal
            # that arrives before the windows move. hwdp's hook follows with
            # the new profile; this just stops us believing anything meanwhile.
            self._begin_transition(ev)
        if ev == "view-geometry-changed" and v.get("id") is not None:
            self._size_changed(v)
        # ONLY A WINDOW FEEDS THE PLACE CLOCK. wayfire sends view-mapped for
        # layer-shell surfaces too (a bar, a notification: role
        # `desktop-environment`), and a dock starts a bar on every new
        # monitor, so a dock inside PLACE_CAP of a login re-opened place
        # mode for IDLE_SETTLE with no window behind it (dragonfly
        # 2026-12-15 08:39:41, 118s after the login). A view with no role
        # is read as a toplevel, which is what one always was here.
        if (ev == "view-mapped" and v.get("id") is not None
                and v.get("role", "toplevel") == "toplevel"):
            self.deadline[v["id"]] = time.time() + PLACE_GRACE  # start grace
            self.mapped_at[v["id"]] = time.time()
            if self._placing_now():
                self.late_ok.add(v["id"])   # see Watcher.late_ok
            with self.lock:
                self.st["last_map"] = time.time()  # feed the IDLE_SETTLE clock
        if ev in PLACE_EVENTS:
            vid = v.get("id")
            if vid is not None and vid not in self.placed:
                # Defer to _placer_loop. Browsers wait TITLE_QUIET (re-armed
                # on every title change) so we never move one mid-restore;
                # other apps are stable at map -> a tiny settle, placed on the
                # next tick.
                wait = (TITLE_QUIET if is_browser(app_of(v))
                        else TITLE_QUIET_FAST)
                with self.lock:
                    self.pending[vid] = {"v": v, "due": time.time() + wait}
        elif ev == "view-unmapped" and v.get("id") is not None:
            self.placed.discard(v["id"])
            self.identified.discard(v["id"])
            self.deadline.pop(v["id"], None)
            # RELEASE THE SLOT, or closing a window would leave its place
            # permanently unusable and the NEXT window of that app would be
            # left adrift for the rest of the session.
            with self.lock:
                for _k in [k for k, _vid in self.slot_held.items()
                           if _vid == v["id"]]:
                    self.slot_held.pop(_k, None)
                self.learned.pop(v["id"], None)
                self.user_placed.discard(v["id"])
                self.mapped_at.pop(v["id"], None)
                self.seeded_as.pop(v["id"], None)
                self.seed_blind.discard(v["id"])
                self.left_keys.pop(v["id"], None)
                self.guard.pop(v["id"], None)
                # and forget having SAID it was refused, or a new window
                # reusing this vid would be refused silently. Same reason the
                # rest of this block exists: a per-view set that only grows
                # is a leak in a process that runs for weeks.
                self.slot_said = {p for p in self.slot_said
                                  if p[0] != v["id"]}
                self.cell_said.discard(v["id"])
                self.rescued.pop(v["id"], None)
                self.size_tried = {p for p in self.size_tried
                                   if p[0] != v["id"]}
                # and having said it would never be remembered, for the same
                # two reasons: a vid is reused, and a set that only grows is a
                # leak in a process that runs for weeks.
                self.refused_said = {p for p in self.refused_said
                                     if p[0] != v["id"]}
            # and the identity chrome resolved for it once and remembered. A
            # cache that only ever grows is a leak in a process that runs for
            # weeks, and this is the one moment we know the view is gone.
            chrome.forget_window(v["id"])
            # and the identity another ACCOUNT reported for it, cached for
            # the life of the view for the same reason chrome's is.
            engine.forget_source_window(v["id"])
            with self.lock:
                self.pending.pop(v["id"], None)
                # The retry budget is PER MAP, so it goes with the window.
                self.verify.pop(v["id"], None)
                self.watched.pop(v["id"], None)
                self.transpose_vids.discard(v["id"])
                self.place_tries.pop(v["id"], None)
                self.late_ok.discard(v["id"])
        if ev in KNOWLEDGE_TRIGGERS:
            with self.lock:
                self.st["dirty"] = True
                self.st["last"] = time.time()
                if ev in LAYOUT_TRIGGERS:
                    self.st["layout"] = True


def watch_worker(launch=True):
    """The supervised worker (the internal `_worker` verb): one Watcher, run
    until the compositor goes away or it crashes for the supervisor to
    catch."""
    Watcher(launch).run()
