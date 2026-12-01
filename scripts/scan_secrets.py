#!/usr/bin/env python3
"""Fail if Terraform plan/state output, CI logs or other text contain key material (docs/SECRETS.md).

    scan_secrets.py plan.json state.json build.log ...        # exit 1 when anything is found
    scan_secrets.py --known-file keys.txt logs/*              # also look for exact values (one per line, never printed)

Finds: Fernet keys, 64-hex keys, PEM private keys, a non-empty ``secret_data``, and any exact known value.  Findings print the
file, line and rule only - never the matched text.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

RULES = [
    ("fernet-key", re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}=(?![A-Za-z0-9=])")),
    ("hex-256-bit-key", re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{64}(?![0-9A-Fa-f])")),
    ("pem-private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("secret-data-value", re.compile(r'secret_data["\']?\s*[:=]\s*["\']?[^"\'\s,}]{8,}')),
]


def scan_text(text: str, name: str, known: list[str] | None = None) -> list[tuple[str, int, str]]:
    found = []
    values = [k for k in (known or []) if len(k) >= 8]
    for i, line in enumerate(text.splitlines(), 1):
        for rule, rx in RULES:
            if rx.search(line):
                found.append((name, i, rule))
        for k in values:
            if k in line:
                found.append((name, i, "known-secret-value"))
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--known-file", help="file with exact secret values to search for, one per line")
    a = ap.parse_args(argv)
    known = Path(a.known_file).read_text().split() if a.known_file else []
    bad = []
    for f in a.files:
        p = Path(f)
        if p.is_file():
            bad += scan_text(p.read_text(errors="replace"), str(p), known)
    for name, line, rule in bad:
        print(f"{name}:{line}: {rule}")
    print(f"{len(bad)} finding(s) in {len(a.files)} file(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
