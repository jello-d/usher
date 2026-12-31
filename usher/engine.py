"""The engine: the store, window identity, the plugins, and the verbs.

Everything usher knows how to DO, minus the daemon that does it
continuously (see usher.watch) and the verb dispatch that invokes it
(see usher.cli). Nothing here imports either of those.

Store ($XDG_STATE_HOME/usher, default ~/.local/state/usher):
  current.json             the latest snapshot
  history/<epoch>.json     rolling recent snapshots (match hints)
  milestones/<date>.json   first snapshot of each day (a stable "yesterday")

Identity for matching is (app_id, key), where key = identity(view). Unique-
app_id windows (slack, --app Gmail) key by app_id alone, title-independent.
App-SPECIFIC identity + respawn live in PLUGINS (see WindowPlugin): chrome, mux
and kitty ship built in, users add more in ~/.config/usher/plugins/. THE
VOLATILE TITLE IS NEVER THE KEY, and neither is whatever the window currently
shows: chrome keys by the SessionID of the window (from its own session file,
stable across a restart), mux by the COMMAND the terminal runs (`term:resume`,
or `term:latch <host>:<session>`, which is also how it is brought back), kitty
by the shell's CWD from /proc (`kitty:<cwd>`, respawned as a shell there). See
WindowPlugin, plugins(), identity() and learn().
"""
import contextlib
import fnmatch
import glob
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import date

# Chrome's own knowledge lives in usher.chrome, which imports NOTHING
# from here (it is a leaf), so this can be a plain module-level import with
# no cycle. Imported by name rather than qualified because chrome rebinds no
# global of its own (its one cache is mutated in place, never reassigned), so
# there is nothing here that can go stale. The engine's users of it are
# ChromePlugin, chrome_profiles_for, and the selftest fixtures.
from .chrome import (BROWSERS, CHROME_FLAGS, CHROME_STAGGER, browser_pids,
                     strip_counts, after_browser, app_window_argv,
                     is_app_window_argv, is_app_window_id,
                     claim_by_size, last_active_profiles,
                     browser_started, chrome_bind_windows, chrome_profile_map,
                     chrome_slot, chrome_window_group_ids, chrome_window_tabs,
                     is_chrome, is_chrome_slot, recorded_window_ids,
                     seed_slots, session_history, window_slot)

# usher.toplevels is the other leaf, and is imported QUALIFIED rather than by
# name so a test can stub `toplevels.list_toplevels` and have the engine see
# it: a name imported here would be a snapshot, which is the stale-copy hazard
# the package split already records for EXCLUDE_ERRORS and _PLUGINS.
from . import chrome, ready, stacking, toplevels

# pywayfire is needed only to talk to the live compositor, and is guarded so the
# module still imports (and `usher selftest` runs) without it.
try:
    from wayfire import WayfireSocket
    from wayfire.extra.wpe import WPE
except ImportError:
    WayfireSocket = WPE = None


def tolerant_views(views, mapped_toplevel=False):
    """The view list as a list of dicts, filtered the way pywayfire's
    `filter_mapped_toplevel` filters it, WITHOUT RAISING on a description
    that lacks a field. PURE.

    pywayfire indexes `v["mapped"]`, `v["role"]` and `v["pid"]`, and during
    an undock the compositor answered with a view that had no `mapped`: the
    listing raised, the re-place that follows a desk change ran over NO
    windows ("re-placing 0"), and seventeen of 21 were left where the
    undock put them (dragonfly 2026-11-13 17:14:42). A view caught half
    torn down is simply left out of that one listing.

    A REPLY THAT IS NOT A LIST IS NOT "NO VIEWS", it is the answer to some
    other request: read off a socket two threads were sharing, it was
    another call's `{"result": "ok"}`, and reading it as an empty desk made
    a dock re-place nothing (dragonfly 2026-11-17 12:01:30, "re-placing 0"
    over 24 windows). So it RAISES, and every caller already treats a
    listing that raises as "cannot tell yet"."""
    if not isinstance(views, list):
        raise ValueError(f"not a view list: {str(views)[:80]}")
    out = [v for v in views if isinstance(v, dict)]
    # A LIST OF SOMETHING ELSE IS NOT A VIEW LIST EITHER. A socket one
    # reply out of step hands back the previous request's answer, and an
    # output list is a list: filtered, it is no views at all, which is how
    # a dock re-placed nothing with the lock in place (dragonfly 2026-11-18
    # 15:26:34). Every view the compositor describes carries a role.
    if out and not any("role" in v for v in out):
        raise ValueError("not a view list: its items carry no role")
    if mapped_toplevel:
        out = [v for v in out if v.get("mapped") is True
               and v.get("role") != "desktop-environment"
               and v.get("pid", -1) != -1]
    return out


def tolerant_outputs(outputs):
    """The output list, keeping only outputs that carry a name and a
    geometry. PURE. An output being removed was answered without its
    `name` in the same undock, and every `{o["name"]: o ...}` raised.
    A reply that is not a list RAISES, for tolerant_views' reason."""
    if not isinstance(outputs, list):
        raise ValueError(f"not an output list: {str(outputs)[:80]}")
    if any(isinstance(o, dict) and "role" in o for o in outputs):
        raise ValueError("not an output list: its items are views")
    return [o for o in outputs if isinstance(o, dict) and o.get("name")
            and isinstance(o.get("geometry"), dict)]


def out_of_step(e):
    """True if a request failed without its reply being read whole, so a
    late reply may still arrive and be taken for the next one's. PURE.
    pywayfire raises plain Exceptions, so this reads the message: a
    timeout, a short or failed read, an undecodable reply, a dead socket.
    A clean error reply ("view is not toplevel") is none of these."""
    if isinstance(e, OSError):
        return True
    m = str(e).lower()
    return any(s in m for s in ("timeout", "failed to read",
                                "error reading message: json",
                                "empty response", "not connected"))


if WayfireSocket is not None:
    class UsherSocket(WayfireSocket):
        """pywayfire's socket, with the two listings usher reads made
        tolerant of a half-torn-down view or output (tolerant_views,
        tolerant_outputs). Built only by ipc() and connect()."""

        def send_json(self, msg):
            # ONE REQUEST AND ITS REPLY AT A TIME. pywayfire sends the
            # header and the body in two writes and then reads "the next
            # reply", with no lock, so two threads on one socket swap
            # replies: the capture thread's desk change listed views on the
            # placer's socket and was handed a placement's answer
            # (dragonfly 2026-11-17 12:01, "re-placing 0" over 24 windows).
            #
            # AND A REQUEST THAT DID NOT GET ITS REPLY RECONNECTS, here,
            # for every caller. A timed-out reply still arrives, late, and
            # is read as the answer to the NEXT request, so the socket is
            # one out of step for good. Four call sites logged a timeout
            # and carried on, and a dock read an output list as its view
            # list (dragonfly 2026-11-18 15:26:21, then "re-placing 0").
            # A clean error REPLY was read whole and leaves it in step.
            with self._usher_lock:
                try:
                    return super().send_json(msg)
                except Exception as e:
                    if out_of_step(e):
                        self.resync()
                    raise

        def resync(self):
            """Drop the connection and open a fresh one to the same
            socket, so nothing left unread on the old one can be taken
            for a reply. A failure to reopen leaves it closed, which
            the next request reports as not connected."""
            with self._usher_lock:
                try:
                    self.client.close()
                except Exception:                         # noqa: BLE001
                    pass
                try:
                    self.connect_client(self.socket_name)
                except Exception:                         # noqa: BLE001
                    pass

        @property
        def _usher_lock(self):
            lk = self.__dict__.get("_usher_lk")
            if lk is None:
                lk = self.__dict__.setdefault("_usher_lk",
                                              threading.RLock())
            return lk

        def list_views(self, filter_mapped_toplevel=False):
            try:
                return tolerant_views(super().list_views(False),
                                      filter_mapped_toplevel)
            except ValueError:
                # handed some other request's answer: out of step
                self.resync()
                raise

        def list_outputs(self):
            try:
                return tolerant_outputs(super().list_outputs())
            except ValueError:
                self.resync()
                raise
else:
    UsherSocket = None

# The work/personal boundary: this daemon runs as the personal account, so it
# must not record or move work-enclave windows. mux stamps work terminals with
# a "[WORK: <label>]" title banner; anything matching this is ignored end to
# end (never captured, never placed). Override with USHER_SKIP_TITLE.
SKIP_TITLE = re.compile(os.environ.get("USHER_SKIP_TITLE", r"^\[WORK"))


# THE EXIT CONTRACT, declared in one place because it is a contract: scripts
# and the power menu branch on it. The whole set, so a reader does not have to
# infer it from literals scattered over three modules, and so the check that
# polices it can DERIVE the allowed codes from here rather than carry a
# second hand-written copy that goes stale.
#
# THE SPLIT THAT MATTERS is between 1 and 2, and it is not "error" versus
# "worse error": 1 means usher DID what you asked and the answer is bad, 2
# means it could not do it at all. `doctor` exiting 2 (it cannot see the
# session) must not read like `doctor` exiting 1 (it saw a contract breach),
# because the first says nothing about the system and the second says
# something specific. `verify` with no prediction file and an unknown verb are
# the same shape: nothing was assessed.
EXIT_OK = 0        # did what you asked, and it was fine
EXIT_FAIL = 1      # did what you asked; the answer is bad
EXIT_CANNOT = 2    # could not do it at all: no such verb, no prediction,
#                    no visible session. Nothing was assessed.


def die_cannot(msg):
    """Say it on stderr and exit EXIT_CANNOT.

    **`sys.exit("text")` PRINTS THE TEXT AND EXITS ONE**, which is the
    idiomatic Python way to die with a message and is the wrong code for
    every one of these: the taxonomy above reserves 1 for "usher DID what
    you asked and the answer is bad", and a missing provider, an unreadable
    file, an unknown verb, an absent daemon or an unreachable compositor are
    all "could not do it at all".

    MEASURED: fifteen sites across cli and engine did that, so
    `usher cleanly not-a-verb` exited 1 while `usher not-a-verb` exited 2
    for the same class of mistake, and the man page documents 2 for "no such
    verb" in as many words. The exit-code check could not see them, because
    it classifies the INTEGER literals handed to sys.exit and a string
    argument is not one.

    ONE HELPER RATHER THAN FIFTEEN PAIRS of print-and-exit, so the intent is
    named at each site and a reader cannot mistake the code for a choice made
    there."""
    print(msg, file=sys.stderr)
    sys.exit(EXIT_CANNOT)


# This box's short hostname, matching tmux's #{host_short} (and `hostname -s`).
# It is what tells a LOCAL mux session from one reached over ssh: mux stamps the
# tmux SERVER's host into the terminal title, so the tag naming another box is
# the durable "this session lives on a different machine" signal. See
# mux_host_of.
LOCAL_HOST = os.uname().nodename.split(".")[0]


# --- never-place rules: transient windows session must ignore ---------------
# usher/exclude is the user-grown repository of windows that must open
# wherever you are, never be captured or placed: a blank New Tab, the Chrome
# profile picker, and so on. The old hardcoded Chrome list now ships as the
# file's default content. See the file's header for the format.
# ONE definition of where usher's user config lives. It was built inline three
# times and a fourth was about to be added; the same fact in four places is the
# thing this tree's single-source rule exists to stop.
_XDG_CONFIG = os.environ.get("XDG_CONFIG_HOME",
                             os.path.expanduser("~/.config"))
CONFIG_DIR = os.path.join(_XDG_CONFIG, "usher")


def config_path(name):
    """Where `name` lives. One directory, no fallback.

    This carried a per-file fallback to the pre-rename ~/.config/session for one
    release, so the two repos could cut over independently. Both machines are
    migrated and the old directory is gone from each, so the fallback is dead
    weight that would only ever resurrect a stale file someone restored by
    accident.
    """
    return os.path.join(CONFIG_DIR, name)


# --- the REPLAY allowlist: commands a terminal may be restarted running -----
# A terminal's identity is where its shell is (`kitty:<cwd>`), which cannot
# tell `top` in $HOME from an idle shell in $HOME, and at a login usher would
# bring both back as idle shells. The FOREGROUND COMMAND tells them apart, and
# re-running it brings the window back as what it was.
#
# OPT-IN, PER COMMAND, because re-running something you typed is a different
# kind of act from starting an app out of its desktop entry: `top` is
# harmless and `make deploy` is not. Only a command the user listed here ever
# enters a key or is replayed, so a transient one (`vim foo`, `less`) cannot
# mint a slot either, which is what keeps the key from churning on every
# command a shell runs.
REPLAY_FILE = config_path("replay")
REPLAY_SHELLS = ("sh", "ksh", "mksh", "bash", "dash", "zsh")
_REPLAY = {"sig": None, "rules": frozenset()}


def load_replay_rules(path=None):
    """The allowlisted command lines, one per line as you would type them.
    `#` comments and blank lines ignored, runs of whitespace collapsed, and a
    line holding a TAB or a NUL refused, since those are key separators.
    Cached on the file's mtime, so an edit applies at the next look and a
    missing file means nothing is replayed."""
    path = path or REPLAY_FILE
    try:
        sig = os.stat(path).st_mtime_ns
    except OSError:
        _REPLAY.update(sig=None, rules=frozenset())
        return _REPLAY["rules"]
    if sig == _REPLAY["sig"]:
        return _REPLAY["rules"]
    rules = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if not line or "\t" in raw.rstrip("\n") or "\0" in raw:
                    continue
                rules.add(" ".join(line.split()))
    except OSError:
        rules = set()
    _REPLAY.update(sig=sig, rules=frozenset(rules))
    return _REPLAY["rules"]


def typed_command(argv):
    """`argv` as the user would have typed it: the program's basename and its
    arguments. A SHELL RUNNING A SCRIPT is the script (`/bin/ksh ~/bin/tt` is
    `tt`), since that is the command typed and the interpreter is incidental.
    "" for nothing. PURE."""
    argv = [a for a in (argv or []) if a]
    if not argv:
        return ""
    if (os.path.basename(argv[0]) in REPLAY_SHELLS and len(argv) > 1
            and not argv[1].startswith("-")):
        argv = argv[1:]
    return " ".join([os.path.basename(argv[0])] + argv[1:])


def replay_line(argv, rules=None):
    """The allowlisted command this argv is, or "" when it is not one. The
    answer is the ALLOWLIST'S LINE, never the argv, so what a key carries and
    what a relaunch runs is exactly what the user wrote down."""
    rules = load_replay_rules() if rules is None else rules
    line = typed_command(argv)
    return line if line in rules else ""


def foreground_pid(shell_pid, tpgid, children):
    """The pid whose argv is the shell's FOREGROUND JOB, or None. PURE.

    `children` is the shell's children as (pid, pgrp). A job in another
    process group than the shell's is the job-control case and tpgid names
    it. A tpgid that IS the shell is two different states, and reading it
    as "idle" alone is the bug this exists for: an INTERACTIVE shell at its
    prompt, and a NON-INTERACTIVE one (`ksh -c "top; exec ksh -i"`, which is
    exactly how usher relaunches a remembered command) whose child runs in
    the shell's own group because `-c` has no job control. Exactly one child
    in that group is the job; none, or several, concludes nothing."""
    if not shell_pid or shell_pid < 0 or tpgid <= 0:
        return None
    if tpgid != shell_pid:
        return tpgid
    same = [c for c, g in children if g == tpgid]
    return same[0] if len(same) == 1 else None


def _proc_pgrp(pid):
    """A process's group id, or None."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8",
                  errors="replace") as f:
            return int(f.read().rsplit(")", 1)[1].split()[2])
    except (OSError, IndexError, ValueError):
        return None


def foreground_argv(shell_pid):
    """The argv of the job in the FOREGROUND of a shell's terminal, or [] when
    the shell itself is (idle at its prompt) or it cannot be read. From
    /proc/<pid>/stat's tpgid, the terminal's foreground process group, and
    `foreground_pid` for which process in it is the job."""
    if not shell_pid or shell_pid < 0:
        return []
    try:
        with open(f"/proc/{shell_pid}/stat", encoding="utf-8",
                  errors="replace") as f:
            rest = f.read().rsplit(")", 1)[1].split()
        tpgid = int(rest[5])
    except (OSError, IndexError, ValueError):
        return []
    kids = []
    if tpgid == shell_pid:
        kids = [(c, _proc_pgrp(c)) for c in _proc_children(shell_pid)]
    job = foreground_pid(shell_pid, tpgid, kids)
    return _proc_argv(job) if job else []


EXCLUDE_FILE = os.environ.get(
    "USHER_EXCLUDE_FILE", config_path("exclude"))


REGEX_PROBE_LEN = 20       # measured: every catastrophic pattern tried is
REGEX_PROBE_BUDGET = 0.005  # already 46ms+ here, every realistic one 0.011ms


def regex_probe(pattern):
    """The slowest this pattern runs against a few SHORT adversarial strings,
    in seconds. PURE, and bounded by construction: we choose the input, so
    the worst this can cost is one blown-up match on twenty characters.

    WHY IT EXISTS. A rule file is hand-written and its patterns are matched
    against a title the APPLICATION chose, on every window on every capture.
    CPython's regex engine does not release the GIL, so a catastrophic
    backtracker does not raise and does not merely slow a thread: it freezes
    the whole daemon, capture, placer, status writes and event loop
    together. Measured with `^(a+)+$` against one title: 0.05s at twenty
    characters, NO ANSWER IN EIGHT SECONDS at thirty. The symptom is a grey
    tray and silence, because the process that would report it is the one
    that stopped.

    AND NO TIMEOUT CAN CATCH IT AFTER THE FACT, which is why this runs at
    LOAD: `re` has no timeout, a thread cannot bound a GIL-holding spin (the
    first attempt to measure this printed nothing at all and had to be
    killed from outside), and a subprocess per match is absurd. The only
    moment usher controls the input is here.

    MEASURED RATHER THAN PATTERN-MATCHED, so it needs no theory of which
    constructs are dangerous: at twenty characters the seven catastrophic
    patterns tried took 46 to 182ms and thirteen realistic ones, the
    fleet's own among them, took 0.001 to 0.011ms. A budget of 5ms sits
    450x above the worst real rule and 9x below the fastest bad one.

    PARTIAL, AND SAID SO: a pattern that only explodes on some other shape
    of input passes this. It is a floor under the failure, not a proof of
    safety."""
    n = REGEX_PROBE_LEN
    rx = re.compile(pattern) if isinstance(pattern, str) else pattern
    hi = 0.0
    # EACH PROBE ENDS IN A CHARACTER THAT FORCES THE MATCH TO FAIL, since a
    # backtracker only explores the whole space when it cannot succeed.
    for s in ("a" * n + "!", "x" * n + "!", "ab" * (n // 2) + "!",
              " " * n + "!", "," * n + "!", "0" * n + "!"):
        t0 = time.monotonic()
        try:
            rx.search(s)
        except Exception:                                  # noqa: BLE001
            pass
        hi = max(hi, time.monotonic() - t0)
    return hi


def load_exclude_rules(path=EXCLUDE_FILE):
    """Parse usher/exclude into compiled (app_re, title_re) pairs. Every rule
    is one line, '<app-regex> :: <title-regex>': both fields required, use
    '.*' for "any". A line starting with # is a comment, blanks ignored.
    Patterns are Python regexes matched with re.search, so they are UNANCHORED
    (a substring test): add ^...$ to pin, exactly as the work boundary's own
    ^\\[WORK does. Returns (rules, errors): a line missing '::' or with a bad
    regex is collected into errors: surfaced by `usher exclude`,
    logged by the watcher, and skipped, never crashing the headless
    daemon. A missing
    or unreadable file yields ([], []); the built-in work-boundary and
    scratch-terminal skips still apply. Read once per process, so an edit is
    picked up by the next worker respawn or a re-run of usher-mgr watch."""
    rules, errors = [], []
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return rules, errors
    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "::" not in line:
            errors.append((n, line, "missing '::' (use '<app> :: <title>')"))
            continue
        app, title = (s.strip() for s in line.split("::", 1))
        try:
            _ar, _tr = re.compile(app or ".*"), re.compile(title or ".*")
        except re.error as e:
            errors.append((n, line, f"bad regex: {e}"))
            continue
        slow = [p.pattern for p in (_ar, _tr)
                if regex_probe(p) > REGEX_PROBE_BUDGET]
        if slow:
            # THE SYSTEM IS PROTECTED ABOVE ANY PARTICULAR RULE, so the rule
            # is REFUSED rather than merely flagged. See regex_probe: a
            # pattern this slow on twenty characters freezes the whole
            # daemon on a title an application chose, and the freeze cannot
            # report itself.
            errors.append((n, line, (
                "REFUSED, it can freeze the daemon: %s took over %.0fms on a"
                " %d-character probe, so a long window title would never"
                " finish matching (a nested quantifier like (a+)+ is the"
                " usual cause)"
                % (slow[0][:40], REGEX_PROBE_BUDGET * 1000,
                   REGEX_PROBE_LEN))))
            continue
        rules.append((_ar, _tr))
    return rules, errors


EXCLUDE_RULES, EXCLUDE_ERRORS = load_exclude_rules()


def is_transient(v):
    """True if the window must open wherever the user is: never captured (a
    stored "New Tab" would drag every future new tab to one spot), never placed.
    Takes a view/window/entry dict. Two sources: a usher/exclude config rule
    (blank New Tab, profile picker, a pre-load "Google Chrome" title: config-
    driven, grows without a code change).

    POLICY ONLY. READINESS BELONGS TO Resolution, and conflating the two is a
    bug this has had before: "the user does not want this window remembered"
    is a different fact from "usher cannot identify this window", and they
    produce the same boolean."""
    v = pview(v)
    app, t = v["app"], v["title"].strip()
    return any(ar.search(app) and tr.search(t) for ar, tr in EXCLUDE_RULES)


def reload_exclude():
    """Re-read usher/exclude into the module globals, live: the watch loop
    calls this when the file's mtime changes, so an edit applies on save with no
    reload. is_transient reads EXCLUDE_RULES on each call, so the swap is picked
    up immediately (the GIL makes the rebinding atomic across the threads)."""
    global EXCLUDE_RULES, EXCLUDE_ERRORS
    # THE PATH IS PASSED, as reload_anchor passes INCLUDE_FILE and as this
    # function's own docstring is cited for. A bare call takes
    # load_exclude_rules' DEFAULT, which Python evaluates once at def time,
    # so it is a snapshot of EXCLUDE_FILE and rebinding that global has no
    # effect: harmless in production, where nothing rebinds it, and the
    # reason this reload could not be driven and never was.
    EXCLUDE_RULES, EXCLUDE_ERRORS = load_exclude_rules(EXCLUDE_FILE)
    logline(f"exclude reloaded: {len(EXCLUDE_RULES)} rule(s),"
            f" {len(EXCLUDE_ERRORS)} error(s)")
    for _n, _text, _msg in EXCLUDE_ERRORS:
        logline(f"exclude rule error (line {_n}): {_msg}: {_text!r}")


# --- anchor (include) rules: the OPT-IN set placed in SETTLED state -----------
# usher/include mirrors usher/exclude's '<app-regex> :: <title-regex>'
# format. It is the settled-state whitelist: once the place start window
# ages out, ONLY windows matching an anchor rule are (re)placed; everything else
# opens where you are and stays (default follow-me: an empty/absent file
# anchors nothing). Exclude still wins: a window matching both is never placed.
INCLUDE_FILE = os.environ.get(
    "USHER_INCLUDE_FILE", config_path("include"))

ANCHOR_RULES, ANCHOR_ERRORS = load_exclude_rules(INCLUDE_FILE)


def is_anchored(app, title):
    """True if the window matches a usher/include rule: the opt-in set that
    is STILL placed in the conservative settled state."""
    t = title.strip()
    return any(ar.search(app) and tr.search(t) for ar, tr in ANCHOR_RULES)


def reload_anchor():
    """Re-read usher/include live, exactly as reload_exclude does its file."""
    global ANCHOR_RULES, ANCHOR_ERRORS
    ANCHOR_RULES, ANCHOR_ERRORS = load_exclude_rules(INCLUDE_FILE)
    logline(f"anchor reloaded: {len(ANCHOR_RULES)} rule(s),"
            f" {len(ANCHOR_ERRORS)} error(s)")
    for _n, _text, _msg in ANCHOR_ERRORS:
        logline(f"anchor rule error (line {_n}): {_msg}: {_text!r}")


def is_mux_term(app, title):
    """A named mux terminal: kitty whose title is 'session:window' (a mux
    session attached). NOT a plain 'terminal', a scratch 'ksh:', or a work
    window. These are the only terminals session tracks, places and
    relaunches, and the ones a single window cycles through as it switches
    sessions."""
    return (app == "kitty" and ":" in title
            and not SKIP_TITLE.search(title))


STATE = os.path.join(
    os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
    "usher")
# Marker a worker drops once it has actually RUN launch_missing, so the launch
# survives the first worker dying to the compositor-startup race: the supervisor
# keeps launch on until this exists, not just for the first-spawned worker.
LAUNCHED = os.path.join(STATE, ".launched")
HISTORY_KEEP = 20      # recent snapshots retained under history/
MILESTONE_DAYS = 14    # daily milestones retained under milestones/


# --- display PROFILE: one remembered layout per monitor set -----------------
# A placement only means anything on the monitors it was learned on. With ONE
# flat store, docking and undocking overwrite each other's layout, and a window
# whose output is absent is simply unplaceable, which reads as "usher does
# nothing" rather than "that layout belongs to your other desk". So the
# knowledge base is keyed by the CONNECTED SET.
#
# hwdp owns display identity on these boxes (`hwdp id` is EDID-derived), so it
# is the preferred source and the two agree by construction. It is a SOFT
# dependency, like mux: without it the id is derived from the outputs the last
# snapshot saw, and failing that everything lands in one "default" profile,
# which is exactly the old behaviour.
PROFILE_TTL = 5.0             # seconds; a display change settles well inside it
_PROFILE = {"id": None, "at": 0.0}


def hwdp_id():
    exe = shutil.which("hwdp")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "id"], capture_output=True, text=True,
                             timeout=3)
    except Exception:
        return None
    return out.stdout.strip() or None


# The connector -> panel map, cached like the profile for the same reason: it
# is consulted on every placement and costs a subprocess. Invalidated outright
# on a display change, which is the one moment it is certainly wrong.
PANEL_TTL = 5.0
_PANELS = {"map": None, "at": 0.0}


def panel_map(fresh=False):
    """{connector: panel-id} from `hwdp id --panels`, empty when it cannot be
    asked.

    A SLOT NAMES A MONITOR, NOT A CABLE. usher stores the output a window was
    learned on, and in a docking setup the connector name is the least stable
    thing there is: which port, which MST hub, what order the hub enumerated.
    Measured in a nested compositor, a re-created output came back as WL-3
    having been WL-2, so every slot stored for the old name was unreachable
    while the monitor was sitting right there.

    SOFT, exactly like hwdp_id: with no hwdp the map is empty and every slot
    falls back to matching on the connector name, which is the behaviour this
    had before. An empty map must therefore never be read as "no panel
    matches", only as "we cannot tell", which is what entry_output does."""
    now = time.time()
    if not fresh and _PANELS["map"] is not None \
            and now - _PANELS["at"] < PANEL_TTL:
        return _PANELS["map"]
    out = {}
    exe = shutil.which("hwdp")
    if exe:
        try:
            r = subprocess.run([exe, "id", "--panels"], capture_output=True,
                               text=True, timeout=3)
            for ln in r.stdout.splitlines():
                parts = ln.split()
                if len(parts) == 2:
                    out[parts[0]] = parts[1]
        except Exception:
            out = {}
    _PANELS["map"], _PANELS["at"] = out, now
    return out


# How long a display change may hold learning, and wait for the desk's grid,
# before it gives up and acts on what is there. The reasoning is at its main
# use, watch.DOCK_HOLD; it is defined here because `display-changed` with no
# daemon waits for the grid by the same bound.
DOCK_HOLD = float(os.environ.get("USHER_DOCK_HOLD", 20))

# The desk's surface map, cached like the panel map and for the same reason.
SURFACE_TTL = 5.0
_SURFACES = {"map": None, "why": "", "at": 0.0, "default": None}


def desk_grid():
    """The workspace grid hwdp declares for the desk switched on NOW, as
    (width, height), or None when it declares none or cannot be asked.

    THE TRANSPOSE WAITS ON THIS. A display change is several steps (outputs
    drop or arrive, kanshi arranges them, the integrator sets the grid) and
    the sweep is the last; placed against the old grid, a slot on a cell the
    new grid has is clamped onto one the old grid has, and windows pile up.
    None means usher cannot know which grid is coming, so it does not wait
    for one."""
    exe = shutil.which("hwdp")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "surfaces", "--grid"], capture_output=True,
                           text=True, timeout=5, stdin=subprocess.DEVNULL)
    except Exception:                                      # noqa: BLE001
        return None
    g = (r.stdout or "").split() if r.returncode == 0 else []
    if len(g) == 2 and all(x.isdigit() for x in g):
        return int(g[0]), int(g[1])
    return None


def wait_for_grid(want, outputs, bound, step=0.1, sleep=time.sleep,
                  clock=time.time):
    """Wait until the compositor's grid is `want` on every output, for at
    most `bound` seconds. True when it got there (or nothing is declared),
    False when the bound passed. `outputs` is a callable listing them; one
    that raises reads as "not yet", since a compositor laying out a dock
    can be slow to answer and that is not evidence of a grid.

    WHAT `display-changed` DOES WITH NO DAEMON (hwdp U12): run alongside
    the integrator's hook, it starts before that hook has set the grid, and
    a restore then would put every window owed a cell the new grid adds on
    the cells the old one has. It waits for the GRID, not for a change, so
    an older hwdp running it after the hook finds the grid there at once."""
    if not want:
        return True
    end = clock() + bound
    while True:
        try:
            if grid_settled(outputs(), want):
                return True
        except Exception:                                  # noqa: BLE001
            pass
        if clock() >= end:
            return False
        sleep(step)


def grid_settled(outputs, want):
    """Has the compositor's grid reached `want` on every output? PURE.

    No `want` is settled: there is nothing declared to wait for. No outputs
    is NOT settled, since that is the middle of a change rather than its end.
    An output reporting no grid concludes nothing and so is not settled
    either: waiting costs at most the bound, a sweep against an unknown grid
    is the pile-up this exists to prevent."""
    if not want:
        return True
    if not outputs:
        return False
    for o in outputs:
        ws = o.get("workspace") or {}
        if (ws.get("grid_width"), ws.get("grid_height")) != tuple(want):
            return False
    return True


def surface_map(fresh=False):
    """({surface: slot}, why) from `hwdp surfaces`, where a slot is the same
    shape a store entry uses: output, workspace, pos, size.

    A SURFACE IS A NAME FOR A PART OF A PANEL AT THIS DESK, authored per
    display profile in hwdp. hwdp resolves the rect, so usher never sees a
    fraction and the scale model stays where only hwdp can compute it: a
    4K portrait at scale 1 is logically 2160x3840 and at 1.25 it is 1728x3072,
    so the same "bottom half" is a different rect on the same hardware.

    THE RECT NEEDS NO CONVERSION. hwdp reports it output-local and usher's
    `pos` is cell-local, and those coincide because in wayfire every workspace
    is exactly the output's size. Verified by round-tripping a real row
    through target_geometry and place_of: identical.

    `why` IS EMPTY WHEN THE ANSWER IS TRUSTWORTHY, including when it is
    legitimately empty because this desk has no map authored. It is a sentence
    only when we could not ask, because those are different facts and a report
    that showed an empty map for both would be this project's oldest recurring
    bug. hwdp separates them by STATUS on purpose:

        rc 0   answered; no file is also 0, with nothing printed
        rc 2   the file is BROKEN, and stdout is empty by design
        rc 3   no session, so it cannot know what is switched on

    SO ANY NON-ZERO IS "NO MAP", never a partial one. hwdp refuses a broken
    file whole rather than emitting the good lines, for the reason usher's own
    pick_socket refuses two sockets: a half-right map seeds windows into the
    wrong places silently, which is worse than no map at all."""
    now = time.time()
    if not fresh and _SURFACES["map"] is not None \
            and now - _SURFACES["at"] < SURFACE_TTL:
        return _SURFACES["map"], _SURFACES["why"]
    out, why, dflt = {}, "", None
    exe = shutil.which("hwdp")
    if not exe:
        why = "no hwdp on PATH, so this desk has no surface map"
    else:
        try:
            # THE MAP MODE FIRST (`--map`: the region as a fraction of its
            # panel, and the desk's DEFAULT), the plain record if this hwdp
            # predates it, which it says by refusing the argument.
            r = subprocess.run([exe, "surfaces", "--map"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode and "unexpected argument" in (r.stderr or ""):
                r = subprocess.run([exe, "surfaces"], capture_output=True,
                                   text=True, timeout=5)
            if r.returncode:
                why = (f"`hwdp surfaces` exited {r.returncode}: "
                       + (r.stderr.strip().splitlines() or ["no detail"])[0])
            else:
                out, why, dflt = _parse_surface_map(r.stdout)
        except Exception as e:
            why = f"could not run `hwdp surfaces`: {e}"
    # THE INVARIANT A CONSUMER RELIES ON: a `why` always comes with an EMPTY
    # map, so one test for "usable" is enough downstream and nobody has to
    # check both. Asserted by a check, since duplicating the guard in every
    # caller is how two of them come to disagree.
    if why:
        out, dflt = {}, None
    _SURFACES.update({"map": out, "why": why, "at": now, "default": dflt})
    return out, why


def surface_default(fresh=False):
    """This desk's DEFAULT region as a slot (with its `name`), or None: where
    a window goes whose cell no surface claims. Read through surface_map, so
    one cache answers both and they cannot describe two different desks."""
    surface_map(fresh)
    return _SURFACES["default"]


def _parse_surfaces(text):
    """({surface: slot}, why) for one `hwdp surfaces` stdout. The map's
    DEFAULT, if any, is dropped here: see _parse_surface_map."""
    out, why, _d = _parse_surface_map(text)
    return out, why


def _parse_surface_map(text):
    """({surface: slot}, why, default slot or None) for `hwdp surfaces` or
    `hwdp surfaces --map` stdout. The map record carries five more fields,
    PANEL FX FY FW FH, kept on the slot as `region_panel` and `frac`; the
    DEFAULT is the one record whose cell is `* *`.

    REFUSED WHOLE ON A BAD LINE, matching what hwdp does with a bad FILE. A
    map we have half parsed is the same hazard as one hwdp half validated, and
    the two sides disagreeing about which half to trust is worse than either."""
    out, default = {}, None
    for n, ln in enumerate(text.splitlines(), 1):
        if not ln.strip():
            continue
        f = ln.split()
        if len(f) not in (8, 13):
            return {}, (f"`hwdp surfaces` line {n} has {len(f)} fields, "
                        "expected 8 or 13; ignoring the whole map"), None
        is_default = f[2:4] == ["*", "*"]
        try:
            cell = [0, 0] if is_default else [int(float(x)) for x in f[2:4]]
            rect = [int(float(x)) for x in f[4:8]]
            frac = [float(x) for x in f[9:13]] if len(f) == 13 else None
        except ValueError:
            return {}, (f"`hwdp surfaces` line {n} has a non-numeric field; "
                        "ignoring the whole map"), None
        slot = {"output": f[1], "workspace": cell, "pos": rect[0:2],
                "size": rect[2:4]}
        if len(f) == 13:
            # NOT `panel`: that field is a store entry's and has named
            # writers (checked); a surface's panel is a different record's.
            slot.update({"region_panel": f[8], "frac": frac})
        if is_default:
            if default is not None:
                return {}, (f"`hwdp surfaces` line {n} is a second DEFAULT; "
                            "ignoring the whole map"), None
            default = dict(slot, name=f[0])
        else:
            out[f[0]] = slot
    return out, "", default


def cell_fits(slot, outputs):
    """Is a slot's workspace cell inside the live grid of its output?

    ASKED OF A SEED **AND** OF A LEARNED ENTRY, which is why it is no longer
    named for the surface map. It was written for the seed, where hwdp passes
    a cell through WITHOUT checking it (the grid size is the integrator's,
    tackup's shapes/<shape>/, not hwdp's: measured on a 3x3 desk, `cell 5 9`
    resolves and prints at status 0). A LEARNED entry can name a cell the grid
    does not have too, and that path was unguarded.

    USHER IS THE ONLY ONE THAT CAN CHECK IT. hwdp knows the shape but not the
    grid, the integrator knows the grid but not the slot, and usher reads the
    LIVE grid straight off the compositor. Same division as everything else
    here: a consumer reads geometry, grid included, from the compositor, and
    asks hwdp only for what the compositor cannot know.

    HOW A LEARNED ENTRY COMES TO EXCEED THE GRID, since "the profile decides
    the grid" makes it look impossible: the profile is the ATTACHED panel set
    and the shape is the ENABLED head count, and those are different sets.
    Turning a monitor off without unplugging it keeps the profile and changes
    the shape, so the grid moves under a store keyed to the unchanged
    profile. An edit to a shape's grid does the same thing.

    AND IT MATTERS RATHER THAN BEING TIDY, measured live in a nested
    compositor rather than argued: wayfire ACCEPTS a geometry past the edge of
    the virtual desktop exactly as asked (x=2660 on a 2560px-wide desktop), so
    the window is stranded where no workspace navigation reaches it. Worse,
    `place_of` reads that position back correctly and `placement_landed`
    returns True, so the read-back CONFIRMS the stranding and the next capture
    re-learns the same slot: permanently wrong, and silent.

    THE OUTPUT IS RESOLVED BY PANEL, through entry_output, as placement
    resolves it. A slot learned on DP-7 names the monitor that is DP-11
    after a re-dock (dragonfly 2026-12-08: both externals renamed), so a
    lookup by the stored NAME found nothing and refused every slot on an
    external monitor as off the grid, while the caller had already found
    the right output for it."""
    o = entry_output(slot, outputs)
    if not o:
        return False
    if slot.get("sticky"):
        return True     # on every workspace, so no cell to be outside of
    ws = o.get("workspace") or {}
    gw = int(ws.get("grid_width") or 0)
    gh = int(ws.get("grid_height") or 0)
    if gw <= 0 or gh <= 0:
        return True     # no grid reported: conclude nothing, as ever
    # THE ORIGIN CELL OR THE CENTRE CELL: either on the grid means the
    # window can be shown there (fit_entry rehomes and pulls it in). The
    # centre half is for a window snug at the left edge of the leftmost
    # column: it overhangs by its shadow, so its ORIGIN is in cell -1 while
    # all of it is on screen (dragonfly 2026-11-16: ws(-1,0) x=2144 on a
    # 2160 panel, learned and then refused as off-grid at the next restore).
    def _in(c):
        return 0 <= int(c[0]) < gw and 0 <= int(c[1]) < gh
    return (_in(slot.get("workspace", [0, 0]))
            or _in(rehome(slot, o).get("workspace", [0, 0])))


def clamp_cell(slot, outputs):
    """`slot` with its workspace cell brought inside its output's live grid.
    PURE; the slot itself unless something changed. A grid the compositor
    does not report concludes nothing, as in cell_fits. The output is
    resolved by panel, as there."""
    o = entry_output(slot, outputs)
    ws = (o or {}).get("workspace") or {}
    gw, gh = int(ws.get("grid_width") or 0), int(ws.get("grid_height") or 0)
    if gw <= 0 or gh <= 0:
        return slot
    x, y = [int(n) for n in (slot.get("workspace") or [0, 0])]
    cx, cy = min(max(0, x), gw - 1), min(max(0, y), gh - 1)
    return slot if (cx, cy) == (x, y) else dict(slot, workspace=[cx, cy])


def surface_of(w, surfaces):
    """The surface name whose rect CONTAINS window w's placement, or "".

    Recorded on a learned entry so the slot carries its logical address as
    well as its pixels. That name is the only thing that can carry meaning
    from one desk to another, because a cell coordinate cannot: (2,2) does not
    exist in a 2x2 grid, and a 1920x1080 rect means nothing on a portrait
    panel. The rect stays per-profile and learned; the name is what travels.

    BY CENTRE, NOT BY CORNER OR BY CONTAINMENT. A window is rarely flush with
    a surface and may overhang it, so "which half is it in" is the question
    rather than "is it inside". With halves that is unambiguous, and it is the
    cheapest rule that cannot report nothing for a window plainly in one.

    THE FIRST CONTAINING MATCH WINS, AND THERE CAN ONLY BE ONE. hwdp refuses a
    file whose surfaces overlap inside one panel and cell, verified against the
    real verb (a `full` and a `top` in one cell exits 2, naming the pair), so
    no centre can fall in two. A size tie-break was written here first and
    removed: the planted regression inverting it was UNCATCHABLE, which is how
    code that can never change an outcome announces itself."""
    return surface_region(w, surfaces)[0]


def surface_sig(surfaces, default=None):
    """What a surface map SAYS, as a comparable value: each surface's name,
    output, cell and rect, and the default's. PURE. Two reads of an
    unchanged map give equal values whatever order hwdp printed them in."""
    def one(name, s):
        return (name, s.get("output"),
                tuple(s.get("workspace") or ()), tuple(s.get("pos") or ()),
                tuple(s.get("size") or ()))
    return (tuple(sorted(one(n, s) for n, s in (surfaces or {}).items())),
            one(default.get("name") or "", default) if default else None)


def slot_drifted(e, surfaces, output=None):
    """True when learned slot `e` no longer lies in the surface it was
    learned in, under the map as it stands NOW. PURE.

    THE SURFACE NAME IS THE INTENT, THE RECT ONLY A TUNING of it, valid
    while it still lies in that surface. Move a surface to another panel and
    every slot learned in it still names it while its rect points at the old
    panel; trusting the name would send those windows back where the surface
    used to be. False when there is nothing to check: no surface recorded,
    or a name this map no longer has (renamed or deleted), where there is no
    intent left to enforce and the rect stands.

    `output` is the output the slot RESOLVES to now (entry_output, which
    follows the PANEL), when the caller knows it: a slot names its monitor
    by panel, and a connector renamed under it (another dock port) is the
    same monitor, not a drift."""
    # A PIN IS WHERE THE USER PUT THE WINDOW IN ITS SURFACE, so it is the
    # pin that is asked, and it follows the surface like any slot. It used
    # to be exempt ("wherever the map has moved"), which left five pinned
    # windows in their old cells when a desk's map was re-laid out
    # (dragonfly 2026-11-18 20:02): the user had placed them in a SURFACE,
    # not in a cell number. follow_pins moves the pin itself at a map change.
    e = placement_entry(e)
    name = (e or {}).get("surface") or ""
    if not name or name not in (surfaces or {}):
        return False
    if output:
        e = dict(e, output=output)
    return surface_of(e, surfaces) != name


def panel_output(e, panels):
    """The connector entry `e`'s recorded PANEL is attached to now, from a
    {connector: panel-id} map, or None when the entry has no panel or the
    map does not name it. PURE; entry_output's panel half for code holding
    no live outputs (a store's pins, moved at a map change)."""
    pan = (e or {}).get("panel")
    if not pan:
        return None
    return next((n for n, pid in sorted((panels or {}).items())
                 if pid == pan), None)


def follow_pin(p, surfaces, panels=None):
    """The pin `p` moved to where its surface is NOW, or None when it need
    not move. PURE.

    THE PIN'S MONITOR IS ITS PANEL, from `panels` ({connector: panel-id})
    when given, as placement resolves it: a pin learned on DP-9 is on the
    monitor called DP-11 after a re-dock, which is not a drift. Asked by
    the stored NAME, every pin on an external monitor read as moved at the
    first dock whose connectors were renamed (dragonfly 2026-12-08: eight
    at once), and each was rewritten with its panel cleared, so the next
    rename moved them all again.

    EXACT WHEN THE SURFACE KEPT ITS SIZE, which a re-laid-out map usually
    does (a surface moved to another cell): the window keeps its offset
    inside the surface to the pixel, overhang included, so a window the user
    put snug in a corner stays snug in that corner. Otherwise it is laid
    out the way a seed is (surface_seed), from the same name and fraction."""
    if not slot_drifted(p, surfaces, panel_output(p, panels)):
        return None
    name = p.get("surface") or ""
    s = (surfaces or {}).get(name)
    if not s:
        return None
    frac = p.get("surface_frac")
    sw, sh = s["size"]
    moved = None
    if frac and len(frac) == 4 and frac[2] > 0 and frac[3] > 0:
        ow, oh = p["size"][0] / frac[2], p["size"][1] / frac[3]
        if abs(ow - sw) <= 2 and abs(oh - sh) <= 2:
            moved = dict(p, pos=[s["pos"][0] + round(frac[0] * ow),
                                 s["pos"][1] + round(frac[1] * oh)])
    if moved is None:
        seed = surface_seed([dict(p)], {name: s})
        if not seed:
            return None
        moved = dict(p, pos=seed["pos"], size=seed["size"])
    moved.update(output=s["output"], workspace=list(s["workspace"]),
                 panel=(panels or {}).get(s["output"], ""), surface=name)
    moved["surface_frac"] = surface_frac(moved, s)
    return moved


def follow_pins(kb, surfaces, panels=None):
    """Move every pin in `kb` whose surface the map has moved, in place, and
    return how many moved. Run at a map change and when a store is loaded,
    so a pin follows its surface whether or not the daemon was there to see
    the edit."""
    n = 0
    for e in kb.values():
        p = pin_of(e)
        if not p:
            continue
        q = follow_pin(p, surfaces, panels)
        if q:
            e["pinned"] = q
            n += 1
    return n


def carry_surface(new, old, surfaces, outputs):
    """Keep `old`'s surface name on a freshly learned entry while that
    surface sits on a cell the live grid does not have. PURE apart from
    `new`, which it fills.

    A MAP AND ITS GRID ARRIVE SEPARATELY: on dragonfly 2026-11-18 the map
    named a fourth column at 20:02 and the grid had it minutes later. In
    between, every capture labelled a window by whichever surface now covers
    the spot it stood on, so a window that belonged in `personal-main` was
    recorded as `work-comms` and the intent was gone by the time the grid
    could honour it. Not overwriting a name the grid cannot place yet keeps
    the intent until it can be acted on."""
    name = (old or {}).get("surface") or ""
    if not name or name == new.get("surface"):
        return new
    s = (surfaces or {}).get(name)
    if not s:
        return new
    omap = outputs if isinstance(outputs, dict) else {
        o.get("name"): o for o in (outputs or []) if isinstance(o, dict)}
    if not omap or cell_fits(s, omap):
        return new
    new["surface"] = name
    new["surface_frac"] = old.get("surface_frac")
    return new


def surface_region(w, surfaces, default=None):
    """(name, slot) of the surface window w sits in, or ("", None): the
    rect-returning form of surface_of, which the learn side needs to record
    WHERE IN its surface a window sits as well as which one.

    THE DEFAULT IS WHERE A WINDOW IS when its cell has no surface of its own
    on that output: hwdp's definition is "the region every cell no surface
    claims falls to", and a cell some surface claims is not that, even where
    the window's centre is outside the surface."""
    pos = w.get("pos") or [0, 0]
    size = w.get("size") or [0, 0]
    cx = pos[0] + size[0] / 2.0
    cy = pos[1] + size[1] / 2.0
    cell = [int(n) for n in (w.get("workspace") or [0, 0])]
    claimed = False
    for name, s in sorted((surfaces or {}).items()):
        if s["output"] != w.get("output"):
            continue
        if [int(n) for n in s["workspace"]] != cell:
            continue
        claimed = True
        sx, sy = s["pos"]
        sw, sh = s["size"]
        if sx <= cx < sx + sw and sy <= cy < sy + sh:
            return name, s
    if default is None or claimed or default["output"] != w.get("output"):
        return "", None
    dx, dy = default["pos"]
    dw, dh = default["size"]
    if dx <= cx < dx + dw and dy <= cy < dy + dh:
        return default["name"], default
    return "", None


def surface_frac(w, region):
    """Window w's rect as a FRACTION of `region`'s, [fx, fy, fw, fh], or
    None. PURE. What travels between desks with the surface name, so a window
    filling the left half of a laptop cell fills the left half of whatever the
    same name is at the next desk, at that desk's resolution."""
    try:
        rx, ry = region["pos"]
        rw, rh = region["size"]
        if rw <= 0 or rh <= 0:
            return None
        return [round((w["pos"][0] - rx) / rw, 4),
                round((w["pos"][1] - ry) / rh, 4),
                round(w["size"][0] / rw, 4), round(w["size"][1] / rh, 4)]
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def source_ident(source, ident):
    """The per-window identity `ident` names, if it belongs to `source`. PURE.

    A per-window key is `<source>:<identity>`, so the source name is a
    PREFIX of it and not a coincidence. ONE DEFINITION, read by both
    `match_keys` and `entry_matches`, because an arbitrary identity reaching
    either of them becomes a key that is not this account's: the first cut
    of this gate tested only `ident != source` and so offered `slack\0ident`
    to a titan window, which the pre-existing
    `match-keys-foreign-gets-only-its-source` check caught at once.
    """
    return ident if ident and ident.startswith(source + ":") else ""


def match_keys(app, ident, source="", ident_first=False):
    """The store keys a window may match, most specific first.

    ONE DEFINITION, because FIVE places ask this question and a disagreement
    between any two of them is how every silent failure in this package has
    started.

    A WINDOW FROM ANOTHER ACCOUNT MATCHES EXACTLY ONE KEY, ITS OWN SOURCE'S.
    The app_id-only key means "every window of this app whatever its
    identity", which is true only WITHIN one account: offering it to another
    account's window would place a work Slack onto the owner's Slack slot, and
    the owner's onto the work one. `kkey(app, "")` is the OWNER's by
    construction, so a foreign window must never be offered it.

    `ident_first` PRESERVES A PRE-EXISTING DIFFERENCE rather than quietly
    changing it: the placer has always tried the app_id-only key first and
    `other_profile_entries` has always tried the identity first. That
    disagreement is latent (it shows only where BOTH keys exist for one app)
    and worth unifying on its own, not inside this change."""
    if source:
        # MOST SPECIFIC FIRST, the same rule as the owner's own pair: a
        # per-window key when that account could say which window this is,
        # and the source-alone key as the fallback. The fallback is what
        # every entry carried before per-window identities existed and what
        # a window with no per-window handle still uses, so keeping it is
        # what makes this additive rather than a migration.
        if source_ident(source, ident):
            return (kkey(app, ident), kkey(app, source))
        return (kkey(app, source),)
    return ((kkey(app, ident), kkey(app, "")) if ident_first
            else (kkey(app, ""), kkey(app, ident)))


def entry_matches(e, app, ident, source=""):
    """Does stored entry `e` describe this window? The SCAN form of
    match_keys, for the matcher, which walks entries rather than keys.

    Same rule and the same reason: `appid_only` means "every window of this
    app", so an owner's app_id-only entry must not claim another account's
    window. A foreign window matches only an entry stored under its source."""
    if e.get("app_id") != app:
        return False
    if source:
        if e.get("source") != source:
            return False
        # AND A PER-WINDOW ENTRY CLAIMS ONLY ITS OWN WINDOW, exactly as an
        # owner's per-title entry does. An entry stored under the source
        # ALONE is that account's app_id-only key and claims any of its
        # windows, which is what the shape meant before this.
        et = e.get("title") or ""
        return et == source or (bool(source_ident(source, ident))
                                and et == ident)
    return bool(e.get("appid_only")) or e.get("title") == ident


def is_fallback_entry(e, ident, source=""):
    """Is `e` only the SOURCE-ALONE fallback for a window that has a
    per-window identity of its own? PURE.

    That entry claims any window of its account (`entry_matches`), which is
    right for a window with no per-window handle and wrong to prefer over the
    window's own entry. A window with no per-window identity has no more
    specific entry to lose to, so for it nothing is a fallback."""
    return bool(source and source_ident(source, ident)
                and (e.get("title") or "") == source)


def other_profile_entries(app, ident, profile=None, source=""):
    """This identity's learned entries from every OTHER display profile,
    newest first. Reads the stores directly, since the point is the desks that
    are not attached.

    IT SEES ONLY SLOT 0 OF AN INDEXED FAMILY, so it cannot say which
    surface a SECOND window of that family held. An earlier note here said
    that changed nothing observable; it stopped being true once the surface
    decided placement at a desk change. Two work-account terminals together
    on the laptop's `product` were split at a dock (dragonfly 2026-11-13):
    one went to a stale slot, the other was left at its laptop position,
    which on the smaller grid was `personal-overflow`. The daemon now asks
    `left_entry` with the exact key each window held on the desk it left;
    this stays the answer when that is unknown (a one-shot `restore`, or a
    window learned on no desk this session) only for a window with no
    family: a family is paired as a set instead (other_family,
    paired_other)."""
    profile = profile or profile_id()
    keys = match_keys(app, ident, source, ident_first=True)
    found = []
    for _name, kb in _other_stores(profile):
        for k in keys:
            e = kb.get(k)
            if e:
                found.append(e)
                break
    found.sort(key=lambda e: e.get("last_seen", 0), reverse=True)
    return found


def _other_stores(profile):
    """(desk, store) for every desk's store but `profile`'s, in name order.

    ITS EXISTING CHECK PASSED FOR THE WRONG REASON: the notes recorded "a
    corrupt store being skipped rather than fatal", and only ever saw an
    UNPARSEABLE one, where valid JSON that is not an object went straight
    through to `kb.get` and raised. So anything not an object is skipped."""
    for path in sorted(glob.glob(os.path.join(STATE, "knowledge-*.json"))):
        name = os.path.basename(path)[len("knowledge-"):-len(".json")]
        if name == profile:
            continue
        kb = json_object(path)
        if kb is not None:
            yield name, kb


def family_of(kb, key):
    """{k: entry} for every slot of `key`'s family in `kb`, the base key
    whether or not it is still stored. PURE."""
    base = slot_base(key)
    return {k: e for k, e in kb.items()
            if slot_base(k) == base and isinstance(e, dict)}


def other_family(app, ident, profile=None, source=""):
    """This identity's WHOLE FAMILY on the other desk that saw it last,
    {that desk's key: entry}, or {} when no other desk holds it. The key it
    is found under is the one other_profile_entries would read (match_keys,
    identity first), so a single window gets the same answer from both."""
    profile = profile or profile_id()
    keys = match_keys(app, ident, source, ident_first=True)
    best, newest = {}, None
    for _name, kb in _other_stores(profile):
        fam = next((f for f in (family_of(kb, k) for k in keys) if f), {})
        if not fam:
            continue
        t = max(float(e.get("last_seen") or 0) for e in fam.values())
        if newest is None or t > newest:
            best, newest = fam, t
    return best


def _slot_n(k):
    """The slot index a key carries, 0 for a family's base. PURE."""
    tail = k[len(slot_base(k)):]
    return int(tail[1:]) if tail else 0


def family_pairing(here, there):
    """{this desk's key: the other desk's entry} for ONE family. PURE.

    `here` is this desk's slots of the family, {key: entry, or None for a
    key a window is about to take with nothing stored yet}; `there` is the
    family on the desk it came from (other_family).

    THE MEMBERS ARE INTERCHANGEABLE, which is what a family is: nothing
    tells two shells in one directory apart, so no pairing is "the" right
    one, and what has to survive the move is the SET of surfaces the family
    held. So the family is paired as a set, one other-desk entry each,
    instead of every member reading slot 0 there (other_profile_entries).

    A slot already on a surface the other desk's family also held pairs
    with that member first, so it is left where it is; the rest pair in
    order. Both sides go freshest first (then by index), so a stale sibling
    neither takes a member a live window needed nor dictates anything (it
    also fails surface_dictates' freshness test). A key with no entry sorts
    last, so adding one never changes an earlier pairing."""
    def order(fam):
        return sorted(fam, key=lambda k: (
            -float((fam[k] or {}).get("last_seen") or 0), _slot_n(k)))
    left = order(there)
    out = {}
    mine = order(here)
    for hk in mine:
        s = (here[hk] or {}).get("surface") or ""
        tk = next((t for t in left
                   if s and (there[t].get("surface") or "") == s), None)
        if tk is not None:
            out[hk] = there[tk]
            left.remove(tk)
    for hk in mine:
        if hk not in out and left:
            out[hk] = there[left.pop(0)]
    return out


def paired_other(kb, key, there, taken=()):
    """The other desk's entry paired with this desk's slot `key` of its
    family (family_pairing), or None. `key` need not be stored yet (a
    window about to take a new sibling), and `taken` are such keys other
    live windows already hold, so they count as members. PURE."""
    if not key or not there:
        return None
    here = family_of(kb, key)
    base = slot_base(key)
    for k in list(taken) + [key]:
        if slot_base(k) == base:
            here.setdefault(k, None)
    return family_pairing(here, there).get(key)


def left_entry(profile, key):
    """The entry stored under exactly `key` in desk `profile`'s store, or
    None. For the daemon at a desk change: it knows which key each window
    was learned under on the desk it is leaving, so a member of an indexed
    family finds ITS OWN entry there, where other_profile_entries finds
    slot 0 of the family for every member."""
    if not profile or not key:
        return None
    kb = json_object(os.path.join(STATE, f"knowledge-{profile}.json"))
    e = kb.get(key) if kb else None
    return e if isinstance(e, dict) else None


def surface_dictates(here, others, left_at, shared=1, loaded_at=None):
    """True when the SURFACE a window last sat in on another desk should
    decide where it goes here, over this desk's own learned entry. PURE.

    THE SURFACE MAP DOES THE WORK AND A DESK'S ENTRY ONLY TUNES IT. A desk
    change moves most windows anyway (the grid changes under them), so a
    learned slot that disagrees with where the window has been living since
    is DRIFT: it describes how this desk was arranged the last time, not
    what the window is for now. So the window goes to the surface it held on
    the desk it came from, and this desk's slot is honoured only when it sits
    in that SAME surface, where it is a finer answer than the surface's
    proportion. A slot outside every surface counts as disagreeing, by the
    user's decision (2026-11-13): add a surface for that spot to keep it.

    `others` is newest first (other_profile_entries). The newest decides only
    if it was seen AFTER this desk was last in use, `left_at`, which is the
    store's newest last_seen BEFORE forgive_dormancy shifts it: after the
    shift every entry here looks newer than anything elsewhere, so comparing
    against the loaded values would answer "here" for ever.

    FAIL-SAFE IN EVERY UNCERTAIN CELL, i.e. the old behaviour: no entry here
    (the seed already decides that one), nothing elsewhere, an unknown
    `left_at`, an other-desk entry with no surface, or a window SHARING its
    identity with another live window, where other_profile_entries sees only
    slot 0 of the family and would send every member to one surface, i.e. a
    stack. Callers pass shared=1 when `others` is the window's OWN entry
    (left_entry) or its family's paired member (paired_other), since then
    there is no family to confuse."""
    if not here or not others or left_at is None or shared > 1:
        return False
    # A PINNED SLOT IS THE USER'S DECISION at this desk, and only an
    # explicit placement overrides the layout: never the other way round.
    if pin_of(here):
        return False
    # AN ENTRY LEARNED SINCE THIS DESK WAS ADOPTED IS THIS SESSION'S TRUTH,
    # not drift: you moved the window here, after arriving, so the other
    # desk's surface must not drag it back on the next transpose.
    if loaded_at is not None and float(here.get("last_seen") or 0) > \
            float(loaded_at):
        return False
    newest = others[0]
    if float(newest.get("last_seen") or 0) <= float(left_at):
        return False
    went = newest.get("surface") or ""
    if not went:
        return False
    return (here.get("surface") or "") != went


# WHEN EACH LOADED DESK WAS LAST IN USE, recorded at load BEFORE the dormancy
# shift moves its clock (see surface_dictates). Mutated, never rebound.
_DESK_LEFT = {}
_DESK_LOADED = {}


def desk_left_at(profile):
    """When `profile`'s store last saw a window, as it stood on disk at its
    last load, or None if it has not been loaded by this process."""
    return _DESK_LEFT.get(profile)


def desk_loaded_at(profile):
    """When this process last loaded `profile`'s store, or None."""
    return _DESK_LOADED.get(profile)


def _clock_num(x):
    return (float(x) if isinstance(x, (int, float))
            and not isinstance(x, bool) else None)


def publish_desk_clock(profile, path=None):
    """Write when the daemon's loaded desk was last used and when it was
    adopted, for one-shot verbs. THE DAEMON CALLS THIS; nothing else should.

    A ONE-SHOT CANNOT KNOW WHEN YOU ARRIVED AT A DESK: its own load is not
    the arrival, and the daemon has been refreshing the store since, so its
    own reading makes every other desk look older and `restore` would never
    agree with what the daemon decided (see surface_dictates)."""
    p = DESK_FILE if path is None else path
    blob = json.dumps({"profile": profile,
                       "left_at": _DESK_LEFT.get(profile),
                       "loaded_at": _DESK_LOADED.get(profile)},
                      sort_keys=True)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        write_json(p, blob)
    except OSError:
        return False
    return True


def desk_clock(profile, path=None):
    """(left_at, loaded_at) for `profile`: the DAEMON's, published, when it
    has this desk loaded, else this process's own load. An unreadable or
    other-desk file is no answer, so the local reading stands."""
    p = DESK_FILE if path is None else path
    # NOT `blob`: the roster contract check reads every `blob.get` in the
    # engine as a roster field, and this is not one.
    clock = json_object(p)
    if clock and clock.get("profile") == profile:
        return _clock_num(clock.get("left_at")), _clock_num(
            clock.get("loaded_at"))
    return desk_left_at(profile), desk_loaded_at(profile)


def surface_target(app, ident, src, profile, outs, others=None):
    """Where the SURFACE map puts this window at this desk, as (slot, why):
    a slot, or None and a reason worth saying (an empty reason when there is
    simply no map or no other desk to learn from). One definition for the
    daemon's placer and for `restore`, so the two cannot place the same
    window differently.

    THE ACCOUNT GOES WITH THE QUESTION, or another account's window is
    offered the OWNER's app-id-only key on the other desk. THE DEFAULT HAS NO
    CELL, so it is brought inside this grid; any other surface's cell is
    hwdp's passthrough and is CHECKED, since seeding into a cell the live
    grid lacks puts a window where no workspace navigation reaches it.

    `others` is the caller's own answer to "where was this window", when it
    has a better one than other_profile_entries (see left_entry)."""
    surfaces, _why = surface_map()
    if not surfaces:
        return None, ""
    if others is None:
        others = other_profile_entries(app, ident, profile, src)
    seed = surface_seed(others, surfaces, surface_default(),
                        edge_margins(src))
    if not seed:
        return None, ""
    if seed.get("seeded_default"):
        seed = clamp_cell(seed, outs)
    if not cell_fits(seed, outs):
        return None, (f"surface `{seed['seeded_from']}` names cell "
                      f"{tuple(seed['workspace'])}, which this grid does "
                      f"not have")
    return seed, ""


def _free_share(off, ext, span, size):
    """Where a window of `size` goes along one axis of a region `span` long,
    from its offset and extent where it was learned, as fractions of that
    region. PURE.

    IT KEEPS TO THE EDGE IT WAS NEARER, with that margin as the same share
    of the region, and is CENTRED when its two margins were about equal.
    Keeping the share of the FREE space instead amplifies a near-full
    window's few pixels of margin into a third of a tall panel: a Chrome
    window filling the laptop panel (61px from the top, 34px from the
    bottom) landed 1399px down a 3840px portrait panel (dragonfly,
    2026-11-13). AND "ABOUT EQUAL" IS 1%: at 10% two near-full windows a
    few pixels apart on the laptop were both centred onto ONE rect."""
    free = max(0, int(span) - int(size))
    before, after = float(off), 1.0 - float(off) - float(ext)
    if abs(before - after) <= 0.01:
        return free // 2
    if before < after:
        return min(max(0, int(round(before * span))), free)
    return min(max(0, free - int(round(after * span))), free)


def frame_inset(sock=None):
    """(left, top, right, bottom): how far the compositor draws OUTSIDE a
    window of another account, in logical pixels, or zeros.

    wayfire-mods' enclave-mark frames such a window `thickness` px outside
    its geometry on every side, plus a NAME TAB above the top edge. A window
    at the panel's edge therefore has its frame cut off and reads as hanging
    off the screen (the work calendar at x=0 on dragonfly, 2026-11-13).
    Read live from the plugin's own options, so a config change follows.
    The tab is the label's text extents plus 20% padding top and bottom
    (wf::cairo_text_t), about 1.7x the font size; 2x is used, to be safe.
    Zeros when the plugin is not loaded or the compositor cannot be asked:
    nothing is drawn outside a window, so nothing needs to be left clear."""
    now = time.time()
    if _FRAME["at"] and now - _FRAME["at"] < 60:
        return _FRAME["inset"]
    inset = (0, 0, 0, 0)
    try:
        s = sock or ipc()

        def opt(name):
            r = s.get_option_value(f"enclave-mark/{name}")
            if not isinstance(r, dict) or r.get("result") != "ok":
                raise ValueError(name)
            return str(r.get("value"))
        t = max(0, int(opt("thickness")))
        tab = (2 * max(0, int(opt("label_size")))
               if opt("label").strip().lower() in ("true", "1") else 0)
        inset = (t, t + tab, t, t)
    except Exception:                                      # noqa: BLE001
        inset = (0, 0, 0, 0)
    _FRAME.update(at=now, inset=inset)
    return inset


_FRAME = {"at": 0.0, "inset": (0, 0, 0, 0)}


def deco_shadow(sock=None):
    """The INVISIBLE shadow a server-side decoration draws outside every
    window's visible edge, in logical pixels, or 0.

    usher works in each view's `geometry`, which carries the decoration:
    on dragonfly 22px a side around the client area (pixdecor, measured),
    of which 6 is the visible border and 16 is shadow. So a window usher
    put in a corner sat visibly 16px inset, where the user keeps them snug
    (Signal, 2026-11-13: dragged 16px up under the bar). The shadow is not
    a setting the plugin reports, so it is DERIVED: the compositor's own
    geometry-to-client margin on the side, less the loaded decoration
    plugin's `border_size`. Zeros when no decoration plugin is loaded or
    nothing can be asked; a decoration with no shadow derives 0 on its own.
    The THINNEST decorated window decides, so an odd client (a CSD app with
    its own larger margin) cannot widen it for everyone."""
    now = time.time()
    if _DECO["at"] and now - _DECO["at"] < 60:
        return _DECO["shadow"]
    shadow = 0
    try:
        so = sock or ipc()

        def opt(name):
            r = so.get_option_value(name)
            if not isinstance(r, dict) or r.get("result") != "ok":
                raise ValueError(name)
            return str(r.get("value"))
        loaded = opt("core/plugins").split()
        name = next((n for n in ("pixdecor", "decoration") if n in loaded),
                    None)
        if name:
            border = int(opt(f"{name}/border_size"))
            sides = []
            for v in so.list_views(filter_mapped_toplevel=True):
                g, b = v.get("geometry") or {}, v.get("base-geometry") or {}
                if v.get("fullscreen") or "x" not in g or "x" not in b:
                    continue
                d = float(b["x"]) - float(g["x"])
                if d > 0:
                    sides.append(d)
            if sides:
                shadow = max(0, int(min(sides)) - border)
    except Exception:                                      # noqa: BLE001
        shadow = 0
    _DECO.update(at=now, shadow=shadow)
    return shadow


_DECO = {"at": 0.0, "shadow": 0}


def edge_margins(source=""):
    """(left, top, right, bottom): how far a window's GEOMETRY must stay
    inside a region's edges, negative where it may overhang. What counts is
    the VISIBLE extent (the user, 2026-11-13: "including the enclave border
    is good, but shadow should be excluded"): another account's window keeps
    its frame clear (frame_inset, drawn outside the geometry); any other
    window may overhang by its invisible shadow (deco_shadow), so its
    visible edge sits snug."""
    if source:
        return frame_inset()
    sh = deco_shadow()
    return (-sh, -sh, -sh, -sh)


def inset_pos(pos, size, start, span, before, after):
    """`pos` along one axis, kept `before`/`after` inside a region of `span`
    from `start` when the window fits between the two, else unchanged: a
    window as wide as the region (maxed on that axis) may sit on its edge,
    since using the space matters more than showing a frame. PURE."""
    if size > span - before - after:
        return pos
    return min(max(pos, start + before), start + span - after - size)


# A WINDOW WITHIN THIS MANY PIXELS OF A REGION'S EDGE WHERE IT WAS LEARNED
# WAS AT THAT EDGE, so its seed is put snug against the same edge.
SNUG_EDGE = 24


def _snug_axis(pos, size, own, start, span, before, after, f_off, f_ext):
    """One axis of the snug rule (surface_seed): (pos, size). PURE.

    `before`/`after` are the margins; only NEGATIVE ones (an overhang)
    matter here. The size may grow to the window's own size up to the region
    plus both overhangs; the position snaps to an edge the window was at
    (within SNUG_EDGE of it, by its learned fraction `f_off`/`f_ext`), or to
    the start when it has no learned place, and otherwise stays put, kept
    within the overhang either way."""
    lo, hi = max(0, -before), max(0, -after)
    if not lo and not hi:
        return pos, size
    if own:
        size = max(size, min(float(own), span + lo + hi))
    if f_off is None:
        at_start, at_end = True, False
    else:
        at_start = f_off * span <= SNUG_EDGE
        at_end = (1.0 - f_off - (f_ext or 0)) * span <= SNUG_EDGE
    if at_start:
        pos = start - lo
    elif at_end:
        pos = start + span + hi - size
    return min(max(pos, start - lo), start + span + hi - size), size


def surface_seed(others, surfaces, default=None, inset=(0, 0, 0, 0)):
    """A starting slot for a window this desk has never learned, from the
    SURFACE it occupies on another desk. None when nothing can be derived.

    THE NAME IS THE BRIDGE BETWEEN DESKS and the only thing that can be. A
    cell coordinate cannot travel, because (2,2) does not exist in a 2x2 grid;
    a rect cannot travel, because 1920x1080 means nothing on a portrait panel.
    A name resolves to a different panel and a different rect at every desk,
    which is the whole reason surfaces are named.

    A SEED, NEVER A PROJECTION. It answers only where a profile has NO learned
    slot; the moment the window is placed, the capture loop learns its real
    geometry and that learned slot wins from then on, permanently. So this
    cannot overrule "Slack on the laptop panel at home, on the portrait at the
    office", which is the per-desk divergence the whole per-profile store
    exists for.

    AND IT MAY BE APPROXIMATE AT NO COST, which is what makes guessing
    allowed here where this project normally refuses to. A wrong KEY corrupts
    the store silently and invisibly; a wrong PLACEMENT is visible at once and
    self-corrects on the first nudge. Different risk class, different rule.

    POSITION FROM THE SURFACE, SIZE FROM THE WINDOW, clamped. Filling the
    surface would throw away what the window was: a narrow chat window pinned
    in `comms` on the laptop should arrive narrow, not stretched across a 4K
    half. Clamping is what stops a 1800-tall window overflowing a 1080-tall
    half."""
    for e in others:
        name = e.get("surface") or ""
        s = surfaces.get(name)
        # A NAME THIS DESK DOES NOT PLACE, or a window learned where there was
        # no map, goes by its CELL next: under wsync a cell is the whole desk
        # at once, so the surface this desk puts in the same cell is the same
        # place in the only sense that survives a desk change. Then the
        # DEFAULT, which is what makes the map total.
        by_cell = None
        if s is None:
            cell = [int(n) for n in (e.get("workspace") or [0, 0])]
            by_cell = next((n for n, c in sorted(surfaces.items())
                            if [int(x) for x in c["workspace"]] == cell),
                           None)
            s = surfaces.get(by_cell) if by_cell else None
        to_default = s is None and default is not None
        if to_default:
            s = default
        if not s:
            continue
        sx, sy = s["pos"]
        sw, sh = s["size"]
        # THE FRACTION IS OF THE REGION IT WAS LEARNED IN, so it applies only
        # where that same region is the target.
        frac = e.get("surface_frac") if (
            (not to_default and not by_cell)
            or (to_default and name == default.get("name"))) else None
        if frac and len(frac) == 4:
            # SCALED TO FIT, NOT IN PROPORTION. The window keeps its own size
            # wherever the target region has room for it, and shrinks only
            # as far as it must: proportional scaling made a terminal on a
            # 2880-wide laptop panel 25% narrower on a 2160-wide portrait one
            # with plenty of room beside it (dragonfly, 2026-11-13). The
            # POSITION keeps to the edge it was nearer (see _free_share).
            ow, oh = (e.get("size") or [0, 0])[:2]
            w = max(1, min(int(ow or frac[2] * sw), sw))
            h = max(1, min(int(oh or frac[3] * sh), sh))
            x = sx + _free_share(frac[0], frac[2], sw, w)
            y = sy + _free_share(frac[1], frac[3], sh, h)
        else:
            w = min(int(e.get("size", [0, 0])[0]) or sw, sw)
            h = min(int(e.get("size", [0, 0])[1]) or sh, sh)
            x, y = sx, sy
        # SNUG WHERE IT MAY OVERHANG (a negative margin: the invisible
        # shadow, edge_margins). The window may be that much larger than
        # the region, and one that sat at an edge where it was learned, or
        # had no learned place, sits with its VISIBLE edge on that edge.
        ow2, oh2 = (e.get("size") or [0, 0])[:2]
        x, w = _snug_axis(x, w, ow2, sx, sw, inset[0], inset[2],
                          frac[0] if frac else None,
                          frac[2] if frac else None)
        y, h = _snug_axis(y, h, oh2, sy, sh, inset[1], inset[3],
                          frac[1] if frac else None,
                          frac[3] if frac else None)
        # CLEAR OF A FRAME DRAWN OUTSIDE THE WINDOW (frame_inset), on each
        # axis where it fits inside it
        # (only where there IS a frame: a clamp with no margin would pull a
        # snug window back inside the region)
        if inset[0] > 0 or inset[2] > 0:
            x = inset_pos(x, w, sx, sw, max(0, inset[0]), max(0, inset[2]))
        if inset[1] > 0 or inset[3] > 0:
            y = inset_pos(y, h, sy, sh, max(0, inset[1]), max(0, inset[3]))
        seed = dict(e)
        seed.update({"output": s["output"],
                     # THE DEFAULT HAS NO CELL (`* *`), so the window keeps
                     # its own; the caller clamps it into this desk's grid.
                     "workspace": list(e.get("workspace") or [0, 0])
                     if to_default else list(s["workspace"]),
                     "pos": [x, y], "size": [w, h],
                     "panel": "",
                     "seeded_from": s.get("name") or by_cell or name,
                     "seeded_default": to_default})
        return seed
    return None


def clip_rect(a, b):
    """The (x, y, w, h) where two rects overlap, or None. PURE."""
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1 = min(a[0] + a[2], b[0] + b[2])
    y1 = min(a[1] + a[3], b[1] + b[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1 - x0, y1 - y0)


# THE LAYOUT RULE FOR A WINDOW PLACED FROM A SURFACE (a seed), in order:
#   1. scale to fit            surface_seed
#   2. avoid overlap           a gap that fits it whole, or a repack of the
#                              seeds in its way (lay_out_seed)
#   3. otherwise cascade       never exactly on top of another window
# The user's rule (2026-11-13). An EXPLICIT placement, a learned slot, is
# never moved by any of it: it is somebody's arrangement.

# A SEED OVERLAPPING A PLACEMENT ALREADY MADE BY MORE THAN THIS SHARE OF THE
# SMALLER OF THE TWO is laid out around it. Small enough to ignore the few
# pixels two neighbours share at an edge.
SEED_OVERLAP = 0.10
# ONE CASCADE STEP, down and right: a title bar's worth, so a cascaded
# window always leaves the one under it a visible edge to grab.
CASCADE_STEP = 48


def _overlap_share(a, b):
    """How much of the SMALLER of two (x, y, w, h) rects the other covers."""
    ix = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    iy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    return ix * iy / max(1.0, min(a[2] * a[3], b[2] * b[3]))


def _in_the_way(rect, taken):
    """The indices of `taken` that `rect` overlaps by more than SEED_OVERLAP."""
    return [i for i, t in enumerate(taken)
            if _overlap_share(rect, t) > SEED_OVERLAP]


def fit_beside(rect, region, taken):
    """Where a SEEDED window goes, AT ITS OWN SIZE, so it covers no window
    already placed in its region: an (x, y, w, h) rect, or None when it
    overlaps nothing or no gap fits it. PURE.

    A seed is a guess with no arrangement behind it, so two windows seeded
    into one region from where they sat at another desk (both near the top
    of a laptop panel, say) land on each other. Measured at a dock on
    dragonfly 2026-11-13: two work browser windows in one portrait surface.

    ALONG THE REGION'S LONG AXIS, keeping the other coordinate: a portrait
    region stacks windows top to bottom, a landscape one side by side. It
    takes the gap nearest the seed's own position. IT NEVER SHRINKS THE
    WINDOW: scaling past what the region needs is not part of the rule, and
    a window that fits no gap is cascaded instead (lay_out_seed)."""
    x, y, w, h = (float(n) for n in rect)
    rx, ry, rw, rh = (float(n) for n in region)
    if not _in_the_way((x, y, w, h), taken):
        return None
    vert = rh >= rw
    lo, span = (ry, rh) if vert else (rx, rw)
    size, at = (h, y) if vert else (w, x)
    # what the windows already here occupy along the axis, within the
    # region, counting only those across the seed's own width (or height):
    # a window BESIDE it on the other axis is not in its way
    c0, c1 = (x, x + w) if vert else (y, y + h)
    busy = sorted((max(lo, (t[1] if vert else t[0])),
                   min(lo + span, (t[1] + t[3]) if vert
                       else (t[0] + t[2])))
                  for t in taken
                  if min(c1, (t[0] + t[2]) if vert else (t[1] + t[3]))
                  > max(c0, t[0] if vert else t[1]))
    gaps, edge = [], lo
    for a, b in busy:
        if a > edge:
            gaps.append((edge, a))
        edge = max(edge, b)
    if lo + span > edge:
        gaps.append((edge, lo + span))
    fits = [(a, b) for a, b in gaps if b - a >= size]
    if not fits:
        return None
    a, b = min(fits, key=lambda g: abs(min(max(at, g[0]), g[1] - size)
                                       - at))
    start = min(max(at, a), b - size)
    if vert:
        return (x, start, w, h)
    return (start, y, w, h)


def _corner_clash(rect, taken, step):
    """Whether `rect` overlaps a window of `taken` by more than SEED_OVERLAP
    with its top-left corner within `step` of that window's: the one thing
    a cascade exists to undo."""
    x, y = rect[0], rect[1]
    return any(_overlap_share(rect, t) > SEED_OVERLAP
               and max(abs(x - t[0]), abs(y - t[1])) < step for t in taken)


def cascade(rect, region, taken, step=CASCADE_STEP):
    """`rect` moved down and right in steps until no window it overlaps has
    its top-left corner within one step of its own, kept inside `region`.
    PURE.

    STEP 3 OF THE RULE: when there is no room to lay a window beside the
    others, it may cover them, but never EXACTLY, so every window keeps a
    visible edge. When the region runs out of room for further steps it
    wraps back to its top-left; after a region's worth of tries the last
    candidate stands, since every placement then shares a corner with
    something and refusing to place helps nobody."""
    x, y, w, h = (float(n) for n in rect)
    # NO CLASH WHERE IT IS, NO MOVE: the region clamp below is for the
    # steps, and applied to a window nothing is in the way of it nudged a
    # learned slot that merely overhung its surface (7px on dragonfly
    # 2026-11-15, logged as a cascade). Only a collision overrides a slot.
    if not _corner_clash((x, y, w, h), taken, step):
        return (x, y, w, h)
    rx, ry, rw, rh = (float(n) for n in region)
    mx, my = max(rx, rx + rw - w), max(ry, ry + rh - h)
    cx, cy = min(max(x, rx), mx), min(max(y, ry), my)
    tries = int(max(rw, rh) // step) + 2
    for _ in range(tries):
        if not _corner_clash((cx, cy, w, h), taken, step):
            break
        nx, ny = cx + step, cy + step
        if nx > mx or ny > my:
            nx, ny = (rx if nx > mx else nx), (ry if ny > my else ny)
        cx, cy = nx, ny
    return (cx, cy, w, h)


def lay_out_seed(rect, region, taken, movable=()):
    """Steps 2 and 3 of the rule for a seed: (rect, {index into taken:
    rect}), the rect unchanged when nothing is in its way. PURE.

    FIRST fit_beside, which moves only the new seed. When no gap fits it,
    REPACK: if every window in its way along the axis is a SEED of this pass
    (`movable`, indices into `taken`) and they all fit end to end, they are
    stacked from the region's start in the order they sit, and the earlier
    ones are moved too. That is what stops a near-full window CENTRED on a
    tall portrait panel from leaving no room for the next (dragonfly
    2026-11-13, measured in a repair dry run). A learned slot in the way
    means no repack. FAILING BOTH, cascade: covering the others is allowed,
    covering one exactly is not."""
    rect = tuple(float(n) for n in rect)
    if not _in_the_way(rect, taken):
        return rect, {}
    r = fit_beside(rect, region, taken)
    if r is not None:
        return r, {}
    x, y, w, h = rect
    rx, ry, rw, rh = (float(n) for n in region)
    vert = rh >= rw
    c0, c1 = (x, x + w) if vert else (y, y + h)
    lo, span = (ry, rh) if vert else (rx, rw)
    way = [i for i, t in enumerate(taken)
           if min(c1, (t[0] + t[2]) if vert else (t[1] + t[3]))
           > max(c0, t[0] if vert else t[1])]
    seq = sorted([((t[1] if vert else t[0]), (t[3] if vert else t[2]), i)
                  for i, t in ((i, taken[i]) for i in way)]
                 + [((y if vert else x), (h if vert else w), None)],
                 key=lambda s: (s[0], s[2] is None))
    if (way and all(i in movable for i in way)
            and sum(s[1] for s in seq) <= span):
        at, out, moves = lo, None, {}
        for _start, ln, i in seq:
            t = tuple(float(n) for n in (taken[i] if i is not None
                                         else rect))
            nr = (t[0], at, t[2], t[3]) if vert else (at, t[1], t[2], t[3])
            if i is None:
                out = nr
            elif nr != t:
                moves[i] = nr
            at += ln
        return out, moves
    return cascade(rect, region, taken), {}


def entry_output(e, outputs, panels=None):
    """The live output entry `e` should be placed on, or None.

    THE PANEL WINS OVER THE NAME, because the panel is what the slot means.
    An entry learned on the monitor now called DP-3 is still that monitor's
    entry, and placing it by name would put it on whatever happens to be
    plugged into DP-2 instead.

    FALLS BACK TO THE NAME in every uncertain case, which is the behaviour
    before panels were known and is the fail-safe direction: an entry with no
    panel recorded (learned before this existed), no hwdp to ask, or a panel
    that is genuinely not attached all end up asking the question usher used
    to ask. None means "not attached", which callers report rather than
    guessing around.

    TWO IDENTICAL PANELS SHARE A PANEL ID, so the first match wins and which
    one that is comes down to probe order. Nothing here can do better: a model
    with no serial number is anonymous in its EDID, so the two monitors are
    indistinguishable to every layer below this one.
    """
    if not e:
        return None
    pan = e.get("panel")
    if pan:
        pmap = panel_map() if panels is None else panels
        for name, pid in pmap.items():
            if pid == pan and name in outputs:
                return outputs[name]
    return outputs.get(e.get("output"))


def _derived_id(snap):
    """A stable id for the monitor set the last snapshot saw. Hashed rather
    than spelled out because it becomes a filename and an output list is
    neither short nor guaranteed filename-safe. Geometry is included, so the
    same cables at a different resolution are a different profile."""
    outs = (snap or {}).get("outputs") or []
    if not outs:
        return None
    parts = sorted(f"{o.get('name')}@{(o.get('geometry') or {}).get('width')}"
                   f"x{(o.get('geometry') or {}).get('height')}" for o in outs)
    return hashlib.sha256("+".join(parts).encode()).hexdigest()[:12]


def _safe_profile(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)[:64] or "default"


def profile_id(fresh=False):
    """The current display profile. Cached briefly: this is consulted on every
    knowledge load, and the capture loop runs often. The window in which a
    just-changed display can still resolve to the OLD profile is bounded by
    PROFILE_TTL, and the cost of losing it is a handful of entries written to
    the wrong profile, which the next capture in the right one supersedes.

    `fresh` bypasses the cache, for the one caller that must not be told the
    old answer: the display-change handler, which runs within a second of the
    change and decides whether anything happened at all."""
    env = os.environ.get("USHER_PROFILE")
    if env:
        return _safe_profile(env)
    now = time.time()
    if not fresh and _PROFILE["id"] and now - _PROFILE["at"] < PROFILE_TTL:
        return _PROFILE["id"]
    pid = hwdp_id() or _derived_id(load_snapshot()) or "default"
    _PROFILE["id"], _PROFILE["at"] = _safe_profile(pid), now
    return _PROFILE["id"]


def kb_path(profile=None):
    return os.path.join(STATE, f"knowledge-{profile or profile_id()}.json")


def schema_path(profile=None):
    """Per PROFILE, not global: a schema bump has to be applied to each store
    separately, and a single global stamp would mark them all migrated the
    first time any one of them was."""
    return os.path.join(STATE, f"knowledge-{profile or profile_id()}.schema")


def adopt_legacy_store():
    """Fold a pre-profile knowledge.json into the CURRENT profile, once.

    IT MERGES RATHER THAN ADOPTING ONLY INTO AN EMPTY PROFILE, which is the
    whole point: if anything creates a profile store first (a seed from a
    snapshot, a run before the displays came up) an adopt-if-absent rule skips
    FOREVER and orphans the legacy store in silence. The symptom is windows
    simply staying where they open, which reads as usher having stopped.

    Entries already in the profile WIN: they were learned on these monitors,
    the legacy ones were learned across whatever was attached at the time. So
    the legacy store only fills gaps. The file is RETIRED rather than deleted,
    both so this runs once and so a bad merge is recoverable."""
    legacy = os.path.join(STATE, "knowledge.json")
    if not os.path.exists(legacy):
        return
    # LEFT ALONE RATHER THAN RETIRED when it cannot be read, which is the
    # existing policy and the right one: the file is the only copy of those
    # placements, so a merge that cannot see them must not rename the file
    # out of the way. Measured before json_object: a legacy store holding
    # `null`, a list, a string or a number raised `has no attribute 'items'`
    # out of EVERY load_knowledge.
    old = json_object(legacy)
    if old is None:
        logline("legacy store is missing or not an object, leaving it alone")
        return
    cur = json_object(kb_path()) or {}
    added = 0
    for k, v in old.items():
        if k not in cur:
            cur[k] = v
            added += 1
    try:
        os.makedirs(STATE, exist_ok=True)
        write_json(kb_path(), json.dumps(cur, indent=2))
        # Stamp it: the merged result is in TODAY's key scheme as far as we can
        # tell, and an unstamped store is one load away from having its chrome
        # and kitty entries dropped as stale, which would undo the merge.
        # Legacy keys in an older scheme simply never match and age out by TTL.
        write_json(schema_path(), KB_SCHEMA)
        os.replace(legacy, legacy + ".pre-profile")
        sch = os.path.join(STATE, "knowledge.schema")
        if os.path.exists(sch):
            os.replace(sch, sch + ".pre-profile")
        logline(f"adopted the pre-profile store into profile {profile_id()}: "
                f"{added} entr{'y' if added == 1 else 'ies'} merged, "
                f"{len(cur)} total")
    except OSError as e:
        logline(f"could not adopt the legacy store: {e}")

# Colour-invert is a SEPARATE mechanism (toggle_invert_focused, Super+N): a
# per-view filters shader whose live state lives in its own store, keyed by the
# ephemeral wayfire view id. session bridges it across a restart: it reads that
# store at capture and records an `inverted` flag against each window's DURABLE
# identity, then re-applies the shader when it restores the window, and writes
# the view's new id back to the store, so the two mechanisms share one registry
# and a later Super+N un-inverts on the first press. The path is hardcoded to
# match the toggle script (which does not honour XDG_STATE_HOME).
INVERT_STORE = os.path.expanduser(
    "~/.local/state/wayfire-per-window-invert.json")
INVERT_SHADER = "/opt/wayfire-filters/shaders/invert"
INVERT_VALUE = "invert"


def load_inverts():
    """View-ids recorded colour-inverted, per toggle_invert_focused's store
    (keyed by view id as a string; presence == invert was toggled on). The store
    is invert-SPECIFIC but only session-live in spirit: view ids reset every
    wayfire session while this file persists, so it accumulates stale ids: see
    is_inverted for why we gate it on the live shader. Best-effort: a missing or
    corrupt file means none are inverted.

    THAT LAST SENTENCE WAS NOT TRUE, which is the cleanest kind of finding: a
    docstring stating a contract the code did not keep. `null` parses, so the
    old guard returned None, and `is_inverted` then raised `argument of type
    'NoneType' is not a container` out of `snapshot()` for every window on
    every capture. json_object answers the question properly."""
    return json_object(INVERT_STORE) or {}


def store_mtime(path):
    """mtime of a state file, 0 if absent. Used to notice the invert store
    changing: a Super+N toggle writes it but fires no view event, so the capture
    loop watches this to persist inversion on its own (see capture_loop)."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0


def is_inverted(sock, vid, inverts):
    """True iff the view is colour-inverted RIGHT NOW: recorded in the invert
    store AND actually carrying a live filter shader. The store alone is not
    enough: it is keyed by view id, and ids reset each session while the file
    persists, so a stale id reused by a fresh window would read as inverted (the
    "negates some that never were" bug). Gating on the compositor's live
    view-has-shader kills that: a reused id whose window carries no shader is
    excluded. (view-has-shader is not shader-specific: one "filters"
    transformer name covers invert/monochrome/..., but the store gate keeps
    the result invert-specific, and only Super+N writes the store.)"""
    if vid is None or str(vid) not in inverts:
        return False
    try:
        return bool(WPE(sock).view_has_shader(int(vid)).get("has-shader"))
    except Exception:
        return False


def place_of(view, outputs):
    """Frame-robust placement for one view: output name, ABSOLUTE workspace,
    and position within that workspace.

    Wayfire reports view geometry relative to the output's current workspace
    (the current workspace sits at the origin; a workspace one to the right
    adds the output width). So the view's absolute workspace is the output's
    current workspace plus the whole-screen offset in its geometry.

    NOTE: if a restored window ever lands one workspace off, this offset is
    the thing to re-check first (same caveat the old enforcer carried).
    """
    name = view.get("output-name", "null")
    geo = view.get("geometry", {}) or {}
    gx, gy = geo.get("x", 0), geo.get("y", 0)
    gw, gh = geo.get("width", 0), geo.get("height", 0)

    o = outputs.get(name)
    if not o:
        return {"output": name, "workspace": [0, 0], "pos": [gx, gy],
                "size": [gw, gh], "raw": [gx, gy]}

    ow = o["geometry"].get("width") or 1
    oh = o["geometry"].get("height") or 1
    cx = o["workspace"]["x"]
    cy = o["workspace"]["y"]
    # floor, not round: the workspace holding the window's ORIGIN. A window in
    # the lower half of the current workspace (gy/oh ~ 0.5) is still on it, not
    # the next one down; floor keeps pos within [0, output size) too.
    rx = gx // ow
    ry = gy // oh
    return {
        "output": name,
        "workspace": [cx + rx, cy + ry],
        "pos": [gx - rx * ow, gy - ry * oh],
        "size": [gw, gh],
        "raw": [gx, gy],   # raw geometry, kept for coordinate calibration
    }


# The snapshot FORMAT version, written by snapshot() and checked by
# load_snapshot(). One constant, so the writer and the reader cannot disagree.
SNAPSHOT_VERSION = 1


def viewports(outputs):
    """{output: (x, y)} of each output's current workspace. PURE."""
    out = {}
    for o in outputs:
        ws = o.get("workspace") or {}
        out[o.get("name")] = (ws.get("x"), ws.get("y"))
    return out


STABLE_TRIES = 3


def stable_views(sock, tries=STABLE_TRIES):
    """(outputs, views, stable): the views read BETWEEN two reads of the
    outputs, and whether every output's workspace was the same on both.

    A VIEW'S GEOMETRY IS RELATIVE TO ITS OUTPUT'S CURRENT WORKSPACE, and the
    two come from separate IPC calls. A workspace switch between them puts
    every window one whole screen off, all at once, in the direction of the
    switch. Measured on dragonfly 2026-11-12: the visibility rescue saw eleven
    windows "mostly in cell (1,3), outside this 3x3 grid" in one pass and
    moved them, three times each, while the user flipped workspaces in a
    settled session. Reading the outputs on both sides of the views and
    retrying makes a straddle detectable; a caller that ACTS on the result
    must not act on an unstable one."""
    outs = sock.list_outputs()
    views = []
    for _ in range(max(1, tries)):
        views = sock.list_views(filter_mapped_toplevel=True)
        after = sock.list_outputs()
        if viewports(after) == viewports(outs):
            return after, views, True
        outs = after
    return outs, views, False


def snapshot(sock):
    _outs, _views, _stable = stable_views(sock)
    # SIZES FIRST, so every Chrome window its size names is stamped with
    # its slot below (chrome.claim_by_size).
    note_chrome_sizes(_views)
    outputs = {o["name"]: o for o in _outs}
    inverts = load_inverts()
    windows = []
    for v in _views:
        title = v.get("title", "")
        if SKIP_TITLE.search(title) or is_transient(v):
            continue   # work / scratch / transient-chrome: never record it
        # A CHILD VIEW IS NOT A WINDOW TO REMEMBER, and the PLACER has always
        # said so: it refuses a view with a parent, because a dialog must
        # stay on its parent's output and wayfire refuses to move it anyway
        # ("view in a different output than its parent"). The CAPTURE never
        # asked, so a dialog could be learned, given a slot, and then never
        # placed from it: a store entry with no reachable consumer.
        #
        # AND IT IS THE PRECONDITION FOR GIVING N WINDOWS OF ONE APP N SLOTS.
        # Those slots are interchangeable by assumption, and the ONE case
        # where that is false is two windows of one app where one is a
        # DIALOG, which is not interchangeable with a main window. Refusing
        # it here makes the assumption true by construction rather than by
        # inference, which matters because `filter_mapped_toplevel`'s own
        # definition is not readable on this box (wayfire's source is not
        # checked out and the installed headers do not define it).
        #
        # -1 IS THE RELIABLE TELL, which is the placer's own measured note:
        # `role` and `type` read `toplevel` even for a splash screen, and the
        # parent field is what separates a child from a sibling.
        if v.get("parent", -1) != -1:
            continue
        p = place_of(v, outputs)
        pid = v.get("pid", -1)
        _src, _own = window_origin(pid)
        w = {
            "id": v.get("id"),   # wayfire view id: the in-session window key
            "app_id": v.get("app-id") or v.get("app_id") or "",
            "title": v.get("title", ""),
            # The RESOLVED identity, recorded HERE because this is the only
            # moment it can be: a plugin derives it from live state (kitty reads
            # the shell's cwd out of /proc, chrome the SNSS file), and by the
            # time anything replays this snapshot the pid is gone. Without it
            # the relaunch path had only the raw title to match an identity-
            # shaped prefix against, so it matched nothing and never fired.
            "key": identity(v),
            # How to bring this window BACK, asked of the live
            # window while it can still answer. See
            # WindowPlugin.relaunch_command.
            "cmd": relaunch_command_for(v),
            "pid": pid,
            "output": p["output"],
            "workspace": p["workspace"],
            "pos": p["pos"],
            "size": p["size"],
            "tiled": v.get("tiled-edges", 0),
            "fullscreen": bool(v.get("fullscreen", False)),
            "sticky": bool(v.get("sticky", False)),
            "inverted": is_inverted(sock, v.get("id"), inverts),
            "raw_geometry": p["raw"],
        }
        # WHOSE WINDOW, recorded ONLY when it is not ours, so the field's
        # presence is the fact and our own snapshots are unchanged. The
        # relaunch paths read it: a saved window belonging to another account
        # must not be started by us, since resolving its app-id in OUR
        # registry and running it would launch a second, personal copy of
        # somebody's work application.
        if _own is not None or _src:
            w["owner"] = _own
            # THE NAME AS WELL AS THE NUMBER. The name is what a key carries
            # and what a future relaunch hands to the owning account; the uid
            # is kept because it is the reading usher can always make for
            # itself, so a row stays meaningful with no provider wired.
            if _src:
                w["source"] = _src
            # AND THE COMPOSITOR'S IDENTIFIER FOR IT, which is what lets the
            # DAEMON relay this window's pid to the account that owns it: the
            # refresh runs off a snapshot, not off a live view list, so
            # without this the pid has no handle the far side can join on.
            # Opaque and random, so it carries nothing, and a replayed row's
            # is stale by construction (wlroots mints a new one per map),
            # which costs only a miss because the map it is looked up in
            # holds the CURRENT report.
            _tl = toplevel_identifier_of(v)
            if _tl:
                w["identifier"] = _tl
            # REDACTED, AND THIS IS A PRIVACY BOUNDARY RATHER THAN TIDINESS.
            # A window belonging to another account is captured so the
            # relaunch paths can SKIP it and so a reader can see one was
            # here, and its TITLE is the one field that carries that
            # account's content: a chat window names who is messaging, a
            # browser window names the page.
            #
            # usher's state lives in the OWNER's `~/.local/state/usher`, which
            # every one of the owner's processes can read, and `history/` is a
            # rolling ring, so a title recorded here is work content sitting
            # in the owner's filesystem for as long as the ring holds it.
            # The whole point of a separate account is that the owner's side
            # cannot stumble into that.
            #
            # MEASURED 2026-11-02 before this existed: `current.json` and two
            # history files held a work Slack DM's correspondent, a meeting
            # invitation naming a person, and a calendar week.
            #
            # WHAT SURVIVES IS WHAT usher NEEDS: the app-id, whose window it
            # was, and the geometry. That is enough to skip it in the
            # relaunch, enough to say "a titan window was here" in a report,
            # and enough for a future restore to ask the OWNING account to
            # start that app. Position and size are not content.
            #
            # `cmd` GOES TOO, read from a process tree usher may not run
            # anything from anyway.
            #
            # `key` IS KEPT ONLY WHEN IT IS OPAQUE BY CONSTRUCTION, which is
            # exactly when the window RESOLVED. `identity()` falls back to the
            # raw title for a window that did not, so keeping it unconditional
            # would reinstate the leak under another field name; the foreign
            # branch of `resolution` never reaches a title fallback, so a
            # ready key is the source name plus at most a validated opaque
            # identity. The distinction matters because learn() reads this
            # field and the live title it would otherwise need is blanked
            # one line below.
            w["cmd"] = None
            if not resolution(v).is_ready:
                w["key"] = ""
            w["title"] = ""
        windows.append(w)
    stamp_stack(windows, sock)
    return {
        "version": SNAPSHOT_VERSION,
        "time": int(time.time()),
        "host": os.uname().nodename,
        "outputs": [{"name": o["name"], "geometry": o["geometry"],
                     "workspace": o["workspace"]} for o in outputs.values()],
        "windows": windows,
        # TRUE ONLY WHEN THE VIEWPORT MOVED UNDER EVERY ATTEMPT TO READ IT
        # (stable_views), so its workspaces may be a whole screen off. The
        # daemon does not learn from such a snapshot.
        **({} if _stable else {"unstable": True}),
    }


def prune(dirpath, keep):
    try:
        files = sorted(os.listdir(dirpath))
    except FileNotFoundError:
        return
    for f in files[:-keep]:
        try:
            os.remove(os.path.join(dirpath, f))
        except OSError:
            pass


def write_json(path, blob):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(blob)
    os.replace(tmp, path)


def json_object(path):
    """The JSON OBJECT at `path`, or None if there is not one there: missing,
    unreadable, unparseable, or VALID JSON THAT IS NOT AN OBJECT.

    THE ONE PLACE THAT ASKS, because six readers asked it separately and four
    of them got it wrong the same way. `except (OSError, ValueError)` is the
    obvious guard and it is half of one: `null`, `[1,2]`, `"x"` and `42` all
    parse, so each of those readers handed its caller a value of the wrong
    type and the failure surfaced somewhere else entirely.

    MEASURED, per shape, each against a well-formed control:

        the live store        prune_kb raised in the CAPTURE loop,
                              matched_key in the PLACER, and the save path
                              wrote the corruption back
        current.json          the kb seed, launch_missing and
                              entries_from_snapshot all raised, so the
                              relaunch was gone
        a DORMANT store       broke the LIVE load, because migrate_stores
                              walks every profile on every load: the worst
                              of the six, since a dormant store is old,
                              hand-editable and nobody looks at it
        the legacy store      raised on every load_knowledge
        another desk's store  raised in the surface seed
        the invert store      returned None, and is_inverted then raised
                              from snapshot() for every window

    THE POLICY STAYS WITH THE CALLER, which is why this answers None rather
    than deciding: the store SEEDS, the snapshot REFUSES, a migration SKIPS
    that profile, the inverts fall back to none. One question, six answers.

    AND IT IS ONLY THE SHAPE OF THE CONTAINER. What the object must CONTAIN
    is the caller's business, and deliberately not duplicated here: see
    load_snapshot, whose rows have seven required fields that `snapshot()`
    is the single writer of."""
    try:
        with open(path) as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


# --- plugin framework: app-specific window identity + restore --------------
# The engine is app-AGNOSTIC; how to IDENTIFY and RESPAWN a given app's windows
# lives in a plugin. chrome, mux, and kitty ship built in; a user drops more
# into ~/.config/usher/plugins/*.py (each a module defining a top-level PLUGIN
# with the WindowPlugin surface: duck-typed, no import of this script needed).
# The engine consults the registry (order matters: FIRST owner wins) at each
# app-specific site: identity, transient and relaunch. Every window hook takes
# a normalized VIEW (see pview: app, title, pid so a plugin can read /proc, and
# id so it can cache what it worked out) and every one is optional but owns.


def chrome_profiles_for(saved):
    """The profile directories to start: the ones Chrome itself had open
    when it last ran (chrome.last_active_profiles), however many.

    CHROME'S OWN RECORD, NOT OURS. This used to be derived from the saved
    windows usher had IDENTIFIED, so a window usher could not name (its
    profile's frame differed: see chrome.frame_style) took its profile with
    it: Profile 1 was not started at two logins on dragonfly 2026-12-29.

    Only when that record cannot be read: one per profile a saved window
    maps to, in first-seen order, else a single unnamed launch (Chrome's
    own choice, possibly the picker)."""
    active = last_active_profiles()
    if active:
        return active
    pm = chrome_profile_map()
    out = []
    for w in saved:
        if not is_chrome(w.get("app_id")):
            continue
        prof = pm.get(saved_key(w))
        if prof and prof not in out:
            out.append(prof)
    return out or [None]


def pview(v):
    """Normalize a wayfire view, a snapshot window, or a kb entry to the fields
    plugins read: app, title, pid (-1 when absent, e.g. a stored entry), and
    id.

    `id` is the WAYFIRE VIEW id, or None for anything that is not a live view.
    It is the only handle that is stable for exactly one window's lifetime, so
    it is what a plugin caches a hard-won identity against: chrome resolves a
    window from its title once and then remembers it, because the title is a
    bootstrap and not an identity. Anything replayed from the store has no
    live view and gets None, which means no caching, which is correct."""
    if "app" in v and "app_id" not in v and "app-id" not in v:
        return v                                # already normalized
    return {"app": v.get("app-id") or v.get("app_id") or "",
            "title": v.get("title", ""),
            "pid": v.get("pid", -1),
            "id": v.get("id")}


class Resolution:
    """What a plugin knows about a window's identity RIGHT NOW. Three states,
    and the whole framework is that the third one exists.

        Ready(key)    this is definitively window <key>
        Pending(why)  I will know soon; do not place it, do not remember it
        Never(why)    I will never know; it is not mine to remember

    WHY THIS REPLACED `identity() -> str | None` PLUS `transient() -> bool`:
    four separate bugs, all the same shape, all of them a readiness state
    reported wrongly because the contract could not express it.

        chrome's session file lags      should say PENDING, said Ready(title)
        kitty's cwd unreadable 0.25s    should say PENDING, said NEVER
        mux's banner not painted yet    should say PENDING, said Ready(cwd)
        chrome incognito, never saved   should say NEVER,   said PENDING

    The third row is the sharpest argument: a plugin returning a CONFIDENT
    WRONG KEY is what the old contract allowed, and it cost a mux terminal its
    size. "Ready with a key I am not sure about" is now unrepresentable.

    THE REASON IS CARRIED, not just the state, which is what makes this a
    framework rather than a safer `identity`: the plugin that KNOWS why
    supplies the sentence and the report just prints it, instead of the
    report holding another component's facts.

    ONE PREDICATE, TWO CALL SITES stays the rule it always was. learn() and
    the placer both gate on `.ready`, so a store can no longer be written
    under a key the matcher will never look up."""

    __slots__ = ("state", "key", "why")

    READY = "ready"
    PENDING = "pending"
    NEVER = "never"

    def __init__(self, state, key=None, why=None):
        self.state, self.key, self.why = state, key, why

    @classmethod
    def ready(cls, key):
        return cls(cls.READY, key=key)

    @classmethod
    def pending(cls, why):
        return cls(cls.PENDING, why=why)

    @classmethod
    def never(cls, why):
        return cls(cls.NEVER, why=why)

    @property
    def is_ready(self):
        return self.state == Resolution.READY

    def __repr__(self):
        return (f"Resolution({self.state}"
                + (f", key={self.key!r}" if self.key else "")
                + (f", why={self.why!r}" if self.why else "") + ")")


class WindowPlugin:
    """Base + interface. A plugin CLAIMS an app's windows (owns) and can add
    identity RESOLUTION, a way to respawn a missing window, and a clean stop.
    Every window hook takes a normalized view (v["app"], v["title"], v["pid"]);
    the defaults make each opt-in."""
    name = "base"

    def owns(self, v):
        return False

    def resolve(self, v):
        """What this plugin knows about the window's identity. See Resolution.

        THE DEFAULT IS Ready(title), NOT Pending, because a plugin may
        legitimately claim an app only to provide a relaunch and have no
        identity opinion at all. For such a window the raw title is the best
        handle there is, exactly as it is for an app no plugin claims, and
        defaulting to Pending would defer it forever."""
        return Resolution.ready(v["title"])

    def owns_key(self, ident):
        """Could `resolve` EVER answer this identity? True, False, or None
        for "I cannot say". Asked of a STORED entry, with no live window.

        WHY THE PLUGIN IS THE ONE TO ASK: it is already the authority on what
        a window's identity IS, so it is the only honest authority on what
        its own keys look like. The alternative is a table of key shapes in
        the engine, which is the second copy of another component's facts
        that `PLUGIN_HOOKS` itself exists to have removed.

        WHAT IT IS FOR: an entry no window can ever match is LITTER rather
        than memory, and only the TTL removes it. `match_keys` offers an
        owned app its app_id-only key and the key its plugin RESOLVED, never
        anything else, so a stored identity this plugin could not have
        produced is unreachable by construction.

        NONE IS THE DEFAULT AND MUST DEGRADE TO MATCHABLE, which is the
        fail-safe direction and the reason this can be added without
        breaking a plugin that has never heard of it: reporting a real slot
        as litter invites a human to delete memory that was working, where
        failing to report one costs an entry the TTL was going to take
        anyway."""
        return None

    def relaunch_missing(self, saved, live):
        # respawn this app's saved-but-absent windows; return WHICH app-ids
        # were started. A count still works (see launched_apps) and costs
        # the registry default its chance to start what this plugin did not.
        return set()

    def relaunch_command(self, v):
        """The command that brings THIS window back, read from the live window
        while it can still be read, or None if the plugin has no opinion.

        Recorded per window at capture. That is the difference between asking
        "what was this window DOING" and inferring it from what the window is
        currently SHOWING: a title names one thing, and a window that can show
        many loses the rest."""
        return None

    def wind_down(self, live):
        """Ask this app's windows to exit CLEANLY, and return the pids asked.

        The mirror of relaunch_missing: that one knows how to bring an app
        back, this one knows how to let it go. An app that needs nothing (a
        terminal, whose mux session outlives the window by design) leaves it
        alone and returns [], which is most of them.

        Return pids rather than waiting: the engine waits for all of them at
        once, under ONE bounded deadline, so no plugin can hold up a reboot."""
        return []


# The hooks a plugin may implement, named ONCE: `plugins` and `doctor` both
# report which of them a plugin defines, and listing them separately is how
# relaunch_command and wind_down came to be missing from both.
PLUGIN_HOOKS = ("owns", "resolve", "owns_key", "relaunch_command",
                "relaunch_missing", "wind_down")

PLUGIN_DIR = config_path("plugins")

# THE SESSION-START SEAM. usher does not know how this machine starts a console
# session, and must not: greetd, a different display manager or a bare
# `startx` are all somebody else's business. It knows only that ONE executable
# can do it, found here, usually as a symlink so `ls -l` names the provider.
#
# A SINGLE PATH, NOT A `.d` DIRECTORY, and the difference is the shape of the
# job. A directory fits a fan-out event (hwdp's changed.d, which usher itself
# hooks into): every provider runs, none of them answers. Starting a session is
# one ACTION with one result, needing its exit status and its stdio, since a
# password prompt has to reach the terminal. Two providers would be a bug, not
# a feature.
#
# The provider gets the action as its argument and OBTAINS ITS OWN PRIVILEGE if
# it needs any, which is what lets this stay a plain symlink to a root-owned
# helper rather than usher deciding who should be root.
SESSION_START = config_path("session-start")

_PLUGINS = None


def plugins():
    """The loaded plugin list (built-ins first, then user plugins) lazily
    built and cached. reload_plugins() drops the cache. mux is BEFORE kitty so a
    mux-attached kitty window is claimed by mux, the rest by kitty.

    LOUPE'S ORDER DOES NOT MATTER, unlike that pair: its app-id is its own,
    so no other built-in can claim the window and nothing can claim Loupe's.
    It is last of the built-ins simply because it was added last."""
    global _PLUGINS
    if _PLUGINS is None:
        _PLUGINS = [ChromePlugin(), MuxPlugin(), KittyPlugin(),
                    LoupePlugin()] + _load_user_plugins()
    return _PLUGINS


def plugins_sig():
    """A signature of the user plugin dir: which *.py files are there and when
    each was last written. Changes on an add, a remove and an edit alike, which
    the same shape as chrome.session_sig.

    NOT THE DIRECTORY'S OWN MTIME: importing a plugin writes a `__pycache__`
    beside it, which bumps that mtime and fires the watch again on a change
    its own reload caused. A TRIGGER MUST NOT INCLUDE ANYTHING THE ACTION IT
    TRIGGERS MODIFIES."""
    try:
        return tuple(sorted(
            (f, os.path.getmtime(f))
            for f in glob.glob(os.path.join(PLUGIN_DIR, "*.py"))))
    except OSError:
        return ()


def reload_plugins():
    """Drop the registry cache so the next plugins() rebuilds it, and say so.

    WIRED TO THE PLUGIN DIR'S MTIME, which it was not for a long time: it
    existed, nothing called it, and two comments in other modules cited it as
    the reason _PLUGINS must not be imported by value. A reload function with
    no trigger is the same shape as data captured and never read.

    A user editing a plugin now sees it take effect within a second, which is
    what usher/exclude and usher/include already promise. Safe because
    _load_user_plugins is best-effort: a half-saved file is logged and skipped,
    leaving the built-ins, and the next save fixes it."""
    global _PLUGINS
    _PLUGINS = None
    ps = plugins()
    logline("plugins reloaded: "
            + ", ".join(getattr(p, "name", "?") for p in ps))


def _load_user_plugins():
    """Import every ~/.config/usher/plugins/*.py and collect its top-level
    PLUGIN object. Best-effort: a bad plugin is logged and skipped, never
    crashing the headless daemon."""
    import importlib.util
    out = []
    try:
        files = sorted(glob.glob(os.path.join(PLUGIN_DIR, "*.py")))
    except OSError:
        files = []
    for f in files:
        try:
            spec = importlib.util.spec_from_file_location(
                "session_plugin_" + os.path.basename(f)[:-3], f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            p = getattr(mod, "PLUGIN", None)
            if p is not None:
                out.append(p)
        except Exception as e:
            logline(f"plugin load error ({os.path.basename(f)}): {e}")
    return out


def _owner(v):
    """The first plugin that claims this window (normalized view), or None."""
    v = pview(v)
    for p in plugins():
        try:
            if p.owns(v):
                return p
        except Exception:
            pass
    return None


def stamp_stack(windows, sock):
    """Give each snapshot row its place in the stack (stacking.ranks,
    `stack`), so a login can put the order back beside the positions.
    Absent with no stacking plugin, or when it cannot be read: a snapshot
    without it is what one was before."""
    try:
        rk = stacking.ranks(stacking.read(sock)[0])
    except Exception:                                          # noqa: BLE001
        rk = {}
    for w in windows:
        if w.get("id") in rk:
            w["stack"] = rk[w["id"]]


def identity(v):
    """The kb KEY-title for a window: the single chokepoint every keying site
    routes through (upsert, learn, match, place). An owning plugin's identity()
    wins (Chrome's URL, mux's session, kitty's cwd); otherwise the raw title.

    THE RAW VIEW GOES STRAIGHT THROUGH, which is load-bearing rather than
    tidy: `resolution` reads the recorded source and the toplevel identifier
    BEFORE normalising, because `pview` keeps only the four fields a plugin
    reads. Handing it a pre-normalised view loses both, silently, and for a
    foreign window that means the source-alone key instead of its per-window
    one. `_resolution_raw_inputs` in selftest pins that nothing does."""
    r = resolution(v)
    return r.key if r.key else pview(v)["title"]


def proc_uid(pid):
    """The uid owning process `pid`, or None if it cannot be read.

    `/proc/<pid>`'s OWNER rather than `Uid:` in status: one stat instead of a
    read and parse, and the same fact for anything not setuid."""
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None


# THE WINDOW-SOURCE SEAM. Some windows on this display belong to a different
# account, and usher must treat those differently (see resolution). The uid
# below answers "is it mine"; this answers "WHOSE", which usher cannot work out
# for itself without learning another tool's vocabulary.
#
# SO IT IS A HOOK AND NOT A DEPENDENCY. usher names no provider, knows nothing
# about what a source IS, and works identically with no hook at all. An
# integrator wires whatever on this box can answer the question. Same shape as
# the session-start seam beside it, and the same reasoning: ONE QUESTION WITH
# ONE ANSWER wants a single path rather than a `.d` directory, because it needs
# that provider's exit status and its one word, where a fan-out directory suits
# an event every provider reacts to and none answers.
#
#   usher/window-source <PID>
#     exit 0 + ONE WORD on stdout   that window's SOURCE name
#     exit 1, no output             no source: the session user's own window
#     anything else                 could NOT tell
#
# THREE STATES AND NOT TWO, which this fleet has had to learn repeatedly: "it
# is mine", "it is somebody's, named" and "I cannot tell" are different facts,
# and a hook that cannot answer must not be read as either answer.
#
# A NAME, NEVER A NUMBER, and that is the whole reason this beats the uid for
# anything DURABLE: a uid is an allocation, so a repave or a second account
# renumbers it and every slot keyed on it is orphaned, where a name survives.
SOURCE_HOOK = config_path("window-source")

# pid -> the provider's settled answer, valid for that process's lifetime.
_SOURCE_CACHE = {}


def _pid_stamp(pid):
    """(pid, starttime) or None: a key a REUSED pid cannot collide with.

    starttime is field 22 of /proc/<pid>/stat, read the unambiguous way
    (`comm` can hold spaces and parens, so the fields start after the LAST
    ')'), which is the same reading browser_started already does."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            st = f.read()
        return (pid, st[st.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def window_source(pid, run=None, hook=None):
    """(name, state) for the account a window's process belongs to.

    state is one of:
        "source"   a provider named it; `name` is that name
        "mine"     a provider says this is the session user's own window
        "unknown"  a provider exists and could not answer
        "nohook"   no provider is wired, so nothing was asked

    BOUNDED AND NEVER FATAL. This is called per window on a placement path, so
    a hook that hangs would hang placement: it gets 2 seconds, and every
    failure mode (missing, not executable, raising, timing out, answering
    rubbish) lands in a state the caller already handles rather than in an
    exception.

    ONE WORD, VALIDATED. A provider that prints a usage block or a sentence has
    not answered the question, and reading its first word as a source name
    would key windows on prose. Anything that is not a single bare token is
    "unknown".
    """
    path = SOURCE_HOOK if hook is None else hook
    if not path or not os.access(path, os.X_OK):
        return (None, "nohook")
    # CACHED PER PROCESS, because a foreign window is re-resolved on every
    # event and every capture pass too, and the answer cannot change while
    # the process lives. KEYED ON THE START TIME AS WELL AS THE PID, since a
    # pid is reused: without it a new window could inherit a dead process's
    # source, which is the mis-binding this whole seam exists to prevent.
    # THE HOOK PATH IS PART OF THE KEY, not just the process: an answer from
    # one provider must never be handed back for another. Found by the checks
    # below, which vary the hook for one pid and got the first hook's answer
    # every time.
    stamp = _pid_stamp(pid)
    stamp = None if stamp is None else (path,) + stamp
    if stamp is not None and stamp in _SOURCE_CACHE:
        return _SOURCE_CACHE[stamp]
    try:
        r = (subprocess.run if run is None else run)(
            [path, str(pid)], capture_output=True, text=True, timeout=2)
    except Exception:                                      # noqa: BLE001
        return (None, "unknown")
    if r.returncode == 1:
        ans = (None, "mine")
    elif r.returncode != 0:
        ans = (None, "unknown")
    else:
        name = (r.stdout or "").strip()
        ans = ((name, "source") if name and len(name.split()) == 1
               else (None, "unknown"))
    # ONLY A SETTLED ANSWER IS CACHED. "unknown" is the state a provider
    # reaches when it could not tell YET (a race, a timeout), and freezing
    # that for the life of the process would turn a blip into a permanent
    # wrong answer.
    if stamp is not None and ans[1] != "unknown":
        _SOURCE_CACHE[stamp] = ans
    return ans


def window_origin(pid, source=None, uid_of=None, me=None):
    """Where this window came from: (source_name, foreign_uid).

    TWO SIGNALS, EACH FOR WHAT IT KNOWS, AND THE uid GOES FIRST:

        uid == mine     -> (None, None)         ours. The hook is NOT asked.
        uid != mine     -> (name-or-None, uid)  foreign; the hook supplies the
                                                NAME when it can

    THE ORDER IS A COST DECISION, measured in forks rather than guessed:
    `resolution` runs on every event and on every capture pass for every
    window, so asking a hook first would mean a subprocess per window per
    second, forever, in a daemon. The uid is one stat and answers for all but
    a handful of windows.

    WHAT THAT GIVES UP, said rather than hidden: a client of the SESSION
    USER'S OWN uid that arrived through another account's display socket reads
    as ours and is never put to the hook. The compositor's security context is
    the only signal that settles that one (U-W1); this seam upgrades "not
    mine" to "whose", which is a different and smaller claim.

    WITH NO PROVIDER WIRED the answer is exactly what usher computed for
    itself before this seam existed, which is what makes it safe to adopt: a
    box with no hook behaves identically to one that never had the concept."""
    other = foreign_owner(pid, uid_of=uid_of, me=me)
    if other is None:
        return (None, None)
    name, state = window_source(pid) if source is None else source
    return (name if state == "source" else None, other)


def source_of(v):
    """This window's SOURCE name, or "" for the session user's own.

    ONE DEFINITION, because `resolution` and `_single_id` both need it and a
    disagreement between them is how this package's silent failures start.

    A RECORDED SOURCE WINS OVER A RE-DERIVED ONE, for the same reason the
    snapshot's `key` field exists: capture is the only moment the fact can be
    read. A replayed row's pid is long dead, so re-deriving would answer "this
    is ours" about a window that was somebody else's, which is the dangerous
    direction. A live view never carries the field, so nothing changes for one.
    """
    if isinstance(v, dict):
        rec = v.get("source")
        if rec:
            return rec
    return window_origin(pview(v).get("pid"))[0] or ""


def chrome_size_pool(views):
    """[(view id, (width, height))] for OUR live Chrome views, which is what
    `claim_by_size` matches against our own session files: ours only,
    since another account's windows are not in those files and would only
    make a tie or a wrong match."""
    out = []
    for v in views:
        if not is_chrome(app_of(v)) or source_of(v):
            continue
        g = v.get("geometry") or {}
        if g.get("width") and g.get("height"):
            out.append((v.get("id"), (g["width"], g["height"])))
    return out


def note_chrome_sizes(views):
    """Name what our Chrome windows' sizes can name, before anything asks a
    title. Returns the view ids claimed. Never raises: a failure here leaves
    the windows unnamed (PENDING) for this pass."""
    try:
        return claim_chrome_sizes(chrome_size_pool(views))
    except Exception:                                      # noqa: BLE001
        return []


def chrome_frames_path():
    """Where this account keeps the frame derived per FRAME STYLE
    (chrome.frame_style). In STATE, like the tab record."""
    return os.path.join(STATE, "chrome-frames.json")


_FRAMES_FROM = [None]   # the path chrome._frames was last loaded from


def claim_chrome_sizes(pool):
    """chrome.claim_by_size, with the frames it derives KEPT ACROSS RUNS.

    A STYLE WITH ONE WINDOW CAN NEVER BE VOTED (one pair is no evidence),
    so it can only use a frame derived while it had two or more, perhaps
    in an earlier session: without the record, a profile that is down to
    one window would lose its name at every restart. A frame is written
    only when a vote changes it, and a stored one only fills a style this
    process has not voted on. A frame that CHANGES is said: a wrong one
    names windows wrongly, and once went a day unnoticed."""
    path = chrome_frames_path()
    if _FRAMES_FROM[0] != path:
        for k, v in (json_object(path) or {}).items():
            if (isinstance(v, list) and len(v) == 2
                    and all(isinstance(n, int) for n in v)):
                chrome._frames.setdefault(k, tuple(v))
        _FRAMES_FROM[0] = path
    before = dict(chrome._frames)
    got = claim_by_size(pool)
    if chrome._frames != before:
        for k in sorted(k for k in chrome._frames if isinstance(k, str)):
            if k in before and before[k] != chrome._frames[k]:
                logline(f"chrome: the frame for title-bar style `{k}` "
                        f"changed by vote, {list(before[k])} -> "
                        f"{list(chrome._frames[k])}")
        save_chrome_frames()
    return got


def save_chrome_frames():
    """Write chrome._frames (the styles with a name) to the frame record."""
    path = chrome_frames_path()
    blob = {k: list(v) for k, v in chrome._frames.items()
            if isinstance(k, str)}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, json.dumps(blob, sort_keys=True))
    except OSError as e:
        logline(f"chrome: the frame record could not be written ({e})")


# RESIZE AND WATCH: how a window of a title-bar style with no frame is named
# (a style never seen with two windows cannot be voted). Steps shrink BOTH
# sides, so a coincidental resize of another window rarely matches; the
# answer is asked of at most PROBE_WAIT seconds of session-file writes.
PROBE_STEPS = ((-6, -6), (-12, -6), (-6, -12), (-12, -12))
PROBE_WAIT = 20.0


def frame_probe_pick(views, prev, tried, rec, styles, frames, held):
    """(vid, (w, h) to resize it to, delta), or None: the window to resize
    so that its profile's frame can be MEASURED. PURE.

    Only when some recorded window, not yet held by a live view (`held`,
    its ids), is of a style whose frame is missing OR EXPLAINS NO LIVE
    WINDOW: no unnamed view is that record's size plus its style's frame.
    A wrong frame is the second case, and nothing else would ever measure
    it again (a profile's one window stayed unnamed a day under one,
    dragonfly 2026-12-30). Only OUR unnamed Chrome views
    are offered (the caller filters), whose size has held across a pass
    (`prev`), that can be resized (not fullscreen, sticky, minimized or
    tiled) and have not been tried. The lowest view id first. The new size
    clashes with no other live Chrome window and keeps NUDGE_MIN."""
    sizes = {}
    for v in views:
        sz = _sized(v)
        if sz:
            sizes[v.get("id")] = sz[1]

    def unexplained(i):
        style = styles.get(i)
        if style is None or i in held:
            return False
        f = frames.get(style)
        if not f:
            return True
        want = (rec[i][0] + f[0], rec[i][1] + f[1])
        return not any(chrome._fits(s, want) for s in sizes.values())
    if not any(unexplained(i) for i in rec):
        return None
    for v in sorted(views, key=lambda x: x.get("id") or 0):
        vid = v.get("id")
        size = sizes.get(vid)
        if (size is None or prev.get(vid) != size or vid in tried
                or v.get("fullscreen") or v.get("sticky")
                or v.get("minimized") or v.get("tiled-edges")):
            continue
        others = [s for o, s in sizes.items() if o != vid]
        for dw, dh in PROBE_STEPS:
            cand = (size[0] + dw, size[1] + dh)
            if min(cand) >= NUDGE_MIN and not size_clashes(cand, others):
                return vid, cand, (dw, dh)
    return None


def frame_probe_start(views, prev, tried, now):
    """The resize-and-watch to start now, as the probe the daemon keeps
    ({"vid", "size", "delta", "before", "at"}), or None. Our own unnamed
    Chrome windows only (frame_probe_pick says which)."""
    mine = [v for v in views if is_chrome(app_of(v)) and not source_of(v)
            and unidentified(v)]
    if not mine:
        return None
    rec = dict(chrome.chrome_session_sizes())
    held = {k[len("chrome:win:"):] for k in chrome._slot_cache.values()}
    pick = frame_probe_pick(mine, prev, tried, rec,
                            chrome.chrome_session_styles(),
                            chrome._frames, held)
    if not pick:
        return None
    vid, size, delta = pick
    return {"vid": vid, "size": size, "delta": delta, "before": rec,
            "at": now}


def frame_probe_check(probe, live_size, rec, now):
    """What a resize-and-watch has come to: ("named", style), ("wait",),
    ("moved",) when the window is not at the size it was given (it refused,
    or a human resized it), ("gone",), or ("timeout",). On "named" the
    window is named and its style's frame learned and recorded."""
    if live_size is None:
        return ("gone",)
    want = probe["size"]
    if (int(round(live_size[0])), int(round(live_size[1]))) != tuple(want):
        return ("moved",)
    rid = chrome.probe_match(probe["before"], rec, probe["delta"])
    if rid is not None:
        style = chrome.learn_by_probe(probe["vid"], rid, live_size)
        save_chrome_frames()
        return ("named", style)
    if now - probe["at"] >= PROBE_WAIT:
        return ("timeout",)
    return ("wait",)


def log_title(v):
    """The title a LOG LINE or a REPORT may carry for this view.

    ANOTHER ACCOUNT'S TITLE IS ITS CONTENT, and `watch.log` sits in the
    session user's own readable state, so a foreign window contributes its
    SOURCE NAME and never its title. The name is not a secret: the compositor
    already paints it on the window's frame.

    THE SAME DISCLOSURE BY A SECOND ROUTE, which is why this exists at all.
    `snapshot()` redacts what is STORED, and that was fixed first; a log line
    printing a LIVE view's title was still live afterwards. Measured on
    manifold within a minute of the fixed daemon starting:

        recognised late, re-graced: google-chrome | Inbox (23) - jello@...

    So the rule is the one this package keeps arriving at: ONE predicate, and
    every site that renders a window for a human asks it. Eight log sites are
    fed by three derivations, and they all come through here.

    THE OWNER'S OWN TITLE IS UNTOUCHED, deliberately. watch.log's entire
    value is being readable afterwards, and this repo's forensics quote those
    lines constantly, so redacting everything would cost the thing the log is
    for.
    """
    src = source_of(v)
    if src:
        return f"[{src}]"
    # A FOREIGN WINDOW NOBODY CAN NAME IS STILL FOREIGN, which this missed
    # until 2026-11-04. `snapshot` redacts on `_own is not None or _src`, the
    # uid OR the name, and this asked only the name, so the two predicates
    # disagreed about the same window: with no provider wired `source_of` is
    # "" for a window the uid plainly says is somebody else's, and the raw
    # title was printed. Sixth instance in this package of a gate scoped to
    # one category meeting something outside it, and the disagreement class
    # this file names as the start of every silent failure here.
    #
    # THE uid IS FINE AS A LABEL where it is banned as a KEY: a key must
    # identify what its data describes and an allocation cannot, but a log
    # line only has to be honest, and it is the reading usher can always make
    # for itself. `snapshot` keeps the same number for the same reason.
    own = v.get("owner") if isinstance(v, dict) else None
    if own is None:
        own = foreign_owner(pview(v).get("pid"))
    if own is not None:
        return f"[uid {own}]"
    return v.get("title") or ""


def foreign_owner(pid, uid_of=None, me=None):
    """The uid owning `pid` when that is NOT this session's user, else None.

    THE WHOLE QUESTION IS "IS THIS WINDOW MINE?", and it is deliberately not
    "which enclave is it": a uid comparison needs no vocabulary from any other
    package, where knowing WHICH would mean usher reading somebody else's
    registry. So this answers the narrow question usher can answer for itself,
    and the compositor's security context is the upgrade when it arrives.

    THREE CASES AND ONLY ONE IS FOREIGN, because the costs are not symmetric.
    A wrong key corrupts the store silently, which is this project's whole bug
    history, while declining costs one placement and is visible. But declining
    a window that IS ours would break every placement, so it answers "foreign"
    only on a POSITIVE read of a different uid:

        pid < 0 or None   a STORED entry, whose pid is long dead   -> ours
        uid unreadable    gone, or a racy read                     -> ours
        uid == mine                                                -> ours
        uid != mine       somebody else's process                  -> FOREIGN

    Injectable so the table is checkable without a second account on the box.
    """
    if pid is None or pid < 0:
        return None
    me = os.getuid() if me is None else me
    u = (proc_uid if uid_of is None else uid_of)(pid)
    if u is None or u == me:
        return None
    return u


def our_views(live):
    """The live views belonging to THIS session's user. PURE given /proc.

    THE ONE DEFINITION OF "IS ONE OF MINE ALREADY UP", which every relaunch
    path has to ask and three of them answered with the whole view list.
    ChromePlugin asked it correctly and stated the reason in a comment, which
    is where this generalises from: another account running its own copy of an
    app "answers neither question for us: its saved window is not ours to
    restore, and its LIVE browser is not evidence that ours is up".

    MEASURED CONSEQUENCES OF NOT ASKING, each a real path: the owner's Signal
    was not started while only the work account's was running; two of the
    owner's shells in one directory came back as ONE whenever any other
    account's terminal was on screen; and doctor reported Chrome as "self"
    where usher would in fact start it. Every one is the QUIET direction, so
    nothing says the window did not come back.

    THE SAVED SIDE HAS ITS OWN SPELLING and keeps it: `snapshot` stamps
    `owner` on a row precisely so a replayed window can be skipped without a
    pid to read, and a stored pid is long dead. This is the LIVE side, where
    the pid is real and is the only honest reading."""
    return [v for v in live if foreign_owner(pview(v).get("pid")) is None]


def resolution(v):
    """What usher knows about this window's identity. See Resolution.

    THE ONE PLACE A PLUGIN IS ASKED, and the only one. identity(),
    unidentified() and _single_id() are thin readers of it, so no two call
    sites can come to disagree about a window's key.

    An UNOWNED app resolves Ready(title), because the title is the only handle
    there is and for those it is the right one. A plugin raising is treated as
    Pending rather than Ready: a broken plugin must not be able to get a
    window remembered under a guessed key.

    NO APP-ID AND NO TITLE IS NO HANDLE AT ALL, and that is NEVER rather than
    Ready(""): the key it would produce carries no information, so it matches
    every other handle-less window and would drag the next one onto whatever
    geometry the last one had. The same rule as a plugin declining, one level
    down, where there is not even an app to ask about."""
    # A RECORDED SOURCE WINS OVER A RE-DERIVED ONE, for the same reason the
    # snapshot's `key` field exists: capture is the only moment the fact can be
    # read. A replayed row's pid is long dead, so re-deriving would answer
    # "this is ours" for a window that was somebody else's, which is the
    # dangerous direction. A live view never carries the field, so nothing
    # changes for one.
    _rec_src = source_of(v)
    # THE JOIN KEY, TAKEN ON THE WAY PAST, for the same reason the recorded
    # source is: `pview` keeps only the four fields a plugin reads, so
    # anything else has to be read from the raw view before it normalises.
    _tlid = toplevel_identifier_of(v)
    v = pview(v)
    # ANOTHER ACCOUNT'S WINDOW IS NOT OURS TO IDENTIFY, asked BEFORE any
    # plugin because no plugin can answer for it: the app's own state lives in
    # a home this user may not read, so every handle a plugin would reach for
    # is missing and the fallbacks are worse than nothing.
    #
    # MEASURED, NOT PREDICTED. On 2026-11-02 a work account's Chrome window
    # joined the OWNER's recorded session ids and was learned into the slot of
    # a personal window, overwriting its workspace and position with the work
    # window's. A title is not a discriminator between two BROWSERS owned by
    # two users, and the elimination of the day (since retired) forced a
    # pairing when one view and one id were left free, which an
    # unidentifiable stranger in the pool made likely rather than rare.
    #
    # NEVER RATHER THAN PENDING, and the reason is honest: waiting cannot
    # help, because the state usher would need is behind a uid wall. It costs
    # the placement of that window, which usher could do, and buys the
    # correctness of every slot of ours it would otherwise take. When the
    # compositor publishes the security context a window arrived through,
    # these become keyable per source and the trade goes away.
    _unused_src, other = window_origin(v.get("pid"))
    src = _rec_src
    if src:
        # A NAMED SOURCE *IS* THE KEY. Keyed on the NAME and never on the uid,
        # which is an allocation: `useradd --system` picks a number, a repave
        # or a second account renumbers it, and every slot keyed on it is
        # orphaned with nothing to say it was ever valid.
        #
        # THE SOURCE ALONE, with no per-window part, because there is no
        # per-window handle to add: the app's own state lives in a home usher
        # may not read, so the SNSS-style join that tells the owner's Chrome
        # windows apart is unavailable across the uid wall and the title is
        # precisely the thing that does not discriminate. So several windows
        # of one foreign app share this key, the slot ledger places the first
        # and leaves the rest where they open, and doctor reports the
        # collision: the same honest degradation an app_id-only app has always
        # had, rather than a guess.
        #
        # BUT A SOURCE NAMES THE ACCOUNT, NOT THE WINDOW, so it is only half
        # a key and needs the app-id as the other half. With no app-id the key
        # degenerates to `\0<source>`, which matches EVERY handle-less window
        # of that whole account and would drag the next one onto whatever
        # geometry the last one had.
        #
        # FIFTH INSTANCE OF ONE SHAPE: a rule scoped to one category, met by
        # something outside it. `is_appid_keyed` has refused an empty
        # app-id since `d9dbc9f` killed the `'\0'` wildcard, and the
        # source branch above
        # runs FIRST and never consulted it. Found on manifold as a live
        # `'\x00titan'` entry beside the five legitimate source keys, by
        # sweeping the store by SHAPE after a content filter had twice missed
        # things.
        if not v["app"]:
            return Resolution.never(
                f"this window belongs to the {src} source and reports no "
                "app-id, so the source name is the only handle and keying on "
                "it alone would match every handle-less window of that "
                "account")
        # AND A PER-WINDOW PART WHEN THE SOURCE COULD NAME ONE. The paragraph
        # above said there is no such handle, and that was true of what the
        # OWNER can see: the account's own app state is behind its uid wall.
        # The account itself can read it, so it reports a digest of each live
        # window title beside an opaque identity and the owner joins on the
        # title it already has. Measured 6 of 6 on manifold 2026-11-03.
        #
        # THE SOURCE STAYS THE FIRST COMPONENT, so the key still names the
        # account that owns the window and can never collide with the owner's
        # own `chrome:win:<id>`. The source ALONE remains the fallback, which
        # is every entry stored before this and every window whose account
        # cannot say which one it is, so nothing relearns.
        _per = source_window_state(src, v, _tlid)
        if _per:
            return Resolution.ready(f"{src}:{_per}")
        # NOT REPORTED YET IS NOT THE SAME AS NOTHING TO ADD. The window may
        # be about to get a per-window identity, and the source-alone key is
        # a collapsed slot that every window of the app shares and that holds
        # whatever a cascade last wrote. Placing from it, and then learning
        # the result into the window's own key once the identity arrives, is
        # what put an enclave Chrome and terminal on the wrong workspace at
        # a login. So it WAITS, bounded by SOURCE_PENDING_S.
        if _per is None and source_pending(src, v, _tlid):
            return Resolution.pending(
                f"waiting for the {src} source to say which of its windows "
                "this is")
        return Resolution.ready(src)
    if other is not None:
        # FOREIGN AND UNNAMED: no provider is wired, or it could not answer.
        # NOT keyable, because the only thing usher has is the uid and a uid
        # must not be a key. Declining is what it has always been, and a
        # window with no stable name is better forgotten than mis-filed.
        return Resolution.never(
            f"this window belongs to uid {other}, not to this session's user, "
            f"and nothing here can name its source, so there is no stable "
            f"handle to key it on")
    p = _owner(v)
    if p is None:
        if not v["app"]:
            # NO APP-ID IS NO HANDLE, FULL STOP, and the title does not make
            # one. It used to answer Ready(title) for a titled window, which
            # is the ONE remaining way a title became a store KEY, and it is
            # the same guess this package spent three schema bumps removing
            # from chrome: a title is what a window is SHOWING, not which
            # window it is. The five such entries measured on manifold were
            # Chrome's own chrome-less bars (a screen-sharing indicator, a
            # terms dialog, `New Tab`), all inert and all purged as noise.
            return Resolution.never(
                "the compositor reports no app-id, and a title is not a"
                " handle: there is nothing durable to key this window on")
        # AN UNOWNED APP STILL ANSWERS ITS TITLE, and that is deliberate
        # rather than an oversight: this key is not what the window is STORED
        # under (`stamp_key` answers the app-id-only key for it), it is what
        # `verify` pairs a predicted row with and what the snapshot's `key`
        # field carries. Making it "" here was tried and reverted in the same
        # sitting: `verify_index` skips a row with no key, so every unowned
        # app's window would have fallen back to LABEL matching. The title is
        # payload here and a key nowhere.
        return Resolution.ready(v["title"])
    # A PLUGIN'S `name` IS FOR MESSAGES, SO IT MUST NEVER BE LOAD-BEARING.
    # These two sites read it bare while the other eleven in the tree, two of
    # them engine's own relaunch error handlers, all use this getattr. A
    # dropped-in plugin that omits it is not a contract breach: `name` is in
    # neither PLUGIN_HOOKS nor the README nor the man page, and appears only
    # as an uncommented line in the example. Measured before fixing: it
    # raised out of resolution, so identity, unidentified, _single_id and
    # SNAPSHOT all raised, which left the daemon alive and blind, logging
    # `capture error` every second and never learning or placing again. That
    # is the exact outcome the degradation below exists to prevent, defeated
    # by the label used to report it.
    _who = getattr(p, "name", "?")
    try:
        r = p.resolve(v)
    except Exception as e:
        return Resolution.pending(f"plugin {_who} raised: {e}")
    return _as_resolution(r, _who)


def _as_resolution(r, who):
    """Normalise what a plugin returned, accepting the DUCK-TYPED form.

    A user plugin is explicitly documented as needing NO import of usher
    (share/plugins/example.py says so, and that is a feature worth keeping:
    a dropped-in file with no dependency cannot break on an internal move).
    Requiring a Resolution instance would have quietly ended that, so a plain
    2-tuple is equally valid and is the form the example teaches:

        ("ready", "spotify")        same as Resolution.ready("spotify")
        ("pending", "why")          ("never", "why")

    ANYTHING ELSE IS PENDING, NOT READY, including the bare string the OLD
    contract returned. That is deliberate and it is the fail-safe direction:
    forgetting a window costs a placement, keying it on a guess corrupts the
    slot (see the 2026-10-03 shrink bug). The message names the fix."""
    if isinstance(r, Resolution):
        return r
    if (isinstance(r, tuple) and len(r) == 2
            and r[0] in (Resolution.READY, Resolution.PENDING,
                         Resolution.NEVER) and isinstance(r[1], str)):
        return Resolution(r[0], key=r[1] if r[0] == Resolution.READY else None,
                          why=None if r[0] == Resolution.READY else r[1])
    return Resolution.pending(
        f"plugin {who} returned {type(r).__name__}; resolve() must return a "
        f'Resolution or a 2-tuple like ("ready", key)')


def _single_id(v):
    """An owning plugin's stable single-key identity, or None to fall through
    to the title-grouping path. Drives the keying branch in upsert()/learn()."""
    # NO SOURCE BRANCH HERE, DELIBERATELY. One was written and removed: both
    # callers (`upsert` and `_learn_stamp`) now ask `source_of` themselves,
    # because the app_id-only branch above them had to be gated anyway, so a
    # second answer here was unreachable. A planted regression removing it
    # changed nothing, which is this file's own signal for dead code.
    if _owner(pview(v)) is None:
        return None       # unowned: the title-grouping path, as before
    # THE RAW VIEW, not the normalised one `_owner` was asked about: see
    # identity() for why that distinction is not cosmetic.
    r = resolution(v)
    return r.key if r.is_ready else None


def unidentified(v):
    """True if usher cannot say WHICH window this is, so it must neither
    remember it nor match it against anything remembered.

    ASK THIS, NOT identity(), which always answers and falls back to the raw
    title. That fallback is right for an app no plugin claims (the title is
    the only handle there is) and wrong for an owned one, where a title the
    plugin declined to resolve is a key known to be false. Chrome hits it
    whenever its session file has not caught up with a window.

    IT ASKS resolution() AND NOTHING ELSE. It used to require is_owned first,
    which scoped it to "a plugin declined" and left the case where there is no
    plugin AND no handle answering Ready(""). Dropping that gate changes no
    owned answer (the plugin is still the authority) and lets the handle-less
    case be refused by the one predicate both sides already consult.

    BOTH LEARNING AND PLACING MUST ASK THE SAME PREDICATE. A store written
    under a key the matcher never looks up, or matched under a key the writer
    never produces, is the fault this exists to prevent."""
    return not resolution(v).is_ready


def launched_apps(result):
    """The app-ids a plugin says it STARTED, or None if it answered the old
    count-only contract. PURE.

    `relaunch_missing` used to return a count. It returns a set of app-ids
    now, because a count cannot answer the only question the registry
    default needs to ask: did the owning plugin actually start this app, or
    merely claim it? A plugin that still returns a number is read as None
    here, which the callers treat as "may have started anything it owns",
    i.e. exactly the old behaviour. So an unmigrated plugin keeps working
    with an unchanged outcome and this is additive rather than breaking.

    THE DEGRADATION RUNS TOWARDS NOT LAUNCHING, which is the cheap failure.
    Reading an unknown answer as "it started nothing" would have the default
    start the app a second time, and for a browser that is two processes
    against one profile: the singleton fight, a ProcessSingleton error, and
    a window the human has to close."""
    if isinstance(result, (set, frozenset, list, tuple)):
        return {str(a) for a in result if a}
    return None


def launched_count(result):
    """How many a plugin started, under either contract. PURE.

    Keeps every count this package already prints byte-identical, which is
    what makes the change invisible in `watch.log`."""
    apps = launched_apps(result)
    if apps is not None:
        return len(apps)
    try:
        return int(result or 0)
    except (TypeError, ValueError):
        return 0


def roster_claimed(missing, started, registry=None):
    """Which of these app-ids the registry default must NOT start. PURE.

    THE ROSTER PATH ASKS A DIFFERENT QUESTION FROM A RESTORE. On a restore
    the default skips any app a plugin CLAIMS, which is right: the plugin
    has a recorded command per window and would double-launch. A roster row
    is an app-id and NOTHING else, so a plugin keyed on a recorded command
    finds nothing and no-ops, and the claim then stops the one mechanism
    that could have started the app. Measured on manifold: an account's
    terminal was in its roster, counted missing, and started by nobody,
    while slack beside it came back because no plugin claims slack.

    So here the test is what a plugin DID, not what it owns. An app whose
    owner reported starting it is skipped; one whose owner reported a set
    NOT containing it is the default's to start; and an owner that reported
    nothing intelligible keeps its whole claim, which is the old behaviour
    and the safe direction.
    """
    # THE CALLER'S OWN REGISTRY SNAPSHOT, not a fresh `plugins()` call.
    # `started` is keyed by plugin OBJECT, so resolving the owner from a
    # second call would compare different objects the moment the registry is
    # rebuilt (a plugin reload between the two). It would fail SAFE, since a
    # key miss reads as "reported nothing" and keeps the claim, which is
    # exactly why a check could pass over it: measured, a fixture handing a
    # fresh instance proved nothing at all.
    pl = list(plugins()) if registry is None else list(registry)
    # WHAT ANY PLUGIN SAYS IT STARTED, not only what the app's own owner did.
    # The owner is resolved from a bare `{app, "", -1}` view, and for kitty
    # that is always KittyPlugin: MuxPlugin claims a kitty by its TITLE, so
    # it never owns the bare view even when it is the plugin that put the
    # window back. Measured: two mux terminals relaunched from their recorded
    # commands, MuxPlugin reporting `{"kitty"}`, KittyPlugin correctly
    # reporting nothing, and the default then starting a THIRD kitty as a
    # bare shell at $HOME. Asking the owner alone cannot express that.
    _did = set()
    for _r in started.values():
        _a = launched_apps(_r)
        if _a:
            _did |= _a
    out = set()
    for app in missing:
        if app in _did:
            out.add(app)          # somebody started it; one is enough
            continue
        v = pview({"app-id": app, "title": "", "pid": -1})
        p = next((q for q in pl if _owns(q, v)), None)
        if p is None:
            continue              # unclaimed: the default has always had it
        if launched_apps(started.get(p)) is None:
            out.add(app)          # no intelligible answer: keep the claim
    return out


def _owns(p, v):
    """Does this plugin claim this view? Never raises: a plugin that throws
    from `owns` must not decide a launch, and treating it as "does not own"
    hands the app to the registry default, which is the direction that still
    starts something."""
    try:
        return bool(p.owns(v))
    except Exception:                                      # noqa: BLE001
        return False


def is_owned(app):
    """True if some plugin claims this app-id, so its windows never drop to an
    app_id-only key (the old FORCE_TITLE_APPS rule, now plugin-driven). By app
    alone (chrome/kitty own by app-id; mux is a title-keyed subset of the kitty
    app, already covered)."""
    return _owner({"app": app, "title": "", "pid": -1}) is not None


def relaunch_command_for(v):
    """The OWNING plugin's command for bringing this window back, or None.
    Computed at CAPTURE, because a live window can be asked what it is doing
    and a stored one cannot."""
    v = pview(v)
    p = _owner(v)
    if p is not None:
        try:
            return p.relaunch_command(v)
        except Exception:
            pass
    return None


# --- /proc window introspection (the kitty/mux plugins' stable-identity source)
def _proc_children(pid):
    try:
        return [int(x) for x in
                open(f"/proc/{pid}/task/{pid}/children").read().split()]
    except OSError:
        return []


def _proc_argv0(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            a0 = f.read().split(b"\0", 1)[0]
        return os.path.basename(a0.decode("utf-8", "replace"))
    except OSError:
        return ""


def _term_shell(pid):
    """A kitty window's SHELL: its first non-helper child, or None."""
    if not pid or pid < 0:
        return None
    for k in _proc_children(pid):
        if _proc_argv0(k) in ("kitten", "kitty"):
            continue                            # skip kitty's atexit helper
        return k
    return None


def _term_cwd(pid):
    """The working dir of a kitty window's SHELL. kitty itself stays at $HOME
    (--directory), but the shell's cwd tracks the user's cd, so it is where
    the window 'is'. '' if unreadable/none."""
    k = _term_shell(pid)
    if k is None:
        return ""
    try:
        return os.readlink(f"/proc/{k}/cwd")
    except OSError:
        return ""


# A KITTY KEY IS `kitty:<cwd>`, plus a TAB and the allowlisted command when
# the shell is running one (see REPLAY_FILE). TAB because a path may hold
# almost anything and an allowlist line may hold no tab, so splitting on the
# LAST tab is unambiguous.
KITTY_RUN_SEP = "\t"


def kitty_key(cwd, line=""):
    return f"kitty:{cwd}{KITTY_RUN_SEP}{line}" if line else f"kitty:{cwd}"


def kitty_key_parts(ident):
    """(cwd, command) from a kitty key, or None when it is not one. PURE."""
    if not (ident or "").startswith("kitty:"):
        return None
    body = ident[len("kitty:"):]
    cwd, sep, line = body.rpartition(KITTY_RUN_SEP)
    return (cwd, line) if sep else (body, "")


def _proc_argv(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [x.decode("utf-8", "replace")
                    for x in f.read().split(b"\0") if x]
    except OSError:
        return []


def _latch_target_in(argv):
    """The HOST[:SESSION] in one process's argv, if it is a mux latch. Pure, so
    the matching is testable without a live process tree, which matters
    because this is what decides whether a window is replayed as a latch or
    falls back to `mux resume`."""
    for i, a in enumerate(argv):
        if os.path.basename(a) == "mux-latch" and i + 1 < len(argv):
            return argv[i + 1]
    return None


def _names_mux(word):
    """Is this word the mux command, HOWEVER it is spelled?

    By BASENAME, so `mux`, `~/.local/bin/mux` and `/usr/local/bin/mux` all
    answer yes and a window started before or after mux changed install mode
    is read the same way. `mux-latch` is mux's own helper and counts.
    """
    return os.path.basename(word) in ("mux", "mux-latch")


def _shell_words(s):
    """`s` split the way a shell would, or on whitespace if it will not parse.

    NEVER RAISES: this reads a live process's argv, which is arbitrary bytes
    that may hold an unbalanced quote, and a placement path must not fall over
    on one.
    """
    try:
        return shlex.split(s)
    except ValueError:
        return s.split()


def _mux_pending_in(argv):
    """True if this process IS a mux command, or a shell wrapping one.

    PURE, so it is testable without a process tree. Getting it wrong COSTS
    the window its remembered size.

    TWO SHAPES, because spawn_term wraps the command in `ksh -c "<cmd>; exec
    ksh -i"`, so the mux invocation is INSIDE one argv element rather than
    being its own:

        ['/bin/sh', '.../libexec/mux-latch', 'manifold']     a real process
        ['ksh', '-c', '/home/.../mux resume; exec ksh -i']    wrapped

    IT SELF-CLEARS, which is what bounds the deferral: `exec ksh -i` REPLACES
    the wrapper once the mux command ends, so the argv stops naming mux and
    the window becomes an ordinary kitty with no timer involved."""
    for a in argv:
        if _names_mux(a):
            return True
        # THE WRAPPED FORM IS ONE ELEMENT HOLDING A WHOLE COMMAND LINE, so the
        # command has to be dug out of it rather than compared to the element.
        #
        # ANCHORED TO COMMAND POSITION, not matched anywhere in the string: a
        # bare substring test would defer any window whose argv merely
        # mentions a path ending in `mux` (`~/src/mux`), and deferring
        # FOREVER is the direction that costs a window its memory. spawn_term
        # builds `"<cmd>; exec ksh -i"`, so mux is always the FIRST token.
        toks = _shell_words(a)
        if toks and _names_mux(toks[0]):
            return True
    return False


def _term_mux_pending(pid):
    """True while a mux command is still running in this window's tree.

    Same depth as _term_latch_target, and for the same reason: the command
    sits under the shell kitty spawned, not under kitty itself."""
    if not pid or pid < 0:
        return False
    for p in [pid] + _proc_children(pid):
        for kid in [p] + _proc_children(p):
            if _mux_pending_in(_proc_argv(kid)):
                return True
    return False


def _term_latch_target(pid):
    """The HOST[:SESSION] a `mux latch` running in this window is holding, or
    None.

    latch is the ONE mux verb that can be seen after the fact. It is a
    long-lived supervisor with a job (hold the attachment across drops), so it
    stays in the process tree; `mux go` and `mux resume` exec into a tmux
    client and are gone. That asymmetry is the whole basis of the rule below:
    a command we can see, we replay; everything else was a local mux, and the
    command a human would have typed for that is `mux resume`.

    Matched on the argv rather than argv0, because latch runs as
    `/bin/sh .../libexec/mux-latch <target>` and argv0 is the shell. The scan
    itself is _latch_target_in, kept separate so it can be tested without a
    process tree."""
    for p in [pid] + _proc_children(pid):
        for kid in [p] + _proc_children(p):
            hit = _latch_target_in(_proc_argv(kid))
            if hit:
                return hit
    return None


def mux_session_of(title):
    """The mux SESSION from a `session:window` banner: the durable unit that
    `mux go`/`mux ls` name (#{session_name}). Strips a leading [LABEL] context
    prefix, then takes up to the first ":". None if not a session banner."""
    t = re.sub(r"^\[[^\]]*\]\s*", "", title.strip())
    if ":" not in t:
        return None
    return t.split(":", 1)[0].strip() or None


def mux_host_of(title):
    """The HOST a mux session lives on, from the TRAILING `[host]` tag mux
    stamps into the terminal title (its set-titles-string ends in the tmux
    format `[#{host_short}]`). That tag names the tmux SERVER's host, so a
    session reached over ssh reads as the REMOTE box and a local one as this
    box. It is the SERVER's host, never the route taken, and it survives into
    a STORED entry, whose pid is long dead by the time anything replays it.

    None when there is no trailing tag (an older mux, or a title that merely
    looks like a banner); callers treat that as local. ANCHORED AT THE END so
    the LEADING [LABEL] context prefix (a work banner) is never mistaken for
    it."""
    m = re.search(r"\[([^\[\]]+)\]\s*$", title.strip())
    if not m:
        return None
    return m.group(1).strip() or None


# A terminal's SLOT: what it owns a remembered place as. Keyed by the COMMAND
# the window runs, not by the session it is showing.
#
# The session was the obvious key and the wrong one. A window can show many
# sessions over its life (that is what mux is for), so keying on the current
# one meant switching sessions made the window a stranger with no remembered
# place, and purged the slot it used to own. Exactly the Chrome active-tab
# problem, and the cause of "my terminals came back on the wrong desktop".
#
# The command does not change when you switch what the window displays, so the
# slot survives. It is also the SAME fact that says how to bring the window
# back, so identity and relaunch can no longer disagree with each other.
#
# Known consequence, accepted: two windows running the same command share one
# slot. Within a partition that means two local mux windows, which is not a
# thing anyone runs.
TERM_KEY_RE = re.compile(r"^term:")


def _mux_slot(latch_target):
    return f"term:latch {latch_target}" if latch_target else "term:resume"


class ChromePlugin(WindowPlugin):
    """Chrome / Chromium: a window's identity is its SessionID, read from
    the SNSS session file and joined to the live window by size (see the
    `chrome` module). Transient states (a blank profile picker) are handled
    by the usher/exclude config, not here.

    APP WINDOWS (PWAs: Gmail, Calendar) ARE NOT THE BROWSER'S TO RESTORE.
    Their app-id is `chrome-<id>-<profile>` (`is_app_window_id`), not this
    plugin's, and each is started by its own desktop entry. They live in the
    browser process, so when Chrome exits they close with it, and a
    restarted Chrome reopens only its browser windows. At a login the
    relaunch starts them; mid-session, for another account, its roster
    keeps them owed across the restart and the owner asks it to reopen them
    (`roster_carry`)."""
    name = "chrome"

    def owns(self, v):
        return is_chrome(v["app"])

    def resolve(self, v):
        """`chrome:win:<SessionID>`, or why not.

        TWO DISTINCT NO-ANSWERS, which doctor used to hardcode. A window Chrome
        has simply not written to its session file yet is PENDING and resolves
        itself within seconds. An INCOGNITO or GUEST window is NEVER: Chrome
        does not record those anywhere, by design, so no amount of waiting,
        title normalising or tab-set widening will ever join it. Telling them
        apart is the difference between "wait" and "stop asking"."""
        # THE ONE LOOKUP, so the one place the adoption hooks. Lazy and not
        # per verb, which is the sources map's own argument: a list of the
        # verbs that need it is a SELECTOR, and a listed selector silently
        # covers less the moment something is added.
        adopt_snapshot_slots()
        slot = window_slot(v.get("id"))
        if slot:
            return Resolution.ready(slot)
        # PENDING, NOT NEVER, and the reason names BOTH causes because usher
        # cannot tell them apart from one observation: a window Chrome has not
        # got round to writing looks identical to one it will never write.
        # Asserting incognito here would be an overclaim.
        return Resolution.pending(
            "Chrome has not written this window to its session file yet; an "
            "incognito or guest window is never written at all")

    def owns_key(self, ident):
        """Only a `chrome:win:<SessionID>` slot, which is all `resolve`
        answers. A raw TITLE here is the identity fallback that no longer
        exists, and schema 7 purged 265 of them on one box."""
        return is_chrome_slot(ident)

    def wind_down(self, live):
        """SIGTERM the BROWSER process. Measured on Chrome 154: it exits in
        about a second and records profile.exit_type = "SessionEnded".

        That is the whole point. Killed mid-flight, which is what a bare
        `systemctl reboot` does, since it tears the session down with the
        compositor still needed: the profile keeps exit_type = "Crashed",
        and every subsequent login opens with a "Chrome didn't shut down
        correctly" prompt instead of the windows."""
        # ONLY WHAT WAS ACTUALLY SIGNALLED IS RETURNED, because the caller
        # WAITS on this list and a pid we could not signal would be waited
        # for and then read as having exited. `browser_pids` already narrows
        # to this user, so a refusal here means something moved under us:
        # that is worth a line, not a silent drop.
        asked, refused = [], []
        for p in browser_pids():
            try:
                os.kill(p, signal.SIGTERM)
                asked.append(p)
            except OSError as e:
                refused.append((p, e.strerror))
        for p, why in refused:
            logline(f"wind-down could not signal browser {p} ({why}), so it "
                    f"is left running and NOT waited for")
        return asked

    def relaunch_missing(self, saved, live):
        """Start each browser whose windows the last session had, when none
        of ITS windows is up now. Chrome restores its OWN windows, but only
        once something starts it, so on a login where nothing did, usher was
        leaving the largest part of the desk shut. It starts the browser and
        nothing more: which windows come back stays Chrome's business.

        ONE BROWSER AT A TIME (chrome.BROWSERS): a Chromium window starts
        Chromium and nothing else, and a live Chromium says nothing about
        Google Chrome.

        Google Chrome is started PER PROFILE, naming each one. A bare
        `google-chrome` on a box with several profiles and no `Default`
        opens the profile PICKER and waits for a human, restoring nothing
        at all, so the one thing usher had to get right about starting it
        was which profile to start."""
        # PER USER ON BOTH SIDES, because another account running its own
        # browser on this display answers neither question for us: its saved
        # window is not ours to restore, and its LIVE browser is not evidence
        # that ours is up. Without the second test a personal Chrome would
        # simply not come back on any login where the work one was already
        # running, which is the quiet direction.
        up = {pview(v)["app"].lower() for v in our_views(live)}
        started = set()
        for name, exes, profiled in BROWSERS:
            rows = [w for w in saved if w.get("owner") is None
                    and (w.get("app_id") or "").lower() == name]
            if not rows or name in up:
                continue
            exe = next((shutil.which(c) for c in exes if shutil.which(c)),
                       None)
            if not exe:
                continue
            profs = chrome_profiles_for(rows) if profiled else [None]
            if _start_browser(exe, profs):
                # THE APP-IDS AS THE SAVED ROWS SPELL THEM, not a literal:
                # XWayland reports `Google-chrome` where native Wayland
                # reports `google-chrome` and BOTH are in a real store, so
                # returning one spelling would leave the registry default
                # free to start the browser a second time under the other.
                started |= {w.get("app_id") for w in rows}
        if started:
            # WHEN, so an app window started after this waits for the
            # browser instead of racing it (chrome.after_browser).
            global _BROWSER_LAUNCHED_AT
            _BROWSER_LAUNCHED_AT = time.time()
        return started


def _start_browser(exe, profs):
    """Start `exe` once per profile in `profs` (None: no profile named).
    Returns how many were started."""
    n = 0
    for prof in profs:
        if n:
            # STAGGER. Chrome is a singleton per user-data-dir: the first
            # invocation becomes the browser process and later ones hand
            # their request to it over a socket that does not exist yet.
            # Firing both in the same second is a race, and the loser does
            # not restore its session. Observed on manifold, where two
            # profiles were launched in the same second and only one came
            # back with its windows.
            time.sleep(CHROME_STAGGER)
        argv = ([exe] + CHROME_FLAGS
                + ([f"--profile-directory={prof}"] if prof else []))
        _announce("launch  " + " ".join([os.path.basename(exe)] + argv[1:]))
        app_spawn(argv, _SPAWN_WATCH)
        n += 1
    return n


class MuxPlugin(WindowPlugin):
    """mux-attached kitty terminals: a kitty window wearing a mux
    `session:window` banner (is_mux_term). Identity is the mux SESSION plus the
    HOST it lives on (`mux@<host>:<session>`), both parsed from the title: the
    session is the durable unit `mux go` names, and the host is the trailing tag
    mux stamps (see mux_host_of). NOT the full title, which churns as you switch
    windows within a session and carries padding.

    Claims a REMOTE session (one whose host is not this box) as readily as a
    local one: it is the same kind of window doing the same job, wants the same
    slot back, and differs only in how it respawns: `mux go` here, the same
    through `ssh` there. Respawn is the sole mux-BINARY touchpoint, best-effort
    so it no-ops without mux (the soft dep)."""
    name = "mux"

    def owns(self, v):
        return is_mux_term(v["app"], v["title"])

    def resolve(self, v):
        """The SLOT, from the command this window runs. See TERM_KEY_RE.

        ALWAYS READY, and that is not an oversight: ownership here already
        requires the banner (is_mux_term) or a mux command in the tree, so by
        the time this is asked the window HAS a command, and the absence of a
        latch is itself the answer (a local mux, replayed as `mux resume`).

        A STORED entry (pid < 0) cannot be asked, but does not need to be: the
        slot was resolved at capture and recorded in the snapshot's `key`."""
        return Resolution.ready(_mux_slot(_term_latch_target(v.get("pid", -1))))

    def owns_key(self, ident):
        """A terminal slot, which is what `_mux_slot` builds. BUT it shares
        the kitty app-id with KittyPlugin, so this says nothing about a
        `kitty:<cwd>` key: ownership here is TITLE-based while the key is
        COMMAND-based, so one window flips between the two plugins depending
        on whether mux is attached when it is captured, and both key shapes
        are legitimately reachable for the same app."""
        return bool(TERM_KEY_RE.match(ident or "")) or (
            ident or "").startswith("kitty:")

    def relaunch_command(self, v):
        """A latch if one is running here, otherwise nothing, which the
        relaunch reads as `mux resume`. See MUX_RESUME for why that default is
        right rather than merely convenient."""
        t = _term_latch_target(v.get("pid", -1))
        return f"{shlex.quote(MUX_BIN)} latch {shlex.quote(t)}" if t else None

    def relaunch_missing(self, saved, live):
        return mux_relaunch_missing(saved, live)


class KittyPlugin(WindowPlugin):
    """Non-mux kitty terminals: a shell or a program (e.g. Claude Code) in a
    working dir. Claims any kitty window mux did not (registry order). Identity
    is the shell's CWD from /proc (`kitty:<cwd>`), so the window keeps its place
    across restarts regardless of the volatile title, plus the foreground
    command when it is one the user allowlisted (see REPLAY_FILE). Respawns a
    missing one in that cwd, running that command only if it is STILL listed,
    and otherwise as a plain shell; an unlisted captured command is never
    re-run.

    A SHELL AT $HOME USED TO BE A SCRATCH TERMINAL, excluded end to end: never
    captured, never placed, never brought back. That was the same kind of
    exception as chrome's retired `^New Tab$` rule and it is retired for the
    same two reasons. Place-vs-settled means a terminal opened during
    normal use is left exactly where it opens, so the whack-a-mole the rule
    was written against cannot happen; and when USHER is the one spawning the
    window at session start, it can put it where it belongs. The goal is every
    window you left open coming back at the right size in the right place, and
    an exception is a window usher gives up on."""
    name = "kitty"

    def owns(self, v):
        return v["app"] == "kitty"

    # NO transient HOOK, deliberately. Retiring the scratch exception left it
    # with nothing genuine to report. What it was reduced to, "I cannot read
    # the cwd", is a DIFFERENT QUESTION that already has an owner.
    #
    # `transient` means "never remember this window". `unidentified` means "I
    # cannot say WHICH window this is, ask again". Conflating them cost real
    # behaviour: a kitty window cannot be identified for its first 0.25s (the
    # shell is not in /proc yet), so it reported transient, and _place_view
    # tests transient BEFORE it tests identity and returns there. Every non-mux
    # terminal was therefore dropped in the one 0.15s window it gets, and only
    # landed if _recheck_all happened along. Measured on manifestor: mapped at
    # 19:28:48, placed at 19:29:12, by an unrelated Chrome session-file write.

    def resolve(self, v):
        """`kitty:<cwd>`, or PENDING while usher cannot yet say WHICH window
        this is.

        PENDING WHILE A MUX COMMAND IS IN FLIGHT, and answering a cwd key
        there is how a terminal loses its size. A relaunched mux terminal MAPS
        BEFORE mux attaches (a latch has to ssh first), so its title is `ksh`
        with no colon and `is_mux_term` is False: claim it and the placer
        matches the bare-kitty slot, RESIZES the window to it, and the capture
        loop learns that size back into `term:latch <host>`. Self-worsening,
        because the next relaunch then ASKS for the shrunken size.

        Declining only ever DEFERS, which is the conservative direction:
        `unidentified` keeps learning and placing off the window,
        grace-from-recognition re-graces it the instant mux paints its banner,
        and MuxPlugin claims it with the right key. Widening MuxPlugin's claim
        to the process tree was the alternative and is worse, since it could
        STEAL a genuine bare-kitty window.

        NOT a `transient` hook: "I cannot tell yet" and "never remember this
        window" are different questions with the same boolean."""
        if not v["pid"] or v["pid"] < 0:
            return Resolution.never(
                "a stored entry's pid is long dead, so its cwd can never be "
                "read; replay uses the key recorded at capture instead")
        if _term_mux_pending(v["pid"]):
            # A LATCH NAMES ITS SLOT BEFORE IT CONNECTS: `mux-latch <target>`
            # is in this window's tree from the moment it starts, and that
            # target is exactly what MuxPlugin keys on once the banner
            # arrives (_mux_slot(_term_latch_target)), so this is the same
            # answer, earlier, rather than a guess. Waiting for the banner
            # instead left a latch to an UNREACHABLE host unplaced for as
            # long as it could not connect (dragonfly 2026-12-07, docked off
            # the home network: both latch windows sat stacked at the
            # cascade). A wrapped `mux resume` names no target and attaches
            # locally within a second, so it still waits.
            target = _term_latch_target(v["pid"])
            if target:
                return Resolution.ready(_mux_slot(target))
            return Resolution.pending(
                "a mux command is still starting in this window, so its real "
                "identity is a terminal slot, not this cwd")
        cwd = _term_cwd(v["pid"])
        if cwd:
            # THE FOREGROUND COMMAND IS PART OF WHICH WINDOW THIS IS, but only
            # an ALLOWLISTED one: `top` in $HOME is not the idle shell beside
            # it, while `vim foo` is a moment in a shell's life and must not
            # re-key it.
            line = replay_line(
                foreground_argv(_term_shell(v["pid"])))
            return Resolution.ready(kitty_key(cwd, line))
        return Resolution.pending(
            "the shell's cwd is not readable yet (a kitty needs ~0.25s)")

    def owns_key(self, ident):
        """`kitty:<cwd>`, or a terminal slot. BOTH, for the reason MuxPlugin
        gives: these two share an app-id and a window moves between them as
        mux attaches and detaches, so either key shape is reachable for a
        kitty and a plugin that claimed only its own would report the other's
        working slots as litter."""
        return (ident or "").startswith("kitty:") or bool(
            TERM_KEY_RE.match(ident or ""))

    def relaunch_missing(self, saved, live):
        return kitty_relaunch_missing(saved, live)


_APP_NAMES = {"at": 0.0, "map": {}}
APP_NAME_TTL = 60.0


def app_display_name(app):
    """The `Name=` an app's own desktop entry gives it, or "". Cached.

    THE REGISTRY IS THE AUTHORITY ON WHAT AN APP CALLS ITSELF, so this is not
    a second copy of that fact. It is read through a TTL because `resolution`
    runs per window per capture and `desktop_entries` parses 189 files here:
    re-reading it there is the measurable pause this report already records
    for the relaunch section.

    CASE-INSENSITIVE, which `desktop_launch_for` already is for the reason
    this file records twice: XWayland reports `Google-chrome` where native
    Wayland reports `google-chrome` and both are in a real store, and the
    entry FILENAMES are lowercased on the way in. An exact lookup answered
    "" for `org.gnome.Loupe` against the key `org.gnome.loupe`, so the one
    arm this exists to serve silently never fired."""
    now = time.time()
    if now - _APP_NAMES["at"] > APP_NAME_TTL:
        try:
            _APP_NAMES["map"] = {k.lower(): (v.get("name") or "")
                                 for k, v in desktop_entries().items()}
        except Exception:                                  # noqa: BLE001
            _APP_NAMES["map"] = {}
        _APP_NAMES["at"] = now
    return _APP_NAMES["map"].get((app or "").lower(), "")


class LoupePlugin(WindowPlugin):
    """GNOME's image viewer: one window per picture, keyed on the picture.

    WHY A PLUGIN AT ALL, since the identity it answers IS the title. A plugin
    CHOOSING the title and the engine GUESSING it are different things, and
    the difference is that a plugin is the AUTHORITY: it can say `owns_key`
    so the orphan detector works for its entries, and it can say PENDING and
    NEVER, which a blind title fallback cannot express at all.

    AND /proc CANNOT ANSWER, measured rather than assumed, in a nested
    compositor with three Loupe windows open:

        3 mapped toplevels, ONE pid        a GApplication, DBusActivatable,
                                           so the second invocation hands off
                                           over D-Bus. chrome's shape.
        argv  `loupe`                      the FIRST invocation's, which here
                                           had no file at all
        open fds  no image files           it reads a picture and closes it;
                                           the fds are logs and dmabufs
        cwd  /                             and no GIO_LAUNCHED_DESKTOP_FILE

    So there is no per-window handle in /proc and not even a SET of paths to
    join a basename against, which is what killed the obvious design (the
    chrome title -> SessionID bootstrap, applied to basename -> path). The
    title is the whole of what exists.

    THE EMPTY VIEWER IS WHAT MAKES THIS WORTH DOING. A Loupe window with no
    picture titles itself with the app's own display name (measured:
    `Image Viewer`, which is `Name=` in its desktop entry), so a blind title
    fallback mints a slot for "the empty viewer" and every later empty window
    is dragged onto it. That is the transient-title class schema 7 purged.
    Here it is NEVER, with a reason.

    IT IS PLACED AND NOT STARTED, deliberately. The title is a BASENAME, not
    a path, so this plugin could not name the file even if it wanted to, and
    the standing invariant is that THE ONLY COMMAND usher EVER RUNS IS AN
    `Exec=` OUT OF A DESKTOP FILE IT READ: `loupe.desktop`'s `%U` is stripped
    for exactly the reason that reopening a document may reopen one that is
    gone. So no `relaunch_command` and no `relaunch_missing`: open the
    picture again and it goes back where you had it.

    WHAT THIS REPLACES is an EXCLUSION. `usher/exclude` carries
    `org.gnome.Loupe :: ^.*$`, whose own comment says "no plugin claims it,
    so there is no better handle to key on". There is now, so the rule can
    go, and a window usher gave up on is remembered instead."""
    name = "loupe"
    APP = "org.gnome.Loupe"

    def owns(self, v):
        return v["app"] == self.APP

    def resolve(self, v):
        t = (v["title"] or "").strip()
        if not t:
            return Resolution.pending(
                "the viewer has not said which picture it is showing yet")
        # THE APP'S OWN `Name=`, asked of the registry rather than hardcoded,
        # which also makes a localised desktop work: a French entry titles
        # its empty window in French and the comparison still holds. With no
        # entry at all the name is "" and nothing matches it, so the window
        # keys on its title, which is the blind fallback's answer and no
        # worse: a clean degradation rather than a second mechanism.
        if t == app_display_name(self.APP):
            return Resolution.never(
                "no picture is open, so there is nothing to key this window"
                " on: its title is just the app's own name")
        return Resolution.ready(f"loupe:{t}")

    def owns_key(self, ident):
        return (ident or "").startswith("loupe:")


# --- knowledge base: identity -> latest placement -------------------------
# The daemon matches against this, not raw snapshots. Each capture upserts
# every window's (app_id, title) with its newest placement, so it is a
# superset across time (remembers closed windows) but deduplicated with
# recency (the latest observation wins). Entries unseen for TTL age out; no
# LRU is needed, the TTL bounds the store (see learn() for the grouping).
KNOWLEDGE_TTL = 30 * 86400

# How long a gap since a store was last written means THE DESK WAS AWAY,
# rather than that the daemon restarted. See forgive_dormancy, which shifts a
# store forward by such a gap so a desk's memory ages only while the desk is
# in USE. Small on purpose and NOT a policy knob: its only job is to stop a
# trivial gap rewriting every entry, and a respawn is seconds.
DORMANT_FLOOR = 300

# Apps a plugin claims (is_owned) legitimately SHARE one app_id, and a momentary
# drop to a single window must NOT collapse them to an app_id-only key (which
# would prune the whole title-keyed set), so they always key by identity. This
# was the hardcoded FORCE_TITLE_APPS set (google-chrome/chromium/kitty); it is
# now plugin-driven, so a user plugin's app gets the same protection for free.
# Distinct --app Chrome ids (chrome-mail.google.com__-Default, ...) are NOT
# owned: they are genuinely unique per app and stay title-independent.
def kkey(app_id, title):
    return f"{app_id}\x00{title}"


# A SECOND NUL, which is the only separator that cannot collide. N windows
# sharing one identity need N entries, and the store is a dict, so the second
# write overwrote the first and N-1 windows had nowhere to go. The suffix
# makes them coexist.
#
# WHY NOT A READABLE SEPARATOR: `#` or `:` can appear in a window TITLE, and a
# title-keyed window colliding with another window's indexed slot is the
# place-it-on-somebody-else's-rect class this package has bled over. A NUL
# cannot reach a key from a title (the compositor does not deliver one, and
# every reader here uses the BOUNDED split form, measured: 13 product sites,
# 0 unbounded). So the shape is `app NUL ident NUL n`, and `n` is never 0: the
# FIRST window keeps exactly the key it has today, which is what makes this
# additive with no migration and no existing entry touched.
SLOT_SEP = "\x00"


def slot_key(app, ident, n=0):
    """The nth store key for this identity. n=0 is the key it has today."""
    base = kkey(app, ident)
    return base if not n else f"{base}{SLOT_SEP}{n}"


def slot_base(k):
    """`k` with any slot index stripped: the key its first window holds.

    THE GUARD IS THAT THE HEAD STILL CARRIES A NUL, which is what stops this
    eating the app separator: a window titled `42` has the key `app NUL 42`,
    whose tail is all digits, and stripping it would answer the bare app-id,
    i.e. the app_id-only key that matches every window of that app."""
    head, sep, tail = k.rpartition(SLOT_SEP)
    if sep and tail.isdigit() and SLOT_SEP in head:
        return head
    return k


def slot_keys(kb, app, ident, source=""):
    """Every key in `kb` this window may match, most specific first.

    `match_keys` IS STILL THE RULE and this does not restate it: the base
    keys come from there, in its order, and only the INDEXED SIBLINGS of the
    per-window key are added. A sibling is enumerated from the STORE rather
    than generated, so this cannot invent a key nothing wrote.

    PURE, and the one definition the placer, the learn gate and the report
    all read, because three sites choosing a window's key independently is
    how every silent failure in this package has started."""
    offered = match_keys(app, ident, source)
    out = [k for k in offered if kb.get(k)]
    # AND THE SIBLINGS ARE SIBLINGS OF A KEY THIS WINDOW MAY MATCH, which is
    # the gate this very function first walked past: it added the siblings of
    # `kkey(app, ident)` unconditionally, so a foreign window whose identity
    # `source_ident` REFUSES was offered the indexed siblings of it anyway.
    # That is the shape every silent failure here has: a gate scoped to one
    # category (the base keys) met by something outside it. A planted
    # fixture is what said so.
    base = kkey(app, ident)
    if base not in offered:
        return out
    pre = base + SLOT_SEP
    sibs = sorted((k for k in kb
                   if k.startswith(pre) and k[len(pre):].isdigit()),
                  key=lambda k: int(k[len(pre):]))
    # THE SIBLINGS GO RIGHT AFTER THEIR BASE, not at the end: after it, a
    # LESS specific key (another account's source-alone fallback) is tried
    # before the window's own family. Measured on dragonfly 2026-11-12: the
    # second of two enclave shells took the stale `kitty NUL titan` slot,
    # left over from a cascade, instead of its own family's slot 1.
    # ...whether or not the base itself is still stored (a family whose
    # base was forgotten keeps its siblings in the same place).
    res = []
    for k in offered:
        if kb.get(k) and k not in res:
            res.append(k)
        if k == base:
            res.extend(s for s in sibs if s not in res)
    return res


def slot_order(windows):
    """The windows in a STABLE per-window order, for assigning slot keys.

    BY VIEW ID, which is the only handle stable for a window's whole life.
    The compositor's view list order is not promised, so iterating it as
    given would reshuffle which window owns which entry on every capture: the
    rects would be right and the labels would churn a hundred times an hour.

    A ROW WITH NO ID SORTS LAST and keeps its relative order (`sorted` is
    stable), which is a replayed snapshot written before that field existed.
    """
    return sorted(windows,
                  key=lambda w: (w.get("id") is None, w.get("id") or 0))


def next_slot_key(app, ident, used):
    """The first key for this identity that `used` does not already hold.

    THE WRITER'S ASSIGNMENT, and it is deliberately an assignment rather than
    an identity: nothing distinguishes two shells in one directory, so there
    is nothing to track. What this buys is MULTIPLICITY, and the layout is a
    fixed point under it: N windows are written to N keys bijectively, so the
    SET of remembered rects is unchanged however the labels permute. Which
    window lands in which rect at the next login is arbitrary, which is the
    honest trade for windows that are interchangeable and the reason a window
    you think of as a ROLE wants its own app-id instead (see collision_fix).

    CALLERS MUST ITERATE IN A STABLE ORDER or the entries reshuffle on every
    capture; both writers sort by VIEW ID, the only per-window handle stable
    for a window's life."""
    n = 0
    while True:
        k = slot_key(app, ident, n)
        if k not in used:
            return k
        n += 1


def held_slot(keys, app, ident):
    """Of the keys the placer's ledger says this window HOLDS, the one its
    identity may write: (key, key-title), or (None, None). PURE.

    A KEY IN ITS OWN FAMILY, and nothing else: a window is never placed into
    another identity's slot."""
    base = kkey(app, ident)
    for k in sorted(keys):
        if slot_base(k) == base:
            return k, ident
    return None, None


def matched_key(kb, app, ident, src=""):
    """The store key this window matches, or the fallback it would take. PURE.

    ONE DEFINITION, because three places were choosing it independently (the
    placer's slot ledger, doctor's collision count, and now the learn gate)
    and this package's silent failures all start with two sites disagreeing
    about what a window's key is.

    IT IGNORES SLOT INDICES, deliberately: this answers "which identity is
    this window's", and the index is an assignment rather than part of the
    identity. Anything asking WHICH OF the slots for that identity is free
    wants `free_slot`, which is ledger-aware and is the only thing that can
    answer it.
    """
    ks = match_keys(app, ident, src)
    return next((k for k in ks if kb.get(k)), ks[-1])


SIZE_MATCH = 3   # px either way. Chrome restores a window's size EXACTLY
#                  (measured: six windows to the pixel); kitty rounds to
#                  whole cells and is deliberately NOT covered, since a
#                  near-miss there would pair the wrong two terminals.


NUDGE_STEPS = ((-6, 0), (0, -6), (-12, 0), (0, -12), (-6, -6), (-18, 0),
               (0, -18), (-12, -6), (-6, -12), (-24, 0))
# px. SHRINK ONLY, so a nudged window can never grow off its panel's edge,
# and each step clears SIZE_MATCH from the size it started at. A few pixels
# on a 2500-wide window is invisible; the permutations exist so that four or
# five windows of one size still each find a free one.

NUDGE_MIN = 100  # px a side. A smaller toplevel is no window size names: a
#                  clipboard tool's 1x1 focus surface (wl-copy without
#                  data-control, dragonfly 2026-12-21, 23 at once) was
#                  "nudged" to -5x1, which wayfire took and pixman logged as
#                  an invalid rectangle. No step may shrink a side below it.


def _sized(v):
    """(app, (w, h)) for a toplevel whose size can tell it apart, else
    None. PURE. Not a dialog, an app-id of its own (wayfire reports a
    missing one as the string "nil"), and both sides at least NUDGE_MIN.
    The one gate for size_nudges, nudge_scope and size_apart."""
    if (v.get("parent", -1) or -1) != -1:
        return None
    app = (v.get("app-id") or "").lower()
    if app in ("", "nil"):
        return None
    g = v.get("geometry") or {}
    w, h = g.get("width") or 0, g.get("height") or 0
    if w < NUDGE_MIN or h < NUDGE_MIN:
        return None
    return app, (int(round(w)), int(round(h)))


def size_nudges(views, prev, tried, fixed=()):
    """Make every window's size unique within its app: [(vid, (w, h))] to
    resize. PURE.

    WHY. A window's SIZE is how usher tells apart windows that share an
    identity: Chrome restores each window at its exact size and records it,
    so `claim_by_size` names a window by it, and `free_slot` uses it to
    pick which of a family's slots is this window's. Two windows of one app
    at one size defeat both, and nothing else tells them apart: such a
    window stays unnamed. Measured on dragonfly 2026-11-12: two pairs of work
    Chrome windows at identical sizes, named only because their titles
    happened to differ that login. Nobody notices six pixels; the store
    does.

    `views` are raw compositor views of ONE desk; `prev` is {vid: (w, h)}
    from the last pass, so only a window whose size has HELD across a pass is
    touched (one being dragged or still restoring is not); `tried` is the set
    of (vid, (w, h)) already nudged, so a window is asked once, whether its
    app took the size or refused it, and is never fought.

    THE OLDEST WINDOW KEEPS ITS SIZE (lowest view id), and a window that
    cannot be nudged (fullscreen, tiled, sticky, minimized, or ALREADY
    NUDGED once, or in `fixed`) still claims its size, so the movable one
    gives way. `fixed` is the daemon's: a window it must not resize right
    now (one about to be placed, or one already named while placing).

    A WINDOW WHOSE SIZE HAS NOT HELD TAKES NO PART AT ALL: it neither moves
    nor claims. Chrome opens a new window at the size of the last one, and
    when a still-settling newcomer CLAIMED, the settled window it copied was
    the one nudged: measured on dragonfly 2026-11-14/15, one Gmail window
    walked 2429 -> 2399 in five steps, one per new window. Waiting a pass
    lets the newcomer be the one that moves, and ONE NUDGE PER WINDOW bounds
    whatever is left: no window is ever shrunk twice."""
    groups = {}
    for v in views:
        sz = _sized(v)
        if not sz:
            continue
        app, size = sz
        if prev.get(v.get("id")) != size:
            continue
        movable = not (v.get("fullscreen") or v.get("sticky")
                       or v.get("minimized") or v.get("tiled-edges")
                       or v.get("id") in fixed
                       or any(t[0] == v.get("id") for t in tried))
        groups.setdefault(app, []).append((v.get("id"), size, movable))
    out = []
    for app, ws in groups.items():
        if len(ws) < 2:
            continue
        taken = [s for _v, s, m in ws if not m]
        for vid, size, _m in sorted((w for w in ws if w[2]),
                                    key=lambda w: w[0]):
            cand = clear_size(size, taken)
            if cand and cand != size:
                out.append((vid, cand))
            taken.append(cand or size)
    return out


def nudge_scope(views, ident_of):
    """The view ids whose SIZE must be unique, among windows tied in size
    with another of their app: [vid]. PURE but for `ident_of`, a callable
    giving a view's identity, asked only about windows in a tie (it can be
    a plugin call).

    SIZE IS THE TIE-BREAK FOR WINDOWS AN IDENTITY CANNOT TELL APART, and
    only for them. Chrome's windows are named BY size, in both accounts
    (claim_by_size, and the other account's join to its session file), so
    every Chrome window counts. Any other app's window counts when it
    shares its identity with another live window: `free_slot` then picks
    which of the family's slots is whose by size. A window with an
    identity of its own (a terminal keyed by its own command, a lone
    Signal) gains nothing from a nudge and is never touched."""
    groups = {}
    for v in views:
        sz = _sized(v)
        if sz:
            groups.setdefault(sz[0], []).append((v, sz[1]))
    out = []
    for app, ws in groups.items():
        if len(ws) < 2:
            continue
        tied = [v for i, (v, s) in enumerate(ws)
                if size_clashes(s, [t for j, (_w, t) in enumerate(ws)
                                    if j != i])]
        if not tied:
            continue
        if is_chrome(app):
            out.extend(v.get("id") for v, _s in ws)
            continue
        idents = [ident_of(v) for v, _s in ws]
        out.extend(v.get("id") for (v, _s), i in zip(ws, idents)
                   if idents.count(i) > 1)
    return out


def size_clashes(size, taken):
    """Is `size` within SIZE_MATCH of any size in `taken`? PURE. The one
    test of "these two windows cannot be told apart by size"."""
    return any(abs(size[0] - t[0]) <= SIZE_MATCH
               and abs(size[1] - t[1]) <= SIZE_MATCH for t in taken)


def clear_size(size, taken):
    """`size` itself when it clashes with nothing in `taken`, else the
    first NUDGE_STEPS shrink of it that does, else None. PURE. A step
    that would take a side below NUDGE_MIN is never offered."""
    size = (int(size[0]), int(size[1]))
    if not size_clashes(size, taken):
        return size
    for dw, dh in NUDGE_STEPS:
        cand = (size[0] + dw, size[1] + dh)
        if min(cand) < NUDGE_MIN:
            continue
        if not size_clashes(cand, taken):
            return cand
    return None


def size_apart(size, vid, app, views):
    """The size to give window `vid` of `app` so that no OTHER live window of
    that app shares it: `size` itself when none does, else the first nudge
    step clear of them all (None when no step is). PURE.

    FOR A PLACEMENT FROM A GUESS (a seed). A window placed from the surface
    rule is usually one nobody could name yet, and size is how it gets named:
    another account joins its windows to its session file by exact size, and
    `claim_by_size` does the same for ours. Seeding it at a panel's clamped
    size made it the twin of a window already clamped there (dragonfly
    2026-12-17: a work Chrome window seeded to `calendar` at 2160x1702, the
    size of one already on that panel, stayed unnamed until the settled
    nudge 39s later and the next ask 38s after that). Giving it a size of
    its own as it is placed costs the same six pixels, minutes sooner."""
    others = [sz[1] for sz, w in ((_sized(w), w) for w in views)
              if sz and w.get("id") != vid
              and sz[0] == (app or "").lower()]
    return clear_size(size, others)


SIBLING_SPAN = 600  # s: how far behind its family's newest slot a sibling
#                     may be and still answer to a size. A reboot is
#                     minutes; a slot an hour behind belongs to a window
#                     that was closed.


def size_matches(e, size, tol=SIZE_MATCH):
    """Does slot `e` remember this window's size? PURE."""
    try:
        return (abs(float(e["size"][0]) - float(size[0])) <= tol
                and abs(float(e["size"][1]) - float(size[1])) <= tol)
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def free_slot(kb, held, app, ident, src, vid, live, size=None,
              rivals=()):
    """The slot this window may take: (key, entry).

    `(None, None)` when the identity is not remembered at all, and the LAST
    candidate when every slot for it is owned by another live window, so the
    caller's own `live_holder` answers "held" against a real key.

    IT RETURNS NO HOLDER STATE, deliberately: the caller asks `live_holder`
    anyway (it needs the holder itself for the stale release), and returning
    the state as well would be the same fact computed twice, which is the
    shape every silent failure here starts as.

    THE REFUSAL IS NOW THE HONEST CONDITION. One entry per identity meant
    "somebody else got here first" was the same answer as "there is only one
    rect for four windows", and the second is what it actually was: four
    shells in one directory, one placed and three left at the cascade. With a
    slot per window the ledger refuses only when they are genuinely all
    taken.

    PURE, so every cell is checkable with no compositor and no ledger, which
    is what the ledger's own rules needed (`live_holder` is pure for the same
    reason and this is its caller)."""
    cands = slot_keys(kb, app, ident, src)
    # A STALE SIBLING GOES LAST, and never answers to a size. A family can
    # hold more slots than it has windows (one closed this morning ages out
    # only on the TTL), and a terminal is spawned at its config's DEFAULT
    # size, which is the size its stale slot was learned at too: measured on
    # dragonfly 2026-11-14, two work shells, three slots, and the size rule
    # sent one to the slot unseen since 10:39 over a fresh one seen at the
    # last capture.
    seen = [kb.get(k, {}).get("last_seen", 0) for k in cands if kb.get(k)]
    floor = max(seen, default=0) - SIBLING_SPAN
    cands = ([k for k in cands if kb.get(k, {}).get("last_seen", 0) >= floor]
             + [k for k in cands if kb.get(k, {}).get("last_seen", 0) < floor])
    recent = {k for k in cands if kb.get(k, {}).get("last_seen", 0) >= floor}
    # A SLOT THIS WINDOW ALREADY HOLDS WINS. The writer assigns by view id and
    # the placer takes the first free one, so the two can land on different
    # keys for the same window; without this a re-place (a dock, an anchor, a
    # verify retry) would shuffle interchangeable windows among their OWN
    # rects. The layout is identical either way, since the rects are a
    # bijection, but a visible shuffle that changes nothing is still worth not
    # doing.
    for k in cands:
        if held.get(k) == vid:
            return k, kb[k]
    # THE SLOT THAT REMEMBERS THIS WINDOW'S SIZE, when exactly one free one
    # does. The writer assigns shared slots by view id and the placer took
    # the first free one, which is harmless only while the windows are
    # interchangeable; Chrome restores each window at its remembered size
    # before anything moves it, so the size says which rect is this
    # window's. AMBIGUITY FALLS BACK to the order below, which is the old
    # behaviour, so windows of one size are unaffected.
    if size:
        fit = [k for k in cands
               if kb.get(k) and size_matches(kb[k], size)
               and k in recent
               and live_holder(held.get(k), vid, live) != "held"]
        if len(fit) == 1:
            return fit[0], kb[fit[0]]
    # AND NOT A SLOT ANOTHER LIVE WINDOW'S SIZE CLAIMS, when there is a free
    # one that is nobody's: `rivals` are the sizes of the other live windows
    # sharing this identity, and taking the rect one of them will match
    # leaves THAT window at the cascade, which is what happened above.
    free = [k for k in cands
            if live_holder(held.get(k), vid, live) != "held"]
    unclaimed = [k for k in free
                 if not any(size_matches(kb[k], r) for r in rivals)]
    if unclaimed or free:
        k = (unclaimed or free)[0]
        return k, kb[k]
    return (cands[-1], kb[cands[-1]]) if cands else (None, None)




def slot_hints(kb, me, peers):
    """free_slot's size and rivals for window `me`. PURE.

    `me` and each of `peers` are (vid, app, src, ident, size). ONE
    DEFINITION for the placer and the learner's hold gate, which both ask
    `free_slot` and must get the same slot for the same window, or the gate
    holds a window out of the capture that the placer is about to seat."""
    vid, app, src, ident, size = me
    same = [p for p in peers if p[0] != vid and p[1] == app and p[2] == src]
    rivals = [p[4] for p in same if p[3] == ident and p[4]]
    return {"size": size, "rivals": rivals}


def slot_squatters(kb, held, app, ident, src, vid, views, outs, panels=None,
                   idents=None):
    """{slot key: view id} for slots another live window ALREADY SITS ON.

    **THE HOLDER OF A SLOT IS THE WINDOW AT ITS RECT, not whichever window the
    placer reached first.** Measured on dragonfly's first undock: the laptop
    desk had ONE slot for `kitty:/home/jello` and a kitty that had been on the
    laptop panel all along was already sitting on it. The sweep reached a
    different kitty (from an external) first, made it the holder, and placed
    it exactly on top of the occupant. Two windows stacked, and the capture
    loop then learned the stack into the docked desk's store.

    Only an UNHELD slot is claimed, and only for a window of the same app
    that has genuinely landed there (`placement_landed`: output, workspace
    and position, never the size). PURE, so the cells are checkable with no
    compositor.

    AND ONLY BY A WINDOW OF THE SAME IDENTITY, when `idents` ({view id:
    identity}) says what the others are. One identity's slots are
    interchangeable among ITS windows and nobody else's: measured on
    dragonfly 2026-11-13, five of another account's Chrome windows sat on
    one cascade rect, each with its OWN per-window identity, and each was
    counted as the holder of the others' slots, so all were refused."""
    out = {}
    # ONE WINDOW CLAIMS AT MOST ONE SLOT, and not at all if it already holds
    # one. A store that once learned a stack holds slots with the same (or
    # nearly the same) rect, and a window sitting on that rect "landed" on
    # every one of them: it claimed all, the slots stayed taken, and the
    # windows that really needed them were refused (measured on dragonfly's
    # first reboot after the stack: two of four shells left at the cascade
    # with two free slots in the store).
    spent = {v for v in held.values() if v is not None}
    for k in slot_keys(kb, app, ident, src):
        if held.get(k) is not None:
            continue
        e = kb[k]
        o = entry_output(e, outs, panels)
        for w in views:
            wid = w.get("id")
            if wid == vid or wid in spent or (w.get("app-id") or "") != app:
                continue
            if idents is not None and idents.get(wid) != ident:
                continue
            if placement_landed(w, e, o):
                out[k] = wid
                spent.add(wid)
                break
    return out


def human_age(seconds):
    """A duration for a human, in the unit it is actually in. PURE.

    THE UNITS ARE THE POINT, measured rather than chosen: the dormancy line
    printed `0.0 day(s)` for a 310-second gap, which cannot express anything
    under 72 minutes, so a reader could not tell five minutes from three
    hours. One definition, because a second copy of a wording is how the two
    come to disagree, and this is now wanted by the dormancy line and by a
    roster's age."""
    return (f"{seconds / 86400:.1f} day(s)" if seconds >= 86400
            else f"{seconds / 3600:.1f} hour(s)" if seconds >= 3600
            else f"{seconds / 60:.0f} minute(s)" if seconds >= 90
            else f"{seconds:.0f} second(s)")


def forgive_dormancy(kb, now, floor=DORMANT_FLOOR):
    """A desk's memory must not AGE while the desk is ASLEEP. Shift every
    entry forward by the gap since this store was last written, and return
    the gap applied (0.0 when nothing moved). PURE apart from the clock.

    **THE BUG THIS CLOSES: A DESK YOU HAVE NOT VISITED IN A MONTH LOST ITS
    MEMORY ON THE FIRST VISIT BACK, AFTER PLACING FROM IT ONCE.** `prune_kb`'s
    cutoff is wall-clock and fires in the LEARN path, never on load, so the
    order was: the desk returns, the sweep places every window from the slots
    the store still has, and then the first capture drops every entry older
    than the TTL, which is every window you did not happen to open in that
    minute. A correct restore followed by a silent loss, which is this
    package's "restore works, mostly" shape.

    MEASURED on manifestor: five dormant stores, 25 entries, ages 51 to 74
    days, and a prune today leaves ZERO in every one. With this, zero are
    dropped and the live store is byte-identical.

    THREE STATELESS CUTOFF RULES WERE SIMULATED FIRST AND ALL FAIL, which is
    why this shifts the DATA rather than moving the cutoff:

        min(now, newest)              collapses: `newest` becomes now the
                                      moment one window is refreshed
        newest EXCLUDING this pass    never prunes ANYTHING, ever: the newest
                                      stale entry always sits inside its own
                                      cutoff
        skip if it would EMPTY the    never fires in the real case, because
        store                         the window you just opened is a fresh
                                      entry

    AND RELATIVE STALENESS SURVIVES EXACTLY, which is the property the three
    above lack and the reason this is safe. Every entry moves by the SAME
    gap, so an entry that was already stale when the desk went dormant is
    still stale afterwards: simulated over three ages, the entry 40 days
    behind the desk's last use is still pruned while the other two live. Only
    the DORMANCY is forgiven, never staleness earned while the desk was in
    use.

    SO IT IS THE "unseen for the TTL OF THIS DESK'S USE" RULE, which this
    package recorded as needing per-profile usage state. It needs none: after
    the shift an entry's age is its age AT THE DESK'S LAST USE, and it then
    grows only while the session runs. The use clock is `last_seen` itself.

    SELF-LIMITING, so a worker respawn cannot forgive anything twice: the
    first load moves the gap, after which `newest` IS now and every later
    load computes ~0. Simulated over four loads: 60 days, then 0, 0, 0.

    THE FLOOR IS NOT A POLICY KNOB, and is small on purpose. Its only job is
    to stop a trivial gap rewriting every entry in the store: a respawn is
    seconds. Anything above it is time this desk could not have been seen in,
    whatever the cause, so forgiving all of it is the point rather than a
    concession."""
    seen = [e.get("last_seen") for e in kb.values()
            if isinstance(e, dict) and e.get("last_seen")]
    if not seen:
        return 0.0
    gap = now - max(seen)
    if gap <= floor:
        return 0.0
    for e in kb.values():
        if isinstance(e, dict) and e.get("last_seen"):
            e["last_seen"] += gap
    return gap


def dormancy_rescued(kb, now, gap, ttl=KNOWLEDGE_TTL):
    """How many entries the dormancy shift just saved from the TTL. PURE.

    **A LINE THAT REPORTS A FORGIVENESS MUST REPORT WHAT IT SAVED**, and the
    first version reported `len(kb)`, the store SIZE, dressed as a rescue
    count. Measured on manifestor: NINE lines in one day, four of them from
    the real daemon and three inside one second, every one reading
    `away 0.0 day(s), so 1 entr(ies) are not aged for it` over a store where
    nothing was within the TTL's reach. A quiet desk's newest entry goes
    stale between captures, so the gap clears the floor routinely and the
    shift is both real and inconsequential.

    SO THE CONDITION IS THE VALUE: an entry counts only if it sat OUTSIDE the
    cutoff before the shift and INSIDE it after. That makes the line rare and
    always meaningful with no threshold to tune, where raising the floor would
    have traded one arbitrary number for another and silenced the real case
    along with the noise.

    AND AN ENTRY STILL STALE AFTERWARDS IS NOT COUNTED, which is the other
    half of forgive_dormancy's own promise: only the dormancy is forgiven,
    never staleness earned while the desk was in use.

    NO ZERO-GAP GUARD, deliberately: the comparison below already answers 0
    for any gap at or below zero, since `age <= ttl < age + gap` cannot hold,
    so a guard here would be code no plant could catch. The CALLER skips the
    walk when there is no gap, which is where the saving actually lives."""
    n = 0
    for e in kb.values():
        if not isinstance(e, dict) or not e.get("last_seen"):
            continue
        age = now - e["last_seen"]
        if age <= ttl < age + gap:
            n += 1
    return n


def unmatchable_entries(kb, plugins_=None):
    """Entries no window can EVER match, as (key, why). PURE given the
    registry.

    AN ORPHAN HAS ONE DECIDABLE DEFINITION and this is it: a key `match_keys`
    can never return. That replaces a hand-written list of shapes somebody
    noticed, which is what the orphan watch outside this repo had to be, and
    it is derived from the matcher and the plugins rather than maintained
    beside them. `stale_chrome_titles` was this idea for ONE app and is
    retired rather than wrapped.

    WHY THAT IS THE RIGHT DEFINITION rather than "an entry whose window is
    gone": a store that remembers closed windows is the whole point, and a
    purge keyed on absence is the shape that eventually deletes something
    present, which this package has recorded twice. Unmatchability is
    decidable from the KEY alone, with no reference to what is on screen, and
    that is exactly what makes it safe to report.

    EVERY UNCERTAIN ANSWER READS AS MATCHABLE. A plugin that does not
    implement `owns_key` says None, an app no plugin claims keys by TITLE and
    so can match anything, and the app_id-only key is offered to every owner
    window. So this reports only what it can prove, which is the direction
    that matters: naming a working slot as litter invites a human to delete
    memory, where missing one costs an entry the TTL was going to take.

    WHAT IT CAN PROVE, and each row is a class this store has actually held:

        wildcard       no app-id AND no discriminating identity, so every
                       handle-less window would have matched it. The class
                       that is WORSE than litter, since it matches too much
                       rather than nothing.
        no-app-id      an app-id-less entry with a real title. Narrow once,
                       and dead since `resolution` began answering NEVER for
                       a window with no app-id: a title is not a handle, so
                       nothing will ever key one again.
        plugin-shape   an owned app's entry whose identity its own plugin
                       could not have produced. The chrome case is the
                       measured one: 265 went in schema 7, and three more
                       were found a month later by a CONTENT SWEEP of the
                       dry run rather than by any check.
        source-shape   another account's entry whose identity is neither the
                       source name nor `<source>:<digest>`, so `match_keys`'
                       foreign branch offers it nothing.
    """
    reg = plugins() if plugins_ is None else plugins_
    out = []
    for k, e in kb.items():
        # THROUGH `slot_base`: an indexed sibling is the SAME identity as its
        # first window's entry, so asking a plugin about `kitty:/x NUL 2`
        # would have it answer about a key nobody designed, and the foreign
        # branch's `source_ident` would read the index as part of the digest.
        # Both would condemn N-1 of every group as unmatchable.
        app, _, ident = slot_base(k).partition("\0")
        src = e.get("source") or ""
        # NO APP-ID AND NO DISCRIMINATING IDENTITY IS A WILDCARD, and this
        # is the one class that is worse than litter: it matches TOO MUCH
        # rather than nothing, so the next handle-less window is dragged
        # onto it. Both measured instances are this shape, and a first cut
        # here tested `not ident` alone and missed the second:
        #
        #     `\0`        no app, no identity          (d9dbc9f)
        #     `\0titan`   no app, the SOURCE as the    (5c5fdb0)
        #                 identity, which is that
        #                 account's own fallback and
        #                 so discriminates nothing
        #
        # A BLANK APP-ID WITH A REAL TITLE IS A DIFFERENT CLASS AND NOT
        # THIS, which is why the two reasons stay apart: that one matches
        # NOTHING where a wildcard matches too much, so the cost of leaving
        # one differs and a reader deserves to be told which they have.
        # AGAINST `reg` AND NOT `is_owned`, which reads the live registry:
        # this function's whole contract is to be pure given the registry it
        # was handed, and the table below passes its own.
        if not app and not any(p.owns({"app": app, "title": "", "pid": -1})
                               for p in reg):
            out.append((k, "wildcard" if not ident or ident == src
                        else "no-app-id"))
            continue
        if src:
            # THE FOREIGN BRANCH IS EXACTLY `match_keys`', which is why this
            # cannot drift from it: that function offers a foreign window
            # `kkey(app, source)` always and `kkey(app, ident)` only when
            # `source_ident` holds.
            if ident != src and not source_ident(src, ident):
                out.append((k, "source-shape"))
            continue
        if not ident:
            continue             # the app_id-only key, offered to every one
        for p in reg:
            try:
                if not p.owns({"app": app, "title": "", "pid": -1}):
                    continue
                if p.owns_key(ident) is False:
                    out.append((k, "plugin-shape"))
            except Exception:                                  # noqa: BLE001
                # A BROKEN PLUGIN CANNOT GET AN ENTRY CONDEMNED, the same
                # policy `resolution` applies to one that raises.
                pass
            break
    return sorted(out)


def source_per_window_slots(kb, app, src):
    """How many PER-WINDOW slots the store holds for this source's app. PURE.

    EXISTS SO A REPORT CAN TELL ITS OWN BLINDNESS FROM A REAL COLLISION.
    `_SOURCE_WINDOWS` is module state filled by the refresh, so it belongs to
    the DAEMON's process; a one-shot verb starts empty, every one of that
    source's windows then falls back to the source-alone key, and doctor read
    that as several windows sharing a slot. Measured on manifold 2026-11-04:
    seven of one account's Chrome windows resolved to ONE key in a verb and to
    SEVEN distinct keys once the cache was filled in the same process.

    The store is the evidence a verb CAN see: per-window slots exist only
    because the account reported per-window identities, so a non-zero count
    says those windows are told apart somewhere even though not here. Zero is
    a real collision, which is the terminal case (only chrome-shaped
    identities pass `parse_source_windows`, so a foreign kitty has none).
    """
    if not src:
        return 0
    pre = kkey(app, src + ":")
    return sum(1 for k in kb if k.startswith(pre))


# Bump when the key scheme changes. Schema 2 moved Chrome off per-page-title
# keys onto the normalized active-tab URL; schema 3 moved kitty off per-title
# keys onto mux:<session> / kitty:<cwd>; schema 4 QUALIFIED the mux key with the
# host (mux@<host>:<session>), so a same-named session on two boxes stops
# sharing one slot; schema 5 moved a terminal off the session entirely
# onto its COMMAND (term:...), so switching sessions in a window no
# longer forfeits its place; schema 6 did the same for CHROME, moving it
# off the active-tab URL onto the window's SessionID. The old keys can never
# match again, so the migration drops them once (the store is a rebuildable
# cache).
#
# Schema 7 is the first bump that changes NO key shape. It stopped usher
# LEARNING a window its plugin could not identify, which invalidated exactly
# the chrome entries the old title fallback had written: 265 of 326 stored
# placements on manifestor, 287 of 334 on manifold, none of them matchable by
# anything. See _migrate_store: this one is keyed on the SHAPE of the stored
# key, not on the app, because dropping the app wholesale would take the
# working slots with it.
KB_SCHEMA = "7"
_MIGRATE_APPS = {"kitty"}


def _migrate_wholesale(app):
    """True if a PRE-6 store's entry for this app is unmatchable WHATEVER its
    key: chrome and kitty, whose key shapes both changed before schema 6.

    Which apps a bump invalidates wholesale is not always "all of them":
    schema 5 changed only the terminal key and deliberately spared chrome's
    1045 entries, so this is the pre-6 rule only. From 6 onward the shapes
    are current and only _migrate_store's key-SHAPE rule applies.

    CASE-INSENSITIVELY for chrome, which the set-membership test this replaces
    was not. XWayland reports `Google-chrome` where native Wayland reports
    `google-chrome`, and BOTH are in a real store (measured 2026-09-29: every
    one of this box's six profile stores held capitalised entries that every
    bump since schema 2 had quietly walked past). A migration that misses a
    spelling of the app it is migrating leaves exactly the entries it was
    written to remove."""
    return is_chrome(app) or app in _MIGRATE_APPS


def chrome_tabs_path():
    """The tab record: every Chrome window id this account has seen, with
    a fingerprint of the tabs it last showed. In STATE, so an enclave account
    keeps its own in its own home."""
    return os.path.join(STATE, "chrome-tabs.json")


# A page the browser draws itself (a new tab, settings, an extension's own
# page) says nothing about WHICH window it is in: every window can show one.
CHROME_INTERNAL = ("chrome://", "chrome-untrusted://", "chrome-search://",
                   "chrome-extension://", "devtools://", "about:")


def tab_fingerprint(urls, salt):
    """frozenset of salted digests of the tabs that say which window this
    is. PURE.

    DIGESTS, NOT URLS, because the record is a new copy of every window's
    open tabs kept for a month, and matching only ever compares sets: a
    salted digest compares exactly as a URL does and leaves nothing readable
    on disk. The salt is the record's own, so a digest means nothing outside
    it.

    THE BROWSER'S OWN PAGES ARE LEFT OUT (CHROME_INTERNAL): a window showing
    only a new tab has an EMPTY fingerprint, and an empty one binds nothing,
    rather than matching every other window that showed a new tab."""
    out = set()
    for u in urls or ():
        if u and not u.startswith(CHROME_INTERNAL):
            out.add(hashlib.sha256(
                (salt + "\0" + u).encode("utf-8")).hexdigest()[:16])
    return frozenset(out)


def group_fingerprint(ids, salt):
    """frozenset of salted digests of a window's SAVED TAB GROUP ids. PURE.
    Digests for the same reason as tab_fingerprint, and in their own domain
    (a `group` prefix)."""
    return frozenset(
        hashlib.sha256(("group\0" + salt + "\0" + n).encode("utf-8"))
        .hexdigest()[:16] for n in ids or () if n)


def load_chrome_tabs(path=None):
    """{"salt": str, "windows": {id (str): entry}}. An entry is {"tabs":
    [digest, ...], "seen": t, "profile": p, "file": session file name,
    "open": bool, "final": bool, "bound": new id?, "groups": [digest, ...]}.

    A record with no salt is no record: its digests could not be compared
    with anything, so it is read as empty and rebuilt."""
    d = json_object(path or chrome_tabs_path()) or {}
    salt = d.get("salt")
    w = d.get("windows")
    if not isinstance(salt, str) or not salt or not isinstance(w, dict):
        return {"salt": "", "windows": {}}
    return {"salt": salt,
            "windows": {str(k): v for k, v in w.items()
                        if isinstance(v, dict)
                        and isinstance(v.get("tabs"), list)}}


def save_chrome_tabs(rec, path=None):
    """Write the tab record back. Never fatal: a lost write costs one
    restart's bridge, which the older session files usually still cover."""
    try:
        os.makedirs(STATE, exist_ok=True)
        write_json(path or chrome_tabs_path(),
                   json.dumps(rec, sort_keys=True))
    except OSError as e:
        logline(f"chrome tab record write failed: {e}")


def _chrome_generations(hist, tabs, salt, groups=None):
    """{profile: [(file name, mtime, {id: fingerprint}, {id: group
    fingerprint}), ...]}: each profile's session files, OLDEST FIRST, so the
    last is what the windows are now."""
    _groups = chrome_window_group_ids if groups is None else groups
    out = {}
    for prof, files in (hist or {}).items():
        gens = []
        for f in reversed(files):
            try:
                t = os.path.getmtime(f)
            except OSError:
                t = 0.0
            gens.append((os.path.basename(f), t,
                         {w: tab_fingerprint(urls, salt)
                          for w, urls in tabs(f).items()},
                         {w: group_fingerprint(n, salt)
                          for w, n in _groups(f).items()}))
        if gens:
            out[prof] = gens
    return out


def _chain_to(binding_steps, cur):
    """{old: id in `cur`} by following every step's links to its end. PURE.
    A link whose chain does not end in `cur` is left out."""
    nxt = {}
    for o, n in binding_steps:
        nxt.setdefault(o, n)
    out = {}
    for o in nxt:
        seen, n = {o}, nxt[o]
        while n not in cur and n in nxt and n not in seen:
            seen.add(n)
            n = nxt[n]
        if n in cur and n != o:
            out[o] = n
    return out


def _record_read(wins, prof, files):
    """Fold this pass's read of a profile's session files into the record's
    entries, in place. A window present is `open`; one its own file no
    longer holds was CLOSED in that run. A read of a file a newer one has
    superseded is a read of that run's FINAL state, since Chrome does not
    write a file after it rotates, so its windows are marked `final`."""
    newest = files[-1][0]
    for name, t, g, gg in files:
        for w, fp in g.items():
            e = wins.setdefault(str(w), {})
            e.update(tabs=sorted(fp), seen=t, profile=prof, file=name,
                     open=True, groups=sorted(gg.get(w) or ()))
            if name != newest:
                e["final"] = True
        for k, e in wins.items():
            if (e.get("profile") == prof and e.get("file") == name
                    and k.isdigit() and int(k) not in g):
                e["open"] = False


def _record_candidates(wins, prof, names):
    """The record's dead windows that may still be followed: {id: tabs}.

    ONLY A WINDOW OPEN WHEN ITS RUN ENDED. Chrome restores the windows open
    at exit and no others, and never reuses an id within a run, so a window
    closed during its run, or one of the CURRENT run, can never be a later
    window: binding one to a newcomer would hand the newcomer a stranger's
    slot and pin. So an entry qualifies only if its file is gone (a retained
    file speaks for itself), it was read in its run's final state (`final`)
    and it was still open then.

    AND IT SAYS ENOUGH: a fingerprint of one tab is too thin to follow
    across a run boundary the files no longer witness, so the record offers
    only windows with BIND_MIN_RECORD tabs or more, OR a saved tab group,
    whose id is Chrome's own rather than a fingerprint. A one-tab window is
    still followed while both session files are on disk.

    Answers ({id: tabs}, {id: saved group ids}).

    A BOUND ID IS LEFT OUT: it is reached through its link, and offered
    again it would tie with its own successor. (The session files need no
    such test: an id they still hold rebinds to the same successor.)

    AND A RETAINED FILE'S WINDOWS ARE THAT FILE'S TO OFFER: offered here as
    well, they would be put before the OLDEST file and bound backwards in
    time, to an earlier run's window, breaking the chain they belong to."""
    ok = {k: e for k, e in wins.items()
          if k.isdigit() and e.get("profile") == prof
          and e.get("file") not in names
          and e.get("final") and e.get("open") and not e.get("bound")
          and (len(e.get("tabs") or ()) >= BIND_MIN_RECORD
               or e.get("groups"))}
    return ({int(k): frozenset(e.get("tabs") or ()) for k, e in ok.items()},
            {int(k): frozenset(e.get("groups") or ())
             for k, e in ok.items()})


BIND_MIN_RECORD = 2


def chrome_restart_binding(hist=None, tabs=None, rec=None, now=None,
                           groups=None):
    """(cur, binding, rec): this run's windows {id: fingerprint}, the binding
    {old id: new id} that follows windows across browser restarts, and the
    tab record updated with both. The CALLER commits `rec`
    (save_chrome_tabs) once it has applied the binding, so a pass that fails
    halfway is simply repeated.

    THE TAB RECORD IS WHAT BRIDGES MORE THAN ONE RESTART. Chrome keeps only
    the previous session file or two, so a window whose id changed twice
    before anything looked (two restarts in 90s, measured 2026-11-18), or
    whose old file Chrome had already deleted, could not be followed, and
    the fallback that filled the gap was a guess by size that once handed a
    window a stranger's slot and pin (2026-11-19). Every pass records every
    window's tabs, so an id that has died is still known by its last tabs.
    Which dead ids may still be followed is _record_candidates'.

    ONE GENERATION AT A TIME, oldest first: the record's candidates, then
    each older session file, then the current one. Collapsing them into one
    "previous" set would put A and B (one window, two restarts) side by side
    against C, and the rule's uniqueness would rightly refuse both. Each step
    binds a generation to the next and the chains are followed to the
    current ids, so A and B both land on C.

    AN OLD ID WITH A KNOWN SUCCESSOR IS NOT A CANDIDATE AGAIN: it is marked
    `bound` and reached through its link instead. The answer is therefore the
    same on every pass (idempotent), which the re-key log and the stores
    need, since they apply it and dedupe.

    PRUNED AT KNOWLEDGE_TTL, and a dead entry that can never be a candidate
    or a link goes as soon as its file does."""
    now = time.time() if now is None else now
    _tabs = chrome_window_tabs if tabs is None else tabs
    rec = load_chrome_tabs() if rec is None else rec
    salt = rec.get("salt") or ""
    wins = ({k: dict(v) for k, v in (rec.get("windows") or {}).items()}
            if salt else {})
    salt = salt or os.urandom(16).hex()
    gens = _chrome_generations(
        session_history() if hist is None else hist, _tabs, salt, groups)
    cur, steps, kept = {}, [], {}
    for prof, files in gens.items():
        names = {n for n, _t, _g, _gg in files}
        kept[prof] = names
        oldest = _record_candidates(wins, prof, names)
        _record_read(wins, prof, files)
        chain = (([oldest] if oldest[0] else [])
                 + [(g, gg) for _n, _t, g, gg in files])
        for (g0, q0), (g1, q1) in zip(chain, chain[1:]):
            prev = {w: u for w, u in g0.items() if w not in g1}
            if prev and g1:
                steps.extend(chrome_bind_windows(
                    g1, prev, q1,
                    {w: q for w, q in q0.items() if w in prev}).items())
        cur.update(files[-1][2])
    for o, n in steps:
        wins.setdefault(str(o), {"tabs": [], "seen": now})["bound"] = str(n)
    links = [(int(k), int(v["bound"])) for k, v in wins.items()
             if k.isdigit() and str(v.get("bound") or "").isdigit()]
    binding = _chain_to(links, set(cur))
    floor = now - KNOWLEDGE_TTL

    def keep(e):
        if float(e.get("seen") or 0) < floor:
            return False
        names = kept.get(e.get("profile"))
        if names is None or e.get("file") in names or e.get("bound"):
            return True
        return bool(e.get("final") and e.get("open"))
    wins = {k: v for k, v in wins.items() if keep(v)}
    return cur, binding, {"salt": salt, "windows": wins}


def chrome_bind_misses(cur, rec):
    """The windows of each profile's PREVIOUS run that were open when it
    ended and that nothing bound: [(old id, its tab count, the most tabs it
    shares with any current window, that window's id or None, that window's
    tab count)]. Marks each one `told` in `rec`, so a miss is reported once
    rather than at every pass. Pure but for that mark.

    WHY IT EXISTS: a window the binding misses keeps its slot and pin under a
    dead id and comes back as a stranger, and the binding's own answer cannot
    say why: too few tabs for the partial rule, a page whose address changed
    as it reloaded, or a tie. Counts and ids say which, and they are safe to
    carry to the owner's log, where a URL or a title would not be.

    ONLY THE PREVIOUS RUN, i.e. the newest file whose windows were read in
    their final state: an older run's misses were reported when it was the
    previous one."""
    wins = rec.get("windows") or {}
    last = {}
    for e in wins.values():
        if e.get("final") and e.get("open"):
            p = e.get("profile")
            if float(e.get("seen") or 0) >= last.get(p, (-1.0, None))[0]:
                last[p] = (float(e.get("seen") or 0), e.get("file"))
    out = []
    for k, e in sorted(wins.items()):
        if (not k.isdigit() or int(k) in cur or e.get("bound")
                or e.get("told") or not e.get("final") or not e.get("open")
                or e.get("file") != last.get(e.get("profile"), (0, None))[1]):
            continue
        tabs = frozenset(e.get("tabs") or ())
        best, bid = 0, None
        for n, fp in sorted(cur.items()):
            k2 = len(tabs & fp)
            if k2 > best:
                best, bid = k2, n
        out.append((int(k), len(tabs), best, bid,
                    len(cur[bid]) if bid is not None else 0))
        e["told"] = True
    return out


def chrome_bind_miss_text(miss, name=str):
    """One miss as a log phrase, with each window named by `name`."""
    old, n, best, bid, m = miss
    if bid is None:
        return f"{name(old)} ({n} tab(s)) shares no tab with any window now"
    return (f"{name(old)} ({n} tab(s)) shares at most {best} with "
            f"{name(bid)} ({m} tab(s))")


def rekey_chrome(kb, binding=None, cur=None):
    """Move the store's chrome slots onto the CURRENT session's window ids,
    and return how many moved. `binding` and `cur` are
    chrome_restart_binding's, computed here when not given.

    CHROME DOES NOT KEEP A WINDOW'S SessionID ACROSS A RESTART (a fresh block
    each time, measured on the clean-exit and the crash path), so after a
    restart every `chrome:win:<id>` in the store is a dead key until it is
    bound by its tabs (chrome_bind_windows).

    CONSERVATIVE BY CONSTRUCTION, because this rewrites the store: only
    slots the current session does NOT know are candidates, a current window
    that already has a slot is left alone, and nothing binds unless the tab
    sets agree. Not binding is the safe outcome."""
    if binding is None or cur is None:
        cur, binding, _rec = chrome_restart_binding()
    if not cur or not binding:
        return 0
    # A LIST PER OLD ID, not one key, and through `slot_base`: several entries
    # can share one identity now (see next_slot_key). Keyed on the id alone, a
    # family collapsed to whichever member was seen last and the rest stayed
    # under the dead id, which is an entry nothing can match.
    stale = {}
    for k in kb:
        key = slot_base(k).split("\x00", 1)[-1]
        if is_chrome_slot(key) and int(key.rsplit(":", 1)[1]) not in cur:
            stale.setdefault(int(key.rsplit(":", 1)[1]), []).append(k)
    if not stale:
        return 0
    # THE WHOLE BINDING WAS DECIDED OVER EVERY KNOWN WINDOW, and only then
    # narrowed to what this store holds: deciding over the stored ones alone
    # would hide a tie with a window the store happens not to have.
    return _rekey_chrome_apply(
        kb, stale, {o: n for o, n in binding.items() if o in stale})


def _rekey_chrome_apply(kb, stale, bound):
    """Move the stale chrome slots `bound` names: rekey_chrome's second
    half, its own function to keep that one to a readable length."""
    moved = 0
    for old, new in bound.items():
        for _k in stale[old]:
            app = slot_base(_k).split("\x00", 1)[0]
            # AND THE INDEX IS CARRIED, so the family lands as a family.
            newkey = kkey(app, chrome_slot(new)) + _k[len(slot_base(_k)):]
            if newkey in kb:
                continue
            e = kb.pop(_k)
            # "title" in a kb entry is the KEY-title, i.e. identity(), which
            # is the trap this file keeps falling into. It moves with the key.
            e["title"] = chrome_slot(new)
            kb[newkey] = e
            moved += 1
    return moved


def _migrate_store(kb, frm):
    """Apply every invalidation between schema `frm` and KB_SCHEMA to one
    store, in place. Returns how many entries it dropped.

    A BUMP MUST DROP ONLY WHAT IT INVALIDATED, and the two rules in play
    invalidated different things, so this needs the FROM version rather than
    one blunt sweep:

      before 6   chrome's and kitty's KEY SHAPES changed, repeatedly (2 moved
                 chrome onto the active-tab URL, 3 moved kitty onto
                 kitty:<cwd>, 4 host-qualified mux, 5 moved terminals onto
                 term:<command>, 6 moved chrome onto its SessionID). Nothing
                 stored for those apps under an older schema can ever match
                 again, so they go wholesale.
      7          NO key shape changed. usher simply stopped LEARNING a chrome
                 window its plugin could not identify, which invalidated
                 exactly what that fallback had written: chrome keyed by a
                 raw window title, and nothing else. Dropping all of chrome
                 here would have discarded 45 working slots across two boxes
                 to relearn them identically, which is the mistake schema 5
                 nearly made.
    """
    before = len(kb)
    try:
        old = int(frm)
    except (TypeError, ValueError):
        old = 0
    if old < 6:
        for k in [k for k in kb
                  if _migrate_wholesale(k.split("\x00", 1)[0])]:
            del kb[k]
    # THROUGH `slot_base` FOR THE IDENTITY HALF, which is the difference
    # between dropping a title key and dropping an indexed SIBLING of a
    # working slot. `is_chrome_slot` answers False for
    # `chrome:win:<id> NUL 2`, so the raw split read every sibling of a
    # chrome family as title-keyed spam and deleted it.
    #
    # REACHABLE AT THE NEXT SCHEMA BUMP rather than today: no store at a
    # stamp below 7 can hold an indexed key, since the index postdates that
    # schema by six weeks, but a store AT 7 is full of them and this runs
    # over it the moment KB_SCHEMA moves again. Third instance of one shape,
    # after both re-keys in `57cd71a`, which is why the rule below is a
    # check rather than a third fix.
    #
    # THE APP HALF NEEDS NOTHING, and that asymmetry is the whole rule: an
    # index is appended, so `split(NUL, 1)[0]` is the app whatever follows,
    # and only `[1]` carries the index with it.
    for k in [k for k in kb
              if is_chrome(k.split("\x00", 1)[0])
              and not is_chrome_slot(
                  slot_base(k).split("\x00", 1)[1])]:
        del kb[k]
    return before - len(kb)


def migrate_stores():
    """Bring EVERY display profile's store up to KB_SCHEMA, not only the one
    for the monitors attached right now. Idempotent via the per-profile schema
    stamp beside each store.

    There is one store per monitor set, and migrating only the set you happen
    to be plugged into leaves the others to rot until those monitors come
    back, which may be never. Measured on manifestor 2026-09-29: five of six
    stores were dormant, three of them still stamped schema 4, and 265 of 326
    entries across the lot were chrome keyed by a raw title: 81% of
    everything the box had learned, none of it matchable. The one store the
    old per-load migration could reach held 58 of those 326 entries."""
    for path in sorted(glob.glob(os.path.join(STATE, "knowledge-*.json"))):
        prof = os.path.basename(path)[len("knowledge-"):-len(".json")]
        sp = schema_path(prof)
        try:
            frm = open(sp).read().strip()
        except OSError:
            frm = ""
        if frm == KB_SCHEMA:
            continue
        # SKIP THAT PROFILE, which is the existing policy; what was
        # missing is that a store can be valid JSON and not an object. THE
        # WORST OF THE SIX, because this walks EVERY profile on every load:
        # a corrupt DORMANT store broke the LIVE one's load, and a dormant
        # store is old (47 to 71 days, measured), hand-editable and nobody
        # looks at it.
        kb = json_object(path)
        if kb is None:
            continue
        n = _migrate_store(kb, frm)
        try:
            write_json(path, json.dumps(kb))
            write_json(sp, KB_SCHEMA)
        except OSError:
            continue
        logline(f"store {prof}: schema {frm or 'unstamped'} -> {KB_SCHEMA},"
                f" dropped {n} entry(s) it invalidated, {len(kb)} left")


def load_knowledge(profile=None):
    """The knowledge base for a display profile, the current one by default. A
    monitor set with nothing learned yet starts empty (and seeds from the last
    snapshot), which is right: the placements from another desk would not fit
    here anyway.

    TAKE THE PROFILE AS AN ARGUMENT when you intend to HOLD the result, and
    save it back under the same one: see save_knowledge, and kb_for_profile,
    which pairs the two so they cannot be resolved separately."""
    profile = profile or profile_id()
    adopt_legacy_store()
    migrate_stores()      # every profile's store, not just the one we are on
    # VALID JSON IS NOT A STORE. `null`, a list, a string and a number all
    # parse, and this function used to hand the daemon that value. Measured
    # per shape with a dict control: prune_kb raised in the CAPTURE loop,
    # matched_key in the PLACER, and save_knowledge then WROTE THE
    # CORRUPTION BACK, so the daemon went blind and persisted its own cause.
    # These notes prescribe editing this file by hand in five separate
    # repair recipes, which is exactly how a store comes to hold something
    # that is not an object.
    #
    # A STORE WE CANNOT READ IS NO STORE, so it takes the same branch as one
    # that does not exist yet: the fail-safe direction, and the branch was
    # already there.
    kb = json_object(kb_path(profile))
    if kb is None:
        # A store that does not exist yet is CURRENT by construction, so stamp
        # it NOW. Without this, the first monitor set to be seen writes an
        # unstamped store, and the very next load judges it stale and drops
        # exactly the chrome + kitty entries it has just learned, and every new
        # desk silently losing its browser and terminal placements once.
        try:
            os.makedirs(STATE, exist_ok=True)
            write_json(schema_path(profile), KB_SCHEMA)
        except OSError:
            pass
        snap = load_snapshot()    # seed from the latest snapshot if present
        if snap is None:
            return {}
        kb = {}
        # THE SNAPSHOT'S OWN OUTPUTS, not the live ones: a replayed row's
        # placement is believable against the desk it was RECORDED on. An
        # older snapshot that carries none concludes nothing, which is the
        # fail-safe reading unreadable_placement already takes.
        #
        # AND IT COLLECTS NO REFUSALS, which is the one place that is right:
        # every replayed row whose plugin reads /proc resolves NEVER, because
        # its pid is long dead (measured: a replayed kitty row says so in as
        # many words). So the refusals here are a property of REPLAY rather
        # than a fact about any window, and the capture loop relearns those
        # windows from live rows within a second. Reporting them would be the
        # cries-wolf shape, and a check that fires when nothing is wrong gets
        # switched off.
        upsert(kb, snap["windows"], snap["time"], snap.get("outputs"))
        return kb
    # AND ONE BAD ENTRY MUST NOT COST THE STORE, which is the more reachable
    # half: a hand edit touches one ROW. Measured with a control, a single
    # non-dict entry beside good ones raised in prune_kb (so every capture)
    # and in unmatchable_entries (so doctor's own note), while the rest
    # of the store was perfectly readable.
    #
    # DROPPED RATHER THAN REFUSED, because the asymmetry runs the other way
    # from the whole-file case: an entry that is not an object carries no
    # slot, so nothing that could ever have been placed is lost, where
    # discarding the whole store would throw away every working slot beside
    # it. An EMPTY object is kept: it is a well-formed entry with nothing in
    # it, and the matchers already skip it.
    #
    # AND IT SAYS SO, since dropping learned state silently is this
    # package's recurring failure.
    bad = [k for k, e in kb.items() if not isinstance(e, dict)]
    if bad:
        for k in bad:
            del kb[k]
        logline(f"store {profile}: dropped {len(bad)} entr(ies) that are "
                f"not objects: {', '.join(repr(k) for k in bad[:5])}")
    # AND A DESK'S MEMORY DOES NOT AGE WHILE THE DESK IS ASLEEP, which has to
    # happen HERE: the loss it prevents is the first CAPTURE after a return,
    # and the only moment before that with the whole store in hand is the
    # load. There is nothing to save explicitly either, since the shifted
    # values go to disk with the next ordinary save.
    _seen = [e.get("last_seen") for e in kb.values()
             if isinstance(e.get("last_seen"), (int, float))
             and not isinstance(e.get("last_seen"), bool)]
    _DESK_LEFT[profile] = max(_seen) if _seen else None
    _now = time.time()
    _gap = forgive_dormancy(kb, _now)
    _DESK_LOADED[profile] = _now
    # REPORTED ONLY WHEN IT SAVED SOMETHING, and counting what it saved
    # rather than the store SIZE. See dormancy_rescued: the first version
    # wrote nine lines in one day on a quiet box, every one of them
    # `away 0.0 day(s), so 1 entr(ies) are not aged for it` over a store
    # where nothing was within the TTL's reach.
    _saved = dormancy_rescued(kb, _now, _gap) if _gap else 0
    if _saved:
        logline(f"store {profile}: away {human_age(_gap)}, so {_saved} "
                "entr(ies) are not aged out for it")
    # A LEARNED STACK IS DROPPED AT LOAD as well as at prune, because a desk
    # that comes back is SWEPT (every window placed) before anything is
    # learned or pruned, and a repeated slot is free to be placed onto.
    _dups = drop_duplicate_slots(kb)
    if _dups:
        logline(f"store {profile}: dropped {_dups} slot(s) repeating "
                "another slot's rect (a learned stack)")
    return kb


def is_appid_keyed(app):
    """True if this app's windows key by APP-ID ALONE, title-independent.

    AN UNOWNED APP ALWAYS DOES NOW, however many windows it has, and the
    COUNT is gone. It used to require exactly one window, because a second
    one would have shared the single slot, so N windows fell back to
    per-TITLE keys. ONE SLOT PER WINDOW removed that reason: N windows take N
    indexed slots under this key, so the layout comes back and no title
    enters the keyspace.

    THE TITLE WAS NEVER A GOOD ANSWER, it was the only one available. A
    plugin CHOOSING to key on a title (see LoupePlugin, where /proc provably
    cannot answer) and the ENGINE guessing one are different things: the
    plugin is the authority, so it can also say `owns_key`, PENDING and
    NEVER, none of which a blind fallback can express.

    A PLUGIN-OWNED APP IS NEVER APP-ID KEYED, even when momentarily alone:
    its windows share an app_id, and collapsing them to one key would prune
    the whole per-identity set (kitty's mux terminals hit exactly that).

    AN EMPTY APP-ID IS NOT AN IDENTIFIER, it is the absence of one, and
    treating it as an app is how a window with no app-id came to be stored
    under `kkey("", "")`, a key EVERY app-id-less toplevel matches."""
    return bool(app) and not is_owned(app)


def _entry_surface(w):
    """The `surface` and `surface_frac` a learned entry carries: which named
    region of this desk it sits in, and where inside it, which together are
    what can travel to another desk. Both empty when the desk has no map."""
    name, region = surface_region(w, surface_map()[0], surface_default())
    return {"surface": name,
            "surface_frac": surface_frac(w, region) if region else None}


def kb_entry(w, title, appid_only, when):
    """A knowledge record for one identity at window w's current placement.
    `title` is the KEY-title (identity(): a URL for Chrome); `label` keeps the
    human window title for logs, since the key may no longer read as one."""
    return {
        "app_id": w["app_id"], "title": title, "appid_only": appid_only,
        "label": w.get("title", ""),
        "output": w["output"], "workspace": w["workspace"],
        # WHICH MONITOR, as opposed to which cable. The connector name is kept
        # as well, and is still what an entry falls back to: a box with no
        # hwdp records no panel, and an entry learned before this existed has
        # none, so both must keep working. See entry_output.
        "panel": panel_map().get(w["output"], ""),
        # WHOSE SLOT THIS IS, when it is not the session user's. Recorded
        # rather than inferred from the title, so the prune below and the
        # matcher can both ask directly. Absent for the owner's own entries,
        # which is every entry that existed before this.
        **({"source": w["source"]} if w.get("source") else {}),
        # WHICH NAMED SURFACE this placement sits in, at this desk. The rect
        # beside it is per-profile and learned; this name is the part that can
        # travel to another desk, where the same name resolves to a different
        # panel and a different rect. Empty when the desk has no map, which is
        # most desks and is not a fault.
        **_entry_surface(w),
        "pos": w["pos"], "size": w["size"],
        "sticky": bool(w.get("sticky", False)),
        "inverted": bool(w.get("inverted", False)),
        # FULLSCREEN was captured into the snapshot and stopped here for a long
        # time, so it never reached place() and a window left fullscreen came
        # back windowed at the remembered geometry. Which is not pixel perfect,
        # and is the fifth instance of this file's recurring shape: data
        # captured and never read.
        "fullscreen": bool(w.get("fullscreen", False)),
        "last_seen": when,
    }


PIN_FIELDS = ("output", "panel", "workspace", "pos", "size", "surface",
              "surface_frac")


def pin_record(e, when):
    """The PINNED half of an entry: where the user put this window, taken
    from the entry learned at that moment. PURE.

    TWO FACTS, NOT ONE. A slot used to be a single rect, last seen, and
    every rect looked the same whatever had put the window there: the
    user's drag, the app's own cascade, a Chrome size put-back, or usher's
    layout. So usher could only replay it. A pin is the part the USER
    decided, recorded only when the compositor says they were moving,
    resizing or snapping that window, and it is what placement honours
    exactly. The rest of the entry stays last-seen, which is evidence of
    the window's surface and size and nothing more."""
    return dict({k: e[k] for k in PIN_FIELDS if k in e}, when=when)


def shared_slot(e):
    """Is `e` an account's SHARED fallback slot: keyed by its source name
    alone for an app whose windows are named one by one, so any of that
    account's windows of the app that is not named YET matches it? Indexed
    siblings keep the bare identity as their key-title, so they answer the
    same.

    ONLY FOR AN APP A PLUGIN OWNS (Chrome, kitty), whose windows the account
    names individually. For an app no plugin owns (Slack, a Chrome app
    window, Zoom) the source-alone key IS that app's own key on that account,
    exactly as the owner's app-id-only key is, and a pin on it is the user's
    real placement. The first cut of this rule took those pins away."""
    e = e or {}
    return shared_ident(e.get("app_id") or "", e.get("title") or "",
                        e.get("source") or "")


def shared_ident(app, ident, src):
    """The same question asked of a WINDOW: is `ident` its account's shared
    fallback, i.e. the account has not named it YET? Then anything usher
    does with it (a placement, or a refusal because another window holds
    that slot) is a guess the window's own name must be allowed to undo."""
    return bool(src) and ident == src and is_owned(app)


def pin_of(e):
    """The entry's pin, or None. An unreadable one is no pin: placement
    then falls back to the layout, the cheap direction.

    A SHARED SLOT HAS NO PIN. It names no one window, so a pin on it would
    put WHICHEVER unnamed window of that account turned up next where the
    user had dragged a different one, ahead of the surface map. Measured on
    dragonfly 2026-12-07: a work Chrome window dragged while its account
    could not yet name it pinned the shared slot, and the dry run then sent
    an unrelated unnamed window to that surface. Read here as well as never
    written (carry_pin), so a store from before this carries no such pin
    into placement."""
    if shared_slot(e):
        return None
    p = (e or {}).get("pinned")
    if not isinstance(p, dict):
        return None
    try:
        if len(p["pos"]) == 2 and len(p["size"]) == 2 and p.get("output"):
            return p
    except (KeyError, TypeError):
        pass
    return None


def placement_entry(e):
    """The entry to PLACE from: its pin over its last-seen rect, or the
    entry itself when nothing is pinned. PURE. One definition, so the
    daemon, `restore` and `predict` cannot disagree about where a pinned
    window goes."""
    p = pin_of(e)
    if not p:
        return e
    return dict(e, **{k: p[k] for k in PIN_FIELDS if k in p})


def carry_pin(new, old, pin_now, when):
    """Give a freshly learned entry its pin: a new one when the user just
    placed this window (`pin_now`), else the one its key already had. PURE
    apart from `new`, which it fills. A capture REWRITES every entry from
    the live window, so without this every pin would last one pass.

    NEVER ON A SHARED SLOT (see pin_of): the claim is left unspent, so the
    window is pinned under its own key once its account names it."""
    if shared_slot(new):
        new.pop("pinned", None)
    elif pin_now:
        new["pinned"] = pin_record(new, when)
    elif pin_of(old):
        new["pinned"] = old["pinned"]
    return new


def prune_kb(kb, when):
    """Drop aged-out entries, work-tagged entries, and stale per-title entries
    for an app now keyed by app_id (an app_id-only key ends in NUL).

    A plugin-owned app must never carry an app_id-only key. If a stale one
    lingers (e.g. written before the app got a plugin), it is doubly
    corrosive: it mis-matches every window of that app by app_id alone, AND,
    via appid_keyed below, it deletes every per-title entry the app just
    learned, so the app can never relearn (kitty's mux terminals hit exactly
    this). So enforce the invariant rather than assume it: drop such keys
    outright, and keep owned apps out of appid_keyed so their per-title set
    survives.

    A SOURCE KEY IS NOT A STALE PER-TITLE ENTRY, and that exemption is what
    makes another account's slot survivable at all. `slack\0titan` has the
    same SHAPE as a per-title entry for an app now keyed app_id-only, so the
    owner's `slack\0` deleted it on the very pass that wrote it: measured
    2026-11-02, the foreign window was learned and then pruned within one
    call, and `_learn_stamp` alone looked correct. The entry carries `source`
    for exactly this, so the sweep can tell "a leftover title key" from
    "a different account's slot for the same app".

    FOURTH INSTANCE OF THE SAME SHAPE here: a rule scoped to one category,
    met by something outside the category.

    AND AN INDEXED SIBLING IS THE FIFTH, which is why every key read here
    goes through `slot_base`. `app NUL NUL 1` is the SECOND slot of an
    app-id-only key and reads, to a single-NUL split, as a per-title entry
    for an app now keyed by its app-id alone: exactly what this sweep
    deletes. So the second and later windows of an unowned app were learned
    and dropped within one call, and `_learn_stamp` alone looked perfect.
    Latent while two windows of such an app took a title key each; live the
    moment the title keyspace was retired and both took indexed slots."""
    appid_keyed = {slot_base(k)[:-1] for k in kb
                   if slot_base(k).endswith("\x00")
                   and not is_owned(slot_base(k)[:-1])}
    cutoff = when - KNOWLEDGE_TTL
    for k in [k for k, v in kb.items()
              if v.get("last_seen", 0) < cutoff
              or SKIP_TITLE.search(v.get("title", ""))
              or is_transient(v)
              or (slot_base(k).endswith("\x00")
                  and is_owned(slot_base(k)[:-1]))
              or ("\x00" in slot_base(k)
                  and not slot_base(k).endswith("\x00")
                  and not v.get("source")
                  and slot_base(k).split("\x00", 1)[0] in appid_keyed)]:
        del kb[k]
    drop_duplicate_slots(kb)


def drop_duplicate_slots(kb):
    """Drop every slot `duplicate_slots` names, carrying the newer
    `last_seen` onto the slot kept. Returns how many went."""
    dups = duplicate_slots(kb)
    for k, keep in dups:
        kb[keep]["last_seen"] = max(kb[keep].get("last_seen", 0),
                                    kb[k].get("last_seen", 0))
        del kb[k]
    return len(dups)


def _slot_index(k):
    base = slot_base(k)
    return 0 if base == k else int(k[len(base) + 1:])


def duplicate_slots(kb, tol=None):
    """[(key, kept key)] for every slot of a family that REPEATS the rect of
    a lower-indexed slot in the same family. PURE.

    A REPEATED RECT IS A STACK THAT WAS LEARNED, and it is worse than dead
    weight: one window can only ever occupy one of the two slots, so the
    other is free, and the next window of that family is placed exactly on
    top of it. Measured on dragonfly 2026-11-11 after an undock stacked two
    shells: six stores carried such pairs, including the docked desk's, where
    the stack had overwritten the slot for a whole monitor.

    SAME OUTPUT, SAME CELL, POSITION WITHIN THE PLACEMENT TOLERANCE, and the
    size deliberately ignored, the same test `placement_landed` makes. The
    LOWEST index is kept, so a family never loses its base key to this, and
    the caller carries the newer `last_seen` onto it."""
    tol = PLACE_TOL if tol is None else tol
    fam = {}
    for k in kb:
        fam.setdefault(slot_base(k), []).append(k)
    out = []
    for ks in fam.values():
        if len(ks) < 2:
            continue
        kept = []
        for k in sorted(ks, key=_slot_index):
            e = kb[k]
            dup = next((j for j in kept if _same_rect(e, kb[j], tol)), None)
            if dup is None:
                kept.append(k)
            else:
                out.append((k, dup))
    # AND ACROSS AN ACCOUNT'S SHARED FAMILY AND ITS NAMED SLOTS. A window of
    # another account that was unnamed when first learned took the shared
    # (source-alone) slot, was named later and learned again under its own
    # key, and left the shared slot holding its rect. At the next login an
    # unnamed window takes the shared slot and lands on top of it. Measured
    # on dragonfly 2026-11-12, the shared slot repeating a named window's
    # rect to the pixel. The NAMED slot is kept: it is that window's memory.
    gone = {k for k, _j in out}
    named = {}
    for k in kb:
        app, _, ident = slot_base(k).partition("\x00")
        src = (kb[k] or {}).get("source") or ""
        if src and ident.startswith(src + ":"):
            named.setdefault((app, src), []).append(k)
    for k in sorted(kb, key=_slot_index):
        e = kb[k]
        app, _, ident = slot_base(k).partition("\x00")
        src = (e or {}).get("source") or ""
        if k in gone or not src or ident != src:
            continue
        dup = next((j for j in sorted(named.get((app, src), ()))
                    if _same_rect(e, kb[j], tol)), None)
        if dup is not None:
            out.append((k, dup))
    return out


def _same_rect(a, b, tol):
    try:
        return (a.get("output") == b.get("output")
                and [int(n) for n in a.get("workspace") or ()]
                == [int(n) for n in b.get("workspace") or ()]
                and abs(a["pos"][0] - b["pos"][0]) <= tol
                and abs(a["pos"][1] - b["pos"][1]) <= tol)
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def own_app_counts(windows):
    """How many of OUR OWN windows each app has, which is what decides
    whether an app is keyed by its app-id alone.

    FOREIGN ROWS ARE EXCLUDED BY DESIGN, and that exclusion is the whole
    reason this is a named function rather than a Counter comprehension at
    each writer: it is the fact `stamp_key` depends on, so the two have to
    travel together. With one Slack of each account, a count that included
    the foreign row saw TWO, `is_appid_keyed` went False, and the OWNER's Slack
    flipped off its app-id-only key, orphaning its learned slot in silence."""
    return Counter(w["app_id"] for w in windows
                   if not w.get("source") and w.get("owner") is None)


def stamp_key(w, app, key, counts):
    """Which key this window's entry takes: (identity, key-title, appid_only).

    NONE IS NOW UNREACHABLE FROM EITHER WRITER and is kept as the honest
    answer for "I cannot key this", not as a fall-through: `is_appid_keyed`
    is True for every app a plugin does not own, and `resolution` answers
    NEVER for a window with no app-id, so anything passing the readiness
    gate above has a key. Both callers assert as much in a comment where
    their title branch used to be.

    THE ONE DEFINITION FOR BOTH STORE WRITERS. `learn` and `upsert` are the
    only two things that write the store, so a window they key differently is
    two sites with a different idea of what a window IS. They had been brought
    into agreement by COPYING, three times, and the third time was a
    divergence found in production rather than by the suite.

    MEASURED BEFORE EXTRACTING, because "these look similar" is not a reason:
    a TEN-LINE identical run, 46% of the smaller function, carrying the
    cross-file guard, which is the line with teeth.

    THE TITLE IS NOT A KEY AT ALL NOW, so the asymmetry this used to have to
    leave with the caller (`learn` had title GROUPS where `upsert` had one
    row and one title) is gone with it: the two writers share the WHOLE
    decision rather than everything above a fallback.

    THE GATES ALSO STAY, deliberately and for the same kind of reason: upsert
    asks `unreadable_placement` here while `learn` folds it into its `hold`
    set, which its own note records as load-bearing, since `hold` must not
    reach the terminal purge. Sharing those would break that.

    A FOREIGN WINDOW IS KEYED ON ITS SOURCE AND NEVER app_id-ONLY.
    `kkey(app, "")` is the OWNER's key and matches every window of that app,
    so writing a foreign window there overwrites the owner's slot with it.
    Asked FIRST, because `is_appid_keyed` looks only at the app and cannot
    know whose window it is: with one Slack of each it was True for BOTH, and
    the foreign window took the owner's key."""
    src = source_of(w)
    if src:
        # THE RESOLVED KEY, NOT THE BARE SOURCE, so a per-window identity the
        # account reported is what gets stored. `w["key"]` is what `snapshot`
        # stamped while the window was live, which is the only moment it could
        # be computed: the title this joins on is redacted in that very row,
        # so re-deriving here would answer the source-alone key for every
        # window.
        k = w.get("key") or src
        if k != src and not k.startswith(src + ":"):
            k = src            # not this source's: never cross-file it
        return k, k, False
    if is_appid_keyed(app):
        return "", w["title"], True
    if key:
        return key, key, False
    return None


def upsert(kb, windows, when, outputs=None, refused=None):
    """One-shot knowledge update: record each window's CURRENT identity. Used
    by `usher capture` and the seed-from-snapshot path; the watch daemon uses
    learn() instead.

    THE TWO WRITERS MUST REFUSE THE SAME WINDOWS, which is the whole reason
    the gates below are here rather than at either call site. This and learn()
    are the only things that write the store, so a window one remembers and
    the other declines is two sites with a different idea of what may be
    keyed, and `upsert-and-learn-agree` pins the agreement as a table."""
    counts = own_app_counts(windows)
    # ONE SLOT PER WINDOW, so N sharing an identity get N entries rather than
    # overwriting each other. BY VIEW ID, which is the only per-window handle
    # stable for a window's life: any other order (the compositor's view list
    # is not promised to be stable) reshuffles the entries on every capture.
    used = set()
    for w in slot_order(windows):
        # THE GATES FIRST, WHATEVER KEY SHAPE THE WINDOW WOULD HAVE TAKEN.
        # Asked ahead of the branches because that ordering is itself the
        # fix: when this gate sat third in learn(), an app_id-only window
        # walked past it and another account's Slack was keyed as the
        # owner's. Three shapes diverged from learn() until this was added,
        # and each is a bug that had already been fixed in the other writer:
        # a window whose plugin declined took a raw-TITLE key (the chrome
        # title spam schema 7 purged, and unmatchable for an owned app since
        # the matcher never looks a title up for one); a window belonging to
        # another uid that no provider can NAME took `kkey(app, "")`, which
        # is the owner's key and matches every window of that app; and a
        # window parked on an output nobody has took a slot naming that
        # output, which nothing can ever place.
        #
        # AND IT SAYS WHY, to `refused` when the caller is collecting. Refusing
        # in silence is this package's most repeated failure shape, and the
        # user's rule is the two halves together: log what cannot round-trip,
        # and never write it.
        _r = refusal_of(w, outputs)
        if _r is not None:
            _refuse(refused, w, _r)
            continue
        app = w["app_id"]
        key = _single_id(w)   # plugin single identity (chrome/mux/kitty)
        decided = stamp_key(w, app, key, counts)
        if decided is not None:
            _i, _kt, _only = decided
            _k = next_slot_key(app, _i, used)
            used.add(_k)
            kb[_k] = carry_surface(
                carry_pin(kb_entry(w, _kt, _only, when), kb.get(_k),
                          False, when),
                kb.get(_k), surface_map()[0], outputs)
        # NO TITLE FALLBACK, because there is no longer a shape that
        # reaches one. `is_appid_keyed` answers True for every unowned app and
        # `resolution` answers NEVER for a window with no app-id, so a window
        # that passes the readiness gate above ALWAYS gets a key from
        # `stamp_key`. Proved by a plant: making this branch raise changes
        # nothing, over every shape the writers have ever met.
    prune_kb(kb, when)


def _learn_stamp(kb, groups, windows, counts, when, hold=(), refused=None,
                 ledger=None, assigned=None, pin=(), outputs=None):
    """Write each live view's placement under the right key. `hold` is the set
    of view ids whose CURRENT position must not be believed yet: see the
    watcher's _held: a window the placer has not got to is sitting where its
    app dropped it, and writing that overwrites the slot the placer is about
    to aim at."""
    # Stamp: unique-app_id -> app_id key; a plugin single-identity (Chrome ->
    # its ONE active-tab URL, no title accumulation, restored whatever tab was
    # active) -> that key; other shared apps (mux terminals) -> every title in
    # the view's group, all at the view's current placement.
    # ONE SLOT PER WINDOW, sorted by view id: see slot_order and upsert, which
    # must agree with this or the two writers key a shared identity
    # differently, which is the divergence `stamp_key` exists to prevent.
    # THE PLACER'S LEDGER DECIDES THE LABELS when it has one. A window keeps
    # the key it was placed into, and no window writes over a key another
    # LIVE window holds. Assigning by view id alone disagreed with the
    # placer whenever it chose by size, so the next sweep moved windows onto
    # each other's rects; and a window the ledger refused (more windows than
    # slots) could only be held out of the learn entirely, so it was NEVER
    # remembered while its siblings were open. Measured on dragonfly
    # 2026-11-12: three unnamed work windows, two slots, and the third's
    # hand-placed rect was not in the store. With the holders' keys reserved
    # it takes a NEW sibling and overwrites nothing.
    live = {w.get("id") for w in windows if w.get("id") is not None}
    mine, reserved = {}, set()
    for k, h in (ledger or {}).items():
        if h in live:
            mine.setdefault(h, []).append(k)
            reserved.add(k)
    used = set()
    for w in slot_order(windows):
        app, vid = w["app_id"], w.get("id")
        if vid in hold:
            continue
        # A WINDOW usher CANNOT IDENTIFY IS NOT LEARNED, WHATEVER KEY SHAPE
        # IT WOULD HAVE TAKEN, and the gate belongs HERE rather than inside one
        # branch of the dispatch below.
        #
        # Falling through to the title path stored a key known to be wrong.
        # Chrome hits this whenever its session file has not caught up with a
        # window, which is often, and every title change then minted another
        # entry: measured on manifold 2026-09-29, 286 of a 333-entry store were
        # chrome keyed by raw TITLE, 86% of everything usher knew, none of it
        # matchable. The window is simply not remembered until its id resolves,
        # which is normally seconds, and the cost is a window whose session
        # file never catches up never being remembered. That is the right
        # trade: an entry nothing can ever match is not memory, it is litter,
        # and it crowds out the entries that work.
        #
        # IT USED TO SIT THIRD, reached only after is_appid_keyed and the
        # plugin key had both declined, which made it a rule about OWNED
        # windows whose
        # plugin could not answer. An app_id-only window never reached it,
        # because for that key shape there is no identity to be unsure about:
        # the app-id IS the handle.
        #
        # THAT STOPPED BEING TRUE when `unidentified` gained a second reason. A
        # window belonging to ANOTHER ACCOUNT must not be keyed at all, and a
        # single-window unowned app is exactly the case that bypassed the
        # check: measured 2026-11-02, a work account's Slack was still learned
        # into `slack\0` with the resolution fix in place and the daemon
        # confirmed current, because this branch never asked. Third instance of
        # the shape in this file: a gate scoped to one category, met by
        # something outside the category.
        #
        # NO OUTPUTS HERE, deliberately: that asks the identity half alone,
        # which is all that is left, since `learn` has already folded the
        # parked windows into `hold` and reported them.
        _r = refusal_of(w)
        if _r is not None:
            _refuse(refused, w, _r)
            continue
        key = _single_id(w)
        decided = stamp_key(w, app, key, counts)
        if decided is not None:
            _i, _kt, _only = decided
            _k, _ht = held_slot(mine.get(vid, ()), app, _i)
            if _k is None or _k in used:
                _k, _ht = next_slot_key(app, _i, used | reserved), None
            used.add(_k)
            kb[_k] = carry_surface(
                carry_pin(kb_entry(w, _ht or _kt, _only, when),
                          kb.get(_k), vid in pin, when),
                kb.get(_k), surface_map()[0], outputs)
            if assigned is not None and vid is not None:
                assigned[vid] = _k
            # A WINDOW NAMED SINCE IT WAS PLACED INTO ITS ACCOUNT'S SHARED
            # SLOT leaves that slot behind holding its rect, and at the next
            # login an unnamed window lands on top of it (duplicate_slots
            # catches the same thing at load, while the rect still matches).
            _src = w.get("source") or ""
            if _src and _i != _src:
                for _old in mine.get(vid, ()):
                    if (_old != _k and _old not in used
                            and slot_base(_old) == kkey(app, _src)):
                        kb.pop(_old, None)
        # NO TITLE-GROUP BRANCH, for upsert's reason: every window that
        # passes the readiness gate now gets a key from `stamp_key`, so the
        # fallback this used to need is unreachable. The GROUPS themselves go
        # with it: a group was every title ONE view had worn, and its only
        # consumer was this branch.

def _learn_purge_terminals(kb, windows, seen):
    """Drop the terminal entries whose window we WATCHED GO.

    NOT "is it here?" BUT "did we see it go?". Absence from one snapshot is
    not evidence of a closed window: the daemon captures as soon as it is
    watching, which is before the terminals it just launched have mapped, and
    purging on absence there deletes the slot the placer is about to aim at.
    `seen` is this generation's set of terminal identities observed ALIVE, and
    only what is in it may be dropped. An entry never seen cannot be told
    apart from one whose window has not mapped yet, so it is left alone and
    prune_kb's TTL is the backstop. A reload starts a fresh generation, so the
    purge is briefly quiet until each terminal is seen once; that is the
    fail-safe direction.

    BOTH SIDES MUST BE IDENTITIES. A kb entry's "title" field is the KEY-title
    (kb_entry stamps identity(), not the window title), so comparing it to raw
    window titles matches nothing and silently deletes every terminal entry.
    And the entry is selected by its KEY SHAPE, never by is_mux_term on that
    key: is_mux_term only asks "kitty, with a colon?", which a kitty:<cwd> key
    also satisfies, so that sweeps plain kitty windows out as collateral."""
    live_terms = {identity(w) for w in windows
                  if is_mux_term(w["app_id"], w["title"])}
    seen.update(live_terms)
    for k in [k for k, v in kb.items()
              if TERM_KEY_RE.match(v.get("title", ""))
              and v.get("title") in seen
              and v.get("title") not in live_terms]:
        del kb[k]


def unreadable_placement(w, outputs):
    """True when window w's recorded placement cannot be believed, because the
    output it names is not among those attached.

    place_of's no-such-output branch answers ws[0, 0] with the RAW geometry as
    the position, and that reads exactly like a real answer: a plausible slot
    that is wrong in both coordinates. So a window whose output has gone needs
    holding back from what we LEARN, the same rule as a window whose identity
    the plugin cannot resolve.

    THIS IS THE NORMAL STATE BETWEEN AN UNDOCK AND A REDOCK, not an edge case.
    wayfire's preserve-output plugin parks the views of an unplugged monitor on
    a `null` output and keeps their real geometry itself, so every
    external-monitor window reports an output nobody has while the dock is
    out. Learning those would write a store full of slots naming `null`, which
    nothing can ever place.

    NO OUTPUT LIST CONCLUDES NOTHING, which is the fail-safe direction and the
    same guard recorded_window_ids and seen_terms take: an empty list means we
    were not told what is attached, not that nothing is.

    IT READS BOTH SPELLINGS OF THE FIELD, because this is asked about two row
    shapes and they disagree: a SNAPSHOT row carries `output` (snapshot sets it
    from the raw view) and a RAW view carries `output-name`. Handed a raw view
    while reading only `output`, the answer is None, None is in no attached set,
    and EVERY window reads as parked. `doctor` passes raw views, so the one-line
    version of this predicate was a report that condemned the whole desk. Same
    trap this tree records for `app_id` versus `app` and for the four geometry
    helpers' argument shapes: the fix belongs in the predicate, where no call
    site can get it wrong.

    AND BOTH SHAPES OF THE OUTPUT ARGUMENT, for the same reason and measured
    the hard way: the writers pass `snap["outputs"]`, a LIST of outputs, while
    `doctor` passes the NAME-KEYED MAP that `entry_output`, `cell_fits` and
    `place_of` all take. Iterating the map yields its string KEYS, so reading
    only the list shape raised `'str' object has no attribute 'get'` out of
    every `doctor` run on a box with an unmatched live window, which is most
    boxes. The package genuinely carries both conventions among these four
    helpers, and that is the root; tolerating both here is the fix that no
    caller can get wrong, which is the same call the field spelling above
    took."""
    _o = outputs or []
    names = set(_o) if isinstance(_o, dict) else {o.get("name") for o in _o}
    here = w.get("output") or w.get("output-name")
    return bool(names) and here not in names


def refusal_of(w, outputs=None):
    """Why the store's two writers will not record window w, or None if they
    will. `(kind, why)`, PURE.

    THE WRITERS ASK THIS RATHER THAN THE PREDICATES DIRECTLY, which is the
    whole point: a report built beside a gate is a second answer to the same
    question, and this file records seven gates that drifted from the category
    their author had in mind. Here the DECISION and the REASON come out of one
    call, so a window reported as refused is exactly a window that was.

    THREE KINDS, because what a reader should do about them differs:

        pending  not identifiable YET: chrome's session file has not caught up,
                 a terminal's shell is not in /proc yet (measured at 0.25s).
                 Normal, sub-second, retried every capture. NOT worth a log
                 line: the grace machinery exists for exactly this, and a line
                 per terminal per session is noise in the one record this
                 package's forensics quote verbatim.
        never    no join is possible, ever: no app-id AND no title, so no
                 handle at all; another account's window no provider can name;
                 a plugin saying so (chrome incognito). THIS is the class the
                 design rule is about, and the one worth logging: it is decided
                 and final, so it costs one line per window per session.
        parked   identifiable, but its output is not attached, so its current
                 position is not evidence of where it belongs. CORRECT and
                 self-clearing, and the normal state of every external-monitor
                 window between an undock and a redock.

    IDENTITY IS ASKED FIRST, so a window that is both unidentifiable and parked
    reports the identity reason. One refusal per window, the more fundamental
    one, which also keeps the two writers from reporting it twice.

    NO OUTPUT LIST ASKS THE IDENTITY HALF ALONE, which is not a degradation but
    what `_learn_stamp` wants: `learn` folds the parked set into `hold`
    (deliberately, so the terminal purge still sees those windows as HERE), so
    by the time the stamp runs the parked half has already been answered."""
    r = resolution(w)
    if not r.is_ready:
        return ("never" if r.state == Resolution.NEVER else "pending",
                r.why or "its plugin gave no reason")
    if unreadable_placement(w, outputs):
        return "parked", (
            f"its output {w.get('output') or w.get('output-name') or ''!r} is"
            f" not attached, so its position is not where it belongs")
    return None


def refusal_note(app, label, kind, why):
    """The one wording for a refused window, so the log, `usher save` and the
    report cannot describe the same refusal differently."""
    return f"not remembered ({kind}): {app or '(no app-id)'} | {label}  {why}"


def _refuse(refused, w, r):
    """Record one refusal for a caller that is collecting them.

    THROUGH `log_title`, which is not tidiness: the common `never` case is
    another account's window, and its raw title must not reach a report or the
    log. That predicate answers the source name, or the uid when no provider
    named it, and passes OUR OWN titles through."""
    if refused is not None:
        refused.append((w.get("id"), w.get("app_id") or "", log_title(w)) + r)


def learn(kb, groups, windows, when, hold=(), seen=None, outputs=None,
          refused=None, ledger=None, assigned=None, pin=()):
    """Watch-time knowledge update: each live view's placement, under the key
    its identity and slot index give it.

    THE TITLE IS NOT PART OF ANY KEY. An app no plugin owns keys by its
    app-id ALONE, with the slot INDEX telling its windows apart, and an
    owned app keys on what its plugin says (Chrome's window id, mux's
    command, kitty's cwd, Loupe's picture). So the degroup rule and the
    title GROUPS are both retired: there is nothing for two views to share,
    and `groups` survives only as a parameter the callers still pass.

    `assigned`, when given, is filled with view id -> the key each window
    was written under, so the daemon can find a window's OWN entry on this
    desk after it has left it (see left_entry).

    `pin` is the view ids the USER placed since the last pass (the daemon
    sees the compositor's move, resize and snap): their entries are PINNED
    at the rect learned now, and every other entry keeps the pin its key
    already had (carry_pin)."""
    counts = own_app_counts(windows)
    live = {w["id"] for w in windows if w.get("id") is not None}
    # A WINDOW ON AN OUTPUT NOBODY HAS JOINS THE HOLD, which is the right
    # mechanism rather than a second one: `hold` deliberately does not reach
    # the terminal purge, which asks "is this window still HERE" and a parked
    # window plainly is. A purge on absence would otherwise drop the slot of
    # every terminal on the unplugged monitor.
    #
    # THROUGH `refusal_of` rather than the bare predicate, so the parked
    # windows are REPORTED by the same call that decides to hold them. It
    # answers the identity reason first for a window that is both, which is why
    # only the `parked` kind joins the hold here: the others are the stamp's to
    # refuse and to report.
    parked = set()
    for w in windows:
        if w.get("id") is None:
            continue
        _r = refusal_of(w, outputs)
        if _r is not None and _r[0] == "parked":
            parked.add(w["id"])
            _refuse(refused, w, _r)
    hold = set(hold) | parked
    # NO DEGROUP AND NO FOLD. Both existed only to maintain the title
    # GROUPS, whose only consumer was `_learn_stamp`'s title branch, and the
    # degroup rule itself ("a title two live views wear is not a
    # discriminator") is answered at the source now: a title is not a key at
    # all, so there is nothing for two windows to share.
    _learn_stamp(kb, groups, windows, counts, when, hold, refused, ledger,
                 assigned, pin, outputs)
    # `hold` deliberately does NOT reach the terminal purge: that asks "is
    # this window still HERE", which a held window plainly is. Hiding it
    # would drop the very entry we are protecting.
    #
    # `seen` is the daemon generation's memory of which terminals have actually
    # been observed alive, and it is what makes "gone" decidable. A caller that
    # keeps no such memory can conclude nothing, so it purges NOTHING: that is
    # the fail-safe direction, since the cost of keeping a stale entry is one
    # phantom relaunch and the cost of dropping a live one is losing its slot.
    _learn_purge_terminals(kb, windows, set() if seen is None else seen)
    prune_kb(kb, when)


def kb_for_profile(profile=None):
    """The store AND the profile it belongs to, as one pair.

    Anything holding a store for longer than one verb needs both, and asking
    for them separately is what let them disagree: see save_knowledge."""
    profile = profile or profile_id()
    return load_knowledge(profile), profile


def save_knowledge(kb, profile):
    """Write the store back to the profile it CAME FROM.

    THE PROFILE IS AN ARGUMENT, with no default, because resolving it HERE was
    a bug rather than a convenience. The daemon loads `self.kb` once at worker
    init and the capture loop saves it every second; kb_path() resolved
    profile_id() fresh on every write, so the in-memory store was bound to the
    profile it was loaded under and the file it landed in was not.

    Measured on a seeded sandbox: one capture after a display change wrote the
    OLD profile's whole store into the NEW profile's file, so the new
    profile's own learned entries were gone and every surviving slot named an
    output that was not attached. A docked laptop does that twice a day, and
    the two stores then converge until per-profile stores have stopped
    existing.

    Writing where the data came from is the fail-safe direction. If nothing
    tells us the monitors changed, we go on maintaining the store for the desk
    we loaded, which is wrong but costs only staleness; the other desk's
    layout is untouched either way.
    """
    write_json(kb_path(profile), json.dumps(kb, indent=2))


def forget_matches(kb, selectors, app=None):
    """The store keys `selectors` select, as a sorted list.

    A SELECTOR IS A GLOB OVER THE IDENTITY, which is the half a reader has
    actually seen: `chrome:win:327645084`, `kitty:/src/x`, `term:resume` are
    what doctor and `restore --dry-run` print. An APP-ID-ONLY entry has no
    identity, so there the glob is matched against the app-id instead, which
    is what makes `usher forget signal` mean the obvious thing.

    `app`, A GLOB OVER THE APP-ID, NARROWS IT. Several of an account's apps
    share its name as their identity, so `forget titan` selects every one of
    them and only `--app kitty` can say which (dragonfly 2026-11-14: a stale
    terminal slot beside Slack's, two web apps' and Zoom's).

    A STORE KEY IS `app_id` NUL `identity` AND `term:` IS NOT A PREFIX OF IT.
    That exact confusion cost an investigation here: `startswith('term:')`
    over the keys answers [] whether or not any terminal slot exists. Doing
    the split in ONE place is most of why this verb is worth having over a
    hand-edit."""
    out = []
    for k in kb:
        # THROUGH `slot_base`, so a selector names the WHOLE FAMILY: four
        # shells in one directory are four entries under one identity, and
        # `forget 'kitty:/src/x'` meaning only the first of them would be a
        # verb that silently did a quarter of what it said. The index is an
        # assignment and never something a reader has seen.
        kapp, _, ident = slot_base(k).partition("\x00")
        subject = ident or kapp
        if app is not None and not fnmatch.fnmatchcase(kapp, app):
            continue
        if any(fnmatch.fnmatchcase(subject, s) for s in selectors):
            out.append(k)
    return sorted(out)


# STORE SNAPSHOTS: an undo for learned state, kept OUTSIDE the store. A
# corrupted slot (a cascade learned as a home, a re-key that missed, a stack)
# overwrites what was right, and until now the only way back was a hand
# rebuild from whatever copy happened to exist. Snapper-shaped: taken when
# the store CHANGED, kept by recency buckets, aged out by count.
SNAPSHOT_KEEP = (("hourly", 12, "%Y%m%d%H"),
                 ("daily", 7, "%Y%m%d"),
                 ("weekly", 2, "%G%V"))
SNAPSHOT_EVERY = 300        # seconds between periodic looks; a look whose
#                             store has not changed writes nothing
SNAPSHOT_STAMP = "%Y%m%d-%H%M%S"
# TAKEN BEFORE AN ACT (a forget, an undo, a desk change) and kept BY COUNT,
# outside the buckets, which is snapper's pre/post rule. The buckets keep
# only the newest snapshot of each hour, so a pre-forget snapshot would be
# pruned by the very next periodic one in that hour, which already holds the
# state AFTER the forget: the undo point would vanish within five minutes.
SNAPSHOT_TAGGED = 10
SNAPSHOT_RECENT = 6         # the newest few of all, whatever their bucket


def snapshot_dir(profile):
    """Per DESK: a corruption on one desk must be undoable without rolling
    back another."""
    return os.path.join(STATE, "snapshots", profile)


def snapshot_list(profile):
    """[(epoch, path)] for a desk's snapshots, NEWEST FIRST. The time is the
    file NAME, never its mtime, so a copy or a touch cannot reorder them.
    A name is `<stamp>.json` or `<stamp>-<tag>.json`."""
    out = []
    d = snapshot_dir(profile)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            t = time.mktime(time.strptime(n[:15], SNAPSHOT_STAMP))
        except ValueError:
            continue
        out.append((t, os.path.join(d, n)))
    out.sort(reverse=True)
    return out


def snapshot_tag(path):
    """The act a snapshot was taken before, or "" for a periodic one."""
    return os.path.basename(path)[16:-5]


def snapshot_keep(stamps, keep=SNAPSHOT_KEEP, recent=SNAPSHOT_RECENT):
    """Which of `stamps` (epoch seconds) to keep. PURE.

    For each bucket kind, the NEWEST snapshot in each of the most recent N
    distinct buckets that hold one, which is snapper's rule: 12 hourly means
    the last state of each of the 12 most recent hours anything changed in,
    not a wall-clock window that empties while a desk is unplugged. The union
    of the kinds is kept, and so are the `recent` newest of all, so a change
    made a minute ago and the state just before it both survive the hour.
    Tagged snapshots are not passed here: they are kept by count."""
    stamps = sorted(stamps, reverse=True)
    kept = set(stamps[:max(1, recent)])
    for _kind, n, fmt in keep:
        seen = []
        for t in stamps:
            b = time.strftime(fmt, time.localtime(t))
            if b in seen:
                continue
            if len(seen) >= n:
                break
            seen.append(b)
            kept.add(t)
    return kept


def _slot_view(kb):
    """The store with `last_seen` left out, which moves every capture and so
    says nothing about whether any SLOT changed."""
    return {k: {f: v for f, v in e.items() if f != "last_seen"}
            for k, e in kb.items() if isinstance(e, dict)}


def take_snapshot(kb, profile, now=None, tag=""):
    """Snapshot a desk's store if a slot changed since the last one, prune,
    and return the new path, or None when nothing was written. Never fatal:
    losing a snapshot costs an undo point, never a placement.

    A TAGGED snapshot (the act it precedes: `forget`, `undo`, `desk`) is
    written even when nothing changed, because it is the undo point for that
    act and an untagged twin of it may be pruned by the hour's next one."""
    now = time.time() if now is None else now
    try:
        have = snapshot_list(profile)
        if have and not tag:
            last = json_object(have[0][1])
            if last is not None and _slot_view(last) == _slot_view(kb):
                return None
        d = snapshot_dir(profile)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(
            d, time.strftime(SNAPSHOT_STAMP, time.localtime(now))
            + (f"-{tag}" if tag else "") + ".json")
        write_json(path, json.dumps(kb, indent=2))
        all_ = snapshot_list(profile)
        plain = {t: p for t, p in all_ if not snapshot_tag(p)}
        tagged = [p for _t, p in all_ if snapshot_tag(p)]
        keep = snapshot_keep(list(plain), SNAPSHOT_KEEP, SNAPSHOT_RECENT)
        drop = [p for t, p in plain.items() if t not in keep]
        drop += tagged[SNAPSHOT_TAGGED:]
        for p in drop:
            try:
                os.remove(p)
            except OSError:
                pass
        _old = [snapshot_time(p) for p in glob.glob(
            os.path.join(STATE, "snapshots", "*", "*.json"))]
        _old = [t for t in _old if t is not None]
        if _old:
            prune_rekey_log(min(_old))
        return path
    except Exception as e:                                 # noqa: BLE001
        logline(f"snapshot of {profile} failed: {e}")
        return None


def snapshot_find(profile, which):
    """The snapshot `which` names: an INDEX into the newest-first list
    (`1` is the newest), or a name or a unique prefix of one. None when it
    names nothing or more than one."""
    have = snapshot_list(profile)
    if which.isdigit() and len(which) <= 3:
        i = int(which)
        return have[i - 1][1] if 1 <= i <= len(have) else None
    hits = [p for _t, p in have
            if os.path.basename(p).startswith(which)]
    return hits[0] if len(hits) == 1 else None


def snapshot_merge(kb, snap, selectors=None):
    """Merge a snapshot back into a store: (merged, restored keys). PURE.

    ON A COLLISION THE SNAPSHOT WINS, and an entry only the store has
    SURVIVES: this undoes what was overwritten without forgetting what was
    learned since. Restricted to what `selectors` select, with forget's
    selector rule, when given. An entry counts as restored only if a SLOT
    field differs; `last_seen` takes the later of the two, so a restored
    entry is not judged older than the store already knew it to be."""
    merged = dict(kb)
    keys = forget_matches(snap, selectors) if selectors else sorted(snap)
    restored = []
    for k in keys:
        e = snap.get(k)
        if not isinstance(e, dict):
            continue
        cur = kb.get(k)
        if isinstance(cur, dict) and _slot_view({k: cur}) == _slot_view(
                {k: e}):
            continue
        new = dict(e)
        if isinstance(cur, dict):
            new["last_seen"] = max(cur.get("last_seen", 0),
                                   e.get("last_seen", 0))
        merged[k] = new
        restored.append(k)
    return merged, restored


def snapshot_purge(profile, selectors, app=None):
    """Drop what `selectors` select from EVERY snapshot of a desk, and return
    how many entries went. A PRIVACY purge has to reach these: a snapshot is
    a backup by design, and a backup of a redaction is where the leak
    survives, which this package has met three times."""
    gone = 0
    for _t, p in snapshot_list(profile):
        kb = json_object(p)
        if kb is None:
            continue
        hits = forget_matches(kb, selectors, app)
        if hits:
            for k in hits:
                del kb[k]
            write_json(p, json.dumps(kb, indent=2))
            gone += len(hits)
    return gone


# THE RE-KEY LOG: how a window's identity moved, so a snapshot taken before a
# browser restart can still be merged back. A chrome slot names ONE browser
# run's window, and a restart mints fresh ids for every window; the daemon
# re-keys the live stores, and a snapshot is never rewritten (snapshots are
# immutable, which is the user's call and the point of keeping them). So the
# MOVES are kept beside them and applied when a snapshot is merged.
#
# THE WHOLE BINDING IS LOGGED, NOT JUST WHAT THE STORE HELD: a re-key moves
# only keys the loaded store has, and a snapshot may hold a window the store
# has since forgotten.
REKEY_LOG = "rekeys.jsonl"


def rekey_log_path():
    """Global rather than per desk: a binding is a fact about the WINDOWS,
    which every desk's snapshots name alike."""
    return os.path.join(STATE, "snapshots", REKEY_LOG)


def read_rekey_log():
    """[(epoch, from_identity, to_identity)] in the order written, skipping
    any line that is not exactly that shape."""
    out = []
    try:
        with open(rekey_log_path()) as f:
            lines = f.readlines()
    except OSError:
        return out
    for ln in lines:
        try:
            t, a, b = json.loads(ln)
        except (ValueError, TypeError):
            continue
        if (isinstance(t, (int, float)) and not isinstance(t, bool)
                and isinstance(a, str) and isinstance(b, str) and a and b):
            out.append((float(t), a, b))
    return out


def record_rekeys(pairs, now=None):
    """Append the identity moves `pairs` [(from, to)] to the log, skipping an
    identity pair and a move already logged (a re-key pass repeats while the
    previous session file is still on disk), and return how many went in.
    Never fatal: a lost entry costs a snapshot's chrome slots, never a
    placement."""
    now = time.time() if now is None else now
    try:
        have = {(a, b) for _t, a, b in read_rekey_log()}
        new = [(a, b) for a, b in pairs
               if a and b and a != b and (a, b) not in have]
        if not new:
            return 0
        os.makedirs(os.path.dirname(rekey_log_path()), exist_ok=True)
        with open(rekey_log_path(), "a") as f:
            for a, b in dict.fromkeys(new):
                f.write(json.dumps([now, a, b]) + "\n")
        return len(new)
    except Exception as e:                                 # noqa: BLE001
        logline(f"re-key log write failed: {e}")
        return 0


def prune_rekey_log(before):
    """Drop log entries older than `before`, the oldest snapshot on any desk:
    a move older than every snapshot can never be applied to one, so the log
    is as long as the history it serves and no longer."""
    log = read_rekey_log()
    keep = [e for e in log if e[0] >= before]
    if len(keep) == len(log):
        return 0
    write_json(rekey_log_path(),
               "".join(json.dumps(list(e)) + "\n" for e in keep))
    return len(log) - len(keep)


def snapshot_time(path):
    """The epoch a snapshot was taken, from its NAME, or None."""
    try:
        return time.mktime(time.strptime(os.path.basename(path)[:15],
                                         SNAPSHOT_STAMP))
    except ValueError:
        return None


def carry_identity(ident, log, since):
    """`ident` carried through every move in the re-key `log` made AFTER
    `since`, in order, so a chain (a restart, then another) lands on the id
    the window has NOW: (identity now, how many moves it took). PURE. The
    one definition, for a snapshot merged back (translate_snapshot) and a
    prediction verified after a browser restart (do_verify)."""
    cur, hops = ident, 0
    for t, a, b in log:
        if t > since and cur == a:
            cur, hops = b, hops + 1
    return cur, hops


def translate_snapshot(snap, log, since):
    """The snapshot with each identity carried through every move logged
    AFTER `since`, in order, so a chain (a restart, then another) lands on
    the id the window has NOW: (translated, how many keys moved). PURE.

    The entry's key-title moves with its key, and an index is carried. A
    translation that would land on a key the snapshot already holds is
    skipped: the snapshot's own answer for that key wins, the same
    conservatism the live re-keys keep."""
    if not any(t > since for t, _a, _b in log):
        return dict(snap), 0
    out, n = {}, 0
    for k, e in snap.items():
        base = slot_base(k)
        app, _, ident = slot_base(k).partition("\x00")
        cur, _hops = carry_identity(ident, log, since)
        if cur == ident or not isinstance(e, dict):
            out.setdefault(k, e)
            continue
        nk = kkey(app, cur) + k[len(base):]
        if nk in snap:
            out.setdefault(k, e)
            continue
        out[nk] = dict(e, title=cur)
        n += 1
    return out, n


def forget_apply(kb, selectors, profile=None, purge=False, app=None,
                 unpin=False):
    """Drop what `selectors` select from `kb` IN PLACE, save, and return the
    dropped keys. Each drop is logged, because the store is learned data and
    watch.log is what says who removed it.

    TWO INTENTS, AND THEY WANT OPPOSITE THINGS FROM HISTORY. A plain forget
    is a correction that may be wrong, so the store is SNAPSHOT FIRST and
    `usher undo` can bring it back. A PURGE (`--purge`) is a privacy act, so
    no snapshot is taken and the selected entries are stripped from every
    existing snapshot of this desk as well: a copy of what is being removed
    is exactly what it must not leave behind.

    `profile` is the one `kb` was loaded under, for the daemon, which holds a
    store across display changes. None means resolve it now, which is right
    for the client path: it loads and saves within the same breath."""
    profile = profile or profile_id()
    gone = forget_matches(kb, selectors, app)
    if unpin:
        # UNPIN KEEPS THE SLOT and drops only what the user decided, so the
        # window goes back to the layout. Snapshot first like any edit.
        gone = [k for k in gone if pin_of(kb[k])]
        if not gone:
            return []
        take_snapshot(kb, profile, tag="unpin")
        for k in gone:
            kb[k].pop("pinned", None)
            app_, _, ident = slot_base(k).partition("\x00")
            logline(f"unpin: {app_} | {ident or '(by app-id)'}")
        save_knowledge(kb, profile)
        return gone
    if not gone:
        return []
    if purge:
        n = snapshot_purge(profile, selectors, app)
        logline(f"forget: purged {n} entr(ies) from this desk's snapshots")
    else:
        snap = take_snapshot(kb, profile, tag="forget")
        if snap:
            logline(f"forget: snapshot {os.path.basename(snap)} first, "
                    f"so `usher undo` can bring these back")
    for k in gone:
        del kb[k]
        # `slot_base` so an indexed sibling logs its IDENTITY rather than
        # `ident NUL 2`, which would put a raw control character into the
        # one record this package reads back to settle what happened.
        app, _, ident = slot_base(k).partition("\x00")
        logline(f"forget: dropped {app} | {ident or '(by app-id)'}")
    save_knowledge(kb, profile)
    return gone


def persist(snap, roll=True):
    """Write the snapshot to current.json always. Roll the history ring and the
    daily milestone only for layout-significant changes (roll=True); tab-switch
    captures pass roll=False so the 20-deep recent-layout ring is not flooded
    with title churn. Knowledge is updated separately.

    What the network hold is holding is CARRIED into what is written (see
    carry_held), so a capture during a hold cannot forget those apps."""
    blob = json.dumps(carry_held(snap), indent=2)
    write_json(os.path.join(STATE, "current.json"), blob)
    if not roll:
        return
    hist = os.path.join(STATE, "history")
    mile = os.path.join(STATE, "milestones")
    os.makedirs(hist, exist_ok=True)
    os.makedirs(mile, exist_ok=True)
    write_json(os.path.join(hist, f"{snap['time']}.json"), blob)
    prune(hist, HISTORY_KEEP)
    ms = os.path.join(mile, f"{date.today().isoformat()}.json")
    if not os.path.exists(ms):
        write_json(ms, blob)
    prune(mile, MILESTONE_DAYS)


def do_capture():
    snap = snapshot(ipc())
    os.makedirs(STATE, exist_ok=True)
    persist(snap)
    kb, prof = kb_for_profile()
    refused = []
    upsert(kb, snap["windows"], snap["time"], snap.get("outputs"), refused)
    save_knowledge(kb, prof)
    print(f"usher: captured {len(snap['windows'])} window(s); "
          f"{len(kb)} known -> {STATE}")
    # AND SAY WHAT WAS NOT WRITTEN, which is the answer to "why does it not
    # remember that window". This runs once, so every refusal is printed with
    # its reason rather than rate-limited the way the daemon's log must be.
    for _vid, _app, _label, _kind, _why in refused:
        print(f"  {refusal_note(_app, _label, _kind, _why)}")


def capture_plan(running, foreign):
    """Who should take a hand-asked capture: "ask", "here" or "refuse". PURE.

    THE PROBLEM IS THAT A ONE-SHOT VERB CANNOT SEE ANOTHER ACCOUNT'S WINDOWS
    INDIVIDUALLY. `_SOURCE_WINDOWS` is per process and filled only by a
    trigger, so a capture from a shell stamps the SOURCE-ALONE key for every
    foreign window while the daemon stamps a per-window one. See CAPTURE_FILE.

        running                   ask      it has the map and owns the store
        no daemon, no foreign     here     nothing to be blind about
        no daemon, foreign        refuse   it would write what it cannot see

    THE REFUSAL IS THE CHEAP SIDE OF AN ASYMMETRY. Declining costs one
    command, retried after starting the daemon; proceeding writes a collapsed
    key for windows whose per-window geometry is the whole point, and after a
    purge there is nothing left to put it back from. THIS IS NOT a write that
    can be undone by asking again, which is what decides it.

    AND ASKING IS BETTER THAN MERELY SAFE: it is the FORCED CAPTURE that
    every store-repair recipe in these notes needs, because capture is
    event-driven and dropping a key then waiting relearns nothing at all.
    """
    if running:
        return "ask"
    return "refuse" if foreign else "here"


def live_sources(views=None):
    """The source names with windows on this display right now, sorted. The
    input to `capture_plan`'s blindness test, and deliberately NOT a count of
    what we could identify: the question is whether a one-shot verb is about
    to write about somebody else's window at all."""
    try:
        vs = ipc().list_views(filter_mapped_toplevel=True) \
            if views is None else views
    except Exception:                                      # noqa: BLE001
        return []
    return source_trigger_plan(vs)


def ask_sources_to_capture(lv=None):
    """Ask every other account with windows here to record its own desk NOW
    (`usher save --sources`). Returns how many accepted.

    FOR A CALLER THAT IS ABOUT TO TAKE THE DISPLAY AWAY. An account records
    its roster by reading its own windows through its own display socket, so
    it can only do it while that socket exists. A logout that stops the
    graphical session target first (tackup's session-logoff, for the portal
    race) removes the enclave's display before `cleanly logoff` runs. So the
    caller runs this FIRST. The wind-down still asks (it cannot know this
    ran), and the account answers `gone` with its roster's age, which is
    logged as that, not as a refusal. Never fatal."""
    try:
        lv = ipc().list_views(filter_mapped_toplevel=True) if lv is None \
            else lv
    except Exception as e:                                 # noqa: BLE001
        print(f"usher: could not read the windows to ask about: {e}",
              file=sys.stderr)
        return 0
    plan = source_trigger_plan(lv)
    if not plan:
        print("usher: no other account has windows here, nothing to ask")
        return 0
    win = {}
    n = source_trigger(plan, "capture", windows=win, views=lv)
    for r in source_window_report(lv, win):
        _announce(f"usher: window identity, {r}")
    return n


def do_save():
    """`usher save`: capture, or ask the daemon to. See capture_plan."""
    running = watcher_pid()
    srcs = live_sources()
    plan = capture_plan(bool(running), bool(srcs))
    if plan == "refuse":
        print(f"usher: {', '.join(srcs)} has windows here and no daemon is "
              "running, so a capture from this shell would record them under "
              "one shared key instead of one key each", file=sys.stderr)
        print("usher: start the daemon (`usher-mgr watch`) and ask again; it "
              "holds the per-window map and owns the store.", file=sys.stderr)
        return EXIT_CANNOT
    if plan == "here":
        do_capture()
        return EXIT_OK
    try:
        os.makedirs(os.path.dirname(CAPTURE_FILE), exist_ok=True)
        with open(CAPTURE_FILE, "w") as f:
            f.write(f"{time.time()}\n")
    except OSError as e:
        print(f"usher: cannot ask for a capture: {e}", file=sys.stderr)
        return EXIT_FAIL
    print(f"usher: asked the running daemon (pid {running}) to capture; it "
          "owns the store while it runs")
    return EXIT_OK


def app_of(v):
    return v.get("app-id") or v.get("app_id") or ""


# --- init-launch: bring terminals back (Chrome self-restores on its own) ----

# mux's command names, in one place. `mux resume` is the LOCAL default for a
# terminal whose command was not recorded: it rebuilds the whole recorded set
# rather than the one session a titlebar happened to name, and it is what a
# human types after a reboot. The remote counterpart is `mux latch <host>`,
# which mux itself maps to a `mux resume` on the far side.
# A BARE NAME, RESOLVED BY PATH, never a prefix. This was
# `~/.local/bin/mux` and mux moved to a machine-wide install, which broke four
# things at once from one string (measured 2026-11-02, reported as "usher
# resume fails to bring it back"):
#
#   the relaunch        spawned a command that does not exist, so the terminal
#                       died instantly: the documented `[kitty] <defunct>`
#                       beside a cheerful `launch` line
#   mux_sessions        `<old path> resume --list` failed into its own
#                       `except: return set()`, so the durable session SET came
#                       back EMPTY and the whole relaunch had nothing to
#                       relaunch. That is the 2026-09-15 failure exactly, by a
#                       path instead of by a glyph
#   _mux_pending_in     scanned argv for the OLD absolute path, so a window
#                       started from the new one never deferred and KittyPlugin
#                       claimed it with a confident `kitty:<cwd>` key: the
#                       2026-10-03 shrink bug, back
#   doctor              reported on a path nothing uses
#
# TWO OF THOSE ARE REGRESSIONS OF BUGS THIS PACKAGE ALREADY FIXED ONCE, which
# is what a hardcoded prefix buys. The bare name is resolved by the SHELL at
# spawn time and by execvp for a direct call, so it is correct before and after
# any future move with nothing to update. Same reasoning as the bare
# `usher-mgr` the compositor autostart now carries.
MUX_BIN = "mux"
MUX_RESUME = f"{MUX_BIN} resume"


def _announce(msg):
    """Say it on stdout AND in the daemon's log. Both matter: stdout is what a
    person running `usher launch` by hand reads, and the log is the only
    copy that survives, since the compositor autostart discards the worker's
    stdout entirely."""
    print(msg, flush=True)
    logline(msg)


def load_snapshot():
    """The last snapshot, or None if there is not a readable one we understand.
    The single reader of current.json, so relaunch and doctor always look at
    the same thing.

    THE VERSION STAMP IS CHECKED. snapshot() has written `version` since the
    beginning and nothing read it, which made the stamp a decoration: a future
    format could not be detected, only misread, and the relaunch paths would
    act on fields that had moved. Refusing is the safe failure: no snapshot
    means no relaunch, rather than a wrong one, and it is loud in the log."""
    # VALID JSON IS NOT A SNAPSHOT, and this file feeds the RELAUNCH, so
    # anything raising out of here is "nothing came back at the login".
    # Measured per shape: `null`, a list, a string and a number each raised
    # on the `.get` below and took load_knowledge's seed, launch_missing and
    # entries_from_snapshot with them. These notes prescribe hand-seeding
    # this file to recover an unreachable slot, so a wrong shape here is a
    # state that really happens. json_object is the one place that asks.
    snap = json_object(os.path.join(STATE, "current.json"))
    if snap is None:
        return None
    got = snap.get("version")
    if got != SNAPSHOT_VERSION:
        logline(f"snapshot version {got!r} is not {SNAPSHOT_VERSION}:"
                f" refusing to read it rather than guess at its shape")
        return None
    # AND `windows` IS A LIST OF OBJECTS, which is the shape every consumer
    # reads: the seed, the relaunch, the restore and doctor all iterate it.
    # Measured: a `windows` that is a string, a dict, or a list holding a
    # string or a null each raised in the seed while the relaunch happened
    # to survive, so the file was half-usable in a way no caller could see.
    #
    # SHAPE ONLY, DELIBERATELY. A row missing a FIELD (no `app_id`, no
    # `pos`) still raises in whichever consumer needs it, and that is left
    # alone on purpose: seven fields are required between kb_entry and
    # upsert, `snapshot()` is the single writer that defines them, and a
    # list of them here would be a second copy of the row shape. Recorded as
    # measured rather than guarded.
    # `time` IS AS FUNDAMENTAL AS `version`, so a snapshot whose timestamp
    # is not a number is refused outright rather than half-used: every
    # consumer that reasons about age does arithmetic on it (the seed's TTL
    # among them), and a file with a nonsense timestamp is a broken file
    # rather than one to soldier on with. Refusing costs a relaunch in that
    # one case, which is the cheaper side of writing a store dated by a
    # string.
    if not isinstance(snap.get("time"), (int, float)) \
            or isinstance(snap.get("time"), bool):
        logline(f"current.json: `time` is {snap.get('time')!r}, not a"
                " number: refusing a snapshot that cannot be dated")
        return None
    # AND `outputs` IS A LIST, which unreadable_placement iterates: a string
    # there walks it character by character and raises on the first.
    if not isinstance(snap.get("outputs"), list):
        if snap.get("outputs") is not None:
            logline("current.json: `outputs` is not a list, so this"
                    " snapshot says nothing about which monitors it saw")
        snap["outputs"] = []
    wins = snap.get("windows")
    if not isinstance(wins, list):
        logline(f"current.json: `windows` is a {type(wins).__name__} rather"
                " than a list, so this snapshot names no windows")
        snap["windows"] = []
    else:
        rows = [w for w in wins if isinstance(w, dict)]
        if len(rows) != len(wins):
            logline(f"current.json: dropped {len(wins) - len(rows)} window"
                    " row(s) that are not objects")
        snap["windows"] = rows
    return snap


def saved_sizes(saved):
    """identity -> [w, h] from the last snapshot, so a respawned window can be
    ASKED FOR at the size it had instead of mapping at kitty's configured
    default and waiting to be corrected. Measured: a relaunched terminal mapped
    at 1085x672 (the 80c x 24c in kitty.conf) against a remembered 2132x1690,
    and sat that way until placement caught up."""
    out = {}
    for w in saved:
        k, s = saved_key(w), w.get("size")
        if k and s and len(s) == 2 and s[0] and s[1]:
            out.setdefault(k, [int(s[0]), int(s[1])])
    return out


def _size_opts(size):
    """kitty's initial-size flags. Plain numbers are PIXELS (kitty.conf here
    uses the `c` suffix for cells). kitty rounds to whole cells and adds its
    padding, so this lands CLOSE rather than exact: 2176x1761 for a 2132x1690
    request when measured, and the normal placement pass makes it exact. The
    point is that the window never appears at the wrong size."""
    if not size:
        return []
    return ["-o", f"initial_window_width={int(size[0])}",
            "-o", f"initial_window_height={int(size[1])}"]


def spawn_term(cmd, size=None):
    """Open a terminal running `cmd`, launched through a shell so that the
    command ENDING drops back to that shell instead of closing the window.
    kitty running mux as its direct child would exit on detach (mux exits ->
    kitty exits -> window vanishes). Running it inside `ksh -c '... ; exec ksh
    -i'` leaves an interactive shell after detach: the window survives and,
    re-sourcing kshrc, becomes a plain untracked terminal, which is exactly
    what a detached scratch terminal should be. TMUX is cleared so mux does a
    fresh attach, not a switch-client that hijacks another window.

    The command is passed in rather than derived here. Every mux verb needs a
    TTY (arranging one is what mux is FOR) so a window is the right place
    for all of them, local and remote alike, and usher's job is only to put a
    window around the command it recorded."""
    # A RECORDED COMMAND WHOSE PROGRAM IS GONE MUST NOT BE SPAWNED, and the
    # reason is that the failure is INVISIBLE rather than noisy: kitty starts,
    # `ksh -c` cannot find the program, the shell exits, `exec ksh -i` never
    # runs, and the window vanishes. What a reader finds afterwards is
    # `[kitty] <defunct>` in the process table beside a cheerful `launch` line
    # in watch.log, which this file already records as reading like a
    # successful relaunch.
    #
    # MEASURED 2026-11-02: mux changed install mode, every recorded mux
    # command named a path that no longer existed, and `usher resume` brought
    # nothing back with nothing anywhere saying why. usher tracks where a
    # window WAS; it did not notice that the command to recreate it had been
    # replaced, which is the general fault and not a mux one.
    #
    # BOTH TESTS, because a recorded command may name either a program on PATH
    # or an absolute path to one: `which` answers the first, `os.path.exists`
    # the second, and refusing when neither holds is the only safe reading.
    prog = _shell_words(cmd)[:1]
    if prog and not shutil.which(prog[0]) and not os.path.exists(prog[0]):
        logline(f"NOT launching {cmd!r}: {prog[0]} is not on PATH, so the "
                f"window would open and close. The recorded command names a "
                f"program this box no longer has (did it change install "
                f"mode?)")
        return False
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    app_spawn(["kitty"] + _size_opts(size)
              + ["ksh", "-c", f"{cmd}; exec ksh -i"], env=env)
    return True


def saved_key(w):
    """The identity a saved snapshot window was recorded under. Prefers the
    `key` snapshot() now stores; falls back to re-deriving it for a snapshot
    written before that field existed (which works for a title-derived identity
    like mux's, and honestly yields nothing for a /proc-derived one, whose pid
    is gone)."""
    k = w.get("key")
    if k:
        return k
    return identity(w) or ""


def mux_sessions():
    """`(names, why)`: the session names mux would rebuild on this box, from
    `mux resume --list`, one bare NAME per line. `why` is "" when the command
    answered and a reason when it could not.

    IT RETURNS THE REASON BECAUSE AN EMPTY SET HAS TWO CAUSES and only one of
    them is fine. This was a bare `set()` on any failure, and it did not read
    the exit code at all, so a mux that FAILS (a broken install, a bad socket,
    a version that moved the verb) answered the same empty set as a box with
    no sessions built. `doctor` then printed

        [OK]   `mux resume --list` -> 0 bare name(s)

    over a dead contract, in the section whose whole job is catching that.
    Measured with a stub mux exiting 3: indistinguishable.

    A SOFT DEPENDENCY'S `except` IS A PLACE BUGS GO TO BE QUIET, which this
    file records from the time `~/.local/bin/mux` was hardcoded and the whole
    relaunch path went dead inside this very handler. The no-op is still the
    right BEHAVIOUR; what was wrong is that nothing could tell it had
    happened.

    THE RELAUNCH NO LONGER READS THIS, checked rather than assumed: the only
    product caller is `doctor`, since terminals are relaunched from the
    STORE's own keys through `mux_candidates`. So this is a report fault
    rather than a dead relaunch, which is why it is a rename and not a
    scramble.

    THE DURABLE SET, NOT THE LIVE SERVER, which is the point: the case that
    matters is a COLD BOOT, where no session is live but `mux go` rebuilds
    from exactly this set.

    NEVER SCRAPE `mux ls` FOR THIS. It is a HUMAN listing and leads each line
    with an agent-state glyph, so a scrape of it matches nothing and leaves
    this whole path dead with no symptom. selftest asserts the bare-name shape
    against the real binary, so a change to mux's output fails LOUD here.

    Empty when mux is absent or errors: the soft-dep no-op."""
    try:
        r = subprocess.run([MUX_BIN, "resume", "--list"],
                           capture_output=True, text=True, timeout=5)
    except Exception as e:                                 # noqa: BLE001
        return set(), f"{MUX_BIN} could not be run: {e}"
    if r.returncode != 0:
        # THE STATUS, which this never read. A non-zero exit with nothing on
        # stdout is exactly a broken mux, and it is the one reading that
        # tells it from a box with no sessions.
        return set(), (f"`{MUX_BIN} resume --list` exited {r.returncode}"
                       f"{': ' + r.stderr.strip()[:60] if r.stderr else ''}")
    return {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}, ""


def live_keys(live):
    """The resolved identities of the windows currently on screen, as a SET.
    Comparing identities rather than raw state is what keeps the plugins from
    tripping over each other: a mux-attached window keys term:..., so it can
    never be mistaken for a kitty:<cwd> window whose shell happens to sit in
    the same place.

    A SET, so it answers "is this showing" and not "how many". The relaunch
    paths need the COUNT (see kitty_candidates and mux_candidates, both of
    which do their own tallying), so this is doctor's reader now: it used to
    claim to be the one definition every relaunch path tests against and that
    stopped being true when the kitty path learned to count."""
    out = set()
    for v in live:
        k = identity(v)
        if k:
            out.add(k)
    return out


def mux_cmd_of_saved(w):
    """The command that brings a saved terminal window back: the one recorded
    at capture, or `mux resume` when there is none.

    THE DEFAULT IS THE POINT. A window with no recorded command was running a
    LOCAL mux, and `mux resume` is what a human types for that: it rebuilds the
    whole recorded set rather than the single session the titlebar happened to
    name. Deriving `mux go <session>` from the title instead is what restored
    one session out of six, because a title can only ever name one.

    Within a partition the sessions are the same set whichever window you look
    from, so the only thing lost by not naming one is which session gets
    initial focus, and running two windows on the same box in the same
    partition is not a thing anyone does. KNOWN HOLE: telling local mux
    windows apart ACROSS partitions. Narrower than it sounds, because the work
    partition is excluded end to end by SKIP_TITLE and never captured at all.

    A LATCH WITH NO RECORDED COMMAND IS STILL A LATCH: its key names the
    target. KittyPlugin keys a latch that is still connecting (no banner,
    so MuxPlugin does not own it yet) by its slot and records no command,
    and falling back to `mux resume` for it brought each such latch back as
    a LOCAL mux: dragonfly 2026-12-07, three `mux resume` windows where
    there had been one plus two latches to unreachable hosts."""
    if w.get("cmd"):
        return w["cmd"]
    k = saved_key(w)
    if k.startswith("term:latch "):
        t = k[len("term:latch "):]
        if t:
            return f"{shlex.quote(MUX_BIN)} latch {shlex.quote(t)}"
    return MUX_RESUME


def mux_cmd_of_live(v):
    """The same question asked of a window that is on screen right now."""
    t = _term_latch_target(pview(v).get("pid", -1))
    return f"{shlex.quote(MUX_BIN)} latch {shlex.quote(t)}" if t else MUX_RESUME


def mux_candidates(saved, live):
    """The commands to run, one per terminal window that is missing.

    COUNTED PER COMMAND, not matched per session. usher owns windows; which
    session a window shows is mux's business and changes under it, so the
    question is "how many windows was I running this command in, and how many
    are up?" rather than "is session X on screen". That also means a window
    keeps coming back after you switch what it displays, which the old
    identity match could not do.

    Returns a list of (cmd, size), size being the remembered geometry of the
    first window recorded for that command, or None."""
    want, sizes = Counter(), {}
    for w in saved:
        if w.get("app_id") != "kitty":
            continue
        if not TERM_KEY_RE.match(saved_key(w)):
            continue
        c = mux_cmd_of_saved(w)
        want[c] += 1
        s = w.get("size")
        if c not in sizes and s and len(s) == 2 and s[0] and s[1]:
            sizes[c] = [int(s[0]), int(s[1])]
    have = Counter()
    for v in live:
        vv = pview(v)
        if is_mux_term(vv["app"], vv["title"]):
            have[mux_cmd_of_live(v)] += 1
    out = []
    for c, n in want.items():
        for _ in range(max(0, n - have[c])):
            out.append((c, sizes.get(c)))
    return out


def mux_relaunch_missing(saved, live):
    """Reopen each terminal window that was up at the last snapshot and is
    not now, running the command it was running."""
    n = 0
    for cmd, size in mux_candidates(saved, live):
        # COUNTED AND ANNOUNCED ONLY IF IT ACTUALLY STARTED. `launch  <cmd>`
        # is the line a reader trusts to mean a window was opened, and the
        # refusal above logs its own reason, so announcing both would be two
        # claims about one event with only one of them true.
        if not spawn_term(cmd, size):
            continue
        n += 1
        _announce(f"launch  {cmd}")
    # THIS PLUGIN'S OWN APP, which is what it just put on screen. Not read
    # from the saved rows because `mux_candidates` yields commands rather
    # than rows, and a terminal this reopens is a kitty by construction.
    return {"kitty"} if n else set()


def _spawn_kitty(cwd, size=None, run=""):
    """Open a kitty shell in cwd, running `run` first when it is given. `run`
    is an ALLOWLIST LINE (see REPLAY_FILE), never a captured argv, and it runs
    the way spawn_term runs a mux command: inside a shell that stays when it
    ends, so quitting `top` leaves a terminal rather than closing the window.
    """
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    tail = ["ksh", "-c", f"{run}; exec ksh -i"] if run else []
    # THROUGH app_spawn, so an enclave resume starts it in that account's
    # own session (T13) exactly as it starts an app.
    app_spawn(["kitty"] + _size_opts(size) + ["--directory", cwd] + tail,
              env=env)


def kitty_live_counts(live):
    """(count per cwd, whether the live side is READABLE) for plain kitty
    windows. PURE given the plugins.

    THE SECOND HALF IS WHAT MAKES COUNTING SAFE. A live kitty view resolves to
    `kitty:<cwd>` or to a `term:` slot; anything else means its identity could
    not be read (a stored row's dead pid, a relay that dropped the pids, a
    cwd that is not readable yet), and a window we cannot account for must not
    be assumed absent. See kitty_candidates.
    """
    have, ok = Counter(), True
    # ANOTHER ACCOUNT'S TERMINAL IS ACCOUNTED FOR, NOT UNREADABLE, which is
    # the same statement the `term:` branch below makes. Counted as a kitty we
    # could not place, it flipped `ok` false for the whole pass, and
    # kitty_candidates then fell back to one-per-cwd: two of the owner's
    # shells in ONE directory came back as one whenever any other account had
    # a terminal on screen, which is the bug the per-window counting was
    # written to fix, reintroduced through this flag.
    for v in our_views(live):
        vv = pview(v)
        k = identity(v) or ""
        if kitty_key_parts(k) is not None:
            have[kitty_key_parts(k)] += 1
        elif TERM_KEY_RE.match(k):
            pass                       # a mux terminal: accounted for, not ours
        elif vv["app"] == "kitty":
            ok = False                 # a kitty we cannot place in either set
    return have, ok


def kitty_candidates(saved, live):
    """(cwd, command) pairs to reopen a kitty in, ONE PER MISSING WINDOW. The
    command is "" for a plain shell, or the allowlisted command it was running
    (see REPLAY_FILE), counted separately so `top` in $HOME is not satisfied
    by an idle shell in $HOME.
    Pure, for the same reason mux_candidates is.

    COUNTED PER CWD, which is the same question `mux_candidates` asks per
    command: "how many windows was I running here, and how many are up?". It
    used to DEDUP, so N windows sharing a cwd came back as ONE, and the
    enclave is what made that visible: an account's four shells in its own
    home are four roster rows carrying one key, so a resume started one
    terminal of four. The owner has always had the same bug and had not met
    it, because its four terminals sit in four different cwds and commands.

    THE OLD CHECK ENCODED THE BUG, which is the third time in this file: it
    asserted that two `kitty:/tmp` rows yield ONE cwd. A check that pins a
    mistaken belief passes right up until the belief is corrected.

    AND THE LIVE SIDE HAS TO BE READABLE BEFORE COUNTING UP, or the asymmetry
    runs the wrong way. Under-spawning costs a window the human reopens;
    over-spawning puts four terminals on screen at every resume, and a resume
    is triggered at every login. So an unreadable live side caps the ask at
    one per cwd, which is exactly the old behaviour: a dropped pid relay then
    costs windows rather than duplicating them.
    """
    want = Counter()
    for w in saved:
        if w.get("app_id") != "kitty":
            continue
        parts = kitty_key_parts(saved_key(w))
        if parts is None:
            continue
        if not parts[0] or not os.path.isdir(parts[0]):
            continue
        want[parts] += 1
    have, readable = kitty_live_counts(live)
    out = []
    for parts in want:
        n = max(0, want[parts] - have[parts])
        out.extend([parts] * (min(n, 1) if not readable else n))
    return out


def kitty_relaunch_missing(saved, live):
    """The kitty plugin's relaunch: reopen a non-mux kitty window (identity
    'kitty:<cwd>') that was open at the last snapshot but is not on screen, as a
    plain shell in that cwd.

    ONE PER MISSING WINDOW, counted per cwd: see kitty_candidates for why it
    used to be one per cwd however many windows were saved, and what the
    enclave's four shells in one home made of that."""
    n = 0
    sizes = saved_sizes(saved)
    rules = load_replay_rules()
    for cwd, line in kitty_candidates(saved, live):
        # ASKED AGAIN NOW, not trusted from the key: the allowlist may have
        # lost a command since it was captured, and only what it lists TODAY
        # is ever run. A command no longer listed comes back as a plain shell.
        run = line if line in rules else ""
        _spawn_kitty(cwd, sizes.get(kitty_key(cwd, line)), run)
        n += 1
        _announce(f"launch  kitty {cwd}" + (f" :: {run}" if run else ""))
    return {"kitty"} if n else set()


# --- the DEFAULT relaunch: any app, from the freedesktop registry ---------
# THE GOAL IS EVERYTHING YOU LEFT OPEN COMING BACK, and until now an app no
# plugin claimed came back only if you reopened it yourself. calibre was the
# case that prompted this: usher remembers its slot perfectly and had no way
# to start it.
#
# THE ONLY COMMAND usher EVER RUNS IS AN `Exec=` OUT OF A DESKTOP FILE IT
# READ. That invariant comes from the session-start seam and it is what makes
# a generic relaunch safe rather than reckless. The obvious alternative,
# replaying /proc/<pid>/cmdline, was measured and is worse in four ways:
#
#   chrome REWRITES its own argv into one space-joined string
#   kitty's cmdline carries the -o initial_window_* flags USHER injected
#   all six chrome windows report ONE pid, so it is a per-APP fact anyway
#   a one-off `loupe /tmp/x.png` would reopen a file that is gone
#
# A desktop entry has none of those problems, and its field codes (%U, %f) are
# a FEATURE: stripping them is exactly the no-document launch we want.
#
# IT IS NOT A PLUGIN IN THE REGISTRY, and that distinction is load-bearing.
# `owns()` gates identity as well as relaunch, and `is_appid_keyed()` reads
# `is_owned()` to decide whether an app may key by app_id ALONE. A catch-all
# plugin would therefore make is_owned true everywhere, flip every unowned app
# off its app_id-only key, and silently invalidate those slots: Signal is
# stored as `signal\0` today and would become title-keyed. So this is
# plugin-SHAPED (same hooks, same contract) and consulted only for windows no
# plugin claimed. A specific plugin overrides it by claiming the app, which is
# what the registry already does.
DESKTOP_DIRS = ("/usr/local/share/applications", "/usr/share/applications",
                "~/.local/share/applications",
                "/var/lib/flatpak/exports/share/applications",
                "/var/lib/snapd/desktop/applications")

# The field codes a launcher is required to substitute or drop. We launch with
# NO document, so every one of them is dropped, which is the whole reason this
# cannot reopen a file that has since been deleted.
_FIELD_CODES = ("%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c",
                "%k", "%v", "%m")


def desktop_entries(dirs=None):
    """{entry name: parsed [Desktop Entry] dict} over the registry.

    MAIN GROUP ONLY. An action group ([Desktop Action new-window]) carries its
    own Name and Exec, and folding those in picks up a command the user did not
    ask for. The greeter work met the same trap and its check for it passed
    for the wrong reason until the fixture carried a key the main group
    lacked."""
    import configparser
    out = {}
    _user_dir = os.path.expanduser("~/.local/share/applications")
    for d in (dirs if dirs is not None else DESKTOP_DIRS):
        for path in sorted(glob.glob(os.path.join(os.path.expanduser(d),
                                                  "*.desktop"))):
            cp = configparser.RawConfigParser(strict=False)
            try:
                cp.read(path, encoding="utf8")
                if not cp.has_section("Desktop Entry"):
                    continue
                d = dict(cp["Desktop Entry"])
                # WHO AUTHORED IT, which decides how NoDisplay is read below.
                # The key is namespaced so it cannot collide with a real
                # desktop key, present or future.
                d["x-usher-user-authored"] = str(path.startswith(_user_dir))
                out[os.path.basename(path)[:-8]] = d
            except Exception:
                continue        # a malformed entry is skipped, never fatal
    return out


def strip_field_codes(ex):
    """An Exec= line as an argv, with the field codes dropped.

    Minimal splitting on purpose: a desktop Exec may quote arguments, and
    shlex handles that, but it must NOT be handed to a shell. We exec a list."""
    try:
        argv = shlex.split(ex)
    except ValueError:
        return []
    return [a for a in argv if a not in _FIELD_CODES]


def desktop_entry_for(app, entries):
    """(name, entry, why-not): the ONE desktop entry for an app-id, or why
    there is not exactly one. The lookup both the launch and the network
    hold read, so the entry that says how to start an app is the same entry
    that says whether it needs the network."""
    low = (app or "").lower()
    if not low:
        return None, None, "the window has no app-id"
    hits = [(n, e) for n, e in entries.items() if n.lower() == low]
    if not hits:
        # StartupWMClass is the sanctioned reverse join and it is not
        # cosmetic: Signal's app-id is `signal` and its entry is
        # `signal-desktop`, so without this the clearest case fails.
        hits = [(n, e) for n, e in entries.items()
                if (e.get("startupwmclass") or "").lower() == low]
    if not hits:
        return None, None, "no desktop entry names this app"
    if len(hits) > 1:
        return None, None, (f"{len(hits)} desktop entries match "
                            f"({', '.join(sorted(n for n, _ in hits))})")
    return hits[0][0], hits[0][1], None


def desktop_launch_for(app, entries):
    """(argv, why-not) for an app-id: the command that starts it, or why not.

    EVERY REFUSAL IS A CASE MEASURED ON A REAL STORE, not a hypothetical:

      several entries match   never guess, the rule everywhere else here
      no entry                gamescope, gnome-disks, lxqt-policykit-agent
      NoDisplay / Hidden      nm-applet (a tray applet already in autostart)
                              and xdg-desktop-portal-gtk, whose "window" is a
                              transient file dialog a portal opens on demand.
                              THIS FILTER IS THE POLICY: the registry already
                              knows which entries are user-facing, and
                              honouring its own visibility rules is what the
                              greeter resolution does for the same reason.
      Type != Application     a Link or Directory entry is not a program
      Terminal=true           needs a terminal arranged around it, which is a
                              different launch than this one
      argv0 unresolvable      a stale entry pointing at something uninstalled
    """
    name, e, why = desktop_entry_for(app, entries)
    if e is None:
        return None, why
    if e.get("type", "Application") != "Application":
        return None, f"{name}.desktop is Type={e.get('type')}, not Application"
    # HIDDEN IS A TOMBSTONE AND IS ALWAYS HONOURED. The spec's words: it
    # means the user DELETED (at their level) something that was present, so
    # a launcher must behave as though the entry does not exist.
    if (e.get("hidden") or "false").lower() == "true":
        return None, f"{name}.desktop is Hidden=true (a deleted entry)"
    # NODISPLAY IS ADVISORY, AND ONLY FOR SOMEBODY ELSE'S ENTRY. The spec says
    # it means "this application exists, but don't display it in the menus",
    # which says nothing about launching. Reading it as "do not start this" is
    # a REPURPOSING, and it is a good one for a SYSTEM entry: there, hidden
    # correlates almost perfectly with not-an-app (nm-applet is a tray applet
    # already in autostart, xdg-desktop-portal-gtk is a D-Bus service whose
    # window is a transient dialog), and those are exactly what must not be
    # started at login.
    #
    # In the user's OWN applications dir that correlation does not hold: an
    # entry there is the user's declaration, and the obvious reason to author
    # one with NoDisplay is to let usher relaunch a CLI-launched app WITHOUT
    # cluttering the app menu. Refusing it second-guesses the only person who
    # knows. The DIRECTORY is the authorship signal, so it is what decides.
    if (e.get("nodisplay") or "false").lower() == "true":
        if e.get("x-usher-user-authored") != "True":
            return None, (f"{name}.desktop is NoDisplay=true: the registry "
                          f"says it is not a user-facing app")
    if (e.get("terminal") or "false").lower() == "true":
        return None, f"{name}.desktop needs a terminal (Terminal=true)"
    argv = strip_field_codes(e.get("exec") or "")
    if not argv:
        return None, f"{name}.desktop has no usable Exec"
    if not (shutil.which(argv[0]) or os.path.exists(argv[0])):
        return None, f"{name}.desktop Exec names {argv[0]}, which is not here"
    return argv, None


# When ChromePlugin last started a browser in this process, or 0. Read by
# the registry default, which starts Chrome's APP windows (see chrome.py,
# after_browser): they must not reach Chrome before the browser does.
_BROWSER_LAUNCHED_AT = 0.0


def desktop_relaunch_missing(saved, live, spawn=None, claimed=None,
                             wait=None):
    """Start any saved app that no plugin claims and that is not running.

    PER APP, NOT PER WINDOW, which falls out of the measurement rather than
    being a simplification: all six chrome windows report one pid, and a
    desktop entry describes an APP. One invocation per missing app, and the
    app brings back whatever windows it brings back."""
    # AN OFF SWITCH, because this STARTS PROGRAMS at session login, which is a
    # bigger behaviour change than anything else usher does by default. Per-app
    # opt-out already exists two ways (a plugin that claims the app overrides
    # it, and usher/exclude drops the window end to end); this is the blunt
    # one, for a box where the whole idea is unwanted.
    if os.environ.get("USHER_NO_DEFAULT_RELAUNCH") == "1":
        return set()
    want = {}
    for w in saved:
        app = w.get("app_id") or ""
        if not app or is_transient(w):
            continue
        # WHOSE APP IS IT. With no `claimed` set this is a RESTORE, where any
        # app a plugin owns is the plugin's to start: it has a recorded
        # command per window and starting it here too would double-launch.
        # With one, the caller has asked each plugin what it actually DID,
        # so the test is that answer rather than the claim. See
        # roster_claimed, and the terminal an owned-but-inactive plugin left
        # unstarted.
        if app in claimed if claimed is not None else is_owned(app):
            continue
        # NOT OURS, NOT OURS TO START. The saved entry carries an app-id and
        # nothing else, so resolving it in OUR desktop registry and running it
        # would open a second, PERSONAL copy of another account's application:
        # a work Slack remembered, a personal Slack started, both on the same
        # desk. `snapshot` stamps `owner` for exactly this.
        if w.get("owner") is not None:
            continue
        want.setdefault(app, w)
    if not want:
        return set()
    # OURS ONLY, the same reading ChromePlugin makes: another account's copy
    # of this app is not evidence that the owner's is up, and treating it as
    # evidence leaves the owner's window shut with nothing saying why.
    have = {app_of(v) for v in our_views(live)}
    entries = desktop_entries()
    started = set()
    waited = False
    for app, w in sorted(want.items()):
        if app in have:
            continue            # already running; its windows are its own
        argv, why = desktop_launch_for(app, entries)
        if argv is None:
            logline(f"no relaunch for {app}: {why}")
            continue
        if is_app_window_argv(argv):
            argv = app_window_argv(argv)
            if not waited:
                waited = True
                (wait or (lambda: after_browser(
                    _BROWSER_LAUNCHED_AT, browser_pids, time.sleep,
                    time.time)))()
        _announce(f"launch  {' '.join(argv)}")
        if spawn is None:
            app_spawn(argv, _SPAWN_WATCH)
        else:
            spawn(argv)
        started.add(app)
    return started


# THE SOURCE SEAM. usher can PLACE another account's window (the IPC is
# compositor-side and needs no cooperation from a client usher cannot talk to)
# and it cannot START one: that needs the other account's privilege, which
# usher must not acquire. So it asks, and WHAT IT ASKS FOR IS A TRIGGER.
#
#   usher/source-trigger <SOURCE> capture|resume
#     exit 0        accepted; that account is doing it
#     anything else could not, and usher says so
#
# NO CONTENT CROSSES THIS SEAM, which is its whole security content and was
# the second design rather than the first. The first handed over APP-IDS, and
# that is an escalation: a recognised terminal app-id resolves to a terminal
# on the far side, so the owner could get arbitrary code run as the other
# account, which is exactly what the account boundary exists to prevent. Both
# words here come from a CLOSED SET usher itself defines, so there is nothing
# for the far side to validate and nothing for this side to inject.
#
# THE AUTHORITY MOVED WITH IT. The account decides what it had open and what
# to start, in its own home, which the owner can neither read nor write (see
# `do_source_capture` below, which is what the far side runs). The owner's
# half is now only knowing WHICH ACCOUNTS have windows here, which is the one
# question it can answer and the other cannot.
#
# AND usher NAMES NO MECHANISM. Whether the integrator reaches that account by
# sudo, by a transient unit, or by dropping a request in a shared directory is
# its business, and so is which system account a source name means: that
# mapping is the integrator's vocabulary, not usher's.
SOURCE_TRIGGER_HOOK = config_path("source-trigger")
SOURCE_ACTIONS = ("capture", "resume")
# How many lines of the far side's own report to relay. Two per app, so this
# is "forty apps", which is far past any real roster; the point is that the
# bound exists rather than that it is tight, since a truncated report reads
# as work that did not happen.
SOURCE_RELAY_LINES = 80
# The line prefix a source uses to report one of its own windows, and how
# much of the digest to carry. 16 hex is 64 bits, which is far past collision
# risk over the handful of windows one account has open.
SOURCE_WINDOW_WORD = "window"
# THE THIRD WORD OF A `window` LINE WHEN THE ACCOUNT HAS NOTHING TO ADD: it
# owns the window, looked, and the source-alone key is already the right one
# (a single-window app, a PWA, a dialog). "Reported, nothing more to say" and
# "not reported yet" are different facts, and the owner must be able to tell
# them apart, because it refuses to place from the source-alone key while a
# window might still get a per-window identity.
SOURCE_NONE = "-"
# HOW LONG A FOREIGN WINDOW WAITS FOR ITS ACCOUNT TO SAY WHICH WINDOW IT IS
# before the owner falls back to the source-alone key. The pre-fix behaviour,
# kept as the floor so a source that never reports (hook absent, refusing)
# costs placement quality and never a window's memory outright. Matches
# PLACE_GRACE: a window nothing has identified by then is not going to be.
SOURCE_PENDING_S = 120
SOURCE_REKEY_WORD = "rekey"
# The line prefix the OWNER uses to tell a source which process one of its
# windows is. The one fact an account genuinely cannot get for itself:
# `ext_foreign_toplevel_list_v1` is the only window protocol a sandboxed
# client is given and its whole argument vocabulary is app_id, identifier,
# title and toplevel, so there is no pid in it, and an account therefore
# cannot map one of its OWN toplevels to one of its OWN processes however
# much privilege it has over both.
#
# IT GOES ON STDIN, NOT IN THE ARGV, and that is the security property
# rather than a preference: the trigger's arity is exactly three words, which
# is what lets the integrator's sudoers rule name a FIXED command with no
# wildcard. A variable-length argument list would make the rule wildcarded
# and a wildcard there is execution as the account.
SOURCE_PID_WORD = "pid"
# `size <identifier> <width> <height>`, beside the pid lines and for the same
# reason: the account's window protocol carries no geometry, and its Chrome
# windows are named by their size (chrome.claim_by_size). Its own
# word, so a parser that predates it ignores the line rather than losing
# the pid line it would otherwise have had to share.
SOURCE_SIZE_WORD = "size"
DIGEST_LEN = 16
# How often, at most, to ask one source to identify its windows again. The
# ask is a sudo subprocess, and a window that can NEVER be identified
# (incognito) would otherwise make a loop out of asking about it.
SOURCE_REFRESH_EVERY = 60
# How long that account's window set must be UNCHANGED before asking. The
# ask is a capture, which replaces its roster, so asking mid-login would
# record a partial desk. Measured restores reach their last placement in 2s
# median and 9s at p90 across both boxes' whole logs. It was 10s and is 5s
# now, because a foreign window WAITS for this ask: every second here is a
# second a window sits unplaced. The cost is a higher chance that a slow
# login asks while a straggler is still mapping and records a partial roster,
# which the next logoff capture repairs.
SOURCE_SETTLE = 5
# How many times a Chrome window the account answered `-` for is asked about
# again, at the SOURCE_REFRESH_EVERY rate. Not zero: right after a browser
# restart `-` is usually TRANSIENT (pages still loading, titles not yet in the
# session file), measured on dragonfly 2026-11-12 where five of ten windows
# answered `-` 43s after login and asking never again left the Team Notes
# window on the shared fallback slot, left where it opened. Not unbounded
# either: asking every minute for ever is the loop that was measured first.
SOURCE_DASH_TRIES = 5


def identity_digest(ident):
    """An OPAQUE, stable handle for a window IDENTITY. PURE.

    REPLACES A TITLE FINGERPRINT, and the difference is the whole point. The
    first version had both sides hash the LIVE TITLE, because that was the
    only string they could both see. It worked and it was a heuristic: a
    title is not a window identity, two windows can wear one, and the join
    held only for the interval between the two reads.

    The join key is the compositor's own `toplevel-identifier` now, so this
    no longer carries the join at all: it exists ONLY to keep the identity
    itself unreadable. That matters most for a terminal, whose identity is
    `term:latch <host>:<session>` and therefore names a work host and a work
    session; a digest of it discloses nothing while still telling two
    windows apart.
    """
    return hashlib.sha256(
        (ident or "").encode("utf-8", "replace")).hexdigest()[:DIGEST_LEN]


def is_digest(s):
    """Is this the shape `identity_digest` produces? PURE.

    THE OWNER'S SIDE OF THE OPACITY. A source could otherwise report a
    readable identity (a cwd, a session name, a title) and the owner would
    store it as a key and print it in `watch.log`. Checking the SHAPE on
    arrival means a buggy or hostile source can WITHHOLD an identity and can
    never INJECT one, and it carries no per-app knowledge, which is what the
    old `is_chrome_slot` test did carry.
    """
    return (isinstance(s, str) and len(s) == DIGEST_LEN
            and all(c in "0123456789abcdef" for c in s))


def is_toplevel_identifier(s):
    """Is this a plausible wlroots foreign-toplevel identifier? PURE.

    Hex, and bounded rather than fixed: the LENGTH is wlroots' choice (14
    characters on this fleet today) and pinning it would make a future
    release read as a hostile report.
    """
    return (isinstance(s, str) and 8 <= len(s) <= 64
            and all(c in "0123456789abcdef" for c in s))


def toplevel_identifier_of(v):
    """This view's INSTANCE toplevel-identifier, or None. PURE.

    THE JOIN KEY, and it is the compositor's answer rather than anybody's
    inference. A sandboxed window sits on TWO foreign-toplevel lists and
    wlroots mints a different identifier for each; the account sees only the
    INSTANCE one, which is why `wayfire-mods` put exactly that one on the
    view description (U-W2 R2). MEASURED on manifold 2026-11-06, both sides
    read independently: 17 of 17 identifiers agreed.

    READ FROM THE RAW VIEW, before `pview` normalises, which is the same
    reason `resolution` reads the recorded source first: pview keeps only the
    four fields a plugin reads, so anything else has to be taken on the way
    past.
    """
    if not isinstance(v, dict):
        return None
    sc = v.get("security-context") or {}
    # A SNAPSHOT ROW CARRIES THE SAME FACT AS `identifier`, and the store's
    # writers resolve ROWS rather than live views. Without this a row read as
    # a window nobody could report on, so a window still PENDING at capture
    # was learned under the source-alone key by the very pass that was meant
    # to refuse it (found by the capture-loop check, not by reading).
    tl = sc.get("toplevel-identifier") or v.get("identifier")
    return tl if is_toplevel_identifier(tl) else None


def source_pid_lines(views, src):
    """`pid <identifier> <pid>` for each of `src`'s windows. PURE.

    THE OWNER'S HALF OF THE ONE FACT THE ACCOUNT CANNOT HAVE. wayfire reports
    a view's pid from the client socket's PEER CREDENTIALS, in the same pid
    namespace, so an enclave window's pid IS one of that account's own
    processes (measured on manifold 2026-11-06: chrome 8079, slack 8121, two
    kitty windows one process each, all owned by jello-titan). The account
    cannot read that from its own protocol, so the owner sends it with the
    question it was already asking.

    A WINDOW WITH NO IDENTIFIER IS SKIPPED, not reported under some other
    handle: the identifier is the only thing both ends agree on, so a pair the
    account cannot join is noise it would have to guess about.
    """
    out = []
    for v in views:
        if source_of(v) != src:
            continue
        # EITHER SHAPE: a live view carries it under `security-context`, a
        # snapshot row under `identifier`, and the daemon's refresh has the
        # latter. Same pattern as the recorded source winning over a
        # re-derived one.
        tlid = toplevel_identifier_of(v) or v.get("identifier")
        pid = pview(v).get("pid")
        if not is_toplevel_identifier(tlid):
            continue
        if not isinstance(pid, int) or pid <= 0:
            continue
        out.append(f"{SOURCE_PID_WORD} {tlid} {pid}")
        g = v.get("geometry") or {}
        sz = ((g.get("width"), g.get("height")) if g.get("width")
              else tuple(v.get("size") or ()))
        if (len(sz) == 2 and all(isinstance(n, (int, float))
                                 and not isinstance(n, bool) and n > 0
                                 for n in sz)):
            out.append(f"{SOURCE_SIZE_WORD} {tlid} {int(round(sz[0]))} "
                       f"{int(round(sz[1]))}")
    return out


def parse_source_sizes(text):
    """{identifier: (width, height)} out of what the owner sent. PURE, and
    as lenient as parse_source_pids."""
    out = {}
    for ln in (text or "").splitlines():
        parts = ln.split()
        if (len(parts) == 4 and parts[0] == SOURCE_SIZE_WORD
                and is_toplevel_identifier(parts[1])
                and parts[2].isdigit() and parts[3].isdigit()
                and int(parts[2]) > 0 and int(parts[3]) > 0):
            out[parts[1]] = (int(parts[2]), int(parts[3]))
    return out


def parse_source_pids(text):
    """{identifier: pid} out of what the owner sent. PURE.

    LENIENT, like every other line on these channels, because this shares one
    with prose. Validated on arrival for the same reason the window map's
    identity is, in the OTHER direction: these pids are about to be used to
    read /proc, so a non-numeric or non-positive one is somebody else's line.
    """
    out = {}
    for ln in (text or "").splitlines():
        parts = ln.split()
        if (len(parts) == 3 and parts[0] == SOURCE_PID_WORD
                and is_toplevel_identifier(parts[1])
                and parts[2].isdigit() and int(parts[2]) > 0):
            out[parts[1]] = int(parts[2])
    return out


def own_pid(pid, uid=None):
    """Is `pid` one of THIS account's own processes? PURE given /proc.

    ASKED OF EVERY PID THE OWNER SENDS, before anything is read from it, and
    the request wayfire-mods answered says why: the pid comes from the Wayland
    connection's peer, so if severance ever puts a PROXY or a pid NAMESPACE
    between an app and the compositor it becomes the proxy's pid or one this
    account cannot see. Checking turns either change into a loud refusal
    instead of a confidently wrong key, and it costs one stat.

    IT IS NOT A SECURITY BOUNDARY AND MUST NOT BE READ AS ONE. The owner owns
    the display socket this account draws through, so it could MITM the whole
    GUI; what this prevents is usher reading the wrong process, which is the
    failure that would actually happen.
    """
    return proc_uid(pid) == (os.geteuid() if uid is None else uid)


def source_views(rows, pids=None, uid=None):
    """(identifier, view) for each of THIS account's windows usher may read.
    PURE given /proc. One definition, because two sites ask the same question
    about the same rows and every silent failure in this package starts with
    two of them disagreeing.

    A VIEW IS WHAT THE PLUGINS TAKE, so the account runs the REAL dispatch
    rather than a second implementation of it: `_single_id` for the identity,
    `relaunch_command_for` for the command, both over this account's own
    /proc.
    """
    pm = pids or {}
    for r in rows:
        # THE JOIN KEY IS THE COMPOSITOR'S, not a hash of a title: both sides
        # read the same `toplevel-identifier` for the same window, so there is
        # nothing left to agree about and nothing to go stale between reads.
        tlid = r.get("identifier")
        if not is_toplevel_identifier(tlid):
            continue
        pid = pm.get(tlid, -1)
        if pid > 0 and not own_pid(pid, uid):
            # NOT OURS, SO NOT READ. Reported by the caller as a count rather
            # than per window, because the state that produces it produces it
            # for every window at once.
            continue
        # THE IDENTIFIER STANDS IN FOR THE VIEW ID, which this account does
        # not have: it is unique per window for this session, so chrome's
        # per-view cache can key on it (source_window_lines).
        yield tlid, {"app-id": r.get("app_id") or "",
                     "title": r.get("title") or "",
                     "pid": pid, "id": tlid}


def source_window_lines(rows, pids=None, resolve=None, uid=None,
                        sizes=None):
    """`window <identifier> <digest>` for each of THIS account's windows
    that it can resolve to a per-window identity. PURE given its one seam.

    WHY THE SOURCE HAS TO ANSWER THIS AT ALL: several windows of one app
    share one key on the owner's side, because the handle that tells them
    apart lives in the app's own state and that state is inside a home the
    owner may not read. This account CAN read it, so it is the only thing
    that can say which window is which, and it says so in terms (a digest
    and an opaque id) that disclose nothing.

    IT RUNS THE REAL DISPATCH, which is what makes it generic. It used to be
    chrome-only, joining a live TITLE against this account's own session
    files, and the next app would have needed its own mechanism: a terminal's
    identity is its cwd or its mux command, both of which live in /proc and
    neither of which is in any window protocol. With the pid relayed, every
    field `resolution` reads is available here, so `_single_id` answers for
    chrome, kitty and mux alike and for anything a future plugin claims.

    GATED ON OWNERSHIP RATHER THAN ON THE APP, which falls out of using
    `_single_id`: a plugin is only ever asked about windows it owns, so a
    terminal can no longer be handed to the browser's resolver, and an app NO
    plugin claims has no per-window identity to give. That is deliberate and
    is not a gap: one window of an app is already completely keyed by its
    app-id plus this account's name on the owner's side, and a title-derived
    per-window part would be a key that moves whenever the title does.

    BUT IT ANSWERS `-` RATHER THAN STAYING SILENT. The owner refuses to
    place a foreign window from the source-alone key while the window might
    still get a per-window identity (that collapsed slot holds whatever a
    cascade last wrote, and the window was then learned into its own key),
    so it has to be able to tell "nothing to add" from "not asked yet".
    """
    res = _single_id if resolve is None else resolve
    out = []
    views = list(source_views(rows, pids, uid))
    # A CHROME WINDOW IS NAMED BY ITS SIZE OR NOT AT ALL (see
    # chrome.window_slot).
    if resolve is None:
        # SIZES FIRST, relayed by the owner (this side's protocol has no
        # geometry): see chrome.claim_by_size.
        try:
            claim_chrome_sizes([(tl, (sizes or {})[tl]) for tl, v in views
                                if is_chrome(v["app-id"])
                                and tl in (sizes or {})])
        except Exception:                                  # noqa: BLE001
            pass
    for tlid, v in views:
        try:
            ident = res(v)
        except Exception:                                  # noqa: BLE001
            ident = None
        # EVERY WINDOW GETS A LINE, which is the whole change. A window the
        # account has nothing to add for answers SOURCE_NONE rather than
        # silence, so the owner can tell "nothing more to say" from "not
        # asked yet" and need not place from the source-alone key in the
        # meantime.
        out.append(f"{SOURCE_WINDOW_WORD} {tlid} "
                   f"{identity_digest(ident) if ident else SOURCE_NONE}")
    return out


def source_roster_rows(rows, pids=None, resolve=None, cmd_of=None,
                       uid=None):
    """[{"app_id", "key", "cmd"}] for each of THIS account's windows it can
    describe. PURE given its two seams.

    THE OTHER HALF OF THE RELAY, and the one the user asked for: an app-id
    alone resolves to a bare shell at $HOME, so a terminal came back having
    forgotten its directory and the mux session it was showing.

    ASKED OF THE LIVE WINDOW, which is the only moment it can be:
    `_single_id` reads the shell's cwd and `relaunch_command_for` the process
    tree, and by the time anything replays this the process is gone. Same
    reason the owner's own snapshot stamps both at capture.

    THE SHAPE IS A SNAPSHOT ROW'S, deliberately, so `mux_candidates` and
    `kitty_candidates` read it with no translation: they ask `saved_key(w)`
    and `mux_cmd_of_saved(w)`, and giving them anything else would be a
    second description of the same fact.
    """
    res = _single_id if resolve is None else resolve
    cmd = relaunch_command_for if cmd_of is None else cmd_of
    out = []
    for _tlid, v in source_views(rows, pids, uid):
        try:
            key = res(v)
        except Exception:                                  # noqa: BLE001
            key = None
        if not key:
            # NO KEY, NO ROW. `saved_key` is what every relauncher reads, so
            # a row without one describes nothing and the app-id list already
            # covers the generic case.
            continue
        try:
            c = cmd(v)
        except Exception:                                  # noqa: BLE001
            c = None
        out.append({"app_id": v["app-id"], "key": key, "cmd": c})
    return out


def source_rekey_lines(hist=None, tabs=None, rec=None, save=None):
    """`rekey <old> <new>` for THIS account's own browser restarts.

    A SessionID is per browser RUN, so every per-window key the owner stored
    for this account before a restart names a dead id. The owner cannot do
    the join that fixes that: it needs this account's session files and its
    tab record, and they are in a home it may not read. So the account does
    it, with exactly the machinery the owner uses on its own store
    (chrome_restart_binding), and reports the binding as opaque ids.

    THE PAIRS ARE REPORTED UNFILTERED, because only the owner knows which of
    its stored keys are stale. Reporting more than it needs costs a line;
    guessing on this side would need the owner's store.

    NOTHING BINDS UNLESS THE TABS AGREE (chrome_bind_windows), and not
    binding is the safe outcome: the slot stays where it is and ages out.

    THE RECORD IS COMMITTED AFTER THE LINES ARE BUILT, the owner's own
    order: a pass that fails before it reports is simply repeated, with the
    record as it was.
    """
    _cur, bound, _rec = chrome_restart_binding(hist=None if hist is None
                                               else hist(),
                                               tabs=tabs, rec=rec)
    # DIGESTS ON BOTH SIDES, because these rewrite store KEYS and the keys
    # are digests now. The pair is still exactly as opaque as it was: a
    # SessionID disclosed nothing either, but hashing it keeps ONE shape
    # crossing the boundary rather than two, so the owner's validator carries
    # no per-app knowledge at all.
    lines = [f"{SOURCE_REKEY_WORD} {identity_digest(chrome_slot(old))} "
             f"{identity_digest(chrome_slot(new))}"
             for old, new in sorted(bound.items())]
    # AND WHAT IT COULD NOT BIND, which the owner cannot work out: these
    # tabs are in a home it may not read. Digests and counts only.
    lines += ["usher: could not follow window " + chrome_bind_miss_text(
        m, lambda i: identity_digest(chrome_slot(i)))
        for m in chrome_bind_misses(_cur, _rec)]
    (save_chrome_tabs if save is None else save)(_rec)
    return lines


def parse_source_rekey(text):
    """{old identity: new identity} out of a source's report. PURE.

    BOTH SIDES VALIDATED, for the same reason the window map's identity is:
    these rewrite store KEYS, so a source that reported anything else would
    be editing the owner's store in a shape the owner never chose.
    """
    out = {}
    for ln in (text or "").splitlines():
        parts = ln.split()
        if (len(parts) == 3 and parts[0] == SOURCE_REKEY_WORD
                and is_digest(parts[1]) and is_digest(parts[2])
                and parts[1] != parts[2]):
            out[parts[1]] = parts[2]
    return out


def rekey_source(kb, src, binding):
    """Move `src`'s per-window slots onto the ids its browser has NOW, and
    return how many moved.

    THE SAME THREE CONSERVATISMS AS `rekey_chrome`, because this rewrites
    the store too: a slot the current session already knows is left alone
    (its own answer is at least as good), a second run is a no-op, and a
    pair that does not match anything stored changes nothing.

    AND ONLY THIS SOURCE'S KEYS, which the prefix decides. A source
    reporting a binding can move its own windows' slots and can never touch
    the owner's or another account's.
    """
    if not binding:
        return 0
    moved = 0
    for k in list(kb):
        # THROUGH `slot_base`, AND THE INDEX IS CARRIED ONTO THE NEW KEY, so a
        # FAMILY MOVES AS A FAMILY. Without it `binding.get` is handed
        # `<digest> NUL 2` and answers nothing, so slot 0 moved and the
        # siblings were left under the OLD digest: an entry nothing can match,
        # which `unmatchable_entries` cannot see either (slot_base makes it
        # read as an ordinary per-window key). Measured 1 of 4 moved over a
        # planted family. LATENT today, because a digest is of a chrome
        # SessionID and so is per window, but the shape is wrong and silent.
        app, _, ident = slot_base(k).partition("\x00")
        if not ident.startswith(src + ":"):
            continue
        new = binding.get(ident[len(src) + 1:])
        if not new:
            continue
        newkey = kkey(app, f"{src}:{new}") + k[len(slot_base(k)):]
        if newkey in kb:
            continue
        e = kb.pop(k)
        # "title" in a kb entry is the KEY-title, i.e. the identity, which
        # is the trap this file keeps falling into. It moves with the key.
        e["title"] = f"{src}:{new}"
        kb[newkey] = e
        moved += 1
    return moved


def rekey_other_stores(rekey, profile):
    """Apply a re-key to every OTHER desk's store, and return how many slots
    moved. `rekey` is `lambda kb: <moved>`, the same function the loaded
    store was just given.

    A BINDING IS A FACT ABOUT THE WINDOWS, NOT ABOUT A DESK. A browser
    restart mints fresh ids for every window, and the binding that follows
    them is reported ONCE: applied to the loaded store alone, every other
    desk's slots for those same windows are left under ids no window will
    carry again. Measured on dragonfly 2026-11-12: two work Chrome windows
    arranged on the laptop desk, a restart, then a dock, and the seed could
    not find them because the laptop store still named the OLD ids, so they
    took the shared fallback slot and stacked.

    A DORMANT STORE HAS NO OTHER WRITER (the worker writes only the profile
    it loaded), which is what makes writing it here safe; the caller holds
    its lock, so a desk change cannot load one of these mid-write. Never
    fatal: a store this cannot read is skipped and keeps what it had."""
    moved = 0
    for path in glob.glob(os.path.join(STATE, "knowledge-*.json")):
        name = os.path.basename(path)[len("knowledge-"):-len(".json")]
        if name == profile:
            continue
        kb = json_object(path)
        if kb is None:
            continue
        try:
            n = rekey(kb)
        except Exception:                                  # noqa: BLE001
            continue
        if n:
            write_json(path, json.dumps(kb, indent=2))
            moved += n
    return moved


def source_refresh_plan(live, last, now, seen=None,
                        every=SOURCE_REFRESH_EVERY, settle=SOURCE_SETTLE,
                        answered=None, dashed=None, resized=None):
    """Which sources to ask to identify their windows, and the updated
    stability state. PURE, returning (sources, seen).

    DEMAND-DRIVEN: asked only where a source has a window whose per-window
    identity we do not have, so a desk where everything is identified never
    asks at all and a settled session makes no subprocess.

    AND ONLY ONCE THAT ACCOUNT'S WINDOW SET HAS STOPPED CHANGING, which is
    the constraint that shapes this. The ask is a `capture`, and a capture
    REPLACES the roster with what is live, so asking while a login is still
    bringing windows up records a partial desk. The next logoff capture
    normally repairs that and CAN REFUSE (a source whose display socket has
    already gone), and then the partial roster is what the NEXT login
    restores from.

    THE FIRST VERSION TESTED THE OWNER'S EXPECTATION INSTEAD, requiring
    every app SAVED for that source to be live, and it never fired at a
    login: measured on manifold, 9 of that account's 14 saved apps are Wine
    installers and dialogs that never come back, so the feature was silently
    off at exactly the event it exists for. A test that can block forever is
    the wrong shape for a precondition; `settle` is bounded by construction.

    NOR IS THE REPEAT A SAFETY NET, which is why the bound has to be here:
    after one successful ask every window is identified, so demand goes
    false and nothing asks again. There is no second chance to correct a
    partial roster with.

    A WINDOW USHER RESIZED IS A NEW QUESTION. `resized` is {source: when
    usher last changed the size of one of its windows}. The account names a
    Chrome window by the size in its session file, so a nudge is what makes
    an unnameable window nameable, and the answer changes once Chrome has
    saved the new size: asked `settle` after the resize, whatever the
    backoff says, and not before (an ask before Chrome has written it
    would spend a try on the old answer). Measured on dragonfly
    2026-12-17: a nudge at 14:09:39 waited for the backoff's ask at
    14:10:17 to be named.
    """
    seen = dict(seen or {})
    want, have, waiting, dash_wait = set(), {}, {}, {}
    for w in live:
        src = w.get("source")
        if not src:
            continue
        have.setdefault(src, set()).add(w.get("app_id") or "")
        if (w.get("identifier") and (w.get("app_id") or "")
                and not (w.get("key") or "")):
            waiting.setdefault(src, set()).add(w["identifier"])
        # A WINDOW STILL WAITING (no key: it resolved Pending) wants the ask,
        # and so does a chrome window on its source-alone key that the
        # account has not answered for, or has answered `-` for fewer than
        # SOURCE_DASH_TRIES times: `-` right after a restart is usually
        # transient, and asking for ever is a sudo a minute for as long as
        # the window is open (both measured, see SOURCE_DASH_TRIES).
        _tl = w.get("identifier")
        _n = (dashed or {}).get((src, _tl), 0)
        if ((not (w.get("key") or "") and (w.get("app_id") or ""))
                or (is_chrome(w.get("app_id") or "")
                    and (w.get("key") or "") == src
                    and (_tl not in ((answered or {}).get(src) or {})
                         or _n < SOURCE_DASH_TRIES))):
            want.add(src)
            # A `-` IS RE-ASKED ON A BACKOFF FROM `settle` (5, 10, 20, 40s),
            # not at the once-a-minute rate: right after a login it is
            # usually a page still loading, and a window sits on the shared
            # fallback for as long as it is unanswered.
            if _n:
                dash_wait[src] = min(dash_wait.get(src, every),
                                     settle * 2 ** (_n - 1))
    out = []
    for src in sorted(want):
        apps = frozenset(have.get(src, set()))
        cur = seen.get(src)
        if cur is None:
            was, since, asked = None, now, frozenset()
        else:
            was, since = cur[0], cur[1]
            asked = cur[2] if len(cur) > 2 else frozenset()
        ids = frozenset(waiting.get(src, ()))
        if apps != was:
            seen[src] = (apps, now, asked)   # changed: start the clock again
            continue
        if now - since < settle:
            continue
        _rs = (resized or {}).get(src, 0)
        fresh = _rs > last.get(src, 0)
        if fresh and now - _rs < settle:
            continue
        # THE RATE LIMIT IS FOR A WINDOW THAT CAN NEVER BE IDENTIFIED, and it
        # must not hold off one that has only just appeared. The ask was
        # last made before this window mapped (a browser maps late), so the
        # account has not been asked about it at all, and waiting out the
        # interval left it pending for a further minute. A pending window the
        # last ask did not include is a NEW question, not a repeat.
        if (now - last.get(src, 0) < dash_wait.get(src, every)
                and not (ids - asked) and not fresh):
            continue
        out.append(src)
        seen[src] = (apps, since, ids)
    # A SOURCE WITH NOTHING WANTED KEEPS NO CLOCK, so its windows arriving
    # later start one fresh rather than inheriting a stale "stable since".
    for src in list(seen):
        if src not in want:
            del seen[src]
    return out, seen



# source -> {old identity: new identity}, as last reported and NOT yet
# applied. The worker owns the store, so the trigger records the binding
# here and the worker drains it.
_SOURCE_REKEY = {}


# source -> how many app windows its last capture said are owed (see
# roster_carry), drained by the worker, which then asks for a resume.
_SOURCE_OWED = {}

# A CAPTURE ASKED AFTER THE ACCOUNT'S DISPLAY WENT: `gone <roster age
# seconds|->`. Said by the account, so the owner logs it as what it is
# rather than as a refusal; the sources that last said it, for the
# window-identity report.
SOURCE_GONE_WORD = "gone"
_SOURCE_GONE = set()


def parse_source_gone(text):
    """The roster's age in seconds (None when it has none) if the account
    said its display is gone, else False. PURE."""
    for ln in (text or "").splitlines():
        w = ln.split()
        if len(w) == 2 and w[0] == SOURCE_GONE_WORD:
            if w[1] == "-":
                return None
            try:
                return float(w[1])
            except ValueError:
                continue
    return False


def parse_source_owed(text):
    """n from a source's `owed <n>` line, else 0. PURE. A count and
    nothing else crosses: which apps is the account's to know."""
    n = 0
    for ln in (text or "").splitlines():
        parts = ln.split()
        if (len(parts) == 2 and parts[0] == ROSTER_OWED_WORD
                and parts[1].isdigit()):
            n = int(parts[1])
    return n


def take_source_owed(src):
    """The owed count `src` last reported, removing it."""
    return _SOURCE_OWED.pop(src, 0)


def take_source_rekey(src):
    """The binding `src` last reported, removing it. Draining rather than
    reading, because applying it is a one-shot edit to the store and a
    binding left behind would be re-applied on every pass."""
    return _SOURCE_REKEY.pop(src, {})


def parse_source_windows(text):
    """{identifier: digest} out of a source's own report. PURE. A digest of
    "" means the account reported the window and has nothing to add.

    LENIENT BY DESIGN, because this shares a channel with prose a human
    reads: anything that is not exactly the three-word shape is somebody
    else's line and is skipped rather than being an error.

    AND THE IDENTITY SHAPE IS VALIDATED HERE, which is what makes the
    opacity OURS rather than the far side's to honour. These identities
    become store keys and reach `watch.log`, so a source that reported a
    window TITLE instead of a slot would reinstate the very leak the digest
    exists to avoid. Enforcing the shape on arrival means a buggy or hostile
    source can withhold an identity and can never inject one.
    """
    out = {}
    for ln in (text or "").splitlines():
        parts = ln.split()
        if (len(parts) == 3 and parts[0] == SOURCE_WINDOW_WORD
                and is_toplevel_identifier(parts[1])
                and (is_digest(parts[2]) or parts[2] == SOURCE_NONE)):
            # "" IS "REPORTED, NOTHING TO ADD", kept in the map so that
            # membership is the question "was this window reported".
            out[parts[1]] = "" if parts[2] == SOURCE_NONE else parts[2]
    return out


# source -> {identifier: digest}, as last reported. Filled only by an
# explicit trigger: `resolution` must stay cheap enough for every event, so
# it reads this and never asks the far side itself.
_SOURCE_WINDOWS = {}
# (source, view id) -> digest, resolved ONCE for the life of that view.
# Same reason chrome's own `_slot_cache` exists: a report can go briefly
# absent between an account's captures, and asking again per event would make
# key as volatile as the string. Dropped on view-unmapped.
_SOURCE_SLOT = {}


def set_source_windows(src, mapping):
    """Record what a source last said about its own windows."""
    _SOURCE_WINDOWS[src] = dict(mapping or {})


# WHETHER THE PUBLISHED MAP HAS BEEN READ IN THIS PROCESS. Read-once rather
# than per lookup: `resolution` runs on every event, and the answer only
# changes when the daemon publishes, which it does on its own schedule.
_SOURCES_ADOPTED = False


def publish_sources(path=None):
    """Write the per-window map where any process can read it. THE DAEMON
    CALLS THIS; nothing else should.

    WHY IT HAS TO BE PUBLISHED AT ALL: the map is per PROCESS and filled only
    by a trigger, so every one-shot verb that resolves a LIVE foreign window
    reads it as the source ALONE. Measured on manifold 2026-11-06, with the
    store holding eleven per-window slots: a blind verb matched ZERO of them,
    so `restore`, `restore --dry-run`, `predict` and `verify` were all
    reporting and acting on a collapsed view of another account's desk.

    THE RUNTIME DIR, beside usher.status, and for the same reason: this is a
    FACT THE SERVICE HOLDS and the presenters need. It is per-boot, so a stale
    file cannot outlive the compositor that minted the identifiers in it.

    CONTENT-COMPARED BEFORE WRITING, so a poll that changes nothing does not
    rewrite the file: the mtime is what a reader would otherwise have to
    reason about.

    AND AN EMPTY MAP NEVER OVERWRITES A KNOWN ONE, which is the roster's own
    rule one level over and was found by DEPLOYING this: a reload's first
    capture runs before the refresh, so the map is empty, and the publish at
    the end of that poll wrote `{}` over a perfectly good file. Observed on
    manifold, `published the per-window map for 0 source(s)`.

    THE ASYMMETRY IS THE ROSTER'S EXACTLY. An identifier is per map-to-unmap,
    so a STALE entry simply misses and costs nothing, where an EMPTIED file
    costs every one-shot verb its sightedness until the next refresh. It
    self-corrects either way: any real report replaces that source's entry.
    """
    p = SOURCES_FILE if path is None else path
    blob = json.dumps({s: dict(m) for s, m in _SOURCE_WINDOWS.items() if m},
                      indent=2, sort_keys=True)
    try:
        have = open(p).read() if os.path.exists(p) else ""
        if have == blob:
            return False
        if blob == "{}" and have not in ("", "{}"):
            return False
        os.makedirs(os.path.dirname(p), exist_ok=True)
        write_json(p, blob)
    except OSError:
        return False
    return True


def load_published_sources(path=None):
    """{source: {identifier: digest}} from the published map. Validated the
    same way an arriving report is, and for the same reason: THE OPACITY IS
    OURS TO ENFORCE. A hand-edited or half-written file must not be able to
    put a readable identity into a store key, which is what the digest exists
    to prevent. A missing or unreadable file is simply no map."""
    p = SOURCES_FILE if path is None else path
    try:
        with open(p) as f:
            blob = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(blob, dict):
        return {}
    out = {}
    for src, m in blob.items():
        if not isinstance(src, str) or not src or not isinstance(m, dict):
            continue
        keep = {k: v for k, v in m.items()
                if is_toplevel_identifier(k)
                and (v == "" or is_digest(v))}
        if keep:
            out[src] = keep
    return out


def adopt_published_sources():
    """Fill this process's map from the daemon's published one, ONCE.

    LAZY AND NOT PER VERB, deliberately. A list of the verbs that need it is
    a selector, and this tree's own rule is that a listed selector silently
    covers less the moment something is added: `restore`, `predict`, `verify`
    and `doctor` all resolve live foreign windows today and a fifth would be
    added without anybody remembering. Hooking the one lookup every reader
    goes through cannot go stale.

    A SOURCE ALREADY KNOWN IS NOT OVERWRITTEN, because a live trigger beats a
    published snapshot: the daemon's own map is the thing that produced the
    file, and after a reload the file is the only copy there is until the next
    refresh. That is a second thing this buys, measured at 33s of blindness
    after every reload.
    """
    global _SOURCES_ADOPTED
    if _SOURCES_ADOPTED:
        return 0
    _SOURCES_ADOPTED = True
    got = load_published_sources()
    n = 0
    for src, m in got.items():
        if not _SOURCE_WINDOWS.get(src):
            _SOURCE_WINDOWS[src] = dict(m)
            n += 1
    return n


# WHETHER THE SNAPSHOT'S CHROME SLOTS HAVE BEEN ADOPTED IN THIS PROCESS.
# Read-once for the same reason as the sources flag above.
_SNAP_SLOTS_ADOPTED = False


def adopt_snapshot_slots():
    """Fill chrome's view-to-slot cache from the daemon's snapshot, ONCE.

    THE SAME BLINDNESS THE SOURCES MAP EXISTS FOR, one app over. That cache
    is per PROCESS, filled by whoever resolved a view first and kept for the
    life of the view, so the daemon holds answers a one-shot verb cannot
    reach: Chrome records a title at NAVIGATION time, measured stale by two
    and a half hours, so a window whose title has since drifted is
    unresolvable from scratch while the daemon still has its slot.

    MEASURED ON manifold 2026-11-09, four owner chrome windows: the daemon
    stamped 4 of 4 as slots and a fresh process resolved 3, falling back to
    the RAW TITLE for the fourth. The matcher never looks a title up for an
    owned app, so that window was `unmatched-live` and its slot
    `unmatched-layout` in the dry run, absent from a prediction, and NOT
    PLACED by a hand-run `usher restore`. Reads were wrong and the one write
    path was safe, because `unidentified` already refuses to key on a title.

    NO NEW PUBLISH IS NEEDED, which is why this is small: a snapshot row
    already carries the wayfire view `id` and the `key` the daemon stamped
    for it, so `current.json` is both halves of the join already.

    THE FRESHNESS TEST IS EXACT RATHER THAN A HEURISTIC, and it has to be: a
    view id means nothing across compositor sessions, and a `chrome:win:<id>`
    from a previous BROWSER run names an id no live window has, which is the
    sticky-wrong-slot hazard rather than a miss. A snapshot written AFTER the
    running browser started cannot hold either, since Chrome's ids are minted
    per run and a client cannot outlive its compositor. With no browser
    running there is nothing to adopt for, so it declines."""
    global _SNAP_SLOTS_ADOPTED
    if _SNAP_SLOTS_ADOPTED:
        return 0
    _SNAP_SLOTS_ADOPTED = True
    started = browser_started()
    if not started:
        return 0
    snap = load_snapshot()
    when = snap.get("time") if isinstance(snap, dict) else None
    if not isinstance(when, (int, float)) or isinstance(when, bool):
        return 0
    if when <= started:
        return 0
    return seed_slots(
        (w.get("id"), w.get("key") or "")
        for w in (snap.get("windows") or [])
        if isinstance(w, dict) and not (w.get("source") or ""))


_SOURCE_FIRST = {}      # (source, view id) -> when first seen unreported


def _source_clock():
    return time.time()


def source_window_state(src, v, tlid=None):
    """What `src` has said about this window: None (NOT REPORTED YET), ""
    (reported, nothing to add) or a digest. THREE STATES, which is the point:
    a two-state answer cannot tell a window that will never get a per-window
    identity from one that has not been asked about yet, and the owner must
    not place the second from the source-alone key.

    JOINED ON `tlid`, the compositor's own instance toplevel-identifier,
    which both ends read for themselves. The title is not consulted and must
    not be: it is not a window identity, two windows can wear one, and the
    join would hold only for the interval between the two reads.

    STICKY ON A DIGEST ONLY: one the source has given is answered the same
    way for the life of the view, so a report that goes briefly absent costs
    nothing. "Nothing to add" is re-read every time, since a window the
    account could not resolve at one capture can be resolved at the next.
    """
    vid = v.get("id")
    if vid is not None and (src, vid) in _SOURCE_SLOT:
        return _SOURCE_SLOT[(src, vid)]
    # THE ONE LOOKUP EVERY READER GOES THROUGH, which is why the adoption
    # hangs here rather than on a list of verbs. See adopt_published_sources.
    adopt_published_sources()
    fps = _SOURCE_WINDOWS.get(src) or {}
    if not fps or not tlid or tlid not in fps:
        return None
    ident = fps[tlid]
    if ident and vid is not None:
        _SOURCE_SLOT[(src, vid)] = ident
    return ident


def source_pending(src, v, tlid):
    """Is this foreign window still WAITING for its account to say which
    window it is? Asked by `resolution`, and bounded by SOURCE_PENDING_S so a
    source that never reports costs placement quality and never a window's
    memory.

    Only a window with a toplevel-identifier can be reported on, so one
    without is never pending: nothing could ever answer for it."""
    if not tlid:
        return False
    if source_window_state(src, v, tlid) is not None:
        return False
    vid = v.get("id")
    if vid is None:
        return False
    first = _SOURCE_FIRST.setdefault((src, vid), _source_clock())
    return _source_clock() - first < SOURCE_PENDING_S


def forget_source_window(vid):
    """Drop a view's remembered identity. Called on view-unmapped, because a
    cache that only grows is a leak in a process that runs for weeks."""
    for k in [k for k in _SOURCE_SLOT if k[1] == vid]:
        del _SOURCE_SLOT[k]
    for k in [k for k in _SOURCE_FIRST if k[1] == vid]:
        del _SOURCE_FIRST[k]


def source_window_report(views, windows, gone=None):
    """How many of this source's windows the owner can now tell apart. PURE.

    A MEASUREMENT RATHER THAN A SILENT CAPABILITY, because the join rate is
    the whole question. It is reported per source so a rate of zero cannot
    read as "no such windows".

    IT STILL EARNS ITS KEEP NOW THAT THE JOIN IS THE COMPOSITOR'S OWN
    IDENTIFIER rather than two hashes of a live title. 17 of 17 agreed when
    that was measured on one box on one day, and the two ends read the field
    independently through two different protocols: a rate that drops is the
    only thing that would say so.

    THE SOURCES COME FROM BOTH SIDES, which is the promise above kept rather
    than merely stated: iterating the REPORTED side alone means a source that
    reported NOTHING is not mentioned, so "the account named none of its
    windows" is silent and reads exactly like "there are no such windows".
    Measured in the enclave rig, where that silence cost a VM boot and a
    purpose-written probe to learn what this line exists to say.

    AND EVERY WINDOW OF THE SOURCE COUNTS, not only chrome's. That filter was
    written when only a chrome slot was an acceptable identity; the account
    reports an opaque DIGEST for anything its own plugins can resolve now, so
    restricting the denominator hides a whole account whose windows are
    terminals.

    THREE NUMBERS, BECAUSE THE DISAGREEMENT IS ONLY ONE OF THEM. An
    identifier REPORTED and not found live is the two ends disagreeing and
    must never happen; a window here that the account named nothing for is
    ordinary (a single-window app needs no per-window identity), so it is
    reported beside the rate rather than counted as a miss.
    """
    out = []
    gone = _SOURCE_GONE if gone is None else gone
    for src in sorted(set(windows) | {s for s in map(source_of, views) if s}):
        if src in gone and src not in windows:
            # NOTHING WAS ASKED OF IT TO MEASURE: "0 of 0" would read as the
            # two ends disagreeing.
            out.append(f"{src}: not measured, its display was already gone")
            continue
        fps = windows.get(src) or {}
        mine = [v for v in views if source_of(v) == src]
        live = {toplevel_identifier_of(v) or "" for v in mine}
        hit = sum(1 for f in fps if f in live)
        out.append(f"{src}: {hit} of {len(fps)} reported identifier(s) match "
                   f"a live window ({len(mine)} here)")
    return out


def source_trigger_plan(rows):
    """The sources named by these windows, sorted. PURE.

    A SOURCE WITH NOTHING HERE IS NOT TRIGGERED AT ALL, which is what keeps a
    box with no enclaves silent and keeps usher from waking an account the
    human has never used on this desk.
    """
    return sorted({s for s in (source_of(w) for w in rows) if s})


def source_trigger(sources, action, run=None, hook=None, windows=None,
                   views=None):
    """Ask each source to capture or resume ITSELF. Returns how many accepted.

    `views`, when given, is the live view list, and each source is sent
    `pid <identifier> <pid>` for ITS OWN windows ON STDIN. See
    SOURCE_PID_WORD for why stdin and not the argv. A source gets only its
    own rows, which is not a privacy measure (it owns those processes) but
    keeps the question the account is asked about itself.

    NEVER FATAL AND NEVER SILENT. A missing hook is reported only when there
    is something it would have been asked, so a box with no other accounts
    gains no new line at every login, and a box with them never loses the
    reason nothing came back.

    `windows`, when given, is FILLED IN with {source: {identifier: digest}}
    from each report. An out-parameter rather than a second return value
    because the int return is what two callers read and what every check
    asserts on, and widening that for data most callers do not want is the
    shape this tree bans two copies of.
    """
    if action not in SOURCE_ACTIONS:
        raise ValueError(f"source_trigger: no such action {action!r}")
    if not sources:
        return 0
    # AN ACCOUNT HELD FOR THE NETWORK IS NOT ASKED TO CAPTURE: nothing of it
    # was started, so what it has open is not its desk, and a roster written
    # now would make the release (or the next login) start less.
    if action == "capture":
        _hs = held_sources()
        for src in sorted(set(sources) & _hs):
            logline(f"not asking {src} to capture: it is held for the "
                    "network, so what it has open is not its desk")
        sources = set(sources) - _hs
        if not sources:
            return 0
    path = SOURCE_TRIGGER_HOOK if hook is None else hook
    if not path or not os.access(path, os.X_OK):
        for src in sorted(sources):
            logline(f"cannot ask {src} to {action}: no source-trigger hook "
                    f"at {path}, and usher has no privilege to act as "
                    "another account")
        return 0
    def one(src):
        try:
            return _trigger_one(src, action, path, run, views, windows)
        except Exception as e:                                 # noqa: BLE001
            logline(f"source-trigger {action} for {src} failed: {e}")
            return 0
    srcs = sorted(sources)
    # A RESUME CAN WAIT (usher/ready.py), so each account waits on its own
    # thread: one account whose session is slow must not hold up another.
    if action != "resume" or len(srcs) < 2:
        return sum(one(src) for src in srcs)
    got = {}
    ths = [threading.Thread(target=lambda s=s: got.__setitem__(s, one(s)),
                            daemon=True) for s in srcs]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    return sum(got.values())


# AN ACCOUNT'S RESUME AS THE OWNER SEES IT (usher/ready.py). Runtime facts,
# written by whoever triggered (the daemon or a one-shot verb): who is being
# waited for now, by which process, and how each account's last resume
# ended. The tray shows a wait and a resume that could not start; doctor
# shows both; a restarted daemon asks again for a wait its predecessor
# was holding.
# (WAITING_FILE and RESUMED_FILE are with the other runtime files.)
# The outcomes somebody should know of (ready.LOUD), in two kinds:
# BLOCKED, the apps were NOT started (asking again waits again), and EARLY,
# they were started without the session saying it was ready (and after a
# heal, which ones should be restarted). CANCELLED is the owner's own doing,
# ENDING the session's, and UNWIRED starts as resumes always did.
RESUME_BLOCKED = tuple(o for o in ready.LOUD if o not in ready.LAUNCH)
RESUME_EARLY = tuple(o for o in ready.LOUD if o in ready.LAUNCH)
# A wait is shown only past this, so a session that is already ready does
# not flash the tray for the second the question takes.
WAIT_SHOWN_AFTER = 2.0
# The daemon's, set by the Watcher: called (source, outcome) when a resume
# reports how its wait ended. None in a one-shot verb.
SOURCE_WAIT_HOOK = None
_RESUME_LOCK = threading.Lock()


def _resume_put(path, src, value):
    """Set (or with None, drop) one source's row in a resume state file."""
    with _RESUME_LOCK:
        d = json_object(path) or {}
        if value is None:
            d.pop(src, None)
        else:
            d[src] = value
        if d:
            write_json(path, json.dumps(d, sort_keys=True))
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def mark_waiting(src, pid=None):
    """Record that this process is waiting on `src`'s resume, or with no
    pid, that it is not."""
    _resume_put(WAITING_FILE, src, None if pid is None
                else {"since": time.time(), "pid": pid})


def note_resumed(src, outcome):
    """Record how `src`'s last resume ended: (outcome, seconds, detail)."""
    _resume_put(RESUMED_FILE, src, {"at": time.time(),
                                    "outcome": outcome[0],
                                    "seconds": outcome[1],
                                    "detail": outcome[2]})


def note_healed(src, healed):
    """Add to `src`'s last resume how the wait after an early start ended:
    (outcome, seconds, [apps started early]). A row that is gone (a newer
    resume replaced it and was itself cleared) is left gone."""
    with _RESUME_LOCK:
        d = json_object(RESUMED_FILE) or {}
        row = d.get(src)
        if not isinstance(row, dict):
            return
        row.update({"healed": healed[0], "healed_after": healed[1],
                    "early": list(healed[2])})
        write_json(RESUMED_FILE, json.dumps(d, sort_keys=True))


def _rows_of(path):
    d = json_object(path) or {}
    return {k: v for k, v in d.items()
            if isinstance(k, str) and isinstance(v, dict)}


def load_waiting():
    """{source: {"since", "pid"}}, shape-checked."""
    return {k: v for k, v in _rows_of(WAITING_FILE).items()
            if isinstance(v.get("since"), (int, float))
            and isinstance(v.get("pid"), int)}


def load_resumed():
    """{source: {"at", "outcome", "seconds", "detail"}}, shape-checked."""
    return {k: v for k, v in _rows_of(RESUMED_FILE).items()
            if v.get("outcome") in ready.OUTCOMES}


def waiting_names(waiting=None, now=None):
    """The accounts waited for long enough to show. PURE given its args."""
    now = time.time() if now is None else now
    w = load_waiting() if waiting is None else waiting
    return sorted(k for k, v in w.items()
                  if now - v["since"] >= WAIT_SHOWN_AFTER)


def blocked_names(resumed=None):
    """The accounts whose last resume could not start their apps."""
    r = load_resumed() if resumed is None else resumed
    return sorted(k for k, v in r.items()
                  if v["outcome"] in RESUME_BLOCKED)


def early_names(resumed=None):
    """The accounts whose apps started before their session said it was
    ready (RESUME_EARLY). Asking again clears it: a ready session then
    reports READY and starts nothing twice."""
    r = load_resumed() if resumed is None else resumed
    return sorted(k for k, v in r.items()
                  if v["outcome"] in RESUME_EARLY)


def attention_names():
    """Every account a release asks again: blocked, then early."""
    r = load_resumed()
    return sorted(set(blocked_names(r)) | set(early_names(r)))


def orphaned_waits(waiting=None, now=None, alive=None):
    """The accounts a DEAD process was waiting on, within the expiry: a
    daemon that restarted mid-wait asks these again. The account's waiter
    ended with its pipe, so asking again cannot start anything twice."""
    now = time.time() if now is None else now
    w = load_waiting() if waiting is None else waiting
    alive = alive or (lambda pid: os.path.exists(f"/proc/{pid}"))
    return sorted(k for k, v in w.items()
                  if now - v["since"] < ready.EXPIRY
                  and not alive(v["pid"]))


# HOW LONG A TRIGGER MAY TAKE. A capture answers at once; a resume may wait
# for the account's session (ready.EXPIRY), and is given a margin past it so
# the account, not this timeout, is what ends the wait.
SOURCE_TRIGGER_TIMEOUT = 30
SOURCE_RESUME_MARGIN = 60


def _trigger_one(src, action, path, run, views, windows):
    """Ask one source; 1 if it accepted. source_trigger's body."""
    # ONE SOURCE'S ROWS ONLY, and an empty string rather than None so
    # the child always gets a CLOSED stdin: a child that reads stdin with
    # nothing attached would inherit ours and block, and this runs from
    # the capture loop.
    _in = "" if views is None else "".join(
        ln + "\n" for ln in source_pid_lines(views, src))
    resume = action == "resume"
    if resume:
        mark_waiting(src, os.getpid())
    try:
        if resume and run is None:
            r = _stream_resume(src, [path, src, action], _in)
        else:
            r = (subprocess.run if run is None else run)(
                [path, src, action], capture_output=True, text=True,
                timeout=(ready.EXPIRY + SOURCE_RESUME_MARGIN if resume
                         else SOURCE_TRIGGER_TIMEOUT), input=_in)
    finally:
        if resume:
            mark_waiting(src, None)
    _ro = ready.parse_outcome(r.stdout) if resume else None
    if _ro:
        note_resumed(src, _ro)
        # THE DAEMON'S EDGE: a wait that ended ready is when that account's
        # windows are about to map, so place mode is armed for them.
        _hook = SOURCE_WAIT_HOOK
        if _hook is not None:
            try:
                _hook(src, _ro)
            except Exception as e:                             # noqa: BLE001
                logline(f"resume hook for {src} failed: {e}")
    # A HEAL IN WHAT CAME BACK: only from an injected run, which returns
    # the whole output at once (a streamed one hears it on its own thread).
    _h = ready.parse_healed(r.stdout) if _ro else None
    if _h:
        source_healed(src, _h)
    _gone = (parse_source_gone(r.stdout) if action == "capture"
             else False)
    if _gone is not False and r.returncode != 0:
        _SOURCE_GONE.add(src)
        logline(f"  {src} capture: its display is already gone, so it "
                f"keeps the roster it has"
                + ("" if _gone is None
                   else f", captured {human_age(_gone)} ago"))
        return 0
    if action == "capture":
        _SOURCE_GONE.discard(src)
    if r.returncode != 0:
        if _ro and _ro[0] not in ready.LAUNCH:
            logline(f"  {src} {action}: NOT STARTED, its session "
                    f"{_ro[0]} after {_ro[1]:.0f}s: {_ro[2][:140]}")
        logline(f"source-trigger {action} for {src} refused (rc "
                f"{r.returncode}): {(r.stderr or '').strip()[:160]}")
        return 0
    _announce(f"asked {src} to {action}")
    if _ro and _ro[0] in RESUME_EARLY:
        logline(f"  {src} {action}: STARTED WITHOUT A READY SESSION "
                f"({_ro[0]} after {_ro[1]:.0f}s: {_ro[2][:110]}); "
                f"watching for it to become ready")
    elif _ro and _ro[0] != ready.UNWIRED:
        logline(f"  {src} {action}: its session was ready after "
                f"{_ro[1]:.1f}s ({_ro[2][:120]})")
    elif _ro:
        logline(f"  {src} {action}: no readiness target is configured "
                f"there, so it started at once")
    # AND RELAY WHAT IT SAID, which is not a nicety: the far side writes
    # its own watch.log inside a home THIS user cannot read, so dropping
    # its stdout on success leaves no record here at all of what happened.
    # "asked titan to resume" with nothing after it is indistinguishable
    # from a resume that found no roster, refused every app, or launched
    # something that died, and those are exactly the cases somebody reads
    # this log to tell apart.
    #
    # SAFE TO RELAY, checked rather than assumed: the far side prints
    # APP-IDS and desktop `Exec=` commands and never a window title, and
    # both are already in the owner's store. A title would be that
    # account's content and is redacted at the source.
    #
    # THE TWO STREAMS NEED DIFFERENT CAPS, and one cap for both HID HALF
    # OF A REAL RESUME: the far side prints two lines per app, so a
    # four-app roster emits eight and a cap of four relayed the first two
    # apps. Measured on manifold 2026-11-03, where the log read as two
    # launches while four windows came back, which is the shape that
    # invites a hunt for a mystery there is none of.
    #
    # So stdout is capped at what the far side can legitimately say, which
    # the ROSTER bounds (two lines per app, and an account runs tens of
    # apps at most), while stderr stays tight because nothing bounds it: a
    # traceback or a chatty provider must not turn the log into the
    # problem. stderr is relayed at all because "worked, with a complaint"
    # is a case a bare rc hides.
    _w = parse_source_windows(r.stdout)
    if _w:
        # RECORDED WHETHER OR NOT THE CALLER ASKED, because the cache is
        # what `resolution` reads and the caller's interest in the map is
        # a separate question from the daemon needing it.
        set_source_windows(src, _w)
        if windows is not None:
            windows[src] = _w
    _rk = parse_source_rekey(r.stdout)
    if _rk:
        # LEFT FOR THE WORKER, which owns the store. Merged rather than
        # replaced, so a binding reported while the previous one is still
        # undrained is not lost.
        _SOURCE_REKEY.setdefault(src, {}).update(_rk)
    _ow = parse_source_owed(r.stdout) if action == "capture" else 0
    if _ow:
        _SOURCE_OWED[src] = _ow
    for _stream, _txt, _cap in (("", r.stdout, SOURCE_RELAY_LINES),
                                ("stderr: ", r.stderr, 4)):
        _lines = (_txt or "").strip().splitlines()
        if not _stream:
            _lines = relay_lines(_lines)
        for _ln in _lines[:_cap]:
            logline(f"  {src} {action}: {_stream}{_ln.strip()[:150]}")
        if len(_lines) > _cap:
            logline(f"  {src} {action}: {_stream}... and "
                    f"{len(_lines) - _cap} more line(s)")
    return 1


def _stream_resume(src, argv, _in):
    """Run a resume and return at the end of its LAUNCH PHASE (the account's
    `phase launched <n> <rc>` line) or its exit, as a CompletedProcess with
    what it said so far and the phase's rc. What it says after the phase
    (the heal wait's `healed` line) is read on a thread and handed to
    source_healed. The whole run is bounded: past twice the expiry plus the
    margin it is killed, which also ends a heal wait nobody hears.

    Closing our end is the account's cancel (ready.cancelled), so a daemon
    that exits mid-wait stops the account's wait with it."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    killer = threading.Timer(2 * ready.EXPIRY + SOURCE_RESUME_MARGIN,
                             p.kill)
    killer.daemon = True
    killer.start()
    err = []
    et = threading.Thread(target=lambda: err.extend(p.stderr), daemon=True)
    et.start()
    try:
        p.stdin.write(_in)
        p.stdin.close()
    except OSError:
        pass
    out, phase = [], None
    for ln in p.stdout:
        out.append(ln)
        phase = ready.parse_phase(ln)
        if phase:
            break
    if phase is None:
        p.wait()
        killer.cancel()
        et.join()
        return subprocess.CompletedProcess(argv, p.returncode,
                                           "".join(out), "".join(err))
    # STILL RUNNING (a heal wait), or about to exit: what it printed on
    # stderr before the phase line is in the pipe already, so a moment is
    # enough to have it for the log.
    et.join(0.5)

    def rest():
        more = list(p.stdout)
        p.wait()
        killer.cancel()
        h = ready.parse_healed("".join(more))
        if h:
            source_healed(src, h)
    threading.Thread(target=rest, daemon=True).start()
    return subprocess.CompletedProcess(argv, phase[1], "".join(out),
                                       "".join(err))


def source_healed(src, h):
    """An account whose apps started early reports how the wait after it
    ended: record it, and say loudly which apps came up before the session
    was ready (they may have read it wrong for good: restarting them is
    what fixes that)."""
    try:
        note_healed(src, h)
    except OSError as e:
        logline(f"cannot record how {src}'s session wait ended: {e}")
    apps = ", ".join(h[2]) or "nothing"
    if h[0] == ready.READY:
        logline(f"{src}: ITS SESSION IS READY NOW, {h[1]:.0f}s after its "
                f"apps were started; started before it was: {apps}. "
                f"Restart those; `usher release` clears this")
    else:
        logline(f"{src}: its session did not become ready ({h[0]} after "
                f"{h[1]:.0f}s); started without it: {apps}")
    _hook = SOURCE_WAIT_HOOK
    if _hook is not None:
        try:
            _hook(src, None)
        except Exception as e:                                 # noqa: BLE001
            logline(f"resume hook for {src} failed: {e}")


def relay_lines(lines):
    """A source's stdout as it is relayed into the log: the `rekey` pairs
    as ONE count line, everything else as it came. PURE.

    THE PAIRS BURIED THE ONE LINE THAT SAYS WHY. An account binds every id
    of its previous runs to the current ones, so a dozen windows report
    eighty opaque pairs, the relay cap took them all, and the
    "could not follow window" lines that come after (the reason a window
    came back unnamed) were cut as "... and N more line(s)", twice on one
    evening (dragonfly 2026-12-11 20:20, 20:57). A pair is two digests and
    says nothing on its own; how many there were is what a reader wants."""
    rk = [ln for ln in lines if ln.split(None, 1)[:1] == [SOURCE_REKEY_WORD]]
    # THE READINESS LINE is said once, in words, by _trigger_one
    out = [ln for ln in lines
           if ln.split(None, 1)[:1] != [SOURCE_REKEY_WORD]
           and ready.parse_outcome(ln) is None
           and ready.parse_phase(ln) is None
           and ready.parse_healed(ln) is None]
    if rk:
        out.append(f"{len(rk)} {SOURCE_REKEY_WORD} pair(s)")
    return out


# --- the OTHER side of that seam: this account's own roster ----------------
# Everything above is the OWNER asking a source to act. These two verbs are
# what the source RUNS, as itself, and they are the half that makes the ask
# safe: the record of what an account had open is written BY that account, in
# its own home, which the owner can neither read nor write. So the owner
# supplies a TRIGGER and never CONTENT, and cannot introduce an app the human
# did not run inside the enclave. An app-id list crossing the boundary was the
# first design and it was an escalation: a recognised terminal app-id resolves
# to a terminal, and arbitrary code as the enclave user is exactly what the
# account boundary exists to prevent.
#
# A ROSTER AND NOT A LAYOUT, because that is all there is to be had. NO
# WAYLAND PROTOCOL EXPOSES A WINDOW'S POSITION, not even to the window's own
# client (`xdg_toplevel.configure` is width, height and states), and the
# compositor that does know is reachable only over an IPC socket sitting in
# the session user's 0700 runtime dir. So this side can neither read a
# position nor act on one, and the owner doing all the placing is the only
# split available. Hence two verbs of their own rather than `save` and
# `restore` meaning something different depending on who typed them: one name
# for two operations is the split this package already made once.
# NOT because of the security-context allowlist, which an earlier version of
# this comment cited: that filters wayland GLOBALS and never governed the IPC
# socket at all.
#
# PLACEMENT IS STILL THE OWNER'S, and nothing here duplicates it. The owner's
# daemon sees every window on the desk, enclave windows included, and already
# keys and places them by source. This only ever STARTS things.
#
# NO ARGUMENTS, EVER. Both verbs discover everything: who they are from the
# euid, which windows are theirs from the compositor's own filtering, what to
# start from their own roster. That is what lets the sudoers grant name a
# fixed command with no wildcard and nothing to validate.
ROSTER_VERSION = 1


def roster_path():
    return os.path.join(STATE, "roster.json")


def save_roster(apps, when=None, path=None, windows=None, hosts=None,
                owed=None, offered=None):
    """Record which apps this account has open. Returns what was written.

    `windows` is one row per window THIS ACCOUNT CAN DESCRIBE:
    `{"app_id", "key", "cmd"}`, which is exactly the subset of a snapshot row
    that the relaunchers read (`saved_key`, `mux_cmd_of_saved`), so the
    account's resume runs the SAME code the owner's does over the same shape.

    AN APP-ID ALONE IS NOT ENOUGH FOR A TERMINAL, which is why this exists:
    `kitty` resolves to a bare shell at $HOME, so the window came back having
    forgotten both its directory and the mux session it was showing.

    ADDITIVE, SO NO VERSION BUMP AND NOTHING RELEARNS. A roster without the
    field reads exactly as it did, and a bump would cost one login where this
    account's desk does not come back at all.

    NO TITLE AND NO GEOMETRY. A title is this account's content and is
    redacted everywhere else, so it must not reappear here; geometry is the
    OWNER's job and sending it back would be a second copy of the slot.

    `hosts` is {app-id: [[pid, starttime], ...]}, the processes that drew
    each app's windows, `owed` the app-ids kept although no window shows
    them, and `offered` those a resume has asked for (see `roster_carry`).
    All additive, like `windows`.
    """
    kept = sorted({a for a in apps if a})
    rows = [{"app_id": w.get("app_id") or "",
             "key": w.get("key") or "",
             "cmd": w.get("cmd") or None}
            for w in (windows or [])
            if (w.get("app_id") or "") and (w.get("key") or "")]
    p = roster_path() if path is None else path
    os.makedirs(os.path.dirname(p), exist_ok=True)
    blob = {"version": ROSTER_VERSION,
            "when": time.time() if when is None else when,
            "apps": kept}
    if rows:
        blob["windows"] = rows
    if hosts:
        blob["hosts"] = hosts
    if owed:
        blob["owed"] = sorted(set(owed))
    if offered:
        blob["offered"] = sorted(set(offered))
    write_json(p, json.dumps(blob, indent=2))
    return kept


def read_roster(path=None):
    """(blob, why) from this account's roster file. ONE PARSE, read by both
    `load_roster` and `roster_windows`, so the two cannot come to disagree
    about whether a file is readable."""
    p = roster_path() if path is None else path
    try:
        with open(p) as f:
            blob = json.load(f)
    except FileNotFoundError:
        return None, (f"no roster at {p}, so this account has never been "
                      "captured: nothing can be brought back yet")
    except (OSError, ValueError) as e:
        return None, f"cannot read the roster at {p}: {e}"
    if not isinstance(blob, dict):
        return None, f"the roster at {p} is not an object"
    got = blob.get("version")
    if got != ROSTER_VERSION:
        return None, (f"the roster at {p} is version {got!r} and this usher "
                      f"writes {ROSTER_VERSION}")
    return blob, ""


def load_roster(path=None):
    """(apps, why) from this account's roster.

    THREE STATES AND NOT TWO. An empty list with why == "" means the account
    was captured and had nothing open; why != "" means it could not be read at
    all, and the caller must not start anything on the strength of that.
    """
    blob, why = read_roster(path)
    if why:
        return [], why
    apps = blob.get("apps")
    if not isinstance(apps, list):
        p = roster_path() if path is None else path
        return [], f"the roster at {p} carries no app list"
    return sorted({a for a in apps if isinstance(a, str) and a}), ""


def roster_age(path=None, now=None):
    """How long ago this account was captured, in seconds, or None.

    THE SEVENTH PUBLISHED-AND-NEVER-READ FIELD. `save_roster` has stamped
    `when` since the roster existed and nothing read it, which is the shape
    these notes count after the milestones, `wid`, the SNSS window id, the
    URL rules, five snapshot fields and `recording`.

    AND ITS AGE IS THE ONE FACT THAT INTERPRETS A RESUME. The roster is all
    that stands between a REFUSED logoff capture and a restored desk, and
    this fleet has had that state: three `source-trigger capture ... refused`
    lines, the roster surviving from an earlier capture, and the login
    correctly restoring from it. Reading `asked for 1 of 3 missing app(s)` a
    reader cannot tell a roster written a minute ago from one written six
    days ago, and only the second explains a shortfall.

    IT DISCLOSES NOTHING NEW ACROSS THE BOUNDARY, which is what makes it
    free to relay: the owner's own daemon is what TRIGGERS every capture, so
    it already knows when the last one happened. The roster itself never
    crosses at all, living in this account's own 0700 state.

    NONE RATHER THAN A GUESS for a roster with no `when` (one written before
    the field, or by hand), a `when` that is not a number, and a FUTURE
    instant, which a clock step produces and which `read_status` guards for
    the same reason. A bool is an int in Python, so it is excluded by name
    or `True` dates a roster to 1970.

    IT REPORTS AND DOES NOT DECIDE. No threshold has been measured, and a
    verb that refused a stale roster would cost the desk to prevent a window
    somebody then reopens."""
    blob, why = read_roster(path)
    if why:
        return None
    w = blob.get("when")
    if isinstance(w, bool) or not isinstance(w, (int, float)):
        return None
    age = (time.time() if now is None else now) - float(w)
    return age if age >= 0 else None


def roster_windows(path=None):
    """The per-window rows, each `{"app_id", "key", "cmd"}`. [] when the roster
    has none, which is every roster written before this existed.

    NORMALISED ON THE WAY OUT rather than trusted, and the fixture for it is a
    HAND-WRITTEN file rather than a round trip: a filter only ever fed its own
    writer's output is tested by nothing, which this suite has been caught by
    once already.
    """
    blob, why = read_roster(path)
    if why or not isinstance(blob.get("windows"), list):
        return []
    out = []
    for r in blob["windows"]:
        if not isinstance(r, dict):
            continue
        app, key, cmd = r.get("app_id"), r.get("key"), r.get("cmd")
        if not isinstance(app, str) or not app:
            continue
        if not isinstance(key, str) or not key:
            continue
        if cmd is not None and (not isinstance(cmd, str) or not cmd):
            continue
        out.append({"app_id": app, "key": key, "cmd": cmd})
    return out


def roster_plan(saved, live):
    """The apps to start: remembered, and not up now. PURE, so the decision
    is checkable with no compositor and no other account."""
    return sorted({a for a in saved if a} - {a for a in live if a})


ROSTER_OWED_WORD = "owed"
# `owed <n>`: what a capture prints when its browser is running and n Chrome
# app windows it took down are still closed, so the owner asks for a resume.


def roster_hosts(rows, pids, stamp=None):
    """{app-id: [[pid, starttime], ...]}: the processes drawing each app's
    windows now. PURE given /proc (`stamp` is `_pid_stamp`). The starttime
    is what makes "that process has exited" safe to ask later: a pid can be
    reused, a (pid, starttime) cannot."""
    stamp = _pid_stamp if stamp is None else stamp
    out = {}
    for r in rows:
        a, p = r.get("app_id"), (pids or {}).get(r.get("identifier"))
        if not a or isinstance(p, bool) or not isinstance(p, int) or p <= 0:
            continue
        st = stamp(p)
        if st:
            out.setdefault(a, set()).add((st[0], str(st[1])))
    return {a: sorted([list(x) for x in v]) for a, v in sorted(out.items())}


def _host_alive(st):
    """Is the process recorded as `[pid, starttime]` still running, and
    still ours? A reused pid has another starttime."""
    try:
        pid, start = int(st[0]), str(st[1])
    except (TypeError, ValueError, IndexError):
        return False
    return _pid_stamp(pid) == (pid, start) and own_pid(pid)


def roster_carry(blob, live, alive=None):
    """The Chrome app windows to keep in the roster though no window shows
    them: [app-id]. PURE but for `alive` (`_host_alive`).

    WHY. A Chrome app window (Gmail, Calendar) lives in the BROWSER process,
    so when Chrome exits it closes too, and a restarted Chrome reopens only
    its browser windows: `--restore-last-session` does not bring app windows
    back, and neither does Chrome's own restore. The roster is what starts
    them at a login, so a capture that replaced it after a mid-session
    restart forgot them for good (dragonfly 2026-12-21: Gmail and Calendar
    left the work account's roster at 13:54, with Chrome back up).

    THE TEST IS THE HOST PROCESS. An app window gone while the process that
    drew it is still running is one you closed, and it is dropped as always.
    One gone together with its process went away under you, and is OWED.

    ONCE, THEN IT IS DROPPED. A resume marks what it was owed as `offered`
    (`roster_mark_offered`), and an offered app still closed at the next
    capture is let go, so a launch that keeps failing, or a window you close
    again, cannot come back for ever. `blob` is the last roster, `live` the
    app-ids with a window now."""
    if not isinstance(blob, dict):
        return []
    alive = _host_alive if alive is None else alive
    live = {a for a in live if a}
    hosts = blob.get("hosts") if isinstance(blob.get("hosts"), dict) else {}
    owed = set(blob.get("owed") or [])
    offered = set(blob.get("offered") or [])
    out = []
    for a in blob.get("apps") or []:
        if not isinstance(a, str) or a in live or not is_app_window_id(a):
            continue
        if a in owed:
            if a not in offered:
                out.append(a)
            continue
        hs = [h for h in (hosts.get(a) or []) if isinstance(h, list)]
        if hs and not any(alive(h) for h in hs):
            out.append(a)
    return sorted(set(out))


def roster_mark_offered(path=None):
    """Record that every app the roster owes has now been asked for, so the
    next capture lets go of any that did not come back. Returns them."""
    blob, why = read_roster(path)
    if why or not blob.get("owed"):
        return []
    owed = sorted({a for a in blob["owed"] if isinstance(a, str) and a})
    apps, _w = load_roster(path)
    save_roster(apps, when=blob.get("when"), path=path,
                windows=roster_windows(path), hosts=blob.get("hosts"),
                owed=owed, offered=owed)
    return owed


def roster_saved(apps, live, windows=None):
    """The saved rows to hand the relaunchers. PURE.

    TWO KINDS, AND THE PER-WINDOW ONES WIN. A row describing a window (an
    app-id, its identity and its command) is strictly better than an app-id
    on its own, so an app with rows contributes those and nothing else; an
    app with none falls back to the app-id row that is all this ever had.

    THE APP-ID ROWS ARE STILL FILTERED BY LIVENESS and the per-window rows
    are NOT, deliberately: "is this app up" is the only question an app-id
    can answer, where a window row lets the relaunchers ask the sharper one
    they are built for ("how many windows was I running THIS command in, and
    how many are up?"), which they do against the live views themselves.
    """
    rows = [dict(r) for r in (windows or []) if r.get("app_id")]
    named = {r["app_id"] for r in rows}
    return rows + [{"app_id": a} for a in roster_plan(apps, live)
                   if a not in named]


def roster_launch(apps, live, spawn=None, windows=None, seen=None):
    """Start each remembered app of this account's that is not running.

    THROUGH THE SAME MACHINERY THE OWNER USES, so the standing invariant holds
    on this side too: the only command usher ever runs is an `Exec=` out of a
    desktop file it read. Here that registry is the ENCLAVE'S OWN, which is
    the whole point, since the owner cannot read it and so must not be the one
    resolving an app-id into a command.

    DELIBERATELY NOT `launch_missing`, whose last step asks every OTHER source
    to start its own apps. An account reached through that seam must not reach
    back through it: one enclave triggering another is a loop, and nothing
    here is the owner.

    A ROW CAN NOW CARRY `key` AND `cmd`, which is what brings a TERMINAL
    back: the app-id alone resolves to a bare shell at $HOME, so the window
    returned having forgotten its directory and its mux session. See
    `roster_saved` for how the two kinds of row combine.

    AND `seen` IS THE LIVE VIEWS WITH THEIR PIDS when the caller has them,
    because that is what lets `mux_candidates` count per COMMAND rather than
    per app: two mux terminals and one of them up is a shortfall of one
    SPECIFIC command, and an app-id can only say "kitty is running".
    """
    saved = roster_saved(apps, live, windows)
    if not saved:
        return 0
    if seen is None:
        seen = [{"app-id": a, "pid": -1} for a in live if a]
    n = 0
    # ARMED BEFORE THE PLUGINS RUN, because ChromePlugin starts the browser
    # and that is the app this exists for: arming after the loop covered
    # three of the four and left the main one launching the old way.
    global _SESSION_LAUNCH, _SPAWN_WATCH
    watch = [] if spawn is None else None
    if watch is not None:
        _SESSION_UNITS.clear()
        _SESSION_LAUNCH = True
        _SPAWN_WATCH = _spawn_watched(watch)
    # ONE SNAPSHOT OF THE REGISTRY, used for both the loop and the claim,
    # so `started`'s keys and the owner lookup cannot be different objects.
    pl = list(plugins())
    started = {}
    for p in pl:
        try:
            started[p] = p.relaunch_missing(saved, seen)
            n += launched_count(started[p])
        except Exception as e:                                 # noqa: BLE001
            logline(f"relaunch ({getattr(p, 'name', '?')}) error: {e}")
            # A RAISE IS NOT "IT STARTED NOTHING". The plugin may have
            # launched some of its apps before failing, so its claim is left
            # whole and the default does not touch them: the same safe
            # direction `launched_apps` takes for the old contract.
            started[p] = None
    # A RELAUNCHED APP'S STDERR IS KEPT, BRIEFLY, which is the one thing that
    # makes an instant death diagnosable. `desktop_relaunch_missing` sends it
    # to DEVNULL, so an app that starts and exits in 100ms leaves NOTHING
    # anywhere: measured on manifold, four enclave apps died in 0.05 to 0.27
    # seconds with not one line in the journal, and the only way to see it at
    # all was polling /proc from outside.
    #
    # THIS SIDE IS WHERE IT MATTERS, because the enclave's apps are started
    # from a sudo with almost no session environment, where the owner's are
    # started by a daemon that has one. So the failure is plausible here and
    # has never happened there.
    # AN INJECTED SPAWN ALWAYS WINS, which is what keeps the suite from
    # launching anything real: watching is only for the production path.
    try:
        # THE DEFAULT GETS WHAT THE PLUGINS DID NOT START. A plugin keyed on
        # a recorded command no-ops over an app-id-only row, and its CLAIM
        # would otherwise be the only thing standing between the app and the
        # one mechanism that can start it.
        #
        # ASKED ABOUT WHAT WE HANDED THE PLUGINS, not about a separately
        # computed "missing" list: the two can differ now that a per-window
        # row bypasses the liveness filter, and the question is about the
        # rows the loop above actually saw.
        n += launched_count(desktop_relaunch_missing(
            saved, seen, spawn,
            claimed=roster_claimed(
                sorted({r["app_id"] for r in saved if r.get("app_id")}),
                started, pl)))
    except Exception as e:                                     # noqa: BLE001
        logline(f"relaunch (desktop default) error: {e}")
    if watch:
        _report_quick_deaths(watch)
    return n


# ARMED ONLY FOR THIS ACCOUNT'S OWN RESUME. A module flag rather than an
# argument because the two launch sites are SHARED with the owner's restore
# (ChromePlugin's browser start and the registry default), and threading a
# launcher through a plugin's documented `relaunch_missing` signature to say
# one thing would be a worse trade. Safe as a global because `_source-resume`
# is a ONE-SHOT process: it is set once, before anything launches, and the
# daemon never sets it.
_SESSION_LAUNCH = False
# The stderr-keeping spawn, when one is armed. Same reasoning as the flag
# above: the two launch sites are shared with the owner's restore, so the
# enclave-only behaviour is armed here rather than threaded through a
# plugin's signature.
_SPAWN_WATCH = None


def _session_env():
    """The environment a launched app should get, with XDG_RUNTIME_DIR
    DERIVED when we were not told one.

    `sudo` strips the caller's environment (measured: five variants of the
    trigger produced byte-identical app stderr), so an app started from one
    has no runtime dir and therefore no way to reach its own user bus. The
    spec DEFINES that path per uid, so this is a derivation and not a guess,
    and it is only filled in when the directory actually exists.
    """
    env = dict(os.environ)
    if not env.get("XDG_RUNTIME_DIR"):
        cand = toplevels.standard_runtime_dir()
        if os.path.isdir(cand):
            env["XDG_RUNTIME_DIR"] = cand
    return env


def _session_spawn(argv):
    """Start argv inside THIS account's own systemd user session.

    (ok, detail). The point is the ENVIRONMENT: a transient unit is started
    by the account's own user manager and inherits that manager's
    environment, which is the session the account really has. An app started
    as a bare child of a `sudo` inherits almost nothing instead, and dies:
    measured on manifold, Chrome and Slack both chose the X11 ozone backend,
    found no X display, and exited in under 0.3s.

    SO THE ENVIRONMENT IS INHERITED RATHER THAN LISTED, which is the whole
    reason for this shape. Enumerating the variables an app needs would be a
    copy of another component's facts maintained here, and the copy nobody
    looks at is the one that drifts.

    SYNCHRONOUS ON PURPOSE: `systemd-run` registers the unit and returns, so
    its exit status says whether the app was STARTED, which a bare spawn
    cannot tell us at all. A failure here is reported and falls back.
    """
    runner = shutil.which("systemd-run")
    if not runner:
        return False, "systemd-run is not installed"
    unit = session_unit_name(argv, _SESSION_UNITS)
    try:
        r = subprocess.run(
            [runner, "--user", "--quiet", "--collect", f"--unit={unit}",
             "--"] + list(argv),
            capture_output=True, text=True, timeout=20, env=_session_env())
    except Exception as e:                                     # noqa: BLE001
        return False, f"systemd-run could not run: {e}"
    if r.returncode != 0 and "already" in (r.stderr or ""):
        # THE SAME LAUNCH IS STILL RUNNING (an earlier resume's): systemd
        # refuses the name, which is the duplicate refused, not a failure.
        # Reported as done so nothing falls back to a direct start.
        return True, f"already running as {unit}"
    if r.returncode != 0:
        return False, (f"systemd-run rc={r.returncode}: "
                       f"{(r.stderr or '').strip()[:140]}")
    return True, "started in this account's own session"


# THE UNIT NAME A LAUNCH GETS, so the same launch asked for twice is one
# unit: the command's digest and its occurrence in this resume (two windows
# of one command are two units). Counted per resume (reset when armed).
_SESSION_UNITS = {}


def session_unit_name(argv, counts):
    """`usher-launch-<command>-<digest>-<n>`, the n-th launch of this exact
    argv in this resume. PURE but for `counts`, which it advances."""
    key = "\0".join(argv)
    counts[key] = counts.get(key, 0) + 1
    base = re.sub(r"[^A-Za-z0-9_.-]", "_",
                  os.path.basename(argv[0]) if argv else "app")[:40]
    dig = hashlib.sha256(key.encode()).hexdigest()[:10]
    return f"usher-launch-{base}-{dig}-{counts[key]}"


def app_spawn(argv, watch=None, env=None):
    """THE one place an app is started, so a launch policy has one home.

    Direct and unchanged for the owner's restore, where this process already
    has a full session environment and the current behaviour works. Routed
    through the account's own session manager for a sudo'd enclave resume,
    where it does not and does not.

    TERMINALS GO THROUGH HERE TOO (T13): a kitty started as a bare child of
    the sudo had no session bus and no runtime dir, so everything started
    FROM it (Zoom's tray, the portal, the keyring) inherited that. `env` is
    for the direct path only: a session-spawned unit takes its environment
    from the account's manager, which is the point.
    """
    if _SESSION_LAUNCH:
        ok, why = _session_spawn(argv)
        _announce(f"  via session: {why}")
        if ok:
            return
    if watch is None:
        subprocess.Popen(argv, start_new_session=True, env=env,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return
    watch(argv)


def _spawn_watched(watch):
    """A spawn that keeps each child's stderr in a temp file for a moment.

    Returns a callable of the shape `desktop_relaunch_missing` expects, and
    records (proc, path, argv) so the caller can report whatever died fast.
    """
    import tempfile

    def _spawn(argv):
        fh = tempfile.NamedTemporaryFile(
            prefix="usher-relaunch-", suffix=".err", delete=False)
        proc = subprocess.Popen(argv, start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=fh)
        fh.close()
        watch.append((proc, fh.name, argv))
    return _spawn


def _report_quick_deaths(watch, grace=3.0, lines=4, width=150):
    """Log the stderr of anything that exited within `grace` seconds.

    ONE BOUNDED WAIT FOR THE WHOLE SET, not one per app, so a login costs a
    few seconds once rather than a few per app. An app still RUNNING is the
    normal case and says nothing: its file is removed and its stderr goes
    nowhere from then on, which is the pre-existing behaviour and the reason
    this cannot grow without bound.
    """
    time.sleep(grace)
    for proc, path, argv in watch:
        rc = proc.poll()
        try:
            if rc is not None:
                # _announce, NOT logline, and this is the whole reason it
                # matters: on the enclave side `logline` writes into THAT
                # ACCOUNT'S state dir, inside a 0700 home the session user
                # cannot open. A death reported only there is reported
                # nowhere a reader can reach. Only STDOUT crosses, because
                # the trigger relays it.
                #
                # MADE THIS EXACT MISTAKE ONE COMMIT AFTER FIXING IT. The
                # relay exists because the far side's log is unreadable, and
                # then the first diagnostic added to the far side used the
                # log. Anything the enclave verbs want a human to see must
                # be announced.
                _announce(f"relaunch DIED rc={rc} within {grace:g}s: "
                          f"{' '.join(argv)[:120]}")
                with open(path, errors="replace") as fh:
                    tail = [ln.strip() for ln in fh if ln.strip()][-lines:]
                for ln in tail:
                    _announce(f"  its stderr: {ln[:width]}")
                if not tail:
                    _announce("  its stderr: (nothing at all)")
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)


# How long to wait for the owner's relayed pids. A BUDGET RATHER THAN A
# HEURISTIC: `subprocess.run(input=...)` writes the whole thing and closes
# before it waits for us, so the data and the EOF are already in the pipe by
# the time this verb starts, and anything not here in two seconds is not
# coming.
STDIN_WAIT = 2.0


def _read_stdin(deadline=None):
    """Everything on stdin, or "" if there is none. Never raises, NEVER
    BLOCKS INDEFINITELY.

    A TTY IS READ AS NOTHING, which is what keeps the verb usable by hand: a
    human running it in a terminal must not have it wait for input that is
    never coming.

    AND THE BOUND IS NOT BELT AND BRACES. A plain `sys.stdin.read()` returns
    at once on the relay's closed pipe and HANGS FOR EVER on an inherited one
    that nobody will close, which is what a miswired shim or a hand-run from
    a pipeline gives it. The owner's own `timeout=30` would mask that as a
    refused trigger with no cause; from a terminal there is no bound at all.
    """
    want = STDIN_WAIT if deadline is None else deadline
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        fd = sys.stdin.fileno()
        end = time.monotonic() + want
        chunks = []
        while True:
            left = end - time.monotonic()
            if left <= 0:
                break
            if not select.select([fd], [], [], left)[0]:
                break
            got = os.read(fd, 65536)
            if not got:
                break                                  # EOF: the whole thing
            chunks.append(got)
        return b"".join(chunks).decode("utf-8", "replace")
    except Exception:                                      # noqa: BLE001
        return ""


def do_source_capture():
    """Record this account's own open apps. Takes no arguments.

    RUN AS THE SESSION USER THIS WORKS AND IS MEANINGLESS, and it is left
    that way deliberately. An unsandboxed client sees every toplevel, so the
    roster would list other accounts' apps, and nothing on the owner's side
    reads a roster at all. `doctor` reports a roster in the owner's state,
    which is how one got noticed, and that is the whole of the protection.

    AN ADVISORY FOR IT WAS BUILT AND REMOVED THE SAME DAY. It tested
    `window_origin(os.getpid())`, which is uid-relative to the CALLER and so
    can never report a process as foreign to itself: it therefore fired on
    the FIRST REAL RUN, through the integrator's own seam, as noise on the one
    path the verb exists for. Being a print rather than a refusal is the only
    reason that was noise instead of a breakage, which is the asymmetry it
    was commented with, paying off within the hour.

    A CORRECT VERSION IS AVAILABLE AND NOT WORTH IT: the source hook does
    answer for a non-window process of an enclave (measured, rc=0 by uid), so
    asking it about our own pid would work, at one subprocess per capture and
    a fresh false positive on any box with no hook. The convenience was for a
    one-time integration that has now happened."""
    rows, why = toplevels.list_toplevels()
    if why and toplevels.display_gone():
        # NOT A FAILURE TO REPORT AS ONE: the session ended before this was
        # asked (a logoff that stopped the session target, then a wind-down
        # that asks every account with windows still listed). The roster
        # already written stays, and the owner is told how old it is.
        _ra = roster_age()
        print(f"{SOURCE_GONE_WORD} {'-' if _ra is None else f'{_ra:.0f}'}")
        print("usher: this account's display is already gone; keeping the "
              "roster" + ("" if _ra is None
                          else f" captured {human_age(_ra)} ago"))
        return EXIT_CANNOT
    if why:
        print(f"usher: cannot read this account's own windows: {why}",
              file=sys.stderr)
        return EXIT_CANNOT
    apps = sorted({r["app_id"] for r in rows if r["app_id"]})
    # AN EMPTY OBSERVATION NEVER OVERWRITES A REMEMBERED DESK. The ordering
    # discipline is the real protection (capture while the session is intact,
    # THEN tear it down), and this is the backstop for getting it wrong: an
    # enclave captured after its apps are killed records an empty desk, and
    # the next login then restores nothing from a record that looks perfectly
    # valid. That is September's browser-less capture, one account over.
    #
    # IT STILL SELF-CORRECTS, which is what keeps the rule narrow: any
    # observation with at least one window REPLACES the roster wholesale, so
    # an app the human really did close stops coming back at the next capture.
    # Only the all-zero case is refused, and refusing costs at most one
    # unwanted window, where accepting costs the whole restore.
    # THE RELAYED PIDS, READ BEFORE ANYTHING IS SAVED, because the roster
    # now carries a COMMAND per window and the command is only readable with
    # the pid. See SOURCE_PID_WORD for why they arrive on stdin.
    #
    # DEGRADES RATHER THAN FAILING: no stdin, a relay that drops it, or an
    # older owner means an empty map, and then the roster is app-ids only,
    # which is exactly where this started.
    _in = _read_stdin()
    _pids = parse_source_pids(_in)
    _sizes = parse_source_sizes(_in)
    _mine = {k: v for k, v in _pids.items() if own_pid(v)}
    if len(_mine) != len(_pids):
        # LOUD, AND COUNTED RATHER THAN PER WINDOW. The state that causes this
        # (a Wayland proxy, or a pid namespace between the app and the
        # compositor) causes it for every window at once, so a line each would
        # be noise; and saying nothing would leave a silently reduced capture,
        # which is this package's most repeated failure shape.
        print(f"usher: {len(_pids) - len(_mine)} of {len(_pids)} relayed "
              "pid(s) are not this account's processes, so those windows "
              "cannot be identified here", file=sys.stderr)
    if not apps:
        had, _why = load_roster()
        if had:
            print(f"usher: this account shows no windows, and its roster "
                  f"remembers {len(had)} app(s), so it is NOT being "
                  f"overwritten: {' '.join(had)}", file=sys.stderr)
            print(f"usher: capture while the session is still intact, "
                  "before anything is torn down.", file=sys.stderr)
            return EXIT_CANNOT
    # AND HOW TO BRING EACH WINDOW BACK, which for a terminal is the whole
    # answer: `kitty` resolves to a bare shell at $HOME and forgets the
    # session the window was showing. Recorded rather than printed, because
    # it is THIS account that will run it and the owner must never see or
    # supply a command.
    _wrows = source_roster_rows(rows, _mine)
    # AND WHAT ITS BROWSER TOOK DOWN WITH IT (roster_carry): a Chrome app
    # window that closed because Chrome exited stays, owed, rather than
    # being forgotten by the first capture after a restart.
    _prev, _pwhy = read_roster()
    _owed = roster_carry(None if _pwhy else _prev, apps)
    save_roster(sorted(set(apps) | set(_owed)), windows=_wrows,
                hosts=roster_hosts(rows, _mine), owed=_owed)
    print(f"usher: recorded {len(apps)} app(s) for this account"
          + (": " + " ".join(apps) if apps else ""))
    if _owed:
        print(f"usher: and kept {len(_owed)} app window(s) its browser "
              f"closed when it exited: {' '.join(_owed)}")
        # THE OWNER ASKS FOR A RESUME ONLY WITH THE BROWSER BACK: started
        # with no browser running, an app window becomes the browser,
        # without the restore, and you quit Chrome on purpose.
        if any(is_chrome(a) for a in apps):
            print(f"{ROSTER_OWED_WORD} {len(_owed)}")
    if _wrows:
        print(f"usher: and how to bring back {len(_wrows)} of "
              f"{len(rows)} window(s)")
    # AND WHICH WINDOW IS WHICH, for the apps where that is answerable here
    # and nowhere else. Printed rather than stored, because the owner cannot
    # read this account's files and the report is what already crosses.
    for _ln in source_window_lines(rows, _mine, sizes=_sizes):
        print(_ln)
    # AND HOW THIS ACCOUNT'S OWN IDS MOVED ACROSS ITS LAST BROWSER RESTART,
    # which is what makes the per-window keys survive a login: they name the
    # previous run's ids, and only this side can do the join that rebinds
    # them.
    try:
        for _ln in source_rekey_lines():
            print(_ln)
    except Exception as _e:                                # noqa: BLE001
        # NEVER FATAL: the roster above is the part a restore cannot do
        # without, and a session-file problem here must not cost it.
        print(f"usher: could not bind this account's window ids: {_e}",
              file=sys.stderr)
    return EXIT_OK


def do_source_resume():
    """Start this account's remembered apps. Takes no arguments."""
    apps, why = load_roster()
    if why:
        print(f"usher: {why}", file=sys.stderr)
        return EXIT_CANNOT
    # THE AGE, on every line that crosses to the owner's log. A resume's
    # shortfall has two explanations and only this one tells them apart: the
    # apps really are up, or the roster predates them because the logoff
    # capture refused. See roster_age; a roster with no readable `when` says
    # nothing rather than guessing.
    _ra = roster_age()
    _as = "" if _ra is None else f" (captured {human_age(_ra)} ago)"
    if not apps:
        print(f"usher: this account's roster is empty, so there is nothing "
              f"to start{_as}")
        return EXIT_OK
    # READ NOW, before any wait: the owner wrote it and closed it.
    _stdin = _read_stdin()
    # ONE RESUME AT A TIME IN THIS ACCOUNT, across the wait AND the launch:
    # a restarted owner asks again while the old request may still be here,
    # and two that both saw the session ready would both find the apps
    # missing (neither has mapped yet) and both start them.
    with resume_lock():
        out = session_ready()
        if out[0] not in ready.LAUNCH:
            print(ready.phase_line(0, EXIT_FAIL), flush=True)
            return EXIT_FAIL
        # AND THE OWNER MUST STILL BE THERE: a request it abandoned while
        # this waited (or queued for the lock) starts nothing.
        if ready.cancelled(_stdout_fd()):
            return EXIT_FAIL
        rc, early = _resume_launch(apps, _as, _stdin)
        print(ready.phase_line(len(early), rc), flush=True)
    # AFTER A LOUD LAUNCH, KEEP WATCHING (ready.wait_healed), outside the
    # lock so a later resume is not held up by it: when the session becomes
    # ready after all, the owner can say which apps started too early.
    if out[0] in ready.HEALS and early:
        h = ready.wait_healed(_session_target(), ready.JeepneyBus(),
                              cancel_fd=_stdout_fd())
        print(ready.healed_line(h[0], h[1], early), flush=True)
    return rc


def _resume_launch(apps, _as, _stdin):
    """The launch half of do_source_resume: (exit code, the app-ids it
    found missing and asked for)."""
    # LIVENESS IS REQUIRED, NOT OPTIONAL. Without it we cannot tell a cold
    # start from a second trigger, and starting a second copy of everything is
    # worse than starting nothing: this is the only path here that acts.
    rows, lwhy = toplevels.list_toplevels()
    if lwhy:
        print(f"usher: cannot see which of this account's apps are already "
              f"running, so it is not starting any: {lwhy}", file=sys.stderr)
        return EXIT_CANNOT, []
    live = [r["app_id"] for r in rows if r["app_id"]]
    # THE PER-WINDOW ROWS, which is what brings a TERMINAL back rather than a
    # bare shell at $HOME. Absent from a roster written before they existed,
    # and then this behaves exactly as it did.
    wins = roster_windows()
    # AND THE LIVE WINDOWS WITH THEIR PIDS, so the relaunchers can count per
    # COMMAND: two mux terminals with one of them up is a shortfall of one
    # SPECIFIC command, and an app-id can only say "kitty is running". The
    # pids arrive on stdin exactly as they do for a capture; without them
    # `source_views` yields pid -1 and the counting falls back to per app.
    _pids = parse_source_pids(_stdin)
    seen = [v for _t, v in source_views(
        rows, {k: p for k, p in _pids.items() if own_pid(p)})]
    want = roster_plan(apps, live)
    if not want and not wins:
        print(f"usher: all {len(apps)} remembered app(s) are already "
              f"running{_as}")
        return EXIT_OK, []
    n = roster_launch(apps, live, windows=wins, seen=seen)
    # EACH OWED APP IS ASKED FOR ONCE (roster_carry).
    roster_mark_offered()
    if not want and not n:
        print(f"usher: all {len(apps)} remembered app(s) are already "
              f"running{_as}")
        return EXIT_OK, []
    print(f"usher: made {n} launch(es) for {len(want)} missing app(s)"
          + ((": " + " ".join(want)) if want else "")
          + (f", from {len(wins)} remembered window(s)" if wins else "")
          + _as)
    # WHAT WAS STARTED, for the heal report: the apps found missing, or
    # (a per-window launch with every app up) the count of windows.
    early = (list(want) or [f"{n}-window(s)"]) if n else []
    return (EXIT_OK if n else EXIT_FAIL), early


def _stdout_fd():
    """stdout's descriptor (the owner's pipe), or None when it has none (a
    test's capture): nothing to poll for a hang-up then."""
    try:
        return sys.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        return None


SESSION_READY_FILE = config_path("session-ready")


def _session_target():
    """The configured readiness target, or None (unwired). Raises OSError
    on an unreadable file."""
    return ready.configured_target(SESSION_READY_FILE)


def session_ready(bus=None, cancel_fd=None):
    """Wait until this account's session can start apps (usher/ready.py).
    Returns (outcome, seconds, detail); the caller starts the apps when the
    outcome is in ready.LAUNCH. Says how it went on the owner's log: one
    machine line (`ready <outcome> <seconds> <detail>`, which the owner
    records) and, for a LOUD outcome, why on stderr.

    UNWIRED (no session-ready file) goes ahead at once, as resumes always
    did, and says so: the integrator ships the file with the target. An
    UNREADABLE file is wiring that is broken: the apps start, loudly."""
    res = session_outcome(bus, (_stdout_fd() if cancel_fd is None
                                else cancel_fd))
    print(ready.outcome_line(*res), flush=True)
    if res[0] in ready.LOUD:
        what = ("STARTING THIS ACCOUNT'S APPS ANYWAY"
                if res[0] in ready.LAUNCH else "not starting its apps")
        print(f"usher: {what}: {res[2]}", file=sys.stderr)
    return res


def session_outcome(bus=None, cancel_fd=None):
    """(outcome, seconds, detail) of waiting for THIS account's session to
    be ready, per SESSION_READY_FILE. Says nothing; the callers do (the
    account's resume to its owner, the daemon to its log)."""
    try:
        target = _session_target()
    except OSError as e:
        return (ready.UNREACHABLE, 0.0,
                f"cannot read {SESSION_READY_FILE}: {e}")
    if target is None:
        return (ready.UNWIRED, 0.0,
                f"no {SESSION_READY_FILE}: starting at once")
    return ready.wait_ready(target, bus or ready.JeepneyBus(),
                            cancel_fd=cancel_fd)


# THE OWNER'S OWN ROW in the resume state files (usher.waiting,
# usher.resumed), beside the other accounts'. Not a source name: it has a
# space, so it can never be asked through the source-trigger hook.
OWN_KEY = "this account"


def own_login_launch(snap, bus=None, sources=True):
    """The login relaunch, gated on this account's session (the same file,
    target and outcome table as another account's resume). Returns how
    many it launched.

    ANOTHER ACCOUNT IS ASKED AT ONCE, on its own thread: it has its own
    wait, and must not queue behind ours. The network hold is applied ONCE,
    here, and both halves are given what it left. `sources=False` (a
    release asking our own login again) leaves the other accounts alone."""
    saved = hold_for_network(((snap or {}).get("windows", [])))
    pre = dict(snap or {}, windows=saved)
    if sources:
        threading.Thread(target=lambda: launch_missing(pre, force=True,
                                                       own=False),
                         daemon=True).start()
    mark_waiting(OWN_KEY, os.getpid())
    try:
        res = session_outcome(bus)
    finally:
        mark_waiting(OWN_KEY, None)
    _own_said(res)
    if res[0] not in ready.LAUNCH:
        return 0
    started = []
    n = launch_missing(pre, force=True, sources=False, started=started)
    if res[0] in ready.HEALS and started:
        h = ready.wait_healed(_session_target(), bus or ready.JeepneyBus())
        source_healed(OWN_KEY, (h[0], h[1], started))
    return n


def _own_said(res):
    """Record and log how this account's own wait ended."""
    if res[0] == ready.UNWIRED:
        _resume_put(RESUMED_FILE, OWN_KEY, None)
        logline("login: no readiness target is configured here, so the "
                "relaunch starts at once")
    else:
        note_resumed(OWN_KEY, res)
        if res[0] == ready.READY:
            logline(f"login: this session was ready after {res[1]:.1f}s "
                    f"({res[2][:120]})")
        elif res[0] in ready.LAUNCH:
            logline(f"login: STARTING ANYWAY WITHOUT A READY SESSION "
                    f"({res[0]} after {res[1]:.0f}s: {res[2][:110]}); "
                    f"watching for it to become ready")
        else:
            logline(f"login: NOT STARTING this account's apps, its session "
                    f"{res[0]} after {res[1]:.0f}s: {res[2][:120]}; "
                    f"`usher release` asks again")
    _hook = SOURCE_WAIT_HOOK
    if _hook is not None:
        try:
            _hook(OWN_KEY, res)
        except Exception as e:                                 # noqa: BLE001
            logline(f"resume hook for {OWN_KEY} failed: {e}")


RESUME_LOCK_NAME = "usher-resume.lock"


@contextlib.contextmanager
def resume_lock(path=None):
    """Hold this account's resume lock (flock, in its runtime dir) for the
    block. A second resume WAITS for it in the kernel (no polling), and
    then finds the first one's launches already running (see
    _session_spawn's unit names), so it starts nothing twice."""
    import fcntl
    if path is None:
        rt = _session_env().get("XDG_RUNTIME_DIR") or STATE
        path = os.path.join(rt, RESUME_LOCK_NAME)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def launch_missing(snap=None, force=False, own=True, sources=True,
                   started=None):
    """Ask every plugin to respawn any of its saved-but-absent windows. Takes
    the last snapshot + the live views ONCE and hands both to each plugin's
    relaunch_missing; sums the counts. Chrome self-restores (its plugin returns
    0); mux reopens terminals.

    PASS THE SNAPSHOT IN. Reading it here is a race the daemon loses: by the
    time the worker reaches its relaunch, its own capture loop has already
    written a snapshot of a session where nothing has mapped yet, so this read
    zero saved windows and relaunched nothing. The caller holds the one taken
    before any of that started. Falling back to a read keeps the one-shot verbs
    working, where nothing else is running to clobber it.

    `force` skips the network hold, which is how a release replays what it
    held: see hold_for_network. `own` and `sources` choose the halves (this
    account's apps, the other accounts' resumes), so own_login_launch can
    run them apart; `started`, when given, is filled with the app-ids ours
    started."""
    saved = ((snap if snap is not None else load_snapshot()) or {}).get(
        "windows", [])
    if not force:
        saved = hold_for_network(saved)
    # A FAILED LIVE READ DOES NOT DEGRADE THIS, IT INVERTS IT. Every
    # owner-side path below asks "is mine already up?" and an empty live set
    # answers "no" for everything, so the one error that must not be
    # swallowed here is this one. Measured on a 26-window desk where every
    # saved window WAS live: 0 launches became 4 apps and 6 spawns, a second
    # Chrome, four more terminals and a second Signal.
    #
    # AND IT IS THE STATED REASON A RE-RUN IS SAFE, which is what makes it
    # worth refusing rather than merely logging. Supervisor.run's own comment
    # says a re-run is safe "because the open terminals are live, so
    # launch_missing skips them", and `usher-mgr watch` against a live
    # instance is idempotent for that same reason. Both rest on this read.
    #
    # THE ASYMMETRY DECIDES IT, exactly as it did for the terminal count:
    # refusing costs a relaunch, which the next start repeats and a human can
    # ask for; proceeding duplicates a whole desk, which a human then closes
    # window by window.
    live, blind = [], None
    try:
        live = ipc().list_views(filter_mapped_toplevel=True)
    except Exception as e:
        blind = e
        logline("relaunch: the live windows could not be read "
                f"({e}), so NOTHING of ours is started: with no way to tell "
                "what is already up, every saved app would look missing")
    n = 0
    if blind is None and own:
        for p in plugins():
            try:
                _r = p.relaunch_missing(saved, live)
                n += launched_count(_r)
                if started is not None:
                    started.extend(launched_apps(_r) or [])
            except Exception as e:
                logline(f"relaunch ({getattr(p, 'name', '?')}) error: {e}")
        # THEN THE DEFAULT, for everything no plugin claimed. Last, so a
        # specific plugin always wins: it has already handled its own app by
        # here, and desktop_relaunch_missing skips every is_owned app anyway.
        try:
            # NO `claimed` HERE, DELIBERATELY: this is a restore, where a
            # plugin owning an app really is the thing that starts it, from a
            # recorded command per window. Passing the roster's policy would
            # have the default spawn a BARE kitty at $HOME for a saved
            # terminal whose cwd is unreadable, where today it spawns nothing.
            _r = desktop_relaunch_missing(saved, live)
            n += launched_count(_r)
            if started is not None:
                started.extend(launched_apps(_r) or [])
        except Exception as e:
            logline(f"relaunch (desktop default) error: {e}")
    if not sources:
        return n
    # AND ANOTHER ACCOUNT IS ASKED TO START ITS OWN. Last, because it is the
    # only one that leaves this process: everything above has already decided
    # about the owner's own windows.
    #
    # ASKED EVEN WHEN WE ARE BLIND, which is the one place an empty live set
    # is already the safe answer rather than the inverted one, by the very
    # paragraph below: the ACCOUNT decides what of its own is missing, against
    # its own roster and its own compositor view, and the relayed views only
    # sharpen its per-command terminal count. So a failed read makes it ask
    # for less, never more, and skipping it would cost that account its whole
    # desk for no gain.
    #
    # DRIVEN BY THE SAVED SNAPSHOT, NOT BY WHAT IS MISSING. Which of that
    # account's apps are absent is ITS question, answered against its own
    # roster and its own live windows, so asking is idempotent and the owner
    # does not need (and must not have) an opinion about the contents.
    try:
        # THE LIVE VIEWS, NOT THE SAVED ROWS, and that distinction is the
        # whole reason this took a second pass. A saved row's identifier names
        # a window from a previous session (wlroots mints a new one per map)
        # and its pid is long dead, so relaying those would be relaying
        # nonsense; the LIVE ones are what let the account resolve which of
        # its own windows are already up.
        #
        # AND THAT IS NOW REQUIRED RATHER THAN MERELY MEANINGFUL. The
        # terminal relaunch counts per cwd, so the account has to be able to
        # READ its live terminals or it would ask for all of them again. See
        # kitty_candidates: without a readable live side it caps the ask at
        # one per cwd, which is the old behaviour, so a dropped relay costs
        # windows rather than duplicating them.
        n += source_trigger(source_trigger_plan(saved), "resume", views=live)
    except Exception as e:
        logline(f"relaunch (source) error: {e}")
    return n


# --- the network hold -------------------------------------------------------
# AN APP THAT NEEDS THE NETWORK IS NOT STARTED WITHOUT ONE. Chrome started
# with no network marks every restored tab as failed, and the session it then
# saves is the damaged one, so a login on a laptop that has not joined a
# network yet costs the tabs rather than a minute.
#
# TWO WAYS TO SAY SO, neither a plugin, so the hold stays orthogonal to
# identity:
#
#   ~/.config/usher/needs-network   one app-id per line. THE ONE TO USE for an
#                                   app whose entry a PACKAGE owns: Chrome's
#                                   is 223 lines from google-chrome-stable,
#                                   and a copy carrying one key would shadow
#                                   its menu entry, its default-browser
#                                   lookup and its actions, then go stale at
#                                   the next Chrome update.
#   X-Usher-Needs-Network=true      in a desktop entry YOU author, where the
#                                   fact can sit beside the Exec it is about.
#
# THE WITNESS IS NetworkManager's own verdict (the Connectivity property,
# readable unprivileged on the system bus), which is what tackup's portal
# detector reads too, so the two cannot disagree about whether there is a
# network.
#
# NO TIMEOUT, deliberately: a laptop can sit offline for an hour and starting
# Chrome at minute two is exactly the damage this exists to prevent. The
# person can always say "now" (`usher release`, or the tray click), and an
# unknown verdict is never a reason to hold: see network_ready.

NM_CONNECTIVITY = {0: "unknown", 1: "none", 2: "portal", 3: "limited",
                   4: "full"}
NEEDS_NETWORK_KEY = "x-usher-needs-network"   # configparser lowercases keys
NEEDS_NETWORK_FILE = config_path("needs-network")


def load_needs_network(path=None):
    """The app-ids listed in usher/needs-network, lowercased. `#` comments
    and blank lines ignored; a missing file lists nothing. Read fresh: it is
    asked once per relaunch, so there is nothing to cache."""
    try:
        with open(path or NEEDS_NETWORK_FILE, encoding="utf-8",
                  errors="replace") as f:
            return frozenset(
                w.lower() for raw in f
                for w in raw.split("#", 1)[0].split()[:1])
    except OSError:
        return frozenset()


def connectivity(run=None):
    """NetworkManager's Connectivity as an int, or None if it cannot be
    asked (no NetworkManager, no bus, a reply in a shape we do not know)."""
    try:
        r = (run or subprocess.run)(
            ["busctl", "get-property", "org.freedesktop.NetworkManager",
             "/org/freedesktop/NetworkManager",
             "org.freedesktop.NetworkManager", "Connectivity"],
            capture_output=True, text=True, timeout=3,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    parts = (r.stdout or "").split() if r.returncode == 0 else []
    if len(parts) == 2 and parts[0] == "u" and parts[1].isdigit():
        return int(parts[1])
    return None


def output_power(run=None):
    """({output name: True if powered on}, why) from wlopm, which reads
    wlr-output-power-management: the compositor's own record of DPMS.

    A DARK OUTPUT IS NOT A DISABLED ONE. wayfire keeps a powered-off output
    in its layout at its size, while wlr-output-management (wlr-randr,
    hwdp) reports it `Enabled: no`, so anything resolved against "what is
    switched on" changes at every sleep and wake although no display did.
    This is how usher tells those apart.

    `why` is empty only when the answer is trustworthy; a sentence, with
    an empty dict, when wlopm is missing or answered in a shape we do not
    know. A caller that cannot tell must say so, never assume "on"."""
    try:
        r = (run or subprocess.run)(
            ["wlopm", "--json"], capture_output=True, text=True, timeout=3,
            stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return {}, "no wlopm on PATH"
    except (OSError, subprocess.SubprocessError) as e:
        return {}, f"could not run wlopm: {e}"
    if r.returncode:
        err = (r.stderr or "").strip().splitlines() or ["no detail"]
        return {}, f"wlopm exited {r.returncode}: {err[0]}"
    try:
        rows = json.loads(r.stdout or "")
        out = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("an output that is not an object")
            mode = row["power-mode"]
            if mode not in ("on", "off"):
                raise ValueError(f"power-mode {mode!r}")
            out[str(row["output"])] = mode == "on"
    except (ValueError, TypeError, KeyError) as e:
        return {}, f"wlopm answered in a shape usher does not know: {e}"
    return out, ""


def network_ready(value):
    """Is this verdict a reason to start an app that needs the network?

    ONLY A VERDICT OF NO NETWORK HOLDS. None (NetworkManager cannot be asked)
    and 0 (NetworkManager does not know, which is what it says when its own
    check is switched off) both read as ready, because with no timeout a
    verdict nobody can get would hold the desk for ever. Portal and limited
    hold: a captive portal is precisely the network a browser must not
    restore its tabs into."""
    return value is None or value in (0, 4)


def needs_network(app, entries, listed=frozenset()):
    """Does this app need the network: listed by its app-id in
    usher/needs-network, or so marked in its one desktop entry?"""
    if (app or "").lower() in listed:
        return True
    _n, e, _why = desktop_entry_for(app, entries)
    return bool(e) and (e.get(NEEDS_NETWORK_KEY) or "").strip().lower() in (
        "true", "1", "yes")


def network_split(saved, entries, listed=frozenset()):
    """(keep, held): the saved rows to start now, and those to hold until
    the network arrives. PURE over the rows and the registry.

    ANOTHER ACCOUNT IS HELD WHOLE, because its resume is one request for its
    whole desk: the owner cannot ask it to start some apps and not others,
    and must not, since what to start is that account's question. So if any
    of its saved apps needs the network by the owner's registry (the same
    system entries, overridden only in the owner's own home), all of it waits.

    AND A CHROME APP WINDOW FOLLOWS ITS BROWSER. One reaching Chrome before
    the browser is what opened a restore prompt and doubled the windows (see
    chrome.after_browser), so holding the browser and not its app windows
    would bring that back for exactly the logins this exists for."""
    def _owned_row(w):
        return not w.get("source") and w.get("owner") is None

    apps = {w.get("app_id") or "" for w in saved if _owned_row(w)} - {""}
    held_apps = {a for a in apps if needs_network(a, entries, listed)}
    if any(is_chrome(a) for a in held_apps):
        for a in apps - held_apps:
            argv, _why = desktop_launch_for(a, entries)
            if argv and is_app_window_argv(argv):
                held_apps.add(a)
    held_src = {w["source"] for w in saved
                if w.get("source") and needs_network(w.get("app_id"),
                                                     entries, listed)}
    keep, held = [], []
    for w in saved:
        src = w.get("source") or ""
        hit = (src in held_src if src else
               _owned_row(w) and (w.get("app_id") or "") in held_apps)
        (held if hit else keep).append(w)
    return keep, held


_UNASKED = object()


def hold_for_network(saved, state=_UNASKED, entries=None, now=None,
                     listed=None):
    """The saved rows to start NOW. Rows that need the network while there
    is none are written to HELD_FILE for a release, and logged.

    THE NETWORK IS ASKED ONLY IF SOMETHING NEEDS IT, so a desk with no
    marked app costs no subprocess and behaves exactly as before."""
    if not saved:
        return saved
    entries = desktop_entries() if entries is None else entries
    listed = load_needs_network() if listed is None else listed
    keep, held = network_split(saved, entries, listed)
    if not held:
        return saved
    if state is _UNASKED:
        state = connectivity()
    if network_ready(state):
        return saved
    blob = {"when": time.time() if now is None else now,
            "connectivity": state, "rows": held}
    try:
        os.makedirs(os.path.dirname(HELD_FILE), exist_ok=True)
        write_json(HELD_FILE, json.dumps(blob))
    except OSError as e:
        # A HOLD NOBODY CAN RELEASE IS A DESK THAT NEVER COMES BACK, so a
        # hold that cannot be recorded is not taken: the apps start now.
        logline(f"network hold could not be recorded ({e}): starting "
                "everything now")
        return saved
    logline(f"network {NM_CONNECTIVITY.get(state, state)}: holding "
            f"{', '.join(held_names(blob))} until it is full; "
            "`usher release` starts them now")
    return keep


def load_held():
    """The recorded hold, or None. Shape-checked like every reader here."""
    h = json_object(HELD_FILE)
    if not h or not isinstance(h.get("rows"), list):
        return None
    return dict(h, rows=[r for r in h["rows"] if isinstance(r, dict)])


def held_names(h):
    """What a hold is holding, for a person: the owner's app-ids, and each
    other account by its source name ONLY, since which of its apps those are
    is that account's own business."""
    if not h:
        return []
    own = {r.get("app_id") for r in h["rows"]
           if not r.get("source") and r.get("app_id")}
    src = {r["source"] for r in h["rows"] if r.get("source")}
    return sorted(own) + [f"{s} (account)" for s in sorted(src)]


def held_sources(h=None):
    """The accounts a hold is holding."""
    h = load_held() if h is None else h
    return {r["source"] for r in (h or {}).get("rows", [])
            if r.get("source")}


def carry_held(snap, h=None):
    """The snapshot with the held rows carried, for any held app (or
    account) that has no live window in it. A COPY: what the capture LEARNS
    from is the live snapshot, untouched.

    WITHOUT THIS A HOLD ERASES ITS OWN APPS. current.json is what the next
    login restores from, and a capture taken while Chrome is held names no
    Chrome, so a logout during a hold would come back with no browser. That
    is the browser-less-capture trap wind-down's ordering exists to avoid,
    arriving by another road."""
    h = load_held() if h is None else h
    if not h or not h["rows"]:
        return snap
    have = {(w.get("source") or "", w.get("app_id"))
            for w in snap.get("windows", [])}
    extra = [dict(r, pid=-1) for r in h["rows"]
             if (r.get("source") or "", r.get("app_id")) not in have]
    if not extra:
        return snap
    return dict(snap, windows=list(snap.get("windows", [])) + extra)


def release_held(launch=None):
    """Start what the network hold is holding, now. The number started, or
    None if nothing is held.

    THE FILE GOES AFTER THE LAUNCH, so a process that dies mid-release
    leaves the hold to be released again, which is safe: every relauncher
    skips what is already up."""
    h = load_held()
    if h is None:
        return None
    n = (launch or launch_missing)({"windows": h["rows"]}, force=True)
    try:
        os.remove(HELD_FILE)
    except OSError:
        pass
    return n


def release_blocked(own=None):
    """Ask again each account whose last resume went wrong
    (attention_names). The number that accepted. A new ask WAITS AGAIN for
    that account's session, and a session ready by now reports READY,
    which clears the warning; what is already running is not started
    twice."""
    srcs = attention_names()
    if OWN_KEY in srcs:
        # THIS ACCOUNT'S OWN LOGIN: only the daemon holds the snapshot taken
        # before the session's windows were captured over it, so only it
        # can ask again (`own`); a one-shot verb says so.
        srcs = [s for s in srcs if s != OWN_KEY]
        if own is not None:
            own()
        else:
            logline("cannot ask this account's own login again without the "
                    "daemon, which holds the layout it would start")
    if not srcs:
        return 0
    try:
        live = ipc().list_views(filter_mapped_toplevel=True)
    except Exception as e:                                     # noqa: BLE001
        logline(f"cannot ask {', '.join(srcs)} again: the live windows "
                f"could not be read ({e})")
        return 0
    return source_trigger(srcs, "resume", views=live)


def do_release():
    """`usher release`: start what is held for the network, now, and ask
    again any account whose resume went wrong (release_blocked). The
    daemon does it if one runs, since it also arms place mode for the
    windows that arrive; with none, it is done here."""
    h = load_held()
    blocked = attention_names()
    if h is None and not blocked:
        print("usher: nothing is held for the network, and no account's "
              "resume needs asking again")
        return EXIT_OK
    if h is None:
        names = ", ".join(blocked)
        if watcher_pid():
            try:
                write_json(RELEASE_FILE, json.dumps({"when": time.time()}))
            except OSError as e:
                die_cannot(f"usher: cannot ask the daemon to release: {e}")
            print(f"usher: asked the daemon to ask {names} again")
            return EXIT_OK
        n = release_blocked()
        print(f"usher: asked {n} account(s) again ({names})")
        return EXIT_OK
    names = ", ".join(held_names(h))
    if watcher_pid():
        try:
            write_json(RELEASE_FILE, json.dumps({"when": time.time()}))
        except OSError as e:
            die_cannot(f"usher: cannot ask the daemon to release: {e}")
        print(f"usher: asked the daemon to start {names} now")
        return EXIT_OK
    n = release_held()
    print(f"usher: started {n} app(s) held for the network ({names})")
    return EXIT_OK


# --- restoring from a stored snapshot ---------------------------------------
# persist() has always rolled a history ring and a daily milestone, and NOTHING
# ever read either one: 14 days of "how the desk looked that morning" sat on
# disk with no way to ask for it back. These are the read side.

def entries_from_snapshot(snap):
    """kb-shaped entries from a stored snapshot, so a milestone can drive the
    same placement path the knowledge base does.

    Keys come from saved_key (the recorded identity), NOT from re-deriving
    them: the windows are long dead, so /proc-derived identities like kitty's
    cannot be recomputed. A snapshot written before the `key` field existed
    degrades to what its raw title yields, which for terminals will simply not
    match anything: honest, and better than matching the wrong window."""
    windows = snap.get("windows", [])
    counts = Counter(w.get("app_id", "") for w in windows
                      if not w.get("source") and
                      w.get("owner") is None)
    out = []
    for w in windows:
        app = w.get("app_id", "")
        if is_appid_keyed(app):
            out.append(kb_entry(w, w.get("title", ""), True, snap["time"]))
            continue
        key = saved_key(w)
        if key:
            out.append(kb_entry(w, key, False, snap["time"]))
    return out


def _spec_to_date(spec, today=None):
    """The milestone DATE a --from spec names, or None if it names none."""
    today = today or date.today()
    if spec == "today":
        return today.isoformat()
    if spec == "yesterday":
        return date.fromordinal(today.toordinal() - 1).isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", spec):
        return spec
    return None


def _available():
    miles = sorted(os.path.basename(p)[:-5] for p in
                   glob.glob(os.path.join(STATE, "milestones", "*.json")))
    hist = sorted(glob.glob(os.path.join(STATE, "history", "*.json")))
    return miles, hist


def resolve_snapshot(spec):
    """(label, snapshot) for a --from spec. `latest` is the newest rolled
    snapshot (undo a shuffle you just made); a date (or today/yesterday)
    is that day's FIRST snapshot, the stable 'how it looked that morning'."""
    miles, hist = _available()
    if spec in ("list", ""):
        print("milestones: " + (", ".join(miles) or "(none)"))
        print(f"history:    {len(hist)} rolled snapshot(s); `--from latest`"
              " is the newest")
        sys.exit(0)
    if spec == "latest":
        if not hist:
            die_cannot("usher: no history snapshots yet")
        path, label = hist[-1], "latest (history)"
    else:
        d = _spec_to_date(spec)
        if d is None:
            die_cannot(f"usher: unknown --from '{spec}' (want: latest, "
                     f"today, yesterday, or YYYY-MM-DD). Have: "
                     f"{', '.join(miles) or 'no milestones yet'}")
        path, label = os.path.join(STATE, "milestones", f"{d}.json"), d
        if not os.path.exists(path):
            die_cannot(f"usher: no milestone for {d}. Have: "
                     f"{', '.join(miles) or 'none'}")
    # REFUSED WITH A MESSAGE, never half-read: a milestone that is valid JSON
    # and not an object went straight to entries_from_snapshot and raised
    # there, so `restore --from` answered a traceback where it has a clean
    # refusal to give.
    snap = json_object(path)
    if snap is None:
        die_cannot(f"usher: cannot read {path}, or it is not an object")
    return label, snap


def match(live, entries, outputs=None):
    """Greedily match each live window to a knowledge entry, consume-once. An
    app_id-keyed entry matches on app_id alone (unique-app_id apps whose title
    drifts); the rest need an exact identity too (raw title, or, for Chrome,
    the active-tab URL via identity()). Returns (pairs, unmatched_live,
    unmatched_entries).

    A PER-WINDOW ENTRY BEATS THE SOURCE-ALONE FALLBACK, whatever order the
    entries are in. The fallback claims any window of its account, so a walk
    in entry order handed it to a window that has its own entry (`kitty\\0titan`
    sorts before `kitty\\0titan:<digest>`) and left that entry unmatched, which
    `restore` then reported as a MOVE onto the fallback's rect. match_keys has
    always ordered them the other way; this is the same rule for the scan
    form. TWO PASSES, so a fallback is taken only by a window no exact entry
    claimed, and never ahead of one that would have.

    AND A WINDOW ALREADY ON ONE OF ITS CANDIDATE SLOTS TAKES THAT ONE, when
    `outputs` (name -> output) is given. Interchangeable windows (a family
    of slots under one identity) were paired in walk order, so two
    terminals each sitting exactly on a slot were paired the other way
    round: the dry run read two MOVEs over a correct desk, and a real
    restore would have swapped them (dragonfly 2026-11-13 20:16). This
    pass runs FIRST, so occupancy decides before order does; a window on
    no candidate slot falls through to the passes below unchanged."""
    rem = list(entries)
    got = {}
    seen = []
    for i, lv in enumerate(live):
        src = window_origin(lv.get("pid"))[0] if isinstance(lv, dict) else ""
        seen.append((app_of(lv), identity(lv), src or ""))
    if outputs:
        for i, (app, key, src) in enumerate(seen):
            idx = next((j for j, e in enumerate(rem)
                        if entry_matches(e, app, key, src)
                        and not is_fallback_entry(e, key, src)
                        and _sits_on(live[i], e, outputs)), None)
            if idx is not None:
                got[i] = rem.pop(idx)
    for loose in (False, True):
        for i, (app, key, src) in enumerate(seen):
            if i in got:
                continue
            idx = next((j for j, e in enumerate(rem)
                        if entry_matches(e, app, key, src)
                        and (loose or not is_fallback_entry(e, key, src))),
                       None)
            if idx is not None:
                got[i] = rem.pop(idx)
    pairs = [(lv, got[i]) for i, lv in enumerate(live) if i in got]
    unlive = [lv for i, lv in enumerate(live) if i not in got]
    return pairs, unlive, rem


def _sits_on(v, e, outputs):
    """Is live view v already on slot e (match's occupancy pass)? The same
    question a placement's read-back asks, so the two cannot disagree; any
    shape it cannot read answers no, which leaves match's order to decide."""
    try:
        o = entry_output(e, outputs)
        return bool(o) and placement_landed(v, e, o)
    except Exception:                                      # noqa: BLE001
        return False


def target_geometry(e, o):
    """The geometry (current-workspace-relative, the frame set_geometry uses)
    that lands entry e on its stored absolute workspace of output o."""
    ow = o["geometry"]["width"] or 1
    oh = o["geometry"]["height"] or 1
    cur = o["workspace"]
    # A STICKY SLOT HAS NO WORKSPACE: the window is on every one, so it is
    # placed against the CURRENT viewport (no whole-screen offset), which is
    # the arithmetic that once stranded a sticky prompt 2450px off-screen.
    i, j = ((cur["x"], cur["y"]) if e.get("sticky")
            else e["workspace"])
    px, py = e["pos"]
    w, h = e["size"]
    return {"x": (i - cur["x"]) * ow + px, "y": (j - cur["y"]) * oh + py,
            "width": w, "height": h}


def sticky_entry(v, e):
    """The slot to place `v` from, marked sticky when EITHER side is. PURE.

    A STICKY WINDOW IS ON EVERY WORKSPACE, so it has no workspace to be put
    on: it is placed by MONITOR AND POSITION against the current viewport
    (target_geometry, cell_fits and placement_landed all read the slot's
    flag). It used to be never moved at all, because a workspace offset is
    always wrong for one: wayfire reports a view's geometry relative to the
    current viewport and a sticky view follows the viewport, so a placement
    "onto another workspace" is an offset of whole screens that the window
    then CARRIES with it. Measured live 2026-11-11 on dragonfly: a keyring
    prompt placed that way sat 2450px left of the screen edge, off-screen, on
    every workspace, until it was moved by hand.

    BOTH SIDES ARE ASKED, because either alone leaves a hole. The live view
    is the truth when it says so (a rule may make a window sticky after its
    slot was learned), and the slot carries it for a window whose stickiness
    arrives after it maps; `place()` sends the result, so a sticky window is
    never un-stuck by being placed."""
    if not e or e.get("sticky") or not (v or {}).get("sticky"):
        return e
    return dict(e, sticky=True)


def workarea(o):
    """(x, y, w, h): the part of output `o` windows may use, OUTPUT-LOCAL.

    THE NET SCREEN, which the compositor already computes: its `workarea` is
    the output minus every layer-shell EXCLUSIVE ZONE, i.e. the bars
    (measured on dragonfly's 2880x1800 panel: 48 on top, 50 at the bottom).
    So the bars' heights, which differ with each panel's DPI, need no plugin
    and no copy of waybar's config: whatever reserves space is subtracted by
    the thing that granted it. The whole output when it reports none.

    Output-local as wayfire reports it; a rect that cannot be local (it runs
    past the output) is read as layout coordinates and shifted, so either
    convention lands the same place."""
    g = o.get("geometry") or {}
    gw, gh = float(g.get("width") or 0), float(g.get("height") or 0)
    wa = o.get("workarea") or {}
    try:
        x, y = float(wa["x"]), float(wa["y"])
        w, h = float(wa["width"]), float(wa["height"])
    except (KeyError, TypeError, ValueError):
        return 0.0, 0.0, gw, gh
    if x + w > gw + 1 or y + h > gh + 1:
        x -= float(g.get("x") or 0)
        y -= float(g.get("y") or 0)
    x, y = max(0.0, x), max(0.0, y)
    w, h = min(w, gw - x), min(h, gh - y)
    if w <= 0 or h <= 0:
        return 0.0, 0.0, gw, gh
    return x, y, w, h


def _grid(o):
    """(output width, height, grid width, height); a grid the compositor
    does not report is read as one cell."""
    g = o.get("geometry") or {}
    ws = o.get("workspace") or {}
    return (float(g.get("width") or 0), float(g.get("height") or 0),
            int(ws.get("grid_width") or 0) or 1,
            int(ws.get("grid_height") or 0) or 1)


def rehome(e, o):
    """`e` described from the cell holding its CENTRE. PURE; `e` itself
    when that is already its cell.

    A WORKSPACE IS A REGION OF ONE PLANE, so a slot's cell is a FRAME and
    not a fact: place_of names the cell holding a window's ORIGIN, and a
    window whose origin is 10px inside one cell can lie almost entirely in
    the next. Measured on dragonfly 2026-11-12: Signal recorded at ws(1,0)
    x=2870 on a 2880-wide panel is, to anyone looking, on ws(2,0). Judging
    or clamping it against ws(1,0) moved it off the workspace it was on.
    A sticky slot has no cell, so it is left as it is."""
    if not e or e.get("sticky"):
        return e
    ow, oh, _gw, _gh = _grid(o)
    try:
        cx, cy = int(e["workspace"][0]), int(e["workspace"][1])
        px, py = float(e["pos"][0]), float(e["pos"][1])
        w, h = float(e["size"][0]), float(e["size"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return e
    if ow <= 0 or oh <= 0:
        return e
    ax, ay = cx * ow + px, cy * oh + py
    nx, ny = int((ax + w / 2) // ow), int((ay + h / 2) // oh)
    if (nx, ny) == (cx, cy):
        return e
    return dict(e, workspace=[nx, ny], pos=[ax - nx * ow, ay - ny * oh])


def fit_entry(e, o, strict=False, over=0):
    """`e` with its rect moved, and shrunk if it must be, to lie inside the
    WORK AREA of output `o`, in the cell that holds most of it. PURE; `e`
    itself when nothing changes.

    A SLOT CAN PUT A WINDOW WHERE IT CANNOT BE SEEN, and restoring it
    faithfully then restores the fault: on dragonfly's docked 2x2 desk
    Signal's slot ran off the right of the last column. The window is first
    REHOMED to the cell holding its centre (see rehome: a slot whose origin
    sits at a cell's edge belongs to the next cell), that cell is brought
    inside the grid, and only then is the rect clamped, so a window is
    never pulled off the workspace it is actually on. The size is cut to
    the work area too, so a window learned on a larger panel or under
    thinner bars cannot hang off the bottom of this one.

    BUT A WINDOW THAT FITS AND IS MOSTLY ON SCREEN IS LEFT EXACTLY WHERE IT
    WAS, unless `strict`. The clamp exists to rescue a window that cannot
    be seen, and applied to every placement it moved windows the user had
    put there on purpose: measured on dragonfly 2026-11-12, four of 21
    slots matched the screen exactly and a restore would still have moved
    them by 1 to 16px, Signal among them for overhanging the panel's edge
    by 12px. A restore that cannot reproduce what it learned is not a
    restore. So the clamp runs only when the window is larger than the work
    area, or less than VISIBLE_MIN of it would be on its panel: the same
    test the visibility rescue applies to a live window."""
    if not e or not o:
        return e
    base = e
    e = rehome(e, o)
    if not e.get("sticky"):
        ow, oh, gw, gh = _grid(o)
        try:
            cx, cy = int(e["workspace"][0]), int(e["workspace"][1])
            px0, py0 = float(e["pos"][0]), float(e["pos"][1])
        except (KeyError, IndexError, TypeError, ValueError):
            return base
        kx, ky = min(max(0, cx), gw - 1), min(max(0, cy), gh - 1)
        if (kx, ky) != (cx, cy):
            # RE-EXPRESSED FROM THE SAME PLANE POSITION, so the clamp below
            # pulls it to the NEAREST edge of the grid: a window past the
            # last column lands flush against that column's right edge.
            e = dict(e, workspace=[kx, ky],
                     pos=[px0 + (cx - kx) * ow, py0 + (cy - ky) * oh])
    x, y, w, h = workarea(o)
    # `over`: how far the geometry may overhang the work area (deco_shadow
    # for a window whose shadow is invisible), so a window snug to an edge
    # is not pulled inside it
    x, y, w, h = x - over, y - over, w + 2 * over, h + 2 * over
    try:
        sw, sh = float(e["size"][0]), float(e["size"][1])
        px, py = float(e["pos"][0]), float(e["pos"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return base
    if not strict and sw <= w and sh <= h:
        ow, oh = _grid(o)[:2]
        vis = (max(0.0, min(px + sw, ow) - max(px, 0.0))
               * max(0.0, min(py + sh, oh) - max(py, 0.0)))
        if ow > 0 and oh > 0 and vis >= VISIBLE_MIN * sw * sh:
            return e
    nw, nh = min(sw, w), min(sh, h)
    nx = min(max(px, x), x + w - nw)
    ny = min(max(py, y), y + h - nh)
    if (nx, ny, nw, nh) == (px, py, sw, sh):
        return e
    return dict(e, pos=[nx, ny], size=[nw, nh])


VISIBLE_MIN = 0.25   # of a window's area: below this it is not "visible"


def visibility(v, outputs):
    """Why live view `v` cannot be seen, or "" when it can. PURE.

    THE INVARIANT usher HOLDS: every window is on an attached output, in a
    workspace cell the grid has, with at least VISIBLE_MIN of it on its
    panel. Three ways it failed on one desk in one day, each from a
    different path, which is why it is a test of the RESULT rather than of
    any path: a parked window refused a slot (on the null output), a slot
    learned mostly off its panel (Signal), and a grid shrinking under
    windows."""
    name = v.get("output-name")
    o = outputs.get(name)
    if not o:
        return f"on no attached output ({name})"
    p = place_of(v, outputs)
    ow, oh, gw, gh = _grid(o)
    w, h = float(p["size"][0]), float(p["size"][1])
    if w <= 0 or h <= 0 or ow <= 0 or oh <= 0:
        return ""
    # MEASURED ON THE WHOLE PLANE, not on the cell holding the window's
    # origin: a window straddling two cells is visible on the one holding
    # most of it (see rehome), and the first version of this called Signal
    # invisible for exactly that.
    ax = float(p["workspace"][0]) * ow + float(p["pos"][0])
    ay = float(p["workspace"][1]) * oh + float(p["pos"][1])
    ncx, ncy = int((ax + w / 2) // ow), int((ay + h / 2) // oh)
    if not (0 <= ncx < gw and 0 <= ncy < gh):
        return f"mostly in cell ({ncx},{ncy}), outside this {gw}x{gh} grid"
    vis = (max(0.0, min(ax + w, gw * ow) - max(ax, 0.0))
           * max(0.0, min(ay + h, gh * oh) - max(ay, 0.0)))
    if vis < VISIBLE_MIN * w * h:
        return (f"only {int(100 * vis / (w * h))}% of it is on {name}'s "
                f"workspaces")
    return ""


# HOW MUCH LARGER THAN ITS WORK AREA a window may be before it is refit:
# enough to absorb a client's rounding, never a window hanging off a panel.
OVERSIZE_TOL = 8


def oversize_fit(v, outputs, tol=OVERSIZE_TOL, shadow=0):
    """Live view `v` refit to its panel's WORK AREA when it is larger than
    that, as an entry to place, or None. PURE.

    STEP 1 OF THE PLACEMENT RULE (scale to fit) HELD AS AN INVARIANT, not
    only at the moment of placing. A Chrome window moved to another monitor
    puts back the size it last had there SECONDS after it has been resized
    and the read-back has confirmed it: on dragonfly 2026-11-13 two work
    browser windows were 2148 and 2160 wide at 13:33:48 and 2666 and 2312
    on a 2160-wide panel six seconds later, past every read-back. Nobody
    makes a window wider than the screen on purpose, so this is a check of
    the RESULT, the way `visibility` is.

    It keeps the window where it is (fit_entry clamps only what it must) and
    leaves a FULLSCREEN window alone, which covers the bars by design."""
    o = outputs.get(v.get("output-name"))
    if not o or v.get("fullscreen"):
        return None
    p = place_of(v, outputs)
    _x, _y, ww, wh = workarea(o)
    try:
        sw, sh = float(p["size"][0]), float(p["size"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    # ITS INVISIBLE SHADOW MAY OVERHANG (`shadow`, deco_shadow): a window
    # snugged edge to edge on purpose has a geometry that much wider than
    # the work area, and without this the refit would shrink it every pass.
    # The visible border does not get the same allowance.
    if ww <= 0 or wh <= 0 or (sw <= ww + tol + 2 * shadow
                              and sh <= wh + tol + 2 * shadow):
        return None
    e = {"output": o["name"], "workspace": list(p["workspace"]),
         "pos": list(p["pos"]), "size": [sw, sh],
         "sticky": bool(v.get("sticky")), "fullscreen": False}
    f = fit_entry(e, o, over=shadow)
    return f if (f["size"], f["pos"]) != (e["size"], e["pos"]) else None


def rescue_slot(v, outputs, others=(), surfaces=None, default=None):
    """Where to put an invisible window: a slot on this desk. PURE.

    THE MAP FIRST, through the same order a seed takes (its surface's name
    at another desk, else the surface in its cell, else the default), since
    that is where the user said each place is. Failing that, its own cell on
    its own panel, or the built-in panel when its own is gone. Always fitted
    to the work area, so the answer is visible by construction."""
    p = place_of(v, outputs)
    g = v.get("geometry") or {}
    me = {"workspace": [int(n) for n in p["workspace"]],
          "pos": list(p["pos"]),
          "size": [g.get("width") or 800, g.get("height") or 600],
          "sticky": bool(v.get("sticky"))}
    if outputs.get(v.get("output-name")):
        me = rehome(me, outputs[v.get("output-name")])
    seed = surface_seed([dict(o, size=me["size"], sticky=me["sticky"])
                         for o in others] + [me], surfaces or {}, default)
    if seed:
        tgt = dict(seed)
    else:
        own = outputs.get(v.get("output-name"))
        if own is None:
            own = next((outputs[n] for n in sorted(outputs)
                        if n.startswith("eDP")), None) or next(
                (outputs[n] for n in sorted(outputs)), None)
        if own is None:
            return None
        tgt = dict(me, output=own["name"])
    o = outputs.get(tgt["output"])
    if o is None:
        return None
    return fit_entry(clamp_cell(tgt, outputs), o, strict=True)


def place(sock, view_id, e, o):
    geom = target_geometry(e, o)
    sock.send_json({
        "method": "window-rules/configure-view",
        "data": {"id": view_id, "output_id": o["id"], "geometry": geom,
                 "sticky": bool(e.get("sticky", False))},
    })
    return geom


# How close counts as landed. wayfire reports geometry as floats and a client
# may shave a pixel, so an exact-match test would read a successful placement
# as a failure and re-issue it forever.
PLACE_TOL = 8


def live_holder(holder, vid, live_ids):
    """Does `holder` still own the slot that `vid` is asking for? One of
    "free", "stale" or "held".

    THE LEDGER IS NOT A LEASE, which is the fault this answers. It was
    released only on `view-unmapped`, so a holder whose unmap never reached
    us kept the slot for the whole worker generation and the real window was
    refused FOREVER. Measured on manifold 2026-10-30: calibre's library
    window was refused 18 times over 27 seconds, 22 of those seconds after
    the holder had already left the snapshot, and it ended at wayfire's
    cascade with the capture loop then learning that as its home.

    So liveness is asked of the VIEW LIST, which the placer already reads,
    instead of waiting for an event to arrive.

        holder is None, or it IS us   -> "free"   nobody else holds it
        holder not among live ids     -> "stale"  the holder is gone
        otherwise                     -> "held"   a live window owns it

    NO EVIDENCE REFUSES. An empty `live_ids` means the list could not be
    read, not that every window died, so it answers "held": reading it the
    other way would hand the slot to whoever asked during an IPC blip and
    reintroduce the silent stacking the ledger exists to prevent. Checked
    AFTER the two cheap answers, so a window with no rival is never refused
    for want of a view list.

    LAST-WINS WAS THE OTHER CANDIDATE AND IS WORSE. It mirrors the same
    failure (a transient mapping LATER would steal the slot from the real
    window) and for two genuine windows it restores the perfect stacking of
    2026-10-05. Precedence stays first-wins; only liveness changes.
    """
    if holder is None or holder == vid:
        return "free"
    if not live_ids:
        return "held"
    return "held" if holder in live_ids else "stale"


# HOW FAR A WINDOW'S SIZE MAY DRIFT from the one it was given before it
# counts as PUT BACK (watch.PLACE_LATE): more than a client's rounding to
# whole cells (kitty: a few px), far less than a put-back size.
SIZE_BACK = 32


def size_returned_to(v, prev, e, tol=SIZE_BACK, match=SIZE_MATCH):
    """Has live view `v` gone back to `prev`, the size it had before it was
    re-placed onto slot `e`? PURE. True when its size is within `match` of
    `prev` on both axes AND more than `tol` from the slot's, so a window
    whose two sizes are near-equal can never trigger it.

    THE PUT-BACK GUARD's test (watch.PUTBACK_GUARD). An app restoring the
    size it last had on the other desk lands on it EXACTLY, where a resize by
    hand almost never does, which is the whole of the signal. Position is NOT
    part of it: a Wayland client cannot move its own window, so a window
    that stayed put says nothing."""
    g = v.get("geometry") or {}
    try:
        w, h = float(g["width"]), float(g["height"])
        return (abs(w - float(prev[0])) <= match
                and abs(h - float(prev[1])) <= match
                and size_put_back(v, e, tol))
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def guard_line(v, rec, now, on, limit, mono=None):
    """The put-back guard's LOUD line for live view `v` and its guard record
    `rec` (watch._guard_record), at wall time `now`. PURE but for `mono`,
    the monotonic clock in ns, which defaults to now's.

    It carries what is needed to judge the heuristic from watch.log alone:
    when the window was placed and when its late watch settled, how long
    after each the app put the size back, the two sizes, the fix count, and
    the signals that might explain it (whether it is focused, and how long
    since it last was: wayfire's last-focus-timestamp is CLOCK_MONOTONIC)."""
    if mono is None:
        mono = time.monotonic_ns()
    def hms(t):
        return time.strftime("%H:%M:%S", time.localtime(t)) if t else "-"
    g = v.get("geometry") or {}
    pw, ph = rec["prev"]
    sw, sh = rec["e"]["size"]
    placed, settled = rec.get("placed_at", 0), rec.get("settled_at", 0)
    since = f"{now - placed:.1f}s after it was placed at {hms(placed)}"
    since += (f", {now - settled:.1f}s after it settled at {hms(settled)}"
              if settled else ", before its late watch settled")
    lf = v.get("last-focus-timestamp")
    try:
        focus = f"{(mono - int(lf)) / 1e9:.1f}s ago" if lf else "never"
    except (TypeError, ValueError):
        focus = "unknown"
    act = ("restoring" if on else "would restore (guard OFF)")
    head = "PUT-BACK GUARD" + ("" if on else " (off)")
    return (f"{head}: {app_of(v)[:18]} | {log_title(v)[:28]} went back to "
            f"{pw:.0f}x{ph:.0f} (its size before the re-place) {since}; "
            f"{act} {sw:.0f}x{sh:.0f} (fix {rec['fixes']} of {limit}). "
            f"signals: activated={'yes' if v.get('activated') else 'no'} "
            f"focused={focus} output={v.get('output-name')} "
            f"now={g.get('width', 0):.0f}x{g.get('height', 0):.0f}")


def size_put_back(v, e, tol=SIZE_BACK):
    """Is live view `v` now a different size from the slot `e` it was
    placed into, larger OR smaller, by more than `tol`? PURE. The late
    look (watch.PLACE_LATE) asks this of a placement that had landed."""
    g = v.get("geometry") or {}
    try:
        return (abs(float(g["width"]) - float(e["size"][0])) > tol
                or abs(float(g["height"]) - float(e["size"][1])) > tol)
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def placement_landed(v, e, o, tol=PLACE_TOL, size=True):
    """Did view v actually END UP on the slot e asks for, on output o?

    A placement is a REQUEST and the compositor may ignore it. wayfire's own
    `place` plugin assigns a position to every newly-mapped view, so one that
    runs after usher simply overwrites the slot.

    "DID MY OWN REQUEST LAND" IS A DIFFERENT QUESTION from "did usher move it
    or the human", and a far easier one: a read-back a moment after issuing
    cannot be confounded by a person, because nobody drags a window in 600ms.

    THE SIZE IS COMPARED IN ONE DIRECTION ONLY. A client may legitimately
    come out a little SMALLER than asked (kitty rounds to whole cells), which
    is not evidence the placement failed. But one that stays LARGER than
    asked kept its own size over ours, and on a smaller panel that is a
    window hanging off the edge. Measured on dragonfly 2026-11-13: a Chrome
    window moved to another monitor keeps the size it last had on that
    monitor and ignores the one sent with the move, while the same request
    repeated on the same monitor is honoured. Five of them were left 2500px
    wide on a 2160px portrait panel by a dock. `size=False` asks about the
    position alone, which is how the caller tells a size miss apart.
    """
    if v is None or not e or not o:
        return False
    # Ask the output question BEFORE place_of, whose no-such-output fallback
    # answers ws[0, 0] with the raw geometry as the position, which reads
    # exactly like a real answer.
    #
    # AGAINST THE OUTPUT WE AIMED AT, not against the name in the entry. Those
    # differ exactly when a slot resolved through its PANEL onto a connector
    # that has been renamed, which is the case entry_output exists for;
    # comparing the stored name there would read a correct placement as failed
    # and burn the whole retry budget re-issuing it.
    if o is None or v.get("output-name") != o.get("name"):
        return False
    got = place_of(v, {o["name"]: o})
    # A STICKY SLOT IS LANDED BY OUTPUT AND POSITION: its workspace is
    # whichever one is being viewed, so comparing the stored one would read
    # a correct placement as failed.
    # ON THE WHOLE PLANE, not cell and offset apart: a window snug to a
    # cell's left or top edge overhangs into the cell before it by its
    # shadow, so the compositor reports it in THAT cell at a far offset
    # (ws(1,0) x=2864 for a slot at ws(2,0) x=-16, Signal on dragonfly
    # 2026-11-13), which is the same place and read as a miss.
    ow, oh = _grid(o)[:2]
    try:
        if e.get("sticky"):
            dx = got["pos"][0] - float(e["pos"][0])
            dy = got["pos"][1] - float(e["pos"][1])
        else:
            dx = ((float(got["workspace"][0]) - float(e["workspace"][0]))
                  * ow + got["pos"][0] - float(e["pos"][0]))
            dy = ((float(got["workspace"][1]) - float(e["workspace"][1]))
                  * oh + got["pos"][1] - float(e["pos"][1]))
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    if not (abs(dx) <= tol and abs(dy) <= tol):
        return False
    if not size:
        return True
    # AND NOT MUCH SMALLER EITHER: a client may round down to whole cells
    # (kitty, a few px), but an app that kept or put back a SMALLER size
    # did not take the placement. Undocking grows windows, and a Chrome
    # window that reverted to its docked 2154 for a 2666 slot read as
    # landed, so nothing corrected it (dragonfly 2026-11-13 19:52).
    try:
        w, h = float(e["size"][0]), float(e["size"][1])
        return (w - SIZE_BACK <= got["size"][0] <= w + SIZE_OVER
                and h - SIZE_BACK <= got["size"][1] <= h + SIZE_OVER)
    except (KeyError, IndexError, TypeError, ValueError):
        return True


# HOW MUCH LARGER THAN ASKED A WINDOW MAY COME OUT before a placement counts
# as not landed. Above a terminal's cell, far below the 300 to 600px a client
# keeping its own size produces (see placement_landed).
SIZE_OVER = 48


def apply_fullscreen(sock, view_id):
    """Put a just-restored window back into fullscreen.

    ONLY EVER SET, NEVER CLEARED, exactly as apply_invert is. A remembered
    entry saying "not fullscreen" is not evidence that a window which IS
    fullscreen should be dragged out of it: the human may have pressed F11
    ten seconds ago, and this runs once per map, so it cannot fight them.

    AFTER place(), not instead of it. A fullscreen window's captured geometry
    is the whole output, so the geometry alone makes it LOOK right while
    leaving the window not actually fullscreen: no decoration change, and the
    state lost on the next toggle. Best effort, like every other restore step:
    an IPC hiccup must never abort the rest of a restore."""
    try:
        sock.set_view_fullscreen(int(view_id), True)
    except Exception as e:
        logline(f"fullscreen apply error (view {view_id}): {e}")


def apply_invert(sock, view_id):
    """Re-apply the colour-invert shader to a just-restored window, then record
    the view's new id in toggle_invert_focused's store so the two mechanisms
    share one registry (a later Super+N un-inverts on the first press). Both
    halves are best-effort: a filters/IPC hiccup must never abort a restore."""
    try:
        WPE(sock).set_view_shader(int(view_id), INVERT_SHADER)
    except Exception as e:
        logline(f"invert apply error (view {view_id}): {e}")
        return
    try:
        st = load_inverts()
        st[str(view_id)] = INVERT_VALUE
        write_json(INVERT_STORE, json.dumps(st))
    except OSError as e:
        logline(f"invert store write error: {e}")


def _unlayout_split(unlayout, recorded=None):
    """(still listed, unreachable) over the remembered-but-not-live entries.

    A dry run on a browsing box is 185 UNMATCHED-LAYOUT lines against 12 of
    signal (manifold, 2026-10-13), so the one UNMATCHED-LIVE row that means
    something is buried. Collapsing is presentational only: the header count
    stays the true total.

    COLLAPSE ONLY WHAT CANNOT MATCH, WHICH IS A PROOF AND NOT A HEURISTIC.
    A chrome slot whose SessionID no session file on disk names can never be
    matched again (see recorded_window_ids). Everything else is listed:
    a title, an app-id or a kitty cwd matches again the moment such a window
    opens, and a chrome id a file still names is one rekey_chrome may bind,
    so neither is ours to hide.

    NO EVIDENCE COLLAPSES NOTHING. An empty `recorded` means no session file
    was parsed, not that every slot is dead, and reading it the other way
    would hide exactly the slots a browser about to start is going to claim.

    AND THE TAB RECORD COUNTS AS A FILE: an id it still holds is one
    chrome_restart_binding can bind after the session file naming it is
    gone, so it is reachable too."""
    if recorded is None:
        recorded = recorded_window_ids() | {
            int(k) for k in load_chrome_tabs()["windows"] if k.isdigit()}
    if not recorded:
        return list(unlayout), []
    listed, gone = [], []
    for e in unlayout:
        key = e.get("title") or ""
        if (is_chrome_slot(key)
                and int(key.rsplit(":", 1)[1]) not in recorded):
            gone.append(e)
        else:
            listed.append(e)
    return listed, gone


def _restore_report(pairs, live, unlive, unlayout, unplaceable, outs, dry,
                    acted):
    """The summary a restore prints. Lifted out because a restore that places
    nothing and a restore that COULD place nothing look identical until this
    says which, and it is the part most likely to grow."""
    print(f"matched {len(pairs)}/{len(live)}  unmatched-live {len(unlive)}  "
          f"unmatched-layout {len(unlayout)}  "
          f"unplaceable {len(unplaceable)}  "
          f"{'acted ' + str(acted) if not dry else ''}")
    for lv in unlive:
        # THROUGH `log_title`, because this is the one row here that renders a
        # LIVE view's own title. The matched rows are app-id plus geometry and
        # UNMATCHED-LAYOUT is a stored entry's KEY-title, which for another
        # account is already its source name; this row was the exception the
        # 2026-11-02 audit missed, and it printed six of the work account's
        # window titles in full on manifold.
        print(f"  UNMATCHED-LIVE   {app_of(lv)[:20]:20} | "
              f"{log_title(lv)[:42]}")
    listed, gone = _unlayout_split(unlayout)
    for e in listed:
        print(f"  UNMATCHED-LAYOUT {e['app_id'][:20]:20} | {e['title'][:42]}")
    if gone:
        print(f"  UNREACHABLE      {'google-chrome':20} | {len(gone)} slot(s)"
              f" from previous browser runs, ageing out on the TTL")
    # THE REASON TRAVELS WITH THE ROW, because there are two now and they want
    # different things done: an absent output means come back to that desk,
    # and a cell outside the grid means this desk's grid shrank under a slot
    # that was learned on a wider one. One wording for both would send a
    # reader to the wrong one, which is the trap this report has met before.
    for lv, e, why in unplaceable:
        print(f"  UNPLACEABLE      {app_of(lv)[:20]:20} | {why}")


PROFILE_MARK = "usher.profile"   # last profile we acted on, per boot


def redisplay_plan(was, now, running):
    """What a display event calls for: "none", "ask" or "here".

    Pure, so the whole table is checkable with no compositor and no hwdp. The
    cell that matters is the first: this hook fires on EVERY output burst (a
    screen blanking and waking, a kanshi reapply, a re-detect), and acting on
    those was a measured mistake, so only a real profile change does anything.

    THE DAEMON DOES THE WORK WHEN THERE IS ONE, because it owns the store and
    the placer; the hook placing windows itself is a second placer with no
    verification. With no daemon there is no service to ask and a one-shot
    restore here is all that can happen, which is the same two-branch shape
    `forget` takes."""
    if not now or was == now:
        return "none"
    return "ask" if running else "here"


def do_transpose():
    """Ask the daemon to TRANSPOSE: sweep the existing windows onto where they
    belong now. The client never sweeps itself, for the reason `reload` does
    not start a daemon: placement is the service's job and the service is the
    one holding the store and the placer's socket.

    REFUSES WITH NO DAEMON rather than reporting success, which is the lesson
    the mode verbs taught: `usher settle` used to write the arm file and print
    `settled to settled` having done nothing, because the clock lives in the
    worker. Nothing was assessed here either, so it is EXIT_CANNOT."""
    if not watcher_pid():
        print("usher: no daemon is running, so there are no windows to "
              "transpose: start one with `usher-mgr watch`", file=sys.stderr)
        return EXIT_CANNOT
    try:
        os.makedirs(os.path.dirname(SWEEP_FILE), exist_ok=True)
        with open(SWEEP_FILE, "w") as f:
            f.write(f"{time.time()}\n")
    except OSError as e:
        print(f"usher: cannot ask for a transpose: {e}", file=sys.stderr)
        return EXIT_FAIL
    print("usher: asked the daemon to transpose (sweep the open windows)")
    return EXIT_OK


def do_display_changed():
    """The display-change entry point, for hwdp's `changed` hook.

    That edge fires on EVERY output burst: a monitor blanking and waking, a
    kanshi reapply, a re-detect, not only when the set of monitors actually
    differs. Re-arming the placing window on each of those was a mistake:
    place means every mapped window is put back where it is remembered, so
    a window deliberately moved during the session would be yanked home every
    time a screen blinked, which is exactly the teleporting the settled state
    exists to prevent.

    So act only on a REAL profile change. The marker lives in the runtime dir,
    so it is per-boot: the first display event after login has nothing to
    compare against and is treated as a change. The daemon reads a request
    for the desk it already has loaded, with no output change in force, as
    nothing to do (Watcher._take_redisplay), and its login restore waits
    for the desk's grid itself (Watcher._await_login_grid).
    """
    now = profile_id(fresh=True)
    mark = os.path.join(runtime_dir(), PROFILE_MARK)
    try:
        with open(mark) as f:
            was = f.read().strip()
    except OSError:
        was = ""
    act = redisplay_plan(was, now, watcher_pid())
    if act == "none":
        return 0                     # same monitors; nothing to do, silently
    try:
        with open(mark, "w") as f:
            f.write(now + "\n")
    except OSError as e:
        logline(f"display-changed: cannot record the profile: {e}")
    if act == "ask":
        try:
            os.makedirs(os.path.dirname(REDISPLAY_FILE), exist_ok=True)
            with open(REDISPLAY_FILE, "w") as f:
                f.write(now + "\n")
            logline(f"display changed: profile {was or '(none)'} -> {now}; "
                    "asked the daemon to re-place")
            return 0
        except OSError as e:
            logline(f"display-changed: cannot ask the daemon: {e}")
    logline(f"display changed: profile {was or '(none)'} -> {now}; "
            "no daemon, restoring here")
    want = desk_grid()
    if not wait_for_grid(want, lambda: ipc().list_outputs(), DOCK_HOLD):
        logline(f"display-changed: the {want[0]}x{want[1]} grid never "
                "arrived, so restoring against the one there is")
    try:
        do_restore(dry=False)
    except Exception as e:
        logline(f"display-changed: restore failed: {e}")
    return 0


# Seconds to wait for every app a plugin asked to quit. Bounded on purpose:
# this runs between a human pressing Reboot and the machine rebooting, so it
# must never be the reason that does not happen.
WIND_DOWN_TIMEOUT = float(os.environ.get("USHER_WIND_DOWN_TIMEOUT", 8))


def _wind_down_wait(pids):
    """Wait for everything a plugin asked to quit, under ONE bounded deadline.
    Bounded because this runs between a human pressing Reboot and the machine
    rebooting, so it must never be the reason that does not happen.

    EPERM IS NOT ESRCH, and reading them as one thing is how this reported a
    clean stop it had not performed. `os.kill(p, 0)` answers three ways and
    only two of them used to be distinguished:

        gone            ProcessLookupError (ESRCH, errno 3)   what we waited
                                                              for
        there, not ours PermissionError    (EPERM, errno 1)   NOT gone
        there, ours     no exception

    Measured: against a live process of another uid the probe raises EPERM,
    and against a dead pid ESRCH, so a bare `except OSError` counts a running
    process somebody else owns as having exited. That became reachable the day
    a second account ran its own browser on this display.

    A FOREIGN PID IS REPORTED AND NOT WAITED FOR, rather than waited for and
    then given up on: we can never signal it, so the deadline would be spent
    learning nothing while a human waits to reboot. Its own session is what
    winds it down."""
    if not pids:
        _announce("usher: nothing asked to quit; session captured")
        return 0
    _announce(f"usher: asked {len(pids)} process(es) to quit")
    foreign = set()
    end = time.time() + WIND_DOWN_TIMEOUT
    while time.time() < end:
        alive = []
        for p in pids:
            try:
                os.kill(p, 0)
                alive.append(p)
            except ProcessLookupError:
                pass                     # exited, which is the whole point
            except PermissionError:
                foreign.add(p)           # THERE, and not ours to stop
            except OSError:
                pass
        pids = alive
        if not pids:
            break
        time.sleep(0.2)
    if foreign:
        _announce(f"usher: {len(foreign)} process(es) belong to another "
                  f"user and "
              f"cannot be stopped from here, so they were NOT waited for "
              f"({' '.join(str(p) for p in sorted(foreign))}); that account's "
              f"own session is what winds them down")
    if pids:
        _announce(f"usher: {len(pids)} still running after "
              f"{WIND_DOWN_TIMEOUT:g}s; going ahead anyway")
    elif foreign:
        # NOT "all exited cleanly", which would be the same overclaim one
        # level up: everything we could reach went, and something we could
        # not reach is still there.
        _announce("usher: everything this session owns exited cleanly")
    else:
        _announce("usher: all exited cleanly")
    return 0


def retain_logoff(dest=None):
    """Keep the snapshot AND the store from the last clean logoff. Returns the
    files written.

    WHY, MEASURED 2026-11-05: Signal came back on the wrong workspace after a
    reboot, and the question "what did the store say just before the logoff?"
    was UNANSWERABLE. The store said ws[2,0] at 15:02 (a prediction proves
    it) and ws[0,0] when the daemon loaded it at 15:35, the window was at
    ws[2,0] at 15:34:11 (the ring proves it), and `do_capture` demonstrably
    learns. So a slot was not updated from the window's last position, and
    which pass did it cannot be recovered.

    THE FORENSIC RECORD CANNOT SPAN A SESSION BOUNDARY, which is the gap this
    closes. The history ring is 20 files and covered SEVEN AND A HALF MINUTES
    on that box; the milestones are daily and do not roll. There is nothing in
    between, and a logout/login is precisely where this package's failures
    live: four of the incidents in its notes are "what did this look like
    before the login", asked after the ring had rolled.

    ONE GENERATION, overwritten each logoff, so it is bounded: two files, and
    it answers the only question that needs the pair (the store and the screen
    at the same instant, before anything tore down).

    NO NEW DISCLOSURE SURFACE, which has to be said because a copy of a
    redaction has been the leak three times here. Both sources are ALREADY
    redacted at the point they are written: `snapshot()` blanks a foreign
    window's title and `learn()` its label. This copies them as they are and
    adds nothing, which `test/selftest` asserts rather than assumes.
    """
    d = dest or os.path.join(STATE, "logoff")
    os.makedirs(d, exist_ok=True)
    wrote = []
    snap = os.path.join(STATE, "current.json")
    if os.path.exists(snap):
        shutil.copy2(snap, os.path.join(d, "current.json"))
        wrote.append(os.path.join(d, "current.json"))
    # THE STORE THAT IS LOADED, by name, so the pair describes ONE desk. A
    # glob would copy every profile and the question is about this one.
    kbf = kb_path()
    if os.path.exists(kbf):
        shutil.copy2(kbf, os.path.join(d, os.path.basename(kbf)))
        wrote.append(os.path.join(d, os.path.basename(kbf)))
    return wrote


def do_wind_down():
    """Bring the session to a clean stop: capture, stand down, let go.

    The counterpart of the relaunch path, and the same shape: each plugin
    knows how to release its own app, exactly as it knows how to bring it back.

    THE ORDER IS THE WHOLE THING:

    1. CAPTURE while the session is still intact. This is the last moment the
       layout is true, and the only snapshot guaranteed to describe a desk
       somebody actually had.
    2. STOP THE WATCHER. Without this it keeps capturing as the apps go away
       and faithfully records a session with no browser in it, which is then
       what the next login restores. The capture above would be overwritten by
       the session dying.
    3. Ask each plugin to release its app, then wait once, bounded.

    Deliberately does NOT reboot, log out, or stop anything else. Power is the
    caller's business; usher's is knowing what the session was and letting it
    go tidily. Always exits 0: a failure here must never strand somebody at a
    machine that will not shut down."""
    try:
        do_capture()
        # THE COUNT, IN THE LOG, because "captured 0 window(s)" is the exact
        # signature of the failure this ordering exists to prevent and the
        # power menu discards this process's stdout entirely.
        _announce("usher: wind-down captured %d window(s) with the session "
                  "still intact"
                  % len((load_snapshot() or {}).get("windows", [])))
        # AND KEPT, because the ring cannot reach back this far from the next
        # login. Inside the same `try` deliberately: this is a diagnostic
        # convenience and must never be the reason a machine will not go down.
        _kept = retain_logoff()
        _announce("usher: kept the pre-logoff snapshot and store (%d file(s)) "
                  "so the next login can be compared against it"
                  % len(_kept))
    except Exception as e:
        _announce(f"usher: CAPTURE FAILED, winding down anyway: {e}")
    # STEP 1 NOW REACHES ACROSS ACCOUNTS, and the order is the same feature it
    # has always been, one account over. An enclave captured AFTER its apps
    # are killed records an empty desk, and the next login then restores
    # nothing from a record that looks perfectly valid: September's
    # browser-less capture, on somebody else's uid.
    #
    # ASKED FOR THE ACCOUNTS WITH WINDOWS HERE RIGHT NOW, read live rather
    # than from the snapshot just written, because this is the last moment
    # they are true and a stale source would be woken for nothing.
    #
    # BOUNDED AND NEVER FATAL, like every other step here: a source that
    # cannot be reached is logged and the machine still goes down. `usher
    # cleanly` must never be the reason a box will not reboot.
    try:
        _lv = ipc().list_views(filter_mapped_toplevel=True)
        _win = {}
        source_trigger(source_trigger_plan(_lv), "capture", windows=_win,
                       views=_lv)
        # AND SAY WHETHER THE TWO SIDES AGREED, from the one place that holds
        # both. The join is the compositor's own identifier now rather than
        # two hashes of a live title, so a rate below 100% is a real finding
        # rather than ordinary drift; reported per source so it cannot read
        # as "no windows".
        for _r in source_window_report(_lv, _win):
            _announce(f"usher: window identity, {_r}")
        # AND RE-TAKE THE CAPTURE IF THAT TAUGHT US ANYTHING, which is the
        # same re-take `_capture_once` already does and the one place it was
        # not applied. This runs in the CLI process, so the per-window map was
        # EMPTY when the capture above was stamped (the map is filled by a
        # trigger and lives in the process that was triggered), and `snapshot`
        # stamps each window's key: measured on manifold, seventeen of one
        # account's windows stamped ONE key blind against twelve sighted.
        #
        # THE ORDER IS STILL THE FEATURE. The first capture happens FIRST,
        # while the session is certainly intact, so this is a refinement and
        # never a replacement: the trigger is a sudo subprocess and putting it
        # ahead of the capture would risk the one thing this sequence exists
        # to guarantee.
        if _win:
            do_capture()
            _kept = retain_logoff()
            _announce("usher: re-captured with %d account(s) identified, and "
                      "kept %d pre-logoff file(s)" % (len(_win), len(_kept)))
    except Exception as e:
        print(f"usher: could not ask other accounts to capture: {e}",
              file=sys.stderr)
    try:
        do_stop()
    except Exception:
        pass
    try:
        live = ipc().list_views(filter_mapped_toplevel=True)
    except Exception:
        live = []
    pids = []
    for p in plugins():
        try:
            pids += list(p.wind_down(live) or [])
        except Exception as e:
            print(f"usher: wind-down ({getattr(p, 'name', '?')}): {e}",
                  file=sys.stderr)
    return _wind_down_wait(pids)


# --- the seated session -------------------------------------------------
# MOVED DOWN FROM cli (2026-10-03) because the DAEMON needs it too, and the
# module edge is one-way: cli imports engine, never the reverse.
#
# WHY THE DAEMON CANNOT JUST USE `loginctl lock-session` WITH NO ARGUMENT:
# that acts on the CALLER's session, which is whatever started it. Under the
# compositor autostart that happens to be the right one; started by hand from
# an ssh shell it is the SSH session, which has no seat, so locking it protects
# nothing. Measured while building this: the daemon's XDG_SESSION_ID was 15,
# the ssh connection. Resolve the seat explicitly instead of inheriting it.
def seated_session(user, listing):
    """(session id, leader pid) for `user`'s seated login session, or None.

    PURE, over `loginctl list-sessions` output, so the parsing is testable
    without a session. Columns are SESSION UID USER SEAT LEADER CLASS TTY.

    THREE THINGS MUST AGREE and any two give a wrong answer: this user has a
    SEATLESS session for the ssh connection asking the question and another for
    the user manager, and the greeter holds a SEATED one of its own. So it takes
    user AND seat AND class to mean the login on the physical display.
    """
    for line in listing.splitlines():
        col = line.split()
        if (len(col) >= 6 and col[2] == user and col[3] != "-"
                and col[5] == "user"):
            return col[0], col[4]
    return None


# --- locking a summoned session -----------------------------------------
# A LOGIN YOU SUMMONED IS ONE YOU ARE NOT SITTING AT, so `usher cleanly login`
# leaves a logged-in console unattended and unlocked. usher created that
# exposure, so usher owes the lock and, more importantly, owes the WARNING
# when it cannot deliver one. Leaving it to something else means nobody warns.
#
# usher DOES NOT LOCK ANYTHING ITSELF. It asks logind, and whatever the session
# registered as its locker does the work (vigilance here). Same split as "mux
# owns sessions, usher owns windows": a configured lock COMMAND would be a
# second copy of a fact the session already publishes, and the copy nobody
# looks at is the one that drifts.
#
# THE GATE IS CAPABILITY, NOT CONFIGURATION (the user's call, and the sharper
# rule): it does not matter whether a command is written down, it matters
# whether this box can actually be locked. So the answer is MEASURED, not
# declared, and the measurement is the lock itself plus LockedHint read back.
LOCK_WAIT = 8.0            # seconds to wait for LockedHint after asking
LOCKED_MARKER = "usher.locked"
SUMMON_MARKER = "usher.summoned"


def summon_marker():
    """The one path both sides of the summoned contract name. Resolved on
    call, not at import, because runtime_dir() is what the tests sandbox."""
    return os.path.join(runtime_dir(), SUMMON_MARKER)


def arm_summoned():
    """Record that the login about to start was summoned. Best effort: a
    failure here costs the lock and must never stop the login, which is the
    same reasoning as `cleanly`'s refusal never blocking a power action."""
    try:
        with open(summon_marker(), "w") as f:
            f.write("1")
        return True
    except OSError as e:                                   # noqa: BLE001
        print(f"usher: could not record the summon ({e}); the console may "
              "come up UNLOCKED", file=sys.stderr)
        return False


def take_summoned():
    """Was THIS session summoned? Consumed as it is read, like take_mode.

    TWO SOURCES, because the first one stops working the moment the session
    is composed of UNITS rather than a process tree:

        USHER_SUMMONED=1   `usher-greetd` sets it into greetd's session
                           environment, so it reaches the daemon by plain
                           exec inheritance: greetd -> the session command ->
                           the compositor -> the autostart.
        the MARKER         `cleanly login` writes it before exec'ing the
                           provider, in usher's own runtime dir.

    A UNIT IS NOT A CHILD, which is what the marker is for. Under uwsm (or any
    design where the compositor is a `--user` unit) the daemon is started by
    the user manager and inherits the ACTIVATION environment, not greetd's.
    Measured in uwsm 0.25.2: `env_session.conf` carries exactly
    `Varnames.session_specific` (XDG_SEAT, XDG_SEAT_PATH, XDG_SESSION_ID,
    XDG_SESSION_PATH, XDG_VTNR) from the launching context, and everything
    else in a unit's environment is what the env preloader COMPUTES. A
    per-login flag fits none of that, so the env var silently becomes absent
    and a summoned console is left UNLOCKED with nobody at it.

    THE OBVIOUS FIX IS WRONG IN THE OTHER DIRECTION: naming it in a static
    env file makes EVERY console login read as summoned, so usher would lock a
    console the user is sitting in front of. Worse than the gap it closes.

    WRITTEN BY `cleanly login` AS THE USER, not by the root provider, which
    keeps the privilege rule trivial: the file lives in the user's own runtime
    dir beside every other usher marker, so there is no root-owned file in a
    user tree and no user-writable file in a root tree. It is tmpfs, so it
    cannot survive a boot.

    CONSUMED RATHER THAN DATED, and this is the decision worth keeping. A
    freshness window looks like the way to stop a stale marker locking a later
    CONSOLE login, and it cannot work: the interval between the write and this
    read contains A HUMAN TYPING A PASSWORD at the provider's prompt, so any
    timeout tight enough to reject a stale marker is also tight enough to
    reject a real one, and those two errors are not symmetric (a wrong lock is
    an annoyance; a missed one is the exposure this exists to close). One-shot
    consumption bounds the stale case to a single extra lock instead.
    """
    p = summon_marker()
    present = os.path.exists(p)
    if present:
        # BEFORE acting on it, so a crash between here and the lock cannot
        # leave it to be re-consumed by a later login.
        try:
            os.remove(p)
        except OSError:
            pass
    return present or os.environ.get("USHER_SUMMONED") == "1"


def loginctl(*args, timeout=10):
    """(rc, stdout) from loginctl, or (None, "") if it cannot be run."""
    try:
        r = subprocess.run(["loginctl", *args], capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""


def lock_plan(have_loginctl, seated, hint, forced=False):
    """What to do about locking a summoned session. PURE, so the whole matrix
    is checkable with no session, no logind and no compositor.

    `hint` is the session's CURRENT LockedHint: "yes", "no", or None when it
    could not be read at all. The asymmetry that drives this: refusing to lock
    costs a lock, and locking the WRONG thing (or believing a lock that did
    not happen) costs the console. So every uncertain cell declines and says
    so, and only `forced` suppresses the complaint.

        loginctl  seated  hint   ->
        no        -       -         "no-loginctl"   cannot ask anyone
        yes       no      -         "no-session"    nothing seated to lock
        yes       yes     yes       "already"       somebody already locked it
        yes       yes     no        "lock"          ask, then VERIFY
        yes       yes     None      "unverifiable"  can ask, cannot confirm
    """
    if not have_loginctl:
        return "no-loginctl"
    if not seated:
        return "no-session"
    if hint == "yes":
        return "already"
    if hint is None:
        return "forced-unverifiable" if forced else "unverifiable"
    return "lock"


def session_locked_hint(sid):
    """The session's LockedHint as "yes"/"no", or None if unreadable.

    ONLY TRUSTWORTHY FOR A LOGIND-INITIATED LOCK, which is what usher does.
    A locker started some other way (wlogout's power menu runs a bare
    swaylock) locks the screen without telling logind, so the hint stays "no"
    over a genuinely locked session. That is a real inconsistency in the
    caller, not here, and it is why this is never read as "is the screen
    locked" in general: only as "did the lock I just requested take"."""
    rc, out = loginctl("show-session", str(sid), "-p", "LockedHint",
                        "--value")
    if rc != 0:
        return None
    v = out.strip()
    return v if v in ("yes", "no") else None


def _seated_now():
    """(session id, leader) for this user's seated session, or None. One
    place, because lock_now, lock_capability and the summoned-lock marker all
    ask the same question and a second spelling is how they come to differ."""
    import getpass
    rc, out = loginctl("list-sessions", "--no-legend")
    if rc is None:
        return None
    return seated_session(getpass.getuser(), out)


def lock_capability():
    """(ok, plan, detail): can this box lock its seated session right now?

    Deliberately asks the SAME questions lock_now() will, so a pre-flight
    answer and the real attempt cannot disagree. It genuinely cannot prove a
    LOCKER exists, because logind's Lock is a signal and its subscribers are
    not enumerable, so this is honest about the limit: it reports that a lock
    can be REQUESTED, and the only proof of one being HONOURED is doing it
    and reading the hint back."""
    import getpass
    rc, out = loginctl("list-sessions", "--no-legend")
    have = rc is not None
    seated = seated_session(getpass.getuser(), out) if have else None
    hint = session_locked_hint(seated[0]) if seated else None
    plan = lock_plan(have, seated, hint)
    detail = {
        "no-loginctl": "loginctl cannot be run, so no lock can be requested",
        "no-session": "no seated login session on the physical display",
        "already": "the seated session is already locked",
        "unverifiable": "LockedHint cannot be read, so a lock cannot be "
                        "confirmed",
        "lock": "a lock can be requested and confirmed",
    }.get(plan, plan)
    return plan in ("lock", "already"), plan, detail


def lock_now(wait=LOCK_WAIT, forced=False):
    """Lock the seated session and VERIFY it took. (locked, plan, detail).

    REPORTS THE END STATE, NEVER THE CALL RETURNING, which is the lesson the
    plymouth core-capture script taught the same week: `loginctl lock-session`
    exits 0 whether or not anything is listening, so its status says nothing
    at all. The hint read back is the only evidence."""
    import getpass
    rc, out = loginctl("list-sessions", "--no-legend")
    have = rc is not None
    seated = seated_session(getpass.getuser(), out) if have else None
    hint = session_locked_hint(seated[0]) if seated else None
    plan = lock_plan(have, seated, hint, forced=forced)
    if plan == "already":
        return True, plan, "already locked"
    if plan not in ("lock", "forced-unverifiable"):
        _, _, detail = lock_capability()
        return False, plan, detail
    sid = seated[0]
    lrc, _ = loginctl("lock-session", str(sid))
    deadline = time.time() + wait
    while time.time() < deadline:
        if session_locked_hint(sid) == "yes":
            return True, "locked", f"session {sid} locked and confirmed"
        time.sleep(0.25)
    if plan == "forced-unverifiable":
        return False, "forced-unverifiable", (
            f"asked logind to lock session {sid} (rc {lrc}); LockedHint is "
            f"unreadable, so this is NOT confirmed")
    return False, "not-honoured", (
        f"asked logind to lock session {sid} (rc {lrc}) and LockedHint never "
        f"became yes within {wait:.0f}s: nothing is handling the Lock signal")


def do_lock(forced=False):
    """Lock the seated session, and SAY what happened. Non-zero if it did not.

    A verb of its own because the mechanism has to be checkable by hand: the
    daemon does this at a moment nobody is watching, so "does locking work on
    this box" must be answerable without arranging a summoned login."""
    locked, plan, detail = lock_now(forced=forced)
    print(f"usher: {'locked' if locked else 'NOT locked'} ({plan})")
    print(f"  {detail}")
    if not locked and plan == "not-honoured":
        print("  Nothing is handling logind's Lock signal for this session.")
        print("  On this fleet that is vigilance-logind.service; check it is")
        print("  running, or lock from the desktop once to confirm the path.")
    return 0 if locked else 1


def lock_summoned_session():
    """Lock the console if THIS session was summoned, once per boot.

    WHY HERE AND NOT IN `cleanly login`: that command execs a provider and
    returns before any session exists, so it cannot lock what has not started.
    The daemon runs INSIDE the session and is the first usher code to do so.

    LOCK BEFORE PLACING, because the gap before the lock is the whole
    exposure and placement works perfectly well under one: both a window MOVE
    and the entire relaunch chain have been measured landing against an active
    swaylock.

    ONCE PER SESSION via a runtime marker, because a reload re-execs the
    supervisor and would otherwise lock the user out mid-session on every
    deploy."""
    if not take_summoned():
        return None
    # THE MARKER CARRIES THE SESSION ID, and must: the login user LINGERS on
    # this fleet (so the ssh agent survives the last logout), so
    # XDG_RUNTIME_DIR SURVIVES A LOGOUT and a marker that only asked "does the
    # file exist" would suppress the lock on every summoned login after the
    # first, with no reboot in between, leaving a console open for somebody
    # who is not in front of it. A different session id means not-yet-locked.
    marker = os.path.join(runtime_dir(), LOCKED_MARKER)
    seated = _seated_now()
    sid = seated[0] if seated else ""
    try:
        with open(marker) as f:
            done_for = f.read().strip().split("\n")[-1]
    except OSError:
        done_for = None
    if done_for is not None and done_for == f"session={sid}":
        return None
    locked, plan, detail = lock_now()
    # THE FAILURE IS LOUD AND THE SUCCESS IS NOT SILENT EITHER. An unlocked
    # console after a summoned login is a security state, so it is recorded
    # where the forensic record already lives rather than only on a stdout
    # the autostart discards.
    if locked:
        logline(f"summoned login: locked the console ({plan})")
    else:
        logline(f"summoned login: COULD NOT LOCK THE CONSOLE ({plan}): "
                f"{detail}")
    try:
        with open(marker, "w") as f:
            f.write(f"{plan}\nsession={sid}")
    except OSError:
        pass
    return locked


# --- predict / verify: the only non-circular end-to-end check ------------
# `restore --dry-run` compares the STORE against the SCREEN, so it is CIRCULAR:
# when something teaches the store the wrong answer, both agree and it reports
# everything ok. It did exactly that on manifestor (9/9 ok over a store that
# had been taught a cascade position) and on manifold (ok while two terminal
# slots had been shrunk to kitty's default).
#
# A PREDICTION BREAKS THE CIRCLE BY PREDATING THE EVENT. Record what SHOULD
# come back, reboot, then diff. The reference cannot have been corrupted by
# the thing under test, because it was written before it ran. This is the
# check that made the 2026-10-03 shrink bug a one-line diff instead of an
# argument about what the layout used to be.
PREDICTION = os.path.join(STATE, "prediction.json")


def _prediction_rows():
    """One row per live window: what it IS now and where it SHOULD land.

    Both halves matter. `label` is the RAW title, which is how a chrome window
    is recognised AFTER a restart (its `chrome:win:<id>` key is minted fresh
    by the new browser process, so the key cannot be the only handle). `key`
    is how a TERMINAL is recognised, since `term:resume` is stable across
    restarts where its banner title is not. Verify tries key first, then
    label, and says which one hit."""
    kb = load_knowledge()
    sock = ipc()
    outs = {o["name"]: o for o in sock.list_outputs()}
    panels = panel_map()
    rows = []
    wins = snapshot(sock)["windows"]
    # ONE SLOT PER WINDOW, CONSUMED ONCE, in the writer's own order (view id).
    # Taking the first matching key for every window gave all N shells of one
    # directory slot 0's rect, so a prediction said "ok" over a layout with
    # them stacked, which is the one thing it exists to catch.
    taken = {}
    used = set()
    for w in slot_order(wins):
        app = w.get("app_id") or ""
        ks = slot_keys(kb, app, w.get("key") or "", w.get("source") or "")
        # EXHAUSTED MEANS NO SLOT, not the last one again: the placer leaves
        # such a window where it opened, so predicting a rect for it would
        # claim a placement that is never going to happen.
        k = next((c for c in ks if c not in used), None)
        if k is not None:
            used.add(k)
        taken[id(w)] = k
    for w in wins:
        app = w.get("app_id") or ""
        # An app_id-ONLY key ends in NUL (see kkey / appid_only), which is how
        # a uniquely-identified app like Signal is stored, so both shapes have
        # to be tried or those windows read as having no slot.
        # WHERE IT WILL GO: a pinned slot's pin, else its last-seen rect.
        _e = kb.get(taken.get(id(w)))
        e = placement_entry(_e) if _e else None
        # THE RESOLVED output, not the stored name. Those differ exactly when
        # a panel has moved connector, and a prediction quoting the stale name
        # would report every such window as WRONG on the next verify.
        eo = entry_output(e, outs, panels) if e else None
        rows.append({
            "key": w.get("key"),
            "app_id": w.get("app_id"),
            "label": w.get("title"),
            "cmd": w.get("cmd"),
            "expect_workspace": e.get("workspace") if e else None,
            "expect_sticky": bool(e.get("sticky")) if e else False,
            "expect_pos": e.get("pos") if e else None,
            "expect_size": e.get("size") if e else None,
            "expect_output": eo["name"] if eo else None,
        })
    return rows


def do_predict(out=None):
    """Write what the next restore SHOULD produce. Exits 0 always: this
    records, it does not judge."""
    path = out or PREDICTION
    rows = _prediction_rows()
    doc = {"recorded": time.time(), "host": os.uname().nodename,
           "profile": profile_id(), "windows": rows}
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
    os.replace(tmp, path)
    noslot = [r["key"] for r in rows if r["expect_workspace"] is None]
    print(f"predicted {len(rows)} window(s) -> {path}")
    print(f"  profile {doc['profile']}  host {doc['host']}")
    if noslot:
        # A window with no slot cannot be predicted, and saying so here beats
        # reporting it as a failure later: it was never going to be placed.
        print(f"  {len(noslot)} with NO remembered slot (will not be placed):")
        for k in noslot:
            print(f"      {str(k)[:60]}")
    return 0


def verify_index(live):
    """Live windows grouped by the pair a predicted row names them with. PURE.

    THE PAIR IS `(app_id, identity)`, which is the STORE's own key shape, and
    an index on the identity ALONE is not a near miss: three of one account's
    apps share the source-alone identity, so every one of those rows is handed
    the same window and the rows whose app it is not report WRONG against
    their own correct expectation. Measured on manifold with a store carrying
    no drift at all.

    NOT the store key itself, though that is what placement matches on:
    `verify` compares the SCREEN against a PREDICTION and must not read the
    store, which is the circularity it exists to break. The pair is derivable
    from both sides without it.

    A LIST, because the pair is not unique either. Two windows legitimately
    share one key (the owner's two terminals in one directory, an account's
    windows it cannot tell apart), and a dict keeps whichever was seen last,
    so which row read `ok` came down to iteration order."""
    by_pair, by_label = {}, {}
    for w in live:
        k = w.get("key")
        if k:
            by_pair.setdefault(((w.get("app_id") or ""), k), []).append(w)
        # THE LABEL WITHOUT ITS COUNTS: "Signal (1)" in a prediction is
        # "Signal" once the message is read, and the window is the same one
        lab = strip_counts(w.get("title"))
        if lab:
            by_label.setdefault(lab, []).append(w)
    return by_pair, by_label


def _verify_find(row, live_by_pair, live_by_label):
    """The live windows a predicted row refers to, and which matcher found it.

    KEY FIRST, because it is the thing usher actually places on. LABEL second,
    for the apps whose key is only valid within one process lifetime."""
    k = row.get("key")
    group = live_by_pair.get(((row.get("app_id") or ""), k)) if k else None
    if group:
        return group, "key"
    lab = strip_counts(row.get("label"))
    if lab and lab in live_by_label:
        return live_by_label[lab], "label"
    return None, None


def _verify_deltas(w, row, tol):
    """Which of a row's four expectations this window misses. PURE.

    THE OUTPUT IS ONE OF THEM, and it was not: `expect_output` was written
    into every prediction row and read by NOTHING, so `verify` could not see
    a window that came back ON THE WRONG MONITOR.

    `place_of` returns the position WITHIN its workspace, so `pos` is
    output-relative: the same cell and the same offset on a different panel
    is a numerically IDENTICAL row, and the output name is the only thing
    that separates them. Measured: a row expecting DP-2 against a live
    window at the same ws/pos/size on eDP-1 answered `ok` with no deltas.

    LATENT ONLY WHILE A BOX HAS ONE OUTPUT, which is both of this fleet's
    today and neither of them historically (one has six profile stores). It
    is the DOCK case outright: a window returning to the right cell on the
    laptop panel instead of the external is exactly what the per-panel slot
    work exists to prevent, and the one non-circular check could not say so.

    NOT TOLERANCED, because a name is not a measurement: `tol` exists for a
    client that rounds a size to whole cells, and there is no near-miss
    version of being on another monitor."""
    bad = []
    # A STICKY WINDOW IS ON EVERY WORKSPACE, so its workspace is whichever one
    # was being viewed when each side was read: compare monitor and position.
    _sticky = row.get("expect_sticky") or w.get("sticky")
    for field, exp in (("workspace",
                        None if _sticky else row["expect_workspace"]),
                       ("pos", row["expect_pos"]),
                       ("size", row["expect_size"])):
        got = w.get(field)
        if exp is None or got is None:
            continue
        # A WORKSPACE IS A CELL INDEX, NOT A MEASUREMENT: `tol` is pixels,
        # and on a 3x3 grid no two cells differ by more than 2, so a
        # tolerant compare read every wrong workspace as `ok`.
        _t = 0.5 if field == "workspace" else tol
        if any(abs(float(a) - float(b)) > _t for a, b in zip(got, exp)):
            bad.append(f"{field} {got} != {exp}")
    # AND EITHER SIDE DECLINING TO SAY CONCLUDES NOTHING, the same rule the
    # three numeric fields follow: `expect_output` is None when the entry's
    # panel resolves to no attached output, and a live row carries no
    # `output` at all if the snapshot predates the field.
    _eo, _go = row.get("expect_output"), w.get("output")
    if _eo is not None and _go is not None and _eo != _go:
        bad.append(f"output {_go} != {_eo}")
    return bad


def verify_verdict(wins, row, tol):
    """Did a predicted row's slot come back, and the deltas if not. PURE.

    ANY MEMBER SATISFIES THE ROW, because a shared key holds exactly ONE slot
    and the slot ledger deliberately leaves the other windows where they
    opened, saying so in watch.log. "Did the layout come back" is answered by
    somebody being at the remembered place, not by all of them being, and
    requiring all would report that design as a fault on every box with two
    terminals in one directory."""
    bads = [_verify_deltas(w, row, tol) for w in wins]
    if any(not b for b in bads):
        return True, []
    return False, (bads[0] if bads else [])


def verify_row_name(row):
    """What to call a predicted row in the report. PURE.

    THE APP IS HALF THE KEY, so a row with no label has to print it: another
    account's titles are redacted, so three of that account's apps all report
    as the bare source name and a reader cannot tell which row failed."""
    lab = (row.get("label") or "").strip()
    if lab:
        return lab[:44]
    return f"{row.get('app_id') or '?'} | {row.get('key') or '?'}"[:56]


def do_verify(against=None, tol=2):
    """Diff the live layout against a prediction. Non-zero on any miss.

    TOLERANCE, because an exact pixel match is the wrong bar: kitty rounds to
    whole cells and adds padding, so a window asked for 2138x1672 legitimately
    comes back a pixel or two off (the notes measured 2176x1761 for a 2132x1690
    request). A few pixels is agreement; 1085x672 against 2138x1672 is the bug
    this exists to catch, and no tolerance hides that."""
    path = against or PREDICTION
    if not os.path.exists(path):
        print(f"usher: no prediction at {path}", file=sys.stderr)
        print("usher: run `usher predict` BEFORE the thing you want to "
              "test", file=sys.stderr)
        return EXIT_CANNOT
    # THE SAME REFUSAL AS A MISSING ONE, since this read was not even in a
    # try: an unparseable or non-object prediction answered a raw traceback,
    # and `doc["windows"]` KeyError'd on an object without that key. A
    # prediction we cannot read is no prediction, which is what EXIT_CANNOT
    # means.
    doc = json_object(path)
    if doc is None or not isinstance(doc.get("windows"), list):
        print(f"usher: the prediction at {path} is unreadable or has no"
              " window list", file=sys.stderr)
        print("usher: run `usher predict` again", file=sys.stderr)
        return EXIT_CANNOT
    rows = doc["windows"]
    live = snapshot(ipc())["windows"]
    by_pair, by_label = verify_index(live)
    # A BROWSER RESTART RENAMES EVERY CHROME WINDOW (a SessionID is minted
    # per run), so a prediction taken before a reboot named ids no window
    # has now and every Chrome row read GONE however well the restore went.
    # The re-key log records each move; a row's key is carried through the
    # moves made after the prediction was recorded.
    log = read_rekey_log()
    since = doc.get("recorded", 0)
    if not isinstance(since, (int, float)) or isinstance(since, bool):
        since = 0

    age = (time.time() - doc.get("recorded", 0)) / 3600.0
    print(f"against {path} ({age:.1f}h old, host {doc.get('host')}, "
          f"profile {doc.get('profile')})")
    if doc.get("profile") != profile_id():
        # The single likeliest reason a whole layout fails to come back, and
        # it is NOT a bug: a different monitor set has its own store, which
        # starts empty. Say it loudly rather than printing 17 failures.
        print(f"  PROFILE CHANGED: predicted {doc.get('profile')}, now "
              f"{profile_id()}")
        print("  A different monitor set has its own (empty) store, so "
              "nothing was placed from the predicted one.")

    ok = miss = moved = noslot = 0
    for r in rows:
        name = verify_row_name(r)
        if r.get("expect_workspace") is None:
            noslot += 1
            print(f"  skip   {name}  (had no slot when predicted)")
            continue
        hops = 0
        if r.get("key"):
            ck, hops = carry_identity(r["key"], log, since)
            r = dict(r, key=ck)
        wins, how = _verify_find(r, by_pair, by_label)
        if how == "key" and hops:
            how = f"key, followed {hops} restart(s)"
        if not wins:
            miss += 1
            print(f"  GONE   {name}")
            continue
        landed, bad = verify_verdict(wins, r, tol)
        share = f"  ({len(wins)} share this key)" if len(wins) > 1 else ""
        if landed:
            ok += 1
            print(f"  ok     {name}  (by {how}){share}")
        else:
            moved += 1
            print(f"  WRONG  {name}  (by {how}){share}")
            for b in bad:
                print(f"           {b}")

    print(f"verify: {ok} ok, {moved} wrong, {miss} gone, {noslot} unpredicted")
    return 0 if (moved == 0 and miss == 0) else 1


def restore_by_surface(pairs, unlive, live, outs, profile, kb=None):
    """`restore`'s half of the rule the daemon's placer applies: a paired
    window whose slot here disagrees with the surface it held at the desk it
    came from is given the surface's slot instead (surface_dictates), and a
    live window with no slot here is given its surface's slot (the seed).
    Returns (pairs, unlive). The clock is the DAEMON's (desk_clock), since a
    one-shot's own load is not when you arrived at this desk.

    `kb` is the store the pairs' entries came from, so each entry's key is
    known and a FAMILY is paired as a set with its members on the other
    desk (paired_other), as the daemon does at a login."""
    left, loaded = desk_clock(profile)
    if not surface_map()[0]:
        return pairs, unlive
    kb = kb or {}
    keys = {id(e): k for k, e in kb.items()}
    seen = [(app_of(w), identity(w)) for w in live]

    def _src(w):
        return window_origin(w.get("pid"))[0] or ""

    out = []
    for lv, e in pairs:
        app, ident = app_of(lv), identity(lv)
        if left is not None and not e.get("sticky"):
            src = _src(lv)
            mine = paired_other(kb, keys.get(id(e)),
                                other_family(app, ident, profile, src))
            if surface_dictates(
                    e, [mine] if mine else other_profile_entries(
                        app, ident, profile, src),
                    left, 1 if mine else seen.count((app, ident)), loaded):
                seed, _why = surface_target(app, ident, src, profile, outs,
                                            [mine] if mine else None)
                if seed:
                    e = seed
        out.append((lv, _undrift(lv, e, outs, profile, _src)))
    still = _restore_seeds(unlive, out, outs, profile, kb, _src)
    return out, still


def _undrift(lv, e, outs, profile, src_of):
    """restore_by_surface's second rule for one pair: A SLOT THE MAP HAS
    MOVED OUT FROM UNDER goes to where its surface is now, from its own
    entry. The entry to place from."""
    _o = entry_output(e, outs)
    if not e.get("seeded_from") and not e.get("sticky") and \
            slot_drifted(e, surface_map()[0], _o["name"] if _o else None):
        seed, _why = surface_target(app_of(lv), identity(lv), src_of(lv),
                                    profile, outs, [placement_entry(e)])
        if seed:
            return seed
    return e


def _restore_seeds(unlive, out, outs, profile, kb, src_of):
    """restore_by_surface's seeds: each live window with no slot here is
    given its surface's slot, appended to `out`. Returns those left
    unplaced. A family member takes the next sibling key, and the member
    of its family on the other desk that pairs with it (paired_other)."""
    still, given = [], []
    for lv in unlive:
        # THE DAEMON'S GATES: a window nobody can identify is never placed
        # from a guess, and one the user excluded is left alone.
        if unidentified(lv) or is_transient(lv):
            still.append(lv)
            continue
        app, ident, src = app_of(lv), identity(lv), src_of(lv)
        key = next_slot_key(app, ident, set(kb) | set(given))
        mine = paired_other(kb, key, other_family(app, ident, profile, src),
                            given)
        given.append(key)
        seed, _why = surface_target(app, ident, src, profile, outs,
                                    [mine] if mine else None)
        if seed:
            out.append((lv, seed))
        else:
            still.append(lv)
    return still


def do_restore(dry, only=None, source=None):
    sock = ipc()
    prof = profile_id()
    kb = None
    if source is None:
        kb = load_knowledge(prof)
        entries = list(kb.values())
        print(f"from the knowledge base (profile {prof})")
    else:
        label, snap = source
        entries = entries_from_snapshot(snap)
        print(f"from milestone {label} ({len(entries)} remembered window(s))")
    live = sock.list_views(filter_mapped_toplevel=True)
    outs = {o["name"]: o for o in sock.list_outputs()}
    # Read ONCE for the whole report, so every line is resolved against the
    # same answer rather than re-asking per entry.
    panels = panel_map()

    pairs, unlive, unlayout = match(live, entries, outs)
    # THE SURFACE DECIDES HERE TOO, as it does in the daemon, or `restore`
    # and its dry run report and undo what the daemon chose. Only for the
    # live store: a milestone is a deliberate replay of one moment.
    if source is None:
        pairs, unlive = restore_by_surface(pairs, unlive, live, outs, prof,
                                           kb)
    acted = 0
    unplaceable = []
    for lv, e in pairs:
        if only and (only not in (lv.get("title") or "")) \
                and (only not in app_of(lv)):
            continue
        e = placement_entry(e)
        o = entry_output(e, outs, panels)
        if not o:
            # The window matched a remembered slot on an output that is NOT
            # attached right now (undocked, a monitor off, a different desk).
            # Nothing sane to do with it, but SAY SO: skipping in silence is
            # how a layout learned on another monitor set looks like usher
            # simply not working. See `doctor` and the per-profile store.
            _have = ", ".join(sorted(outs)) or "none"
            unplaceable.append((lv, e, f"saved on {e['output']}, not "
                                f"attached (have: {_have})"))
            continue
        # AND THE CELL MUST EXIST ON THIS DESK, which is the same category as
        # the output being absent: a slot this desk cannot honour. Placing it
        # anyway strands the window past the edge of the virtual desktop,
        # where no workspace navigation reaches it, and the read-back confirms
        # the stranding rather than catching it.
        e = sticky_entry(lv, e)
        if not cell_fits(e, {o["name"]: o}):
            _ws = o.get("workspace") or {}
            unplaceable.append((lv, e, f"saved on ws{tuple(e['workspace'])}, "
                                f"outside this desk's "
                                f"{_ws.get('grid_width')}x"
                                f"{_ws.get('grid_height')} grid"))
            continue
        e = fit_entry(e, o, over=0 if e.get("source") else deco_shadow())
        geom = target_geometry(e, o)
        g = lv.get("geometry", {}) or {}
        same = (g.get("x") == geom["x"] and g.get("y") == geom["y"] and
                lv.get("output-name") == o["name"])
        _cell = ("sticky" if e.get("sticky")
                 else f"ws{tuple(e['workspace'])}")
        label = f"{app_of(lv)[:18]:18} -> {o['name']} " \
            f"{_cell} pos{tuple(e['pos'])}" \
            + (" [inv]" if e.get("inverted") else "") \
            + (f" (surface {e['seeded_from']})" if e.get("seeded_from")
               else "")
        if dry:
            print(("  ok   " if same else "  MOVE ") + label)
            continue
        if not same:
            place(sock, lv["id"], e, o)
            acted += 1
            print("  placed " + label)
        # Invert follows the WINDOW, not the move. A window Chrome already
        # restored at its target position is matched-but-not-moved, and must
        # still get its inversion back: the "forgets some" bug was applying
        # invert only inside the move branch.
        if e.get("inverted"):
            apply_invert(sock, lv["id"])
            if same:
                print("  inverted " + label)
        if e.get("fullscreen"):
            apply_fullscreen(sock, lv["id"])
            if same:
                print("  fullscreen " + label)

    _restore_report(pairs, live, unlive, unlayout, unplaceable,
                    outs, dry, acted)


# --- place vs settled placement (the anti-whack-a-mole state machine) ----
# Placement is PLACE (place any known, non-excluded window) for a window
# after session start (or a `usher place` kick), then goes SETTLED
# (place ONLY usher/include anchors). A GLOBAL phase, orthogonal to the per-
# view PLACE_GRACE. Settled when the FLOOR has passed AND it has been quiet (no
# new window mapped) for IDLE_SETTLE, but never past the CAP:
#   place := not( (now-armed >= FLOOR and now-last_map >= SETTLE)
#                      or now-armed >= CAP )
# FLOOR is a floor, not a race: activity EXTENDS it, so a staggered restore
# keeps place alive as long as windows keep arriving within IDLE_SETTLE of
# each other, and `usher place` re-arms it by hand whenever that is not
# enough. All three are env-overridable.
#
# MEASURED BEFORE SHORTENING, over both boxes' whole logs (2026-10-30):
# restoration finishes in SECONDS, not minutes. The last placement after a
# daemon start was a median of 2s and a p90 of 7-9s, and the richest cold
# login in either log put TWELVE windows back in one second and was entirely
# done by three. The old 300s floor was sized for a job that takes 3s.
#
# AND THE OUTLIERS WERE NOT RESTORATION, which is what makes shortening safe
# rather than merely cheap: the only placements past 60s in either log were
# terminals the user opened at +67s and +87s, and an nm-applet Wi-Fi auth
# dialog at +386s. A window you open a minute in IS a mid-session window, and
# leaving it where it opens is what `settled` is FOR, so those were place mode
# reaching past its purpose rather than earning its length.
#
# A LATE IDENTITY NO LONGER NEEDS THE CLOCK, which is the other half. `late_ok`
# gives any window that MAPPED during place one placement at first
# identification whatever the clock says, so the slow cases this used to
# cover (a mux latch waiting on ssh, a browser that names a window late) are
# held by that instead. Only a late MAP depends on the floor now.
START_FLOOR = float(os.environ.get("USHER_START_FLOOR", 30))   # 30 s
# HOW BIG A GAP IN ARRIVALS MEANS THE STORM IS OVER, which is a property of
# how APPS SPAWN rather than of how long anyone wants placing. Measured over
# both boxes' logs: inter-arrival gaps during a restore run a median of 0s and
# a p90 of 2s, with a largest real gap of 4-5s (Chrome's own profile stagger
# is 4s, USHER_CHROME_STAGGER). The only larger gaps in either log, 20s and
# 65s, were the human opening terminals a minute after login, which is the
# opposite of a storm. So 15s was three times the widest real gap.
#
# RAISED TO 25s (2026-12-07) BY ANOTHER ACCOUNT'S BROWSER. On dragonfly the
# work account's Chrome maps its windows well after that account resumes,
# and a login there measured a REAL 17s gap between arrivals, which 15s
# missed. Across nine starts, 90% of gaps were 21s or less, and every larger
# one was not an arrival (a put-back, a late naming, a compositor restart).
# 25s clears the 17s gap with 8s to spare; widen it only on a measured gap.
#
# DELIBERATELY NOT DERIVED FROM START_FLOOR.
# They answer different questions from different bases, a preference against a
# spawn rate, and a derived knob stops being a knob: this one is public,
# documented and pinned, and the choice is between deleting it or inventing
# "set it to override the derivation", which is worse than either.
IDLE_SETTLE = float(os.environ.get("USHER_IDLE_SETTLE", 25))   # 25 s quiet
PLACE_CAP = float(os.environ.get("USHER_PLACE_CAP", 180))      # 3 min cap

# Runtime seams (ephemeral, like the singleton lock): the kick writes ARM_FILE,
# the worker reads it and publishes STATUS_FILE for `usher status` + the
# (Phase-2) tray gadget.
RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or STATE
ARM_FILE = os.path.join(RUNTIME_DIR, "usher.arm")
# The tray indicator READS this every second, so the name is a contract with
# usher_indicator.STATUS_FILE and the two must move together. It is runtime
# state under XDG_RUNTIME_DIR, recreated each boot, so renaming it needed no
# migration: an old file simply stops being written and goes at reboot.
STATUS_FILE = os.path.join(RUNTIME_DIR, "usher.status")
# A REQUEST, not a store: `usher forget` writes selectors here and the WORKER
# applies them. The daemon is the only writer of the knowledge base while it
# runs, so asking it to make the edit is the one way to do this with no race;
# editing the file under it loses the edit to the next capture, which rewrites
# the whole store from memory. Consumed and removed, like ADOPT_FLAG.
FORGET_FILE = os.path.join(RUNTIME_DIR, "usher.forget")
UNDO_FILE = os.path.join(RUNTIME_DIR, "usher.undo")
# THE SAME SHAPE, for the display-change edge: hwdp's hook writes the new
# profile here and the WORKER does the work. It used to place windows from the
# hook process itself, which is a second placer racing the daemon's, and the
# only placement path that never went through _place_view and so never had its
# read-back verified: that is precisely the condition that lost a placement to
# wayfire's own cascade (see PLACE_VERIFY), running at the one moment the
# compositor is re-laying-out every window it has.
REDISPLAY_FILE = os.path.join(RUNTIME_DIR, "usher.redisplay")
# AND ONE FOR A SWEEP ASKED FOR BY HAND. Separate from the redisplay request
# rather than reusing it with the current profile, because the two mean
# different things: a redisplay RELOADS the store and HOLDS learning while the
# displays settle, where a hand-asked transpose does neither. A request that
# had to claim the profile changed in order to ask for a sweep would be
# lying to the thing it asks.
SWEEP_FILE = os.path.join(RUNTIME_DIR, "usher.sweep")
# AND ONE FOR A CAPTURE ASKED FOR BY HAND, which exists because a one-shot
# verb is BLIND TO ANOTHER ACCOUNT'S WINDOWS. `_SOURCE_WINDOWS` is filled
# only by a trigger and lives in the process that was triggered, so `usher
# save` run from a shell resolves every foreign window to its source ALONE
# and writes that, where the daemon resolves the same windows per window.
# Measured 2026-11-06: ten of one account's chrome windows collapsed onto one
# key, and only the daemon's own next captures put the geometry back.
#
# THE DAEMON HAS THE MAP AND OWNS THE STORE, so it does the capture. Same
# client-asks-service shape as forget, reload, transpose and the redisplay
# edge, and it also gives every store-repair recipe in these notes the FORCED
# CAPTURE they need: capture is event-driven, so dropping a key and waiting
# relearns nothing.
CAPTURE_FILE = os.path.join(RUNTIME_DIR, "usher.capture")
# AND THE PUBLISHED PER-WINDOW MAP, which is not a request but a FACT the
# service holds and every presenter needs. See publish_sources.
SOURCES_FILE = os.path.join(RUNTIME_DIR, "usher.sources")
# AND WHEN THE DAEMON'S DESK WAS LAST USED AND ADOPTED. See desk_clock.
DESK_FILE = os.path.join(RUNTIME_DIR, "usher.desk")
# THE NETWORK HOLD: what is waiting for the network (a fact, written by
# whoever relaunched), and a request to start it now (consumed by the
# daemon). Runtime state, so a hold is about this boot and no other.
HELD_FILE = os.path.join(RUNTIME_DIR, "usher.held")
RELEASE_FILE = os.path.join(RUNTIME_DIR, "usher.release")
# AN ACCOUNT'S RESUME: who is being waited for, and how each last ended
# (see mark_waiting).
WAITING_FILE = os.path.join(RUNTIME_DIR, "usher.waiting")
RESUMED_FILE = os.path.join(RUNTIME_DIR, "usher.resumed")
# AND WHERE FOCUS WAS JUST BEFORE THE LATEST DISPLAY CHANGE, a fact for
# whoever follows the person across a dock (tackup T14). See focus_before.
FOCUS_FILE = os.path.join(RUNTIME_DIR, "usher.focus")
# A focus record younger than this at the moment a change is first seen is
# not trusted to describe the moment BEFORE it (see focus_before).
FOCUS_SETTLE = 1.0
FOCUS_KEEP = 16


def focus_point(v, sizes):
    """(connector, fx, fy, view) for a view: the output it is on, its centre
    as a fraction of that output (0..1), enough to tell the top of a split
    panel from its bottom, and its view id, so the window itself can be
    focused again after a re-place (hwdp U8). None when it is on no output
    we know the size of, which covers a parked view: it reads `null`, and no
    output is named that. PURE.

    A VIEW'S GEOMETRY IS OUTPUT-LOCAL, relative to the workspace on show,
    and a focused window is on the workspace on show, so its centre lies
    within the output; clamped anyway, since a window can overhang."""
    out = v.get("output-name")
    g = v.get("geometry") or {}
    wh = (sizes or {}).get(out)
    if (not out or not wh or wh[0] <= 0 or wh[1] <= 0
            or not all(isinstance(g.get(k), (int, float))
                       for k in ("x", "y", "width", "height"))):
        return None

    def frac(a):
        return round(min(1.0, max(0.0, a)), 4)
    vid = v.get("id")
    return (out, frac((g["x"] + g["width"] / 2) / wh[0]),
            frac((g["y"] + g["height"] / 2) / wh[1]),
            vid if isinstance(vid, int) and not isinstance(vid, bool)
            else None)


def focus_before(records, at, settle=FOCUS_SETTLE):
    """Of [(time, point)], oldest first, the point that describes focus
    BEFORE a display change first seen at `at`. PURE.

    NOT SIMPLY THE LATEST. An output leaving takes focus with it and wayfire
    hands focus to a surviving output, and nothing promises which of the two
    events arrives first. So a record younger than `settle` at `at` is not
    trusted: the answer is the newest one at least that old, which a person
    cannot have changed in the instant before unplugging. Failing that, the
    oldest one that predates `at`, which is the best evidence left."""
    old = [p for t, p in records if t <= at - settle]
    if old:
        return old[-1]
    prior = [p for t, p in records if t <= at]
    return prior[0] if prior else None


def publish_focus(point, serial):
    """Publish where focus was before the change numbered `serial`, or
    remove the answer when there is none, so a reader cannot be handed one
    from an earlier change. Never fatal."""
    try:
        if point is None:
            if os.path.exists(FOCUS_FILE):
                os.remove(FOCUS_FILE)
            return
        write_json(FOCUS_FILE, json.dumps(
            {"connector": point[0], "fx": point[1], "fy": point[2],
             "serial": int(serial),
             "view": point[3] if len(point) > 3 else None}))
    except OSError as e:
        logline(f"focus publish failed: {e}")


def read_focus(path=None):
    """(connector, fx, fy, serial, view) as published, or None. `view` is
    the focused window's id, or None when none was recorded (an answer from
    before it was, or a window with no id)."""
    d = json_object(path or FOCUS_FILE)
    if not d:
        return None
    c, fx, fy, s = (d.get("connector"), d.get("fx"), d.get("fy"),
                    d.get("serial"))
    if (not isinstance(c, str) or not c or isinstance(s, bool)
            or not isinstance(s, int)
            or not all(isinstance(x, (int, float)) and not isinstance(x, bool)
                       and 0 <= x <= 1 for x in (fx, fy))):
        return None
    vw = d.get("view")
    if isinstance(vw, bool) or not isinstance(vw, int):
        vw = None
    return c, float(fx), float(fy), s, vw


def do_last_focus():
    """`usher-mgr last-focus`: where focus was just before the latest
    display change, as `CONNECTOR FX FY SERIAL VIEW`. VIEW is the focused
    window's compositor view id, or `-` when none was recorded; it is LAST
    so a reader of the first four keeps its positions (hwdp U8). Exit 1,
    printing nothing, when there is no answer."""
    f = read_focus()
    if f is None:
        return EXIT_FAIL
    print(f"{f[0]} {f[1]:.4f} {f[2]:.4f} {f[3]} "
          f"{'-' if f[4] is None else f[4]}")
    return EXIT_OK


def focus_shown(v, sizes):
    """Is live view `v` somewhere the person can see it: mapped, not
    minimized, on an output we know, with its centre inside that output?
    PURE. A view's geometry is relative to the workspace ON SHOW, so a
    centre inside the output means the window is on the shown workspace;
    one placed onto another cell lies outside it. Used before giving focus
    back after a re-place, which must not switch the person's workspace."""
    if not v or v.get("minimized") or v.get("mapped") is False:
        return False
    out = v.get("output-name")
    g = v.get("geometry") or {}
    wh = (sizes or {}).get(out)
    if (not out or not wh or not all(isinstance(g.get(k), (int, float))
                                     for k in ("x", "y", "width", "height"))):
        return False
    cx, cy = g["x"] + g["width"] / 2, g["y"] + g["height"] / 2
    return 0 <= cx < wh[0] and 0 <= cy < wh[1]


LOG_CAP = 256 * 1024   # rotate watch.log past this; bounds it to ~2x LOG_CAP


def is_dev_path(path):
    """Does `path` sit outside an install? PURE, so it is checkable.

    SITE-PACKAGES IS THE TEST, and it is the one this tree already uses for
    the cwd-shadow trap: an install (system, user or any venv) puts the
    package there, and `PYTHONPATH=~/src/usher` or a bare `python -m usher`
    from the repo does not.

    A COMPONENT RATHER THAN A SUBSTRING, because a substring test calls
    `~/src/site-packages-notes/usher` an install. Checked against that
    shape."""
    return "site-packages" not in os.path.dirname(
        os.path.abspath(path)).replace(os.sep, "/").split("/")


def from_dev_tree():
    """Is THIS module running from a dev tree? Cached: logline asks per
    line, and the answer cannot change inside a process."""
    global _DEV_TREE
    if _DEV_TREE is None:
        _DEV_TREE = is_dev_path(__file__)
    return _DEV_TREE


_DEV_TREE = None


def logline(msg):
    """Append a timestamped line to the daemon's own log. Autostart discards a
    child's stdout/stderr, so without this a death (or a skipped event) is
    invisible, which is exactly how a slow-login crash went unnoticed. Best
    effort: logging must never itself take the daemon down. Rotated at LOG_CAP
    (one generation kept) so a respawn loop cannot fill the disk: the tree
    has a 14G-session-log scar behind that caution.

    **A LINE FROM A DEV TREE SAYS SO**, because this log is the forensic
    record this package leans on to settle "usher or the human" and nothing
    marked a line that did not come from the installed code. Measured on
    manifestor: five lines, including

        relaunch (desktop default) error: name 'missing' is not defined

    from a HALF-EDITED working tree run against the live session, for a
    NameError no commit ever had, plus `titan capture:` fixture rows on a box
    with no second account at all. A reader six hours later cannot tell those
    from production, and the suite's own `_quiet_log` cannot help: it patches
    this function for the SUITE, and a hand probe, a plant runner or any
    `PYTHONPATH=<tree> python -m usher <verb>` is not the suite.

    THE MARK RATHER THAN A REFUSAL, because a dev run that logs nothing is
    harder to debug than one that logs honestly, and because the daemon this
    is for is the installed one: the prefix costs production nothing and
    makes the other case self-identifying for ever."""
    try:
        os.makedirs(STATE, exist_ok=True)
        path = os.path.join(STATE, "watch.log")
        try:
            if os.path.getsize(path) > LOG_CAP:
                os.replace(path, path + ".1")
        except OSError:
            pass
        mark = "[dev] " if from_dev_tree() else ""
        with open(path, "a") as f:
            f.write(f"{time.strftime('%F %T')} {mark}{msg}\n")
    except OSError:
        pass


def pick_socket(names, env=None):
    """Which compositor socket to use, given the candidate paths.

    PURE, so the decision is testable without a compositor. Returns a path, or
    None when there is nothing to pick (the caller lets pywayfire report it).

    AN EXPLICIT WAYFIRE_SOCKET ALWAYS WINS, because someone who set it means it.
    """
    env = os.environ if env is None else env
    if env.get("WAYFIRE_SOCKET"):
        return env["WAYFIRE_SOCKET"]
    if len(names) == 1:
        return names[0]
    if len(names) > 1:
        # A stale socket from a previous session would have us talk to the
        # wrong compositor, or fail in a way that reads like a bug. Say so
        # rather than picking.
        raise RuntimeError(
            f"{len(names)} wayfire sockets present, so which session to use "
            "is ambiguous. Set WAYFIRE_SOCKET and run again: "
            + ", ".join(names))
    return None


# Set by wayfire_socket() when it had to HUNT rather than read the environment,
# so the daemon can log it and doctor can report it. A path, not a bool: the
# directory searched is the useful half of the message.
SOCKET_HUNTED = None
_HUNT_WARNED = False


def _warn_hunted(rundir, found):
    """Say ONCE, on stderr, that the environment was not clean.

    THE FALLBACK WORKING SILENTLY IS HOW THE ORIGINAL BUG HID. A missing
    WAYFIRE_SOCKET is a FAULT IN WHOEVER SET UP THE SHELL, not a normal
    condition, and the cost of papering over it quietly is that nobody fixes
    the shell: usher keeps working, and the next tool that needs the variable
    fails for a reason nobody connects to this.

    stderr, not the log: a CLI verb must not append to watch.log, which is the
    forensic record of what usher did to a session. The daemon has its stdio
    discarded by the compositor autostart, so watch.py logs this separately at
    startup from SOCKET_HUNTED.
    """
    global _HUNT_WARNED
    if _HUNT_WARNED:
        return
    _HUNT_WARNED = True
    print(f"usher: WAYFIRE_SOCKET is unset, so the socket was found by "
          f"searching {rundir}", file=sys.stderr)
    print(f"usher:   using {found}", file=sys.stderr)
    print("usher:   nothing is broken here, but a tool that does NOT search "
          "will fail", file=sys.stderr)
    print("usher:   in this shell. Export it, or have whatever manages this "
          "shell's", file=sys.stderr)
    print("usher:   environment carry it.", file=sys.stderr)


def wayfire_socket():
    """Find the compositor socket: the environment, else the runtime dir.

    PYWAYFIRE DOES NOT FIND IT, which is the whole reason this exists.
    WayfireSocket() reads WAYFIRE_SOCKET and otherwise gives up; its
    `allow_manual_search` searches /tmp ONLY, and this compositor puts its
    socket in XDG_RUNTIME_DIR, so that option cannot help here either.

    WHY IT MATTERS AWAY FROM THE DAEMON: the compositor exports
    WAYFIRE_SOCKET only to what IT starts, so a shell often does not have it,
    and that is exactly where a person types `usher cleanly logoff`.

    DO NOT ASSERT A CAUSE IN THE WARNING. Report what was observed and what
    the reader can do; an inferred cause sends them after a remedy that
    cannot help.

    XDG_RUNTIME_DIR with a /run/user/<uid> default, since that is the standard
    name for the directory and a shell that has lost one may have lost both.
    """
    global SOCKET_HUNTED
    if os.environ.get("WAYFIRE_SOCKET"):
        return os.environ["WAYFIRE_SOCKET"]
    rundir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    found = pick_socket(sorted(glob.glob(
        os.path.join(rundir, "wayfire-*.socket"))))
    if found:
        SOCKET_HUNTED = rundir
        _warn_hunted(rundir, found)
    return found


def ipc():
    """One IPC socket, now, with the path DISCOVERED. For the one-shot verbs.

    `connect` is the daemon's door (it retries while the compositor comes up);
    this is every other caller's. Both exist so that NOTHING ELSE constructs a
    WayfireSocket: five call sites used to do it directly and therefore skipped
    the discovery, which is why `usher cleanly logoff` could not reach a
    compositor that `usher-mgr` was talking to happily. A selftest check now
    asserts these two are the only constructors.
    """
    return UsherSocket(wayfire_socket())


def connect(retries=25, delay=0.2):
    """Open an IPC socket, retrying while the compositor's socket comes up. At
    autostart the ipc plugin may not have exported WAYFIRE_SOCKET yet, and
    WayfireSocket() raises at once with no retry of its own, so a daemon that
    connects eagerly can die before it ever watches (kanshi-mgr retries the
    same way, ~5s). Only the initial connect retries; a mid-session drop is a
    real teardown and is handled by the caller.

    The socket is DISCOVERED (see wayfire_socket) rather than left to
    pywayfire, which only reads the environment. Re-resolved on every attempt,
    because the retry loop exists for the case where it does not exist yet."""
    last = None
    for _ in range(retries):
        try:
            return UsherSocket(wayfire_socket())
        except Exception as e:      # socket absent/unready: wait and retry
            last = e
            time.sleep(delay)
    raise last


def is_desync_error(e):
    """True if e means the IPC socket is POISONED (off-by-one) and only a
    reconnect can cure it, as opposed to a benign server error-response (e.g.
    "view is not toplevel") that leaves the socket in sync. The desync CAUSE is
    a request timeout, whose response is left unread in the buffer; the SYMPTOM,
    on the next call, is wrong-shaped data (KeyError/TypeError/IndexError) or a
    framing/decoding failure. A clean server error-response is none of these, so
    we must NOT reconnect on it (that would churn a fresh socket on every popup
    the compositor declines to place)."""
    if isinstance(e, (KeyError, IndexError, TypeError, AttributeError)):
        return True
    msg = str(e).lower()
    return "timeout" in msg or "json decod" in msg or "empty response" in msg


def acquire_singleton():
    """One watcher only. Two would double-place every window and race the
    knowledge writes: a hand-launched stopgap outliving the next autostart is
    the concrete case. flock auto-releases when the holder exits (even a
    crash), so the slot frees itself with no stale-pidfile cleanup. Returns the
    held fd (keep it for the process lifetime), None if another watcher holds
    it, or "unlocked" if the lock infra itself is unavailable (never let a lock
    failure disable restore: degrade to unlocked and say so)."""
    import fcntl
    d = os.environ.get("XDG_RUNTIME_DIR") or STATE
    try:
        os.makedirs(d, exist_ok=True)
        fd = os.open(os.path.join(d, "session-watch.lock"),
                     os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as e:
        logline(f"singleton: cannot open lock ({e}); continuing unlocked")
        return "unlocked"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def runtime_dir():
    """XDG_RUNTIME_DIR (session-private tmpfs) or STATE as fallback: the one
    place the lock file and the adopt flag live."""
    return os.environ.get("XDG_RUNTIME_DIR") or STATE


ADOPT_FLAG = "session-adopt"   # armed by resume/reload, consumed at init.
#                                Its CONTENT is the mode; empty reads as adopt,
#                                which is what the flag used to mean.

# How a worker generation starts. There are THREE answers, and for a long time
# there were only two, which cost real data:
#
#   restore  place what is already open against the store   (`watch`)
#   adopt    take the current layout as the new truth       (`resume`)
#   quiet    touch nothing at all                           (`reload`)
#
# `quiet` exists because a CODE DEPLOY needs to restart the daemon without
# expressing an opinion about the layout, and neither of the other two can do
# that. `adopt` looks harmless (it moves no windows) but it CAPTURES, so it
# overwrites every remembered slot with wherever that window currently sits,
# and it deliberately grants no grace deadline, so those windows are never
# placed afterwards either. Used as a deploy reload (five times on manifold on
# 2026-09-24) it quietly rewrote a layout learned over days to match one that
# had failed to restore, and then reported everything as correct, because by
# then it WAS self-consistent.
MODES = ("restore", "adopt", "quiet")


def do_forget(selectors, apply=False, purge=False, app=None, unpin=False):
    """Drop remembered slots the selectors name. Previews unless `apply`.

    WHY A VERB AND NOT A HAND EDIT. Five separate repair recipes in this
    project's notes begin "stop the daemon, edit the store, restart", and
    every one of them risks the same two traps: the capture loop rewrites the
    whole store from memory, so an edit under a running daemon is lost, and a
    restart cannot be quiet (the `watch` verb arms RESTORE itself), so it ends
    in a placement pass that moves windows nobody asked to move.

    SO THE RACE IS AVOIDED TWO WAYS, one per state, and it says which:
      daemon UP   write a request; the WORKER applies it, so the only writer
                  of the store is still the only writer. No stop, no restart,
                  no placement pass.
      daemon DOWN apply it here, because nothing else is writing.

    PREVIEWS BY DEFAULT, since this deletes learned data: a slot can be
    relearned only by putting that window back by hand. `--apply` is the
    explicit act, and the store is copied aside first either way.

    `unpin` is the same path for `usher unpin`: it selects the same way and
    drops only the PIN, so the slot stays and the window goes back to the
    layout."""
    verb = "unpin" if unpin else "forget"
    if not selectors:
        print(f"usher: {verb} needs a selector, e.g."
              " 'chrome:win:*' or 'kitty:/src/*'", file=sys.stderr)
        return EXIT_FAIL
    kb = load_knowledge()
    hits = forget_matches(kb, selectors, app)
    if unpin:
        hits = [k for k in hits if pin_of(kb[k])]
    if not hits:
        print(f"nothing {'pinned ' if unpin else ''}matches "
              f"{' '.join(selectors)}"
              f"{f' for app {app}' if app is not None else ''}"
              f" in {len(kb)} entries")
        return EXIT_OK
    for k in hits:
        # THE PREVIEW SHOWS THE IDENTITY, not the identity plus an index: the
        # index is an ASSIGNMENT nobody has seen, so a row naming it reads as
        # a key the user wrote. Each member of a family still prints its own
        # row, which is what says how many are going.
        kapp, _, ident = slot_base(k).partition("\x00")
        e = kb[k]
        print(f"  {kapp[:20]:20} | {(ident or '(by app-id)')[:40]:40}"
              f" ws{[int(x) for x in e['workspace']]}")
    if not apply:
        print(f"{len(hits)} of {len(kb)} entries would be "
              f"{'unpinned' if unpin else 'dropped'}."
              " Re-run with --apply to do it.")
        return EXIT_OK
    if watcher_pid():
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        with open(FORGET_FILE, "w") as f:
            # A SELECTOR IS A GLOB OVER AN IDENTITY and none starts with
            # `!`, so the marker cannot be mistaken for one.
            f.write(("!unpin\n" if unpin else "")
                    + ("!purge\n" if purge else "")
                    + (f"!app {app}\n" if app is not None else "")
                    + "\n".join(selectors) + "\n")
        print(f"asked the running daemon to {'unpin' if unpin else 'drop'}"
              f" {len(hits)}; it owns the store while it runs, so it makes"
              " the edit")
        return EXIT_OK
    gone = forget_apply(kb, selectors, purge=purge, app=app, unpin=unpin)
    print(f"{'unpinned' if unpin else 'dropped'} {len(gone)}"
          " (no daemon running, so applied here)")
    return EXIT_OK


def do_undo(which=None, selectors=None, apply=False):
    """Merge a snapshot of this desk's store back in and put the windows
    where it says. With no snapshot named, LIST them. Previews unless
    `apply`.

    THE DAEMON MAKES THE EDIT AND MOVES THE WINDOWS, for forget's reason and
    one more: it relearns every open window from where it sits, so a merged
    slot for an open window is overwritten the next time that window moves
    unless the window is first MOVED to it. Without a daemon the merge is
    applied here and `usher restore` places from it."""
    prof = profile_id()
    have = snapshot_list(prof)
    if not which:
        if not have:
            print(f"no snapshots for this desk ({prof}) yet")
            return EXIT_OK
        now = time.time()
        for i, (t, p) in enumerate(have, 1):
            n = len(json_object(p) or {})
            print(f"  {i:3}  {os.path.basename(p)[:15]}  "
                  f"{(now - t) / 3600:6.1f}h ago  {n:4} entries  "
                  f"{('before ' + snapshot_tag(p)) if snapshot_tag(p) else ''}")
        print("usher undo N [SEL...] previews; --apply merges and places")
        return EXIT_OK
    path = snapshot_find(prof, which)
    if not path:
        die_cannot(f"usher: no single snapshot of {prof} is `{which}`;"
                   " `usher undo` lists them")
    snap = json_object(path)
    if snap is None:
        die_cannot(f"usher: {path} is not a readable store")
    snap, moved = translate_snapshot(snap, read_rekey_log(),
                                     snapshot_time(path) or 0)
    if moved:
        print(f"  ({moved} identit(ies) followed through the browser"
              " restarts since it was taken)")
    kb = load_knowledge(prof)
    _m, restored = snapshot_merge(kb, snap, selectors)
    for k in restored:
        app, _, ident = slot_base(k).partition("\x00")
        was, now_e = kb.get(k), snap[k]
        before = (f"ws{[int(x) for x in was['workspace']]}"
                  if isinstance(was, dict) and "workspace" in was else "new")
        print(f"  {app[:20]:20} | {(ident or '(by app-id)')[:34]:34}"
              f" {before} -> ws{[int(x) for x in now_e['workspace']]}")
    name = os.path.basename(path)[:-5]
    if not restored:
        print(f"nothing in {name} differs from the store")
        return EXIT_OK
    if not apply:
        print(f"{len(restored)} entr(ies) would be restored from {name}."
              " Re-run with --apply to merge them and place the windows.")
        return EXIT_OK
    if watcher_pid():
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        with open(UNDO_FILE, "w") as f:
            f.write(json.dumps({"from": name, "sel": selectors or []}))
        print(f"asked the running daemon to restore {len(restored)} from"
              f" {name} and place the windows")
        return EXIT_OK
    take_snapshot(kb, prof, tag="undo")
    merged, _r = snapshot_merge(kb, snap, selectors)
    save_knowledge(merged, prof)
    print(f"restored {len(restored)} from {name} (no daemon running, so"
          " merged here); `usher restore` places the windows")
    return EXIT_OK


def arm_mode(mode):
    """Arm how the next worker generation starts. One-shot, consumed at init."""
    p = os.path.join(runtime_dir(), ADOPT_FLAG)
    try:
        os.makedirs(runtime_dir(), exist_ok=True)
        if mode == "restore":
            if os.path.exists(p):
                os.remove(p)
        else:
            with open(p, "w") as f:
                f.write(mode + "\n")
    except OSError:
        pass


def take_mode():
    """The armed mode, cleared as it is read, so only the FIRST worker after
    the arming acts on it and a later respawn restores. An empty flag file is
    read as `adopt`: that is what its mere presence used to mean."""
    p = os.path.join(runtime_dir(), ADOPT_FLAG)
    try:
        with open(p) as f:
            mode = f.read().strip()
    except OSError:
        return "restore"
    try:
        os.remove(p)
    except OSError:
        pass
    return mode if mode in MODES else "adopt"


def watcher_pid():
    """The running supervisor's pid, or None. Reads the same lock file
    _signal_watcher does, but to ASK ABOUT the daemon rather than act on it,
    so it answers None instead of exiting."""
    d = os.environ.get("XDG_RUNTIME_DIR") or STATE
    try:
        pid = int(open(os.path.join(d, "session-watch.lock")).read().strip())
    except (OSError, ValueError):
        return None
    return pid if os.path.isdir(f"/proc/{pid}") else None


def daemon_code_age(pkg_dir=None):
    """(verdict, detail): is the RUNNING daemon on the code THIS process
    loaded? One of "none", "current", "stale", "unknown".

    INSTALLED IS NOT RUNNING, and nothing used to be able to see the gap. A
    pkg install replaces the venv while the live daemon keeps the code it
    started with, so a fix can sit deployed and inert: measured 2026-10-07 on
    both boxes at once, one of them 41 hours behind, which quietly invalidated
    two verifications that day.

    THE WORKER, NOT THE SUPERVISOR, and getting this backwards is the easy
    mistake: a reload RE-EXECS the supervisor IN PLACE, so its pid and start
    time never change, and comparing those would report stale forever after
    the first reload. The worker is respawned, so its start time is the only
    one that moves.

    `/proc/<pid>` is stat'ed for the start time rather than parsed out of
    `stat`, since its mtime IS that moment, and the children come from
    `/proc/<pid>/task/<pid>/children` rather than a scan of the process table,
    which in this tree has produced a self-match five times.

    `pkg_dir` exists so the three verdicts are checkable without installing
    anything, the same injectable-seam habit pick_session and greeter_choice
    use. It defaults to the package THIS process loaded, which is the honest
    question: is the daemon running the code I am?"""
    pid = watcher_pid()
    if pid is None:
        return "none", "no daemon is running"
    try:
        started = os.stat(f"/proc/{pid}").st_mtime
        kids = open(f"/proc/{pid}/task/{pid}/children").read().split()
        for k in kids:
            try:
                started = max(started, os.stat(f"/proc/{int(k)}").st_mtime)
            except (OSError, ValueError):
                pass
        # THE *.py FILES, NOT THE DIRECTORY, which is the same trap
        # plugins_sig records: IMPORTING this package writes a __pycache__
        # inside it, which bumps the directory's mtime to NOW, so the
        # directory reading called every daemon stale the instant it was
        # asked. A measurement must not be moved by the act of taking it.
        here = pkg_dir or os.path.dirname(os.path.abspath(__file__))
        built = max(os.stat(f).st_mtime
                    for f in glob.glob(os.path.join(here, "*.py")))
    except (OSError, ValueError) as e:
        return "unknown", f"could not read the times ({e})"
    if started >= built:
        return "current", f"worker started {int(started - built)}s after it"
    return "stale", (f"the worker predates this code by "
                     f"{int(built - started)}s, so a reload is owed")


def session_agent_sock():
    """(agent socket or None, where we looked) for the agent a RESPAWNED
    terminal would inherit.

    THE CALLER'S ENVIRONMENT IS THE WRONG ONE TO ASK, and asking it made
    `usher doctor` over ssh report a missing agent on a box whose session had
    one: an ssh shell has no SSH_AUTH_SOCK, and over ssh is exactly where this
    report gets run. The question is whether a window the DAEMON spawns can
    authenticate, and spawn_term inherits the DAEMON's environment, so that is
    the environment to read. Same fault as doctor calling itself blind from an
    unset WAYFIRE_SOCKET, and as the greeter resolution reading the caller's
    XDG_DATA_DIRS: THE ANSWER MUST NOT DEPEND ON WHO ASKS.

    /proc/<pid>/environ is the EXEC-TIME environment, which is the right
    reading here rather than the trap it is elsewhere: it is precisely what
    the daemon's children inherit.

    Falls back to our own environment with no daemon running, and SAYS which
    it used, because the two answers mean different things."""
    pid = watcher_pid()
    if pid is not None:
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                for kv in f.read().split(b"\0"):
                    if kv.startswith(b"SSH_AUTH_SOCK="):
                        return (kv.split(b"=", 1)[1].decode("utf-8", "replace"),
                                f"the daemon (pid {pid})")
            return None, f"the daemon (pid {pid})"
        except OSError:
            pass
    return os.environ.get("SSH_AUTH_SOCK"), "this shell; no daemon is running"


def _signal_watcher(sig, action, done):
    """Signal the running supervisor, whose pid is in the lock file (the single
    place that path lives). Exit if none is running or the signal fails."""
    d = os.environ.get("XDG_RUNTIME_DIR") or STATE
    path = os.path.join(d, "session-watch.lock")
    try:
        pid = int(open(path).read().strip())
    except (OSError, ValueError):
        die_cannot(f"usher: no running watcher to {action}")
    try:
        os.kill(pid, sig)
    except OSError as e:
        die_cannot(f"usher: cannot signal watcher pid {pid}: {e}")
    print(f"usher: {done} watcher (pid {pid})")


def do_stop():
    """Stop the watcher cleanly: SIGTERM the supervisor, whose stop handler
    terminates the worker and exits (releasing the lock). Replaces the
    `pkill -f 'usher-mgr watch'` dance, which races the respawn and can
    match the wrong process: including the shell running the pkill.

    AND IT DISARMS THE MODE, because an armed mode is an instruction to the
    NEXT GENERATION OF THE DAEMON BEING STOPPED, and stopping it voids that
    instruction. Without this, `usher reload` (which arms quiet) followed by a
    stop before the worker consumed it left a LANDMINE: the marker survives in
    the runtime dir, so the next LOGIN started quiet and restored nothing,
    with the session coming up unplaced for no visible reason. Found live
    while testing the reload paths: a `quiet` marker sitting armed with no
    daemon running.

    A later start is a FRESH intent, and a login means restore."""
    _signal_watcher(signal.SIGTERM, "stop", "stopped")
    arm_mode("restore")          # "restore" is the disarm: it removes the flag


def do_reload():
    """Reload the running watcher: arm quiet, then SIGHUP the supervisor,
    which re-execs and picks up new code.

    A CLIENT ACTION, the sibling of do_stop, and it SIGNALS rather than runs
    anything. `usher` is the command interface; it must never become the
    thing it talks to. This used to call `watch.do_watch()`, the SERVICE's
    entry point, which acquires the singleton and BECOMES the supervisor when
    none is running, in the FOREGROUND: a client silently turning into a
    daemon, and indistinguishable from a hang to whoever typed it.

    THE SERVICE KEEPS THAT DUAL NATURE AND SHOULD. `usher-mgr watch` run
    against a live instance signals it instead of starting a second one,
    which is the idempotence the autostart relies on. The mistake was the
    CLIENT borrowing that path, not the path existing.

    IT REFUSES rather than starting one, because a daemon started from a
    command shell inherits THAT shell's environment, and an ssh with no
    WAYLAND_DISPLAY is the recorded cause of a respawned terminal dying
    instantly with nothing but `[kitty] <defunct>` to show for it. The session
    starts the daemon because the session is what has the environment.

    ARMED ONLY ONCE THE SIGNAL IS GOING TO BE SENT. arm_mode writes a marker
    the next worker generation CONSUMES, so arming and then not reloading
    leaves it for the next LOGIN to eat, which would start quiet and restore
    nothing."""
    if watcher_pid() is None:
        print("usher: no daemon is running, so there is nothing to reload.",
              file=sys.stderr)
        print("usher: the session starts it (usher-mgr watch), and a login "
              "picks up new code by itself.", file=sys.stderr)
        sys.exit(EXIT_CANNOT)
    arm_mode("quiet")
    _signal_watcher(signal.SIGHUP, "reload", "reloaded")


