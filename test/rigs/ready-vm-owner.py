"""ready-vm's owner side: ask the account to resume through usher's REAL
trigger path (engine.source_trigger: the hook, sudo, the streamed reply),
then say what was recorded. Run as the owner account inside the guest.

    python3 owner.py resume    one resume, then the recorded outcome
    python3 owner.py heal      the same, then wait for the heal report

Every line it prints that the guest reads starts `RVO `.
"""
import json
import sys
import time

from usher import engine


def row():
    return engine.load_resumed().get("rva", {})


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "resume"
    print(f"RVO usher {engine.__file__}", flush=True)
    t0 = time.monotonic()
    n = engine.source_trigger(["rva"], "resume", views=[])
    print(f"RVO accepted {n} after {time.monotonic() - t0:.1f}s", flush=True)
    print(f"RVO row {json.dumps(row(), sort_keys=True)}", flush=True)
    if mode != "heal":
        return
    # THE HEAL ARRIVES ON THE TRIGGER'S OWN READER THREAD, after the
    # account's later `healed` line; this process must outlive it.
    end = time.monotonic() + 120
    while time.monotonic() < end and "healed" not in row():
        time.sleep(0.5)
    print(f"RVO healed {json.dumps(row(), sort_keys=True)}", flush=True)


if __name__ == "__main__":
    main()
