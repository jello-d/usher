#!/bin/sh
# test/deps.t - `setup.sh deps` and the deps half of `check` (shared-notes
# _install-placement.md "setup.sh deps"). A provisioner (drydock 53) reads
# exit 2 from a verb a package lacks as "not adopted" and any other failure
# as a broken package, so the usage exit is pinned here too; so is `need`,
# the harness skip that names the package from the list.
set -eu
# shellcheck source=SCRIPTDIR/harness_lib
. "$(dirname "$0")/harness_lib"
harness_init deps
S=$HERE/setup.sh
. "$HERE/lib/deps_lib"
# check only READS, but it reads the caller's prefix: point it at scratch.
chk() {
  env HOME="$T/home" PREFIX="$T/home/.local" XDG_CONFIG_HOME="$T/home/.config" \
    XDG_STATE_HOME="$T/home/.state" NO_COLOR=1 USHER_DEPS_LIST="$L" \
    sh "$S" "$@" 2>&1
}
mkdir -p "$T/home"

# --- deps: the validated list, no option, and the usage exit ---------------
_o=$(sh "$S" deps) || fail "setup.sh deps failed"
[ -n "$_o" ] || fail "deps printed nothing"
[ "$_o" = "$(deps_lines < "$HERE/share/deps")" ] \
  || fail "deps did not print the validated share/deps"
_n=$(printf '%s\n' "$_o" | grep -c .) || :
_rc=0; sh "$S" deps --system >/dev/null 2>&1 || _rc=$?
[ "$_rc" = 1 ] || fail "deps took an option (exit $_rc, not 1)"
_rc=0; sh "$S" no-such-verb >/dev/null 2>&1 || _rc=$?
[ "$_rc" = 2 ] || fail "an unknown verb exited $_rc, not the usage exit 2"

# --- check: runtime missing FAILs, test missing WARNs, optional unprobed ----
L=$T/list
printf 'runtime cmd sh dash\nruntime cmd no-such-r pkg-r\n' > "$L"
printf 'test cmd no-such-t pkg-t\noptional cmd no-such-o pkg-o\n' >> "$L"
printf 'runtime cmd no-such-n - # built elsewhere\n' >> "$L"
_o=$(chk check) || :
case $_o in *"[FAIL] missing runtime dep: cmd no-such-r (install pkg-r)"*) ;;
  *) fail "a missing runtime dep was not a FAIL naming pkg-r: $_o" ;; esac
case $_o in *"run: $S deps install"*) ;;
  *) fail "check's FAIL did not name the remedy: $_o" ;; esac
case $_o in *"[WARN] missing test dep: cmd no-such-t (install pkg-t)"*) ;;
  *) fail "a missing test dep was not a WARN naming pkg-t: $_o" ;; esac
case $_o in *"missing runtime dep: cmd no-such-n (not an apt package"*) ;;
  *) fail "a missing - dep was not named as not apt: $_o" ;; esac
case $_o in *no-such-o*) fail "an optional dep was probed: $_o" ;; esac
case $_o in *"runtime and test deps present"*)
  fail "a failing deps check also claimed OK: $_o" ;; esac
# SYSTEM MODE PROBES THEM TOO. Its exit is pinned in setup-system.t, the
# one place check otherwise passes.
case $(chk check --system || :) in
  *"[FAIL] missing runtime dep: cmd no-such-r"*) ;;
  *) fail "check --system did not probe the deps" ;; esac
printf 'runtime cmd sh dash\noptional cmd no-such-o pkg-o\n' > "$L"
_o=$(chk check) || :
case $_o in *"[OK]   1 runtime and test deps present; 1 optional not"*) ;;
  *) fail "a good list was not counted: $_o" ;; esac
printf 'runtime deb x y\n' > "$L"
_o=$(chk check) || :
case $_o in *"unknown kind 'deb'"*"[FAIL] list is malformed"*) ;;
  *) fail "a malformed list was not named: $_o" ;; esac

# --- need: present goes on, missing SKIPs naming the package, undeclared
# FAILs. Each in a subshell, since skip and fail exit.
printf 'test cmd sh dash\ntest cmd no-such-h pkg-h\n' > "$L"
_o=$(USHER_DEPS_LIST=$L; export USHER_DEPS_LIST; need cmd sh; echo went-on)
[ "$_o" = went-on ] || fail "need stopped on a present dep: $_o"
_rc=0
_o=$(USHER_DEPS_LIST=$L; export USHER_DEPS_LIST
     need cmd no-such-h; echo went-on) || _rc=$?
case $_rc:$_o in "0:SKIP deps: needs cmd no-such-h (install pkg-h)") ;;
  *) fail "need did not SKIP naming the package (rc $_rc): $_o" ;; esac
_rc=0
_o=$(USHER_DEPS_LIST=$L; export USHER_DEPS_LIST
     need cmd undeclared-z 2>&1) || _rc=$?
case $_rc:$_o in 1:*"does not declare it"*) ;;
  *) fail "need accepted an undeclared dep (rc $_rc): $_o" ;; esac

# --- deps install, and install's deps hook (deps_install, deps_ensure) ------
# One runtime dep, a file the stub apt-get creates. The stubs name their log
# by LITERAL path, and the stub sudo resets the environment as the real one
# does, so nothing reaches apt through an inherited variable.
mkdir -p "$T/dstub"
DLOG=$T/dlog DHAVE=$T/dhave
printf '%s\n' '#!/bin/sh' "echo \"apt-get \$*\" >> '$DLOG'" 'shift' \
  "for p; do : > '$DHAVE'-\"\${p#pkg-}\"; done" > "$T/dstub/apt-get"
# shellcheck disable=SC2016  # the stub's own $PATH and $HOME, at its run
printf '%s\n' '#!/bin/sh' "echo \"sudo \$*\" >> '$DLOG'" \
  'exec env -i PATH="$PATH" HOME="$HOME" "$@"' > "$T/dstub/sudo"
chmod +x "$T/dstub/apt-get" "$T/dstub/sudo"
printf 'runtime file %s-a pkg-a\n' "$DHAVE" > "$T/dlist"
# install's sandbox is setup.t's: scratch PREFIX and HOME, a stub venv.
mkdir -p "$T/venv/bin"
for _a in usher usher-mgr; do
  printf '#!/bin/sh\n' > "$T/venv/bin/$_a"; chmod +x "$T/venv/bin/$_a"
done
di() {   # setup.sh with the stubs first on PATH and the list a seam
  env PATH="$T/dstub:$PATH" USHER_DEPS_LIST="$T/dlist" HOME="$T/home" \
    PREFIX="$T" XDG_BIN_HOME="$T/bin" XDG_DATA_HOME="$T/share" \
    XDG_CONFIG_HOME="$T/config" USHER_VENV="$T/venv" USHER_SKIP_BUILD=1 \
    NO_COLOR=1 sh "$S" "$@" </dev/null
}
_rc=0; di deps install bogus >/dev/null 2>&1 || _rc=$?
[ "$_rc" = 1 ] || fail "deps install took a bad scope (exit $_rc)"
[ ! -e "$DLOG" ] || fail "deps install ran apt for a bad scope"
rm -f "$DLOG" "$DHAVE-a"
di deps install > "$T/di.out" 2>&1 \
  || fail "deps install failed: $(cat "$T/di.out")"
[ -e "$DHAVE-a" ] || fail "deps install did not install the missing dep"
grep -qx 'sudo apt-get install pkg-a' "$DLOG" \
  || fail "deps install was not one sudo apt-get: $(cat "$DLOG")"
grep -q 'needs root' "$T/di.out" \
  || fail "deps install did not say root is needed: $(cat "$T/di.out")"
rm -f "$DLOG" "$DHAVE-a"
_rc=0; _o=$(di install 2>&1) || _rc=$?
[ "$_rc" != 0 ] || fail "an install off a terminal with a dep missing passed"
case $_o in *'deps install (it needs root'*) ;;
  *) fail "the failed install did not name the command: $_o" ;; esac
[ ! -e "$DLOG" ] || fail "an install off a terminal ran apt"
[ ! -e "$T/share/usher" ] || fail "a failed deps hook still placed the payload"
_o=$(DEPS_INTEGRATOR=drydock di install 2>&1) \
  || fail "under an integrator, a missing dep failed the install: $_o"
case $_o in *'WARNING: missing runtime dep'*) ;;
  *) fail "under an integrator, the miss was not named: $_o" ;; esac
[ -d "$T/share/usher" ] || fail "under an integrator, nothing was installed"

_w="deps lists $_n, usage exit 2, check (both modes, remedy), need,"
pass "$_w deps install, the install hook"
