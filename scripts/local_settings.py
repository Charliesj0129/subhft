"""Apply or revert a harness settings file in ONE checkout's .claude/settings.local.json (git-ignored, per checkout).

apply  <checkout> <settings.json>   merge the file's top-level keys into the checkout's settings.local.json,
                                    keeping the previous file as settings.local.json.harness-backup
revert <checkout>                   restore the backup (or remove the file if there was none before)
show   <checkout>                   print the current settings.local.json
User settings (~/.claude) and other checkouts are never touched.
"""

import argparse
import json
import os
import shutil
import sys

ABSENT = {"__harness_lab_absent__": True}


def paths(checkout):
    d = os.path.join(os.path.abspath(checkout), ".claude")
    return d, os.path.join(d, "settings.local.json"), os.path.join(d, "settings.local.json.harness-backup")


def apply(checkout, settings_path):
    d, local, backup = paths(checkout)
    if os.path.exists(backup):
        raise SystemExit(f"{backup} exists: revert first")
    os.makedirs(d, exist_ok=True)
    current = json.load(open(local)) if os.path.exists(local) else None
    with open(backup, "w") as fh:
        json.dump(current if current is not None else ABSENT, fh, indent=1)
    merged = dict(current or {})
    merged.update(json.load(open(settings_path)))
    with open(local, "w") as fh:
        json.dump(merged, fh, indent=1)
        fh.write("\n")
    return merged


def revert(checkout):
    _, local, backup = paths(checkout)
    if not os.path.exists(backup):
        raise SystemExit("no backup: nothing to revert")
    prev = json.load(open(backup))
    if prev == ABSENT:
        if os.path.exists(local):
            os.remove(local)
    else:
        shutil.copyfile(backup, local)
    os.remove(backup)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["apply", "revert", "show"])
    ap.add_argument("checkout")
    ap.add_argument("settings", nargs="?")
    a = ap.parse_args()
    if a.action == "apply":
        print(json.dumps(apply(a.checkout, a.settings), indent=1))
    elif a.action == "revert":
        revert(a.checkout)
        print("reverted")
    else:
        _, local, _ = paths(a.checkout)
        print(open(local).read() if os.path.exists(local) else "(no settings.local.json)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
