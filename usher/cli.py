"""The verb dispatch, and the console scripts' entries.

TWO FRONT ENDS OVER ONE TABLE, split by who does the typing:

    usher-mgr   the SERVICE. Started by the compositor autostart, by systemd,
                or by a hook. A human should never need to type it.
    usher       the CLI. Everything you ask of a running usher, plus the
                session's own coming and going (`usher cleanly ...`).

They are one dispatch because two lists of verbs drift: this was a single
command once, and the split is in the AUDIENCE column of VERBS rather than in
duplicated code.

The top of the three layers, and the only one that knows about both of the
others, which is what keeps the engine free of any reference to the daemon.
Every name is reached through its module (engine.do_capture, watch.do_watch)
rather than imported: it is a dispatch, so the qualification says which layer
a verb lands in, and it cannot accidentally freeze one of the engine globals
that reload_exclude / reload_anchor / reload_plugins REBIND at runtime: the
exclude and include verbs read two of them.
"""
import json
import os
import signal
import sys
import time

from . import doctor, engine, watch

# WHO MAY TYPE WHAT, and the usage text, in one place. "mgr" is the service,
# "cli" is the human, "both" is anything useful from either side. A verb missing
# here cannot be dispatched, which is deliberate: adding one means saying who it
# is for.
VERBS = {
    "watch":           ("mgr", "start the daemon in RESTORE mode"),
    "resume":          ("mgr", "start the daemon in ADOPT mode (no restore)"),
    "display-changed": ("mgr", "hwdp changed hook; no-op if the set matches"),
    "last-focus":      ("mgr", "where focus was before the display change"),
    "_super":          ("mgr", None),   # internal: the re-exec'd supervisor
    "_worker":         ("mgr", None),   # internal: the supervised worker
    # INTERNAL, AND REACHED THROUGH A SUDOERS GRANT. An enclave account runs
    # these as ITSELF to record and bring back its OWN apps, so the grant
    # names a fixed command with no wildcard and neither verb ever takes an
    # argument. Hidden from the usage text and refused by the `usher` entry
    # point for the same reason `_super` and `_worker` are: a verb a human
    # types is one somebody may extend, and the grant must not be able to
    # mean something nobody reviewed.
    "_source-capture": ("mgr", None),   # internal: this account's own roster
    "_source-resume":  ("mgr", None),   # internal: start this account's apps
    "save":            ("cli", "record the current layout"),
    "capture":         ("both", "record the current layout (alias of save)"),
    "restore":         ("cli", "put windows back [--dry-run] [--only S] "
                               "[--from SPEC]"),
    # predict/verify are a PAIR and only mean anything together: the reference
    # has to predate the event, which is what makes them the one end-to-end
    # check that is not circular the way `restore --dry-run` is.
    "lock":            ("both", "lock the seated session, and verify it took"),
    "predict":         ("cli", "record what the next restore SHOULD produce"),
    "verify":          ("cli", "diff the live layout against a prediction"),
    "cleanly":         ("cli", "login | logout | reboot | poweroff"
                               " [--force]"),
    "reload":          ("both", "pick up new code, touch nothing else"),
    "stop":            ("both", "stop the daemon (SIGTERM, not pkill)"),
    "launch":          ("both", "respawn saved-but-absent windows"),
    "forget":          ("both", "drop remembered slots [SEL...] [--app APP]"
                                " [--apply] [--purge]"),
    "unpin":           ("both", "hand pinned slots back to the layout"
                                " [SEL...] [--app APP] [--apply]"),
    "undo":            ("both", "list snapshots, or restore [N|NAME] [SEL...]"
                                " [--apply]"),
    "wind-down":       ("both", "last capture, then let the apps go"),
    "doctor":          ("both", "what it is doing, and what it is NOT"),
    "status":          ("both", "placement mode and seconds to settled"),
    "place":           ("both", "place every window that maps, a while"),
    "settle":          ("both", "settle now: leave new windows alone"),
    "toggle":          ("both", "flip place/settled (the tray click)"),
    "transpose":       ("both", "sweep open windows onto where they now go"),
    "release":         ("both", "start what waits for the network; ask an "
                                "account whose resume went wrong again"),
    "exclude":         ("both", "show the never-place rules as loaded"),
    "include":         ("both", "show the anchor rules as loaded"),
    "plugins":         ("both", "list loaded plugins"),
    "selftest":        ("both", "offline checks; no compositor needed"),
}

PROG = "usher"     # set per entry point, so messages name what was typed


def gate_blocks(who, audience):
    """Does an ENTRY with this audience refuse a VERB with that one?

    THE RULE, named once. A verb's audience says who it is for ("mgr", "cli",
    "both"); an entry's says what it accepts ("mgr", "cli", "any"). Conflating
    them once refused the SERVICE ITS OWN VERB, so the rule lives here and the
    tests call THIS rather than restating it, because a second copy of a
    predicate is a second thing to get wrong.
    """
    return audience != "any" and who != "both" and who != audience


def _usage(audience):
    shown = [(v, h) for v, (a, h) in VERBS.items()
             if h and (audience == "any" or a in (audience, "both"))]
    print(f"usage: {PROG} <verb> [options]\n", file=sys.stderr)
    for v, h in shown:
        print(f"  {v:16} {h}", file=sys.stderr)
    if audience == "cli":
        print("\nThe daemon itself is usher-mgr, started by the session.",
              file=sys.stderr)
    sys.exit(engine.EXIT_CANNOT)   # nothing was assessed: no such verb


def session_start(action):
    """Hand `action` to whatever this machine uses to start a console session.

    THE SEAM, and the reason usher has no idea what greetd is. The provider is
    exec'd, so it inherits the terminal (a password prompt must reach the human)
    and REPLACES us, which means its exit status is ours with nothing to
    forward or mistranslate.
    """
    path = engine.SESSION_START
    if not os.path.exists(path):
        engine.die_cannot(f"{PROG}: no session-start provider at {path}.\n"
                 "  usher does not know how this machine starts a session.\n"
                 "  Install one (tackup's compositor module provides one) or\n"
                 f"  link it yourself: ln -s <your-starter> {path}")
    if not os.access(path, os.X_OK):
        engine.die_cannot(
            f"{PROG}: {path} is not executable, so it would be silently\n"
                 "  skipped. That is the same no-op a 0644 hook is.")
    try:
        os.execv(path, [path, action])
    except OSError as e:
        engine.die_cannot(f"{PROG}: cannot run {path}: {e}")


# THE VERBS OF `cleanly`, each canonical name with the other words that mean
# it. The canonical names are systemd's and logind's (`systemctl reboot`,
# `systemctl poweroff`, a session's log out), which are also what GNOME and
# KDE call these in their menus ("Log Out", "Restart", "Power Off"). The
# names usher shipped first (`logoff`, `shutdown`) stay as aliases for good:
# tackup's power menu and logoff script call them.
#
# DELIBERATELY ABSENT: `halt` (systemd halts WITHOUT cutting power, so
# mapping it to poweroff would lie), and suspend, hibernate and lock, which
# end nothing and so need no wind-down.
CLEANLY_VERBS = {
    "login":    ("in", "log-in", "logon", "signin", "sign-in", "signon",
                 "sign-on"),
    "logout":   ("logoff", "log-off", "log-out", "out", "signout",
                 "sign-out"),
    "reboot":   ("restart", "bounce"),
    "poweroff": ("shutdown", "power-off", "powerdown", "power-down",
                 "down"),
}


def cleanly_verb(word):
    """The canonical `cleanly` verb `word` names, or None. PURE."""
    for verb, aliases in CLEANLY_VERBS.items():
        if word == verb or word in aliases:
            return verb
    return None


def cleanly_usage():
    """The verb list for a usage message: each canonical name, then what
    else is accepted for it. PURE, and derived, so it cannot drift from
    the table."""
    return "\n".join(f"  {v:9} (also: {', '.join(a)})"
                     for v, a in CLEANLY_VERBS.items())


def do_cleanly(args):
    """Enter and leave the session in good order.

    ONE SEQUENCE, AND IT MUST NOT BE COPIED: capture while the session is
    still true, stop watching so nothing overwrites that capture, let the apps
    go, and only then hand over power. Callers that keep their own copy drift
    apart, which is how the most-used power menu came to have neither the
    socket check nor the capture verification.
    """
    dry = "--dry-run" in args or "-n" in args
    force = "--force" in args or "-f" in args
    # The VERB is the first non-flag word, so `-n reboot` and `reboot -n` both
    # work. Taking args[0] made `-n` the verb and printed usage, which reads
    # like the dry run is unsupported rather than mis-parsed.
    positional = [a for a in args if not a.startswith("-")]
    verb = cleanly_verb(positional[0] if positional else "")
    if verb is None:
        # THE EXIT CONTRACT IS IN THE USAGE, because a caller reaching for
        # this sequence is deciding its own control flow and the asymmetry
        # (reboot and poweroff exec; logout returns) is otherwise only
        # visible in this source. tackup had the wrong belief about it for as
        # long as its power menu existed.
        engine.die_cannot(f"usage: {PROG} cleanly [-n] [--force] <verb>\n"
                 + cleanly_usage() + "\n"
                 "  reboot and poweroff EXEC systemctl and never return on\n"
                 "  success; logout signals the session and returns. A"
                 " non-zero\n"
                 "  exit means usher did NOT hand over, so one idiom covers\n"
                 f"  all three:  {PROG} cleanly <verb> || <your fallback>")
    # ENTERING IS THE ONE THAT RUNS WITH NO SESSION, so it must not meet any of
    # the checks below, every one of which would refuse for the very reason it
    # is being run.
    if verb == "login":
        # A SUMMONED LOGIN LEAVES A CONSOLE YOU ARE NOT SITTING AT, logged in.
        # usher creates that exposure, so it says so plainly and refuses if
        # this box cannot be locked, which is the user's rule: it does not
        # matter whether a lock is CONFIGURED, it matters whether one can
        # actually happen.
        #
        # THE CHECK IS HONEST ABOUT ITS LIMIT. logind's Lock is a signal and
        # its subscribers are not enumerable, so "a lock can be REQUESTED and
        # CONFIRMED" is the strongest thing provable before the session
        # exists. The daemon verifies the real thing in-session and shouts in
        # watch.log if it did not take.
        can, plan, detail = engine.lock_capability()
        if plan == "no-session":
            # Expected: nothing is logged in yet, which is WHY we are here.
            # The lock is the daemon's job once the session exists.
            can = True
            detail = ("no session yet, as expected; the daemon locks it on "
                      "arrival")
        if not can and not force:
            print(f"{PROG}: this box cannot lock its console ({plan})",
                  file=sys.stderr)
            print(f"{PROG}:   {detail}", file=sys.stderr)
            print(f"{PROG}: a summoned login would leave the console LOGGED "
                  f"IN and UNLOCKED,", file=sys.stderr)
            print(f"{PROG}:   with nobody sitting at it. Refusing.",
                  file=sys.stderr)
            print(f"{PROG}: fix the lock, or accept it with:", file=sys.stderr)
            print(f"{PROG}:   {PROG} cleanly login --force", file=sys.stderr)
            return 1
        if dry:
            print(f"{PROG}: would run {engine.SESSION_START} login")
            print(f"{PROG}: lock on arrival: {plan} ({detail})")
            if not can:
                print(f"{PROG}: FORCED past an unlockable console")
            return 0
        if not can:
            print(f"{PROG}: WARNING: forced past an unlockable console "
                  f"({plan}); it will be left UNLOCKED", file=sys.stderr)
        # TELL THE DAEMON THIS LOGIN WAS SUMMONED, by a route that does not
        # depend on being its ancestor. `USHER_SUMMONED=1` travels from the
        # provider through greetd by exec inheritance and stops working the
        # moment the compositor is a `--user` unit; see take_summoned. Written
        # LAST, after every refusal above, so a login that was declined
        # leaves nothing for a later console login to consume.
        engine.arm_summoned()
        session_start("login")     # execs; never returns
    return _cleanly_leave(verb, dry, force)


def session_tops(procs, leader, uid):
    """The topmost processes of a session that WE own, given {pid: (ppid, uid)}.

    PURE, so the walk is testable without a session to destroy.

    WHY NOT THE LEADER ITSELF, which is the obvious answer and is wrong here.
    logind records the process that called PAM as a session's leader, and greetd
    keeps that worker as ROOT so it can run pam_close_session at teardown. So on
    this stack the leader is root-owned and unsignalable by us:

        3423     root   greetd
         661839  root   greetd --session-worker 13      <- logind's Leader
          662787 jello  /bin/sh /usr/local/bin/startwayfire
           662894 jello wayfire

    ONE LEVEL DOWN IS OURS, and it is the session COMMAND the display manager
    exec'd as us, whose exit is the session's own graceful teardown. So: walk
    down from the leader and take every process we own whose PARENT we do not,
    which is the boundary where the display manager handed the session over.
    Usually exactly one. If the leader is already ours (a manager that keeps no
    root worker) that boundary is the leader itself, and this returns it.

    IT NAMES NO COMPOSITOR, which is what makes it generic: "what the display
    manager exec'd as the user" is what a session is.
    """
    def ours(pid):
        ent = procs.get(pid)
        return ent is not None and ent[1] == uid

    tops, seen, queue = [], set(), [leader]
    while queue:
        pid = queue.pop()
        if pid in seen:
            continue
        seen.add(pid)
        if ours(pid) and not ours(procs[pid][0]):
            tops.append(pid)
            continue                  # its children are below a top; stop here
        queue.extend(k for k, (pp, _u) in procs.items() if pp == pid)
    return sorted(tops)


def read_procs():
    """{pid: (ppid, uid)} for every process we can see, for session_tops."""
    out = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            uid = os.stat(f"/proc/{pid}").st_uid
            with open(f"/proc/{pid}/stat") as f:
                # comm can contain spaces and parens, so read ppid AFTER the
                # last ')': field 4 of what follows.
                rest = f.read().rsplit(")", 1)[1].split()
            out[int(pid)] = (int(rest[1]), uid)
        except (OSError, ValueError, IndexError):
            continue
    return out


def _end_session(dry=False):
    """End the graphical session by signalling the part of it WE own.

    (target, message). `target` is None when nothing could be ended.

    NOT `killall wayfire`, which hardcoded the compositor's name, matched by
    name rather than by session, and ignored the session manager entirely.

    NOT `loginctl terminate-session` either, which is the obvious generic answer
    and is closed to us. MEASURED with pkcheck, which asks polkit without
    acting:

        org.freedesktop.login1.manage   allow_active=auth_admin_keep
        "Authorization requires authentication"

    so it wants ADMIN auth even for your own ACTIVE session, which over ssh is a
    prompt nobody can answer.

    SO WE SIGNAL WHAT THE DISPLAY MANAGER HANDED US: see session_tops. That is
    discovered rather than named, needs no privilege because it is ours, and its
    exit is the session's own teardown path.

    BOUNDED AND NEVER RAISING, THROUGH engine's ONE loginctl, because this
    sits on the power path and that path's whole doctrine is that a broken
    usher must never be why a machine will not reboot. Its own call was
    neither, while the two other sites asking logind the same question were
    both, and measured against those as controls: with no `loginctl` on PATH
    this raised FileNotFoundError out of `cleanly`, and against a wedged one
    (a stuck system bus) it never returned at all, where the controls
    answered immediately and at their 10s bound. UNBOUNDED IS THE WORSE HALF:
    the integrator's action is `usher cleanly reboot; systemctl reboot`, and
    the `;` fallback only runs once usher RETURNS, so a hang defeats the one
    thing that separator exists for.

    `rc is None` (cannot be run at all) joins the nonzero arm deliberately:
    "no answer" and "a bad answer" are the same fact to a caller who needed
    to know which session to end.
    """
    import getpass
    rc, out = engine.loginctl("list-sessions", "--no-legend")
    if rc != 0:
        return None, "cannot ask logind which session to end"
    found = engine.seated_session(getpass.getuser(), out)
    if not found:
        return None, "no seated graphical session to end"
    sid, leader = found
    procs = read_procs()
    tops = session_tops(procs, int(leader), os.getuid())
    if not tops:
        return None, (f"session {sid} leads from pid {leader}, which is not "
                      "ours, and nothing below it is either: nothing to signal")
    what = ", ".join(f"{p} ({_argv_of(p)})" for p in tops)
    if dry:
        return tops, f"end session {sid} by signalling {what}"
    for pid in tops:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as e:
            return None, f"cannot signal {pid} in session {sid}: {e}"
    return tops, f"asked session {sid} to end: signalled {what}"


def _argv_of(pid):
    """A short command line for a pid, for saying WHAT was signalled."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read().replace(b"\0", b" ").decode(errors="replace")
        return raw.strip()[:60] or "?"
    except OSError:
        return "?"


def _no_session_here():
    """True when this user has NO login on the physical display.

    ASKED OF logind, NOT OF THE COMPOSITOR, which is the whole point: the
    compositor is the thing we have just failed to reach, so it cannot be the
    witness to its own absence. `seated_session` already knows the three
    columns that have to agree (user AND a real seat AND class `user`), which
    is what excludes the ssh connection asking the question, the user manager,
    and the greeter's own seated session.

    THROUGH engine's ONE loginctl, rather than a third spelling of a bounded
    call: this one was already bounded and already caught, and leaving it as
    its own copy is exactly how the sibling above came to be neither.

    `rc is None` IS THE ONLY CELL THAT MAY NOT COLLAPSE INTO THE OTHERS, and
    it is the opposite of the sibling's reading of the same value. Here
    "cannot tell" must answer FALSE, i.e. assume a session and refuse,
    because this answer authorises skipping a capture. Mapping it to True
    would turn a wedged logind into permission to proceed.
    """
    import getpass
    rc, out = engine.loginctl("list-sessions", "--no-legend")
    if rc is None:
        return False        # cannot tell, so assume a session and refuse
    return engine.seated_session(getpass.getuser(), out) is None


def _leave_plan(verb, reachable, session_present, force=False):
    """What `cleanly <verb>` should DO, as a pure function of four facts.

    PURE ON PURPOSE, so the whole matrix is checkable without a compositor, a
    logind or a reboot.

        reachable  session  verb    force  ->
        yes        -        any     -        wind-down  capture, then go
        no         YES      any     no       refuse     a layout IS at risk
        no         YES      any     YES      forced     and you said so
        no         no       reboot   no      no-session refuse, name --force
        no         no       reboot   YES     forced
        no         no       logout   -       nothing    nothing to end

    IT REFUSES WHEN IT CANNOT SEE A SESSION rather than proceeding, because
    THE COSTS ARE NOT SYMMETRIC: refusing wrongly costs one extra word typed,
    while proceeding wrongly loses the layout, the single thing this program
    exists to preserve. `_no_session_here` is a HEURISTIC over a text listing,
    and A HEURISTIC MAY AUTHORISE AN ANNOYANCE, NEVER AN UNRECOVERABLE ACT.

    SO THE OVERRIDE IS EXPLICIT AND IT IS THE SAME COMMAND. `--force` keeps
    one verb for one intention instead of growing a second spelling, and makes
    the risk the caller's stated choice rather than usher's guess.

    `logout` NEEDS NO FORCE, because with no session there is nothing to end:
    the desired state already holds, and nothing is lost by saying so.
    """
    if reachable:
        return "wind-down"
    if verb == "logout" and not session_present:
        return "nothing"
    if force:
        return "forced"
    return "refuse" if session_present else "no-session"


def _cleanly_leave(verb, dry, force=False):
    """Wind down, then hand over power. REFUSES if a session is AT RISK.

    Refusing early is the whole value: wind-down deliberately continues when its
    capture fails, because a broken usher must never be why a machine will not
    reboot, so checking afterwards would be too late with the browser already
    down.

    BUT "I CANNOT REACH THE COMPOSITOR" IS TWO DIFFERENT FACTS, and treating
    them alike made usher the reason a machine would not reboot, which is the
    exact outcome the paragraph above exists to prevent:

        a session IS running and we cannot see it  -> REFUSE. A layout would
                                                      be lost, and that is
                                                      what this protects.
        there is NO session at all                 -> nothing to lose, so
                                                      refusing protects
                                                      nothing and only blocks
                                                      the power action.

    The case that matters is a box whose greeter has failed: no compositor,
    no layout, and nothing to lose. From a power menu the `;` fallback covers
    a refusal; typed by hand there is no fallback.

    THE SAME SHAPE AS doctor's BLINDNESS BUG, fixed earlier the same day: a
    test that is a PROXY for the real question keeps answering after the thing
    it stands for has changed. "Can I reach the compositor" stood in for "is
    there a layout to lose", and those differ exactly when no session exists.
    """
    reachable, why = True, ""
    try:
        engine.connect()
    except Exception as e:                                 # noqa: BLE001
        reachable, why = False, str(e)
    # ONE loginctl CALL, and only when it can change the answer.
    present = True if reachable else not _no_session_here()
    plan = _leave_plan(verb, reachable, present, force)
    if plan == "refuse":
        engine.die_cannot(f"{PROG}: cannot reach the compositor ({why}).\n"
                 "  A session IS running, so winding down without a capture\n"
                 "  would lose the layout this exists to keep: refusing.\n"
                 f"  To {verb} anyway and LOSE that layout: "
                 f"{PROG} cleanly {verb} --force\n"
                 f"  To START a session from here: {PROG} cleanly login")
    if plan == "no-session":
        # REFUSING HERE IS THE POINT. Seeing no session is not the same fact
        # as there being none, and the capture is the whole job, so the
        # benefit of the doubt goes to the layout.
        engine.die_cannot(
            f"{PROG}: cannot reach the compositor ({why}), and logind "
                 "reports\n"
                 "  no session on the display either, so there is probably "
                 "nothing to\n"
                 "  capture. 'Probably' is not good enough to skip the "
                 "capture, so:\n"
                 f"  To {verb} anyway: {PROG} cleanly {verb} --force\n"
                 f"  To START a session from here: {PROG} cleanly login")
    if plan == "nothing":
        print(f"{PROG}: no session on the display; nothing to log out of")
        return 0
    if plan == "forced":
        # SAID OUT LOUD, AND WHICH RISK IT IS, because a silent skip of the
        # capture is indistinguishable from a capture that worked.
        warn = ("a session IS running and could not be captured, so its "
                "layout is being LOST" if present
                else "no session was found, so there should be nothing to "
                     "lose")
        print(f"{PROG}: --force: {warn}; going straight to {verb}",
              file=sys.stderr)
        if dry:
            print(f"{PROG}: would {verb} (forced, no wind-down)")
            return 0
        if verb == "logout":
            sid, msg = _end_session()
            print(f"{PROG}: {msg}",
                  file=sys.stderr if sid is None else sys.stdout)
            return 0 if sid else 1
        return _hand_over_power(verb)
    if dry:
        if verb == "logout":
            _t, msg = _end_session(dry=True)
            print(f"{PROG}: would wind down, then {msg}")
            return 0
        print(f"{PROG}: would wind down, then {verb}")
        return 0
    rc = engine.do_wind_down()
    if rc:
        print(f"{PROG}: wind-down reported {rc}; continuing to {verb}",
              file=sys.stderr)
    if verb == "logout":
        # Ending the session makes the display manager bring its greeter back,
        # which is what makes `usher cleanly login` usable again afterwards.
        sid, msg = _end_session()
        print(f"{PROG}: {msg}", file=sys.stderr if sid is None else sys.stdout)
        return 0 if sid else 1
    return _hand_over_power(verb)


def _hand_over_power(verb):
    """exec the power action. Never returns on success.

    NAMED ONCE because there are now two routes into it (the normal path and
    the no-session shortcut) and two copies of an `execvp` is how they come to
    disagree about which systemctl verb a word means.
    """
    print(f"{PROG}: {verb}")
    cmd = {"reboot": ["systemctl", "reboot"],
           "poweroff": ["systemctl", "poweroff"]}[verb]
    os.execvp(cmd[0], cmd)


def _dispatch(verb, args):
    """The verb bodies. Gating already happened; this is what each one does."""
    if verb in ("capture", "save"):
        rc = engine.do_save()
        # --sources: also ask every other account to record its own desk
        # now, for a caller about to take the display away
        # (ask_sources_to_capture)
        if "--sources" in args:
            engine.ask_sources_to_capture()
        sys.exit(rc)
    elif verb == "lock":
        sys.exit(engine.do_lock(forced="--force" in args or "-f" in args))

    elif verb == "predict":
        sys.exit(engine.do_predict(out=file_opt(args, "--out")))

    elif verb == "verify":
        sys.exit(engine.do_verify(against=file_opt(args, "--against")))

    elif verb == "restore":
        only = None
        if "--only" in args:
            k = args.index("--only")
            only = args[k + 1] if k + 1 < len(args) else None
        source = None
        if "--from" in args:      # a stored milestone instead of the live kb
            k = args.index("--from")
            source = engine.resolve_snapshot(args[k + 1] if k + 1 < len(args)
                                             else "list")
        engine.do_restore(dry="--dry-run" in args, only=only, source=source)
    elif verb in ("forget", "unpin"):
        # --app GLOB narrows the selectors to one app's entries
        k = args.index("--app") if "--app" in args else -1
        if k >= 0 and k + 1 >= len(args):
            engine.die_cannot("usher forget: --app needs an APP glob")
        app = args[k + 1] if k >= 0 else None
        sel = [a for i, a in enumerate(args)
               if i > 0 and a not in ("--apply", "--purge")
               and not (k >= 0 and i in (k, k + 1))]
        sys.exit(engine.do_forget(sel, apply="--apply" in args,
                                  purge="--purge" in args, app=app,
                                  unpin=verb == "unpin"))
    elif verb == "undo":
        _ua = [a for a in args[1:] if a != "--apply"]
        sys.exit(engine.do_undo(_ua[0] if _ua else None, _ua[1:] or None,
                                apply="--apply" in args))
    elif verb == "cleanly":
        sys.exit(do_cleanly(args[1:]) or 0)
    elif verb == "watch":         # start, or reload if running: RESTORE mode
        engine.arm_mode("restore")
        watch.do_watch(launch="--no-launch" not in args)
    elif verb == "resume":        # start/reload in ADOPT (no restore)
        engine.arm_mode("adopt")
        watch.do_watch(launch="--no-launch" not in args)
    elif verb == "reload":        # pick up new code, touch NOTHING else
        # What a deploy wants. `resume` looks right for this and is not: it
        # captures, so it rewrites every remembered slot to wherever the
        # window currently sits. Never relaunches either. A CLIENT ACTION
        # that signals, like `stop`: see engine.do_reload for why this must
        # not reach into the service's entry point.
        engine.do_reload()
    elif verb == "_super":        # internal: must NOT re-arm the mode
        watch.do_watch(launch="--no-launch" not in args)
    elif verb == "_worker":       # internal: the supervised worker
        watch.watch_worker(launch="--no-launch" not in args)
    elif verb == "_source-capture":   # internal: record THIS account's apps
        sys.exit(engine.do_source_capture())
    elif verb == "_source-resume":    # internal: start THIS account's apps
        sys.exit(engine.do_source_resume())
    elif verb == "stop":          # SIGTERM the supervisor cleanly (no pkill)
        engine.do_stop()
    elif verb == "launch":
        n = engine.launch_missing()
        # APP(S), because that is what the count now is: `relaunch_missing`
        # reports WHICH apps it started, so the unit is apps rather than
        # windows. The old wording said "terminal(s)" and was already wrong
        # in a second way, since this launches the browser and registry apps
        # too. Nothing in the notes or docs quoted it, checked before
        # rewording.
        print(f"{PROG}: started {n} app(s)")
    elif verb == "exclude":       # show the never-place rules as loaded
        for ar, tr in engine.EXCLUDE_RULES:
            print(f"{ar.pattern} :: {tr.pattern}")
        for n, text, msg in engine.EXCLUDE_ERRORS:
            print(f"error: line {n}: {msg}: {text!r}", file=sys.stderr)
        print(f"# {len(engine.EXCLUDE_RULES)} rule(s), "
              f"{len(engine.EXCLUDE_ERRORS)} error(s)"
              f" from {engine.EXCLUDE_FILE}", file=sys.stderr)
        sys.exit(1 if engine.EXCLUDE_ERRORS else 0)
    elif verb == "include":       # show the anchor (settled-state) rules loaded
        for ar, tr in engine.ANCHOR_RULES:
            print(f"{ar.pattern} :: {tr.pattern}")
        for n, text, msg in engine.ANCHOR_ERRORS:
            print(f"error: line {n}: {msg}: {text!r}", file=sys.stderr)
        print(f"# {len(engine.ANCHOR_RULES)} rule(s), "
              f"{len(engine.ANCHOR_ERRORS)} error(s)"
              f" from {engine.INCLUDE_FILE}", file=sys.stderr)
        sys.exit(1 if engine.ANCHOR_ERRORS else 0)
    elif verb == "plugins":       # list loaded plugins (built-in + user)
        for p in engine.plugins():
            hooks = [h for h in engine.PLUGIN_HOOKS
                     if h in getattr(type(p), "__dict__", {})]
            print(f"{getattr(p, 'name', '?'):10} {', '.join(hooks)}")
        print(f"# {len(engine.plugins())} plugin(s); "
              f"user dir {engine.PLUGIN_DIR}", file=sys.stderr)
    elif verb == "wind-down":     # last capture, then let the apps go cleanly
        sys.exit(engine.do_wind_down())
    elif verb == "display-changed":   # hwdp's changed hook; no-op if same set
        sys.exit(engine.do_display_changed())
    elif verb == "last-focus":    # for whoever follows a person across a dock
        sys.exit(engine.do_last_focus())
    elif verb == "doctor":        # what is it doing, and what is it NOT doing
        sys.exit(doctor.do_doctor())
    elif verb == "selftest":      # offline unit checks (no compositor needed)
        # Imported HERE rather than at module scope: the suite pulls in every
        # other module to check them, so importing it up top would make every
        # `usher` invocation pay for 2,300 lines nobody called. Same reason
        # the daemon verbs defer their own imports.
        from . import selftest as _selftest
        sys.exit(_selftest.selftest())
    elif verb == "transpose":     # sweep the open windows, via the daemon
        sys.exit(engine.do_transpose())
    elif verb == "release":       # start what the network hold holds
        sys.exit(engine.do_release())
    elif verb in ("place", "settle", "toggle"):
        sys.exit(_do_arm(verb))
    elif verb == "status":        # everything the daemon publishes
        # EVERY PUBLISHED FIELD HAS A READER NOW, which is why this prints
        # more than the two it used to. `recording` was written every tick
        # and read by NOTHING: not this verb, not doctor, not the tray, not
        # the integrator. Its own comment says it is "published because the
        # exception is worth seeing", and nothing saw it, which is this
        # file's published-and-never-read shape for the sixth time after the
        # milestones, `wid`, the SNSS window id, the URL rules and five
        # snapshot fields.
        #
        # THIS VERB IS THE RIGHT READER rather than doctor: it is the CLI's
        # view OF the status file, where doctor reports the system. And a
        # check now asserts the two sides agree, so a renamed field fails
        # here instead of silently blanking the tray.
        # NO STATUS AND AN UNUSABLE ONE ARE THE SAME ANSWER HERE: either
        # way nothing can be said about a running daemon. Measured before
        # json_object: a status file holding `null`, a list, a string or a
        # number raised an AttributeError out of this verb instead.
        s = engine.json_object(engine.STATUS_FILE)
        if s is None:
            engine.die_cannot(f"{PROG}: no status (watcher not running?)")
        # `transposed_at` IS AN INSTANT and the dwell is the reader's, which
        # is the whole reason the daemon publishes a timestamp rather than a
        # state: so this says HOW LONG AGO rather than inventing a window of
        # its own and disagreeing with the tray's.
        _ta = s.get("transposed_at") or 0
        try:
            _ago = time.time() - float(_ta)
        except (TypeError, ValueError):
            _ago = None
        print(f"mode: {s.get('mode', '?')}  "
              f"seconds_left: {s.get('seconds_left', '?')}  "
              f"arc: {s.get('arc', '?')}")
        print(f"recording: {s.get('recording', '?')}"
              f"   (learning the layout; false while the displays are in"
              f" flux)")
        print("last transpose: "
              + ("never" if not _ta or _ago is None
                 else f"{_ago:.0f}s ago"))
        _held = s.get("held") or []
        if _held:
            print("held for the network: " + ", ".join(map(str, _held))
                  + "   (`usher release` starts them now)")
        _wait = s.get("waiting") or []
        if _wait:
            print("waiting for its session: " + ", ".join(map(str, _wait))
                  + "   (that account starts its apps once it is ready)")
        _blk = s.get("blocked") or []
        if _blk:
            print("resume could not start: " + ", ".join(map(str, _blk))
                  + "   (`usher doctor` says why; `usher release` asks"
                  " again)")
        _ear = s.get("early") or []
        if _ear:
            print("started before its session was ready: "
                  + ", ".join(map(str, _ear))
                  + "   (`usher doctor` names what to restart; `usher"
                  " release` clears it)")


def arm_plan(act, running, mode):
    """(action, message) for a placement-mode request: which of place or
    settle to perform, or "none" and why not. Pure, so the whole table is
    checkable with no daemon, no runtime dir and no compositor.

    THERE IS NOTHING TO ARM WITH NO DAEMON, and saying so is the point. The
    clock lives in the WORKER, which stamps its own `armed_at` at startup and
    BASELINES the arm file's mtime, so a timestamp written before it starts is
    read once as the baseline and never adopted. The write would succeed and
    the old code printed `placing every window that maps` over it: a false
    success of exactly the shape that made a blind `reload` worth refusing.

    TOGGLE RESOLVES FROM THE LIVE MODE, and keeps defaulting to place
    when that cannot be read. With the daemon up a stale or unreadable status
    file is the only way to get here, and arming is the recoverable answer:
    one `settle` undoes it, where declining leaves the tray click dead."""
    if not running:
        return "none", ("no daemon is running, so there is no placement clock"
                        f" to {act}: start one with `usher-mgr watch`")
    if act == "toggle":
        act = "settle" if mode == "place" else "place"
    return act, ("placing every window that maps" if act == "place"
                 else "settled to settled")


def _live_mode():
    """The mode the running daemon last published, or None if unreadable."""
    # UNREADABLE INCLUDES "VALID JSON THAT IS NOT AN OBJECT", which the old
    # guard let through to a `.get` that raised: this feeds `usher toggle`,
    # whose documented behaviour is to arm anyway when the mode cannot be
    # read, and it cannot do that from a traceback.
    s = engine.json_object(engine.STATUS_FILE)
    return s.get("mode") if s else None


def _do_arm(act):
    """Placement-mode controls (tray + CLI). Both ends drive the ONE armed_at
    seam the watcher adopts from ARM_FILE: place arms NOW (place for
    START_FLOOR) and settle arms in the PAST (settled at once, past the CAP)."""
    # THE TRAY CLICK DURING A NETWORK HOLD MEANS "START THEM NOW", and on
    # an account's blocked resume "ask it again". The triangle replaces the
    # mode in the icon, so a click on it is a click on the hold, and a
    # release arms place mode itself. A WAIT (the hourglass) needs nobody,
    # so a click then is the ordinary toggle.
    if act == "toggle" and (engine.load_held() is not None
                            or engine.attention_names()):
        return engine.do_release()
    act, msg = arm_plan(act, engine.watcher_pid(), _live_mode())
    if act == "none":
        print(f"{PROG}: {msg}", file=sys.stderr)
        return engine.EXIT_CANNOT
    ts = (time.time() if act == "place"
          else time.time() - engine.PLACE_CAP - 1)
    try:
        os.makedirs(os.path.dirname(engine.ARM_FILE), exist_ok=True)
        with open(engine.ARM_FILE, "w") as f:
            f.write(f"{ts}\n")
    except OSError as e:
        engine.die_cannot(f"{PROG}: cannot {act}: {e}")
    print(f"{PROG}: {msg}")
    return engine.EXIT_OK


def _run(prog, audience):
    """Dispatch for one entry point.

    TWO DIFFERENT THINGS, and conflating them broke the autostart. A VERB's
    audience says who it is for ("mgr", "cli", or "both"); an ENTRY's audience
    says what it will accept ("mgr", "cli", or "any"). The first version used
    "both" for the permissive entry as well, so the gate read `who != "both" and
    who != audience` with audience="both" and who="mgr" as TRUE on both halves
    and refused: the permissive entry rejected `watch` and `_super`, the two
    verbs the service itself needs. That killed the daemon on its next reload,
    since the supervisor re-execs itself through `_super`, and would have
    killed the autostart at the next login. Caught only because a live reload
    left no daemon behind.
    """
    global PROG
    PROG = prog
    args = sys.argv[1:]
    verb = args[0] if args else ""
    who = VERBS.get(verb, (None, None))[0]
    if who is None:
        _usage(audience)
    if gate_blocks(who, audience):
        other = "usher-mgr" if who == "mgr" else "usher"
        engine.die_cannot(
            f"{prog}: `{verb}` belongs to {other}."
            f" Try: {other} {verb}")
    _dispatch(verb, args)


def file_opt(args, flag):
    """The FILE of `<verb> [flag FILE]`, or None for no flag. ANYTHING ELSE
    IS REFUSED, NOT DROPPED: `verify PATH` read the default prediction in
    PATH's place, so a check against one desk reported on another, and
    `predict --to PATH` overwrote the default prediction, a reference the
    user was keeping (dragonfly 2026-11-13). Both are the same silence."""
    k = args.index(flag) if flag in args else -1
    val = args[k + 1] if 0 <= k < len(args) - 1 else None
    extra = [a for i, a in enumerate(args)
             if i > 0 and not (k >= 0 and i in (k, k + 1))]
    if extra or (k >= 0 and val is None):
        engine.die_cannot(
            f"usher {args[0]} takes only `{flag} FILE`; did not understand: "
            f"{' '.join(extra) or flag + ' with no FILE'}")
    return val


def main():
    """`usher`: the CLI."""
    _run("usher", "cli")


def main_mgr():
    """`usher-mgr`: the service, for the autostart and the hooks."""
    _run("usher-mgr", "mgr")


def main_any():
    """`python -m usher <verb>`: the dev entry, accepting every verb.

    NOT A CONSOLE SCRIPT. The two installed commands are deliberately split and
    each refuses the other's verbs; this is neither, because it is how a dev
    tree is driven against a live session without installing anything, so it has
    to reach `watch` and `selftest` alike.

    The permissive audience outlived the compatibility command it was added
    for: the gate bug that refused the service's own verbs would equally have
    refused `python -m usher watch`, and the checks covering it still guard
    this entry.
    """
    _run("python -m usher", "any")
