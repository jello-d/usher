"""Session readiness: wait, on systemd's own events, until this account can
start apps.

WHY. An enclave account's resume used to start its apps the moment it was
asked, which at a login is seconds after its session began. Its portal
backend was not up yet, so an app that asks the portal for the colour scheme
once at startup came up light in a dark session (dragonfly 2026-12-23,
Notion). The fix is not a delay: it is to start the apps when the session
SAYS it can serve them.

THE CONTRACT (agreed with tackup 2026-12-23). In the account's systemd user
manager, a target named by the account's `~/.config/usher/session-ready`
(default `usher-session-ready.target`), which usher starts itself:

    start job "done"         the account can start apps
    "canceled", or refused   the session is going away
      as destructive
    any other result         a requirement broke while the session is up:
                             why is in that account's journal
    no such unit             the wiring is broken

usher never names what the target requires: the integrator defines it (the
display, its environment, the portals, whatever apps need at start) and ties
it to the session's own readiness. WITHOUT the config file the wait is not
wired at all and the caller starts at once, as before, saying so: the target
and the file are shipped together, so there is no window in which a resume
waits for a target nobody installed.

EVENTS, NOT POLLING. The manager emits JobRemoved only to a connection that
called Subscribe (measured: `busctl wait` alone heard nothing while a unit
started), so this holds ONE connection that subscribes and then STARTS the
target itself (StartUnit; tackup's suggestion), and sleeps in poll() until
THAT job ends, the request expires, or the caller hangs up. Starting it is
safe and is what removes every ambiguity: the integrator orders it after the
session without ever starting the session, so before a lease the job simply
waits, and an earlier failed start is tried again rather than waited out.

MODE "fail", NOT "replace": during a lease drop "replace" would cancel the
target's and the portals' queued STOP jobs, leaving "ready" with no display
(tackup, 2026-12-23). Under "fail" that start is refused instead, and a
refusal because the transaction would be destructive, like a job ended
"canceled", means the session is going away: ENDING.

WHAT EACH OUTCOME DOES is decided here, once (LAUNCH, LOUD, HEALS), with the
human: launch nothing only on positive evidence that starting cannot work
(ENDING, EXPIRED, CANCELLED); otherwise launch, and be loud when it was not
READY. After FAILED the account keeps watching (wait_healed), so the owner
can say which apps started before the session was ready.

THE CALLER HANGING UP is CANCEL_FD: the owner's end of our stdout pipe. When
the owner's daemon exits or abandons the request, poll() reports POLLERR on
it, and a request nobody is waiting for any more starts nothing.

A LEAF: it imports nothing from the package. jeepney (pure Python) is
imported only when a real bus is opened, so the offline checks run where it
is not installed.
"""
import os
import select
import time

DEFAULT_TARGET = "usher-session-ready.target"
# How long a request stays valid. Not a guess at readiness: a request older
# than this belongs to a login that is over, and must not fire at an
# unrelated later one.
# READ BY tackup (86fa683), which parses THIS LINE'S SHAPE from the
# installed file to check its portal probe's bound stays below it: change
# the default or the spelling and tackup's test says so, on purpose.
EXPIRY = float(os.environ.get("USHER_READY_EXPIRY", 300))

SYSTEMD = "org.freedesktop.systemd1"
MANAGER_PATH = "/org/freedesktop/systemd1"
MANAGER_IFACE = "org.freedesktop.systemd1.Manager"
UNIT_IFACE = "org.freedesktop.systemd1.Unit"

# The outcomes, one word each, as they cross to the owner's log.
READY = "ready"
FAILED = "failed"
ABSENT = "absent"
EXPIRED = "expired"
CANCELLED = "cancelled"
UNREACHABLE = "unreachable"
UNWIRED = "unwired"
ENDING = "ending"
OUTCOMES = (READY, FAILED, ABSENT, EXPIRED, CANCELLED, UNREACHABLE, UNWIRED,
            ENDING)
# Start the apps on these outcomes; be loud about these; keep watching for
# the session to become ready after these.
LAUNCH = (READY, UNWIRED, FAILED, ABSENT, UNREACHABLE)
LOUD = (FAILED, ABSENT, UNREACHABLE, EXPIRED)
HEALS = (FAILED,)
# The D-Bus error a "fail"-mode start gets when a stop job is queued.
DESTRUCTIVE = "org.freedesktop.systemd1.TransactionIsDestructive"


class Refused(Exception):
    """The manager would not start the target (it answered StartUnit with
    an error), which is an answer, not an unreachable manager. `name` is the
    D-Bus error name."""

    def __init__(self, msg, name=""):
        super().__init__(msg)
        self.name = name


def _refusal(target, e, took):
    if getattr(e, "name", "") == DESTRUCTIVE:
        return ENDING, took, (f"{target} could not be started: the session "
                              f"is going away ({e})")
    return FAILED, took, f"{target} could not be started: {e}"


def _ended(target, result, took):
    if result == "done":
        return READY, took, f"{target} was reached"
    if result == "canceled":
        return ENDING, took, (f"{target}'s start was canceled: the session "
                              f"is going away")
    return FAILED, took, (f"{target}'s start ended \"{result}\"; why is in "
                          f"this account's journal")


def configured_target(path):
    """The target this account waits for, or None when the file is absent
    (the wait is not wired). PURE apart from the read. The first line that
    is neither blank nor a comment names it; a file with none names the
    default. An unreadable file is an error, not "unwired": it was meant to
    say something."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return None
    for ln in lines:
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            return ln
    return DEFAULT_TARGET


def wait_ready(target, bus, expiry=EXPIRY, cancel_fd=None,
               clock=time.monotonic):
    """Wait until `target` is reached. Returns (outcome, seconds, detail),
    the outcome one of OUTCOMES.

    `bus` is the systemd connection (JeepneyBus, or a stub): open(),
    load_state(unit), active_state(unit), start(unit) -> job path (raises
    Refused), wait_job(timeout, cancel_fd) -> ("job", unit, result, path) |
    ("timeout",) | ("cancelled",), close().
    ORDER: subscribe (open) first, then start, so the job's end is heard
    however soon it comes."""
    t0 = clock()

    def took():
        return round(clock() - t0, 1)
    try:
        bus.open()
    except Exception as e:                                 # noqa: BLE001
        return UNREACHABLE, took(), f"cannot reach the user manager: {e}"
    try:
        load = bus.load_state(target)
        if load != "loaded":
            return ABSENT, took(), f"{target} is {load}"
        if bus.active_state(target) == "active":
            return READY, took(), f"{target} was already reached"
        try:
            job = bus.start(target)
        except Refused as e:
            return _refusal(target, e, took())
        while True:
            left = expiry - (clock() - t0)
            if left <= 0:
                return EXPIRED, took(), (f"{target} was not reached in "
                                         f"{expiry:.0f}s")
            ev = bus.wait_job(left, cancel_fd)
            if ev[0] == "cancelled":
                return CANCELLED, took(), "the owner stopped waiting"
            if ev[0] != "job" or ev[3] != job:
                continue
            return _ended(target, ev[2], took())
    except Exception as e:                                 # noqa: BLE001
        return UNREACHABLE, took(), f"the user manager stopped answering: {e}"
    finally:
        try:
            bus.close()
        except Exception:                                  # noqa: BLE001
            pass


def wait_healed(target, bus, expiry=EXPIRY, cancel_fd=None,
                clock=time.monotonic):
    """After a FAILED start, wait for the session to become ready after all.
    (outcome, seconds, detail): READY once the target is reached, else
    EXPIRED, CANCELLED, ENDING or UNREACHABLE.

    STILL EVENTS: a failed requirement that comes back (a portal restarted
    by its own Restart=) ends a job of its own, "done". Each such job is the
    cue to start the target again; nothing is retried on a timer, and a job
    that did not succeed is not a cue."""
    t0 = clock()

    def took():
        return round(clock() - t0, 1)
    try:
        bus.open()
    except Exception as e:                                 # noqa: BLE001
        return UNREACHABLE, took(), f"cannot reach the user manager: {e}"
    try:
        if bus.active_state(target) == "active":
            return READY, took(), f"{target} was reached"
        pending = None
        while True:
            left = expiry - (clock() - t0)
            if left <= 0:
                return EXPIRED, took(), (f"{target} was not reached in "
                                         f"{expiry:.0f}s")
            ev = bus.wait_job(left, cancel_fd)
            if ev[0] == "cancelled":
                return CANCELLED, took(), "the owner stopped waiting"
            if ev[0] != "job":
                continue
            if pending is not None and ev[3] == pending:
                pending = None
                if ev[2] == "done":
                    return READY, took(), f"{target} was reached"
                if ev[2] == "canceled":
                    return _ended(target, ev[2], took())
                continue
            if ev[2] == "done" and pending is None:
                try:
                    pending = bus.start(target)
                except Refused as e:
                    out = _refusal(target, e, took())
                    if out[0] == ENDING:
                        return out
    except Exception as e:                                 # noqa: BLE001
        return UNREACHABLE, took(), f"the user manager stopped answering: {e}"
    finally:
        try:
            bus.close()
        except Exception:                                  # noqa: BLE001
            pass


def cancelled(fd, timeout=0.0):
    """True when `fd` (the write end of a pipe) has lost its reader. PURE
    apart from the poll."""
    if fd is None:
        return False
    p = select.poll()
    p.register(fd, 0)          # POLLERR/POLLHUP are always reported
    return bool(p.poll(timeout * 1000))


def session_bus_address(env=None):
    """The user bus address: the environment's, else the spec's per-uid
    path. sudo strips the environment, and the path is defined, so this is a
    derivation and not a guess."""
    env = os.environ if env is None else env
    a = env.get("DBUS_SESSION_BUS_ADDRESS")
    if a:
        return a
    rt = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return f"unix:path={rt}/bus"


class JeepneyBus:
    """systemd's user manager over jeepney: the one real `bus`."""

    def __init__(self, address=None):
        self.address = address
        self.conn = self.queue = self._filter = None

    def open(self):
        from jeepney import MatchRule, message_bus
        from jeepney.io.blocking import open_dbus_connection
        self.conn = open_dbus_connection(
            bus=self.address or session_bus_address())
        rule = MatchRule(type="signal", interface=MANAGER_IFACE,
                         member="JobRemoved", path=MANAGER_PATH)
        self.conn.send_and_get_reply(message_bus.AddMatch(rule), timeout=10)
        self._filter = self.conn.filter(rule, bufsize=256)
        self.queue = self._filter.__enter__()
        self._call(MANAGER_PATH, MANAGER_IFACE, "Subscribe")

    def _call(self, path, iface, method, sig=None, body=()):
        from jeepney import DBusAddress, new_method_call
        addr = DBusAddress(path, bus_name=SYSTEMD, interface=iface)
        r = self.conn.send_and_get_reply(
            new_method_call(addr, method, sig, body), timeout=10)
        if r.header.message_type.name == "error":
            raise RuntimeError(f"{method}: {r.body}")
        return r.body

    def _prop(self, unit, name):
        path = self._call(MANAGER_PATH, MANAGER_IFACE, "LoadUnit", "s",
                          (unit,))[0]
        return self._call(path, "org.freedesktop.DBus.Properties", "Get",
                          "ss", (UNIT_IFACE, name))[0][1]

    def start(self, unit):
        from jeepney import DBusAddress, HeaderFields, new_method_call
        addr = DBusAddress(MANAGER_PATH, bus_name=SYSTEMD,
                           interface=MANAGER_IFACE)
        r = self.conn.send_and_get_reply(
            new_method_call(addr, "StartUnit", "ss", (unit, "fail")),
            timeout=10)
        if r.header.message_type.name == "error":
            raise Refused(" ".join(map(str, r.body)) or "refused",
                          r.header.fields.get(HeaderFields.error_name, ""))
        return r.body[0]

    def load_state(self, unit):
        return self._prop(unit, "LoadState")

    def active_state(self, unit):
        return self._prop(unit, "ActiveState")

    def _drain(self):
        """Take in everything already readable WITHOUT blocking. jeepney
        parses ahead: a message read along with an earlier reply sits in
        its parser while the socket is quiet, so poll() alone slept through
        a job that had already ended (measured: a target reached at 3s was
        seen at the 15s timeout)."""
        while True:
            try:
                self.conn.recv_messages(timeout=0)
            except TimeoutError:
                return

    def wait_job(self, timeout, cancel_fd=None):
        end = time.monotonic() + timeout
        while True:
            self._drain()
            if self.queue:
                body = self.queue.popleft().body
                return ("job", body[2], body[3], body[1])
            left = end - time.monotonic()
            if left <= 0:
                return ("timeout",)
            p = select.poll()
            p.register(self.conn.sock.fileno(), select.POLLIN)
            if cancel_fd is not None:
                p.register(cancel_fd, 0)
            for fd, _ev in p.poll(left * 1000):
                if fd == cancel_fd:
                    return ("cancelled",)

    def close(self):
        if self._filter is not None:
            try:
                self._filter.__exit__(None, None, None)
            except Exception:                              # noqa: BLE001
                pass
        if self.conn is not None:
            self.conn.close()


def healed_line(outcome, seconds, early):
    """The machine line after a heal wait: `healed <outcome> <seconds>
    <app,app,...>`, the apps that were started before the session was
    ready. PURE."""
    return f"healed {outcome} {seconds:.1f} {','.join(early) or '-'}"


def parse_healed(text):
    """(outcome, seconds, [apps]) from a resume's stdout, or None. PURE."""
    got = None
    for ln in (text or "").splitlines():
        w = ln.split()
        if len(w) == 4 and w[0] == "healed" and w[1] in OUTCOMES:
            try:
                got = (w[1], float(w[2]),
                       [] if w[3] == "-" else w[3].split(","))
            except ValueError:
                continue
    return got


# THE LAUNCH PHASE'S END, so the owner can stop waiting on a resume that
# goes on watching (wait_healed): `phase launched <n> <rc>`, the number of
# apps it asked for and the exit code the resume would have had then.
PHASE_WORD = "phase"


def phase_line(n, rc):
    """The line that ends a resume's launch phase. PURE."""
    return f"{PHASE_WORD} launched {n} {rc}"


def parse_phase(line):
    """(n, rc) from one line, or None. PURE."""
    w = (line or "").split()
    if len(w) == 4 and w[:2] == [PHASE_WORD, "launched"]:
        try:
            return int(w[2]), int(w[3])
        except ValueError:
            return None
    return None


def outcome_line(outcome, seconds, detail):
    """The machine line a resume prints for the owner:
    `ready <outcome> <seconds> <detail>`. PURE."""
    return f"ready {outcome} {seconds:.1f} {detail}"


def parse_outcome(text):
    """(outcome, seconds, detail) from a resume's stdout, or None when it
    printed no readiness line. PURE. The LAST such line wins."""
    got = None
    for ln in (text or "").splitlines():
        w = ln.split(None, 3)
        if len(w) >= 3 and w[0] == "ready" and w[1] in OUTCOMES:
            try:
                got = (w[1], float(w[2]), w[3] if len(w) > 3 else "")
            except ValueError:
                continue
    return got
