#!/usr/bin/env python3
"""Record the user's decision to run migrations whose Droplock review ended in BLOCK.

    python3 approve_review.py --root PROJECT --reason "the user's words"
    python3 approve_review.py --root PROJECT --revoke

The approval is written into PROJECT/.droplock/review and holds only while every migration file
is exactly as reviewed; the script refuses if anything changed since the review. --revoke marks
the review as revoked, so the migrate gate closes until the next review. Standard library only.
"""

from __future__ import annotations

import argparse
import glob as globmod
import hashlib
import os
import re
import sys


def expand(root, patterns):
    seen, out = set(), []
    for pat in patterns:
        matches = [os.path.relpath(p, root).replace("\\", "/") for p in globmod.glob(os.path.join(root, pat))
                   if os.path.isfile(p)]
        for rel in sorted(matches, key=lambda s: s.encode("utf-8")):
            if rel not in seen:
                seen.add(rel)
                out.append(rel)
    return out


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Approve or revoke a Droplock review.")
    ap.add_argument("--root", default=".", help="the project directory that holds .droplock/review")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--reason", help="why the user accepts the risk, in their words")
    g.add_argument("--revoke", action="store_true")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    path = os.path.join(root, ".droplock", "review")
    if not os.path.isfile(path):
        print(f"droplock: no review found at {path}; run /droplock:review first", file=sys.stderr)
        return 3
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    if a.revoke:
        lines = [("verdict REVOKED" if ln.startswith("verdict ") else "approved no" if ln.startswith("approved ") else ln)
                 for ln in lines if not ln.startswith("reason ")]
        msg = "Review revoked: the migrate gate stays closed until the migrations are reviewed again."
    else:
        verdict = next((ln.split(" ", 1)[1] for ln in lines if ln.startswith("verdict ")), "")
        if verdict == "REVOKED":
            print("droplock: this review was revoked; run /droplock:review again", file=sys.stderr)
            return 3
        globs = [ln[5:] for ln in lines if ln.startswith("glob ")]
        files = [ln[5:].split(" ", 1) for ln in lines if ln.startswith("file ")]
        current = expand(root, globs)
        if current != [f for _, f in files]:
            print("droplock: the migration files changed since the review (files were added, removed or renamed); "
                  "run /droplock:review again", file=sys.stderr)
            return 3
        for h, rel in files:
            if sha256(os.path.join(root, rel)) != h:
                print(f"droplock: {rel} changed since the review; run /droplock:review again", file=sys.stderr)
                return 3
        reason = re.sub(r"[\r\n]+", " ", a.reason).strip()[:500]
        if not reason:
            print("droplock: give the user's reason with --reason", file=sys.stderr)
            return 3
        out = []
        for ln in lines:
            if ln.startswith("reason "):
                continue
            out.append("approved yes" if ln.startswith("approved ") else ln)
            if ln.startswith("approved "):
                out.append("reason " + reason)
        lines = out
        msg = f"Approved: the migrate gate will let these {len(files)} migration files run while they stay unchanged."
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
