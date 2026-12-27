#!/usr/bin/env python3
"""Check a PageForce sealed audit log.

    python verify_audit.py audit.jsonl

Needs only Python 3 (no PageForce install). Each entry in the log carries the
SHA-256 of the entry before it ("prev") and of itself ("hash"), computed over
the entry's JSON with sorted keys and no spaces. If any entry was changed,
removed, added or reordered after it was written, this script reports the
first entry where the chain breaks. It prints the chain's final seal, which
should match the seal printed on the exported report or recorded earlier.
"""
import hashlib
import json
import sys

GENESIS = "0" * 64


def canonical(rec):
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def main(path):
    prev, n = GENESIS, 0
    with open(path, "rb") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                print(f"FAILED: line {lineno} is not a valid entry")
                return 1
            claimed = rec.pop("hash", None)
            if rec.get("prev") != prev:
                print(f"FAILED: entry {rec.get('seq', lineno)} doesn't follow the entry before it")
                return 1
            if rec.get("seq") != n + 1:
                print(f"FAILED: entry numbering jumps at line {lineno}")
                return 1
            if hashlib.sha256(canonical(rec)).hexdigest() != claimed:
                print(f"FAILED: entry {rec['seq']} was changed after it was written")
                return 1
            n, prev = n + 1, claimed
    print(f"PASSED: {n} entries, chain intact")
    print(f"Seal (last entry's fingerprint): {prev}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
