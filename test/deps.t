#!/bin/sh
# test/deps.t - `setup.sh deps` and the deps half of `check` (shared-notes
# _install-placement.md "setup.sh deps"). A provisioner (drydock 53) reads
# exit 2 from a verb a package lacks as "not adopted" and any other failure
# as a broken package, so the usage exit is pinned here too; so is `need`,
# the harness skip that names the package from the list.
set -eu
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
case $_o in *"[WARN] missing test dep: cmd no-such-t (install pkg-t)"*) ;;
  *) fail "a missing test dep was not a WARN naming pkg-t: $_o" ;; esac
case $_o in *"missing runtime dep: cmd no-such-n (not an apt package"*) ;;
  *) fail "a missing - dep was not named as not apt: $_o" ;; esac
case $_o in *no-such-o*) fail "an optional dep was probed: $_o" ;; esac
case $_o in *"runtime and test deps present"*)
  fail "a failing deps check also claimed OK: $_o" ;; esac
# A MISSING RUNTIME DEP IS DRIFT: the exit says so, in system mode too.
_rc=0; chk check --system >/dev/null || _rc=$?
[ "$_rc" != 0 ] || fail "check --system exited 0 with a runtime dep missing"
case $(chk check --system || :) in
  *"[FAIL] missing runtime dep: cmd no-such-r"*) ;;
  *) fail "check --system did not probe the deps" ;; esac
printf 'runtime cmd sh dash\noptional cmd no-such-o pkg-o\n' > "$L"
_o=$(chk check) || :
case $_o in *"[OK]   1 runtime and test deps present; 1 optional not"*) ;;
  *) fail "a good list was not counted: $_o" ;; esac
printf 'runtime deb x y\n' > "$L"
_o=$(chk check) || :
case $_o in *"unknown kind 'deb'"*"[FAIL] share/deps is malformed"*) ;;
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

pass "deps lists $_n, no option, usage exit 2, check (both modes), need"
