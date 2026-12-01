#!/usr/bin/env python3
"""Create and rotate ConvoIQ key material in Secret Manager, outside Terraform (see docs/SECRETS.md).

    provision_secrets.py init   --project P --env E          # first versions; never overwrites an existing key
    provision_secrets.py rotate attestation-key --project P --env E
    provision_secrets.py rotate vault-key       --project P --env E
    provision_secrets.py rotate pii-hmac-key    --project P --env E --i-understand-pseudonyms-change
    provision_secrets.py retire attestation-key --project P --env E     # end of the overlap: clears the *-previous container
    provision_secrets.py status --project P --env E                     # versions and states only, never values

Values are generated here, written to ``gcloud secrets versions add --data-file=-`` on stdin and never printed, logged or
put on a command line.  ``--dry-run`` prints the plan without calling gcloud.
"""
from __future__ import annotations

import argparse
import secrets
import subprocess
import sys

from cryptography.fernet import Fernet

PLACEHOLDER = "-"                        # "no retired key" in a *-previous container
PREVIOUS = {"attestation-key": "attestation-key-previous", "vault-key": "vault-key-previous"}
ALL = ["pii-hmac-key", "attestation-key", "attestation-key-previous", "vault-key", "vault-key-previous"]


def generate(name: str) -> str:
    if name.startswith("vault-key"):
        return Fernet.generate_key().decode()       # 32 bytes, url-safe base64 with padding
    return secrets.token_hex(32)                    # 256 bits


class Gcloud:
    def __init__(self, project: str, env: str, dry_run: bool = False):
        self.project, self.prefix, self.dry = project, f"convoiq-{env}", dry_run

    def sid(self, name: str) -> str:
        return f"{self.prefix}-{name}"

    def run(self, args: list[str], stdin: str | None = None) -> str:
        cmd = ["gcloud", "secrets", *args, f"--project={self.project}"]
        if self.dry:
            print("DRY-RUN", " ".join(cmd), "<value on stdin>" if stdin is not None else "")
            return ""
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, check=False)   # noqa: S603
        if r.returncode:
            raise SystemExit(f"gcloud failed: {r.stderr.strip()[:300]}")        # stderr never carries the value we sent
        return r.stdout

    def has_version(self, name: str) -> bool:
        if self.dry:
            return False
        out = self.run(["versions", "list", self.sid(name), "--filter=state=ENABLED", "--format=value(name)", "--limit=1"])
        return bool(out.strip())

    def latest_value(self, name: str) -> str:
        return self.run(["versions", "access", "latest", f"--secret={self.sid(name)}"]).strip()

    def add(self, name: str, value: str) -> None:
        self.run(["versions", "add", self.sid(name), "--data-file=-"], stdin=value)


def init(g: Gcloud) -> list[str]:
    done = []
    for name in ALL:
        if g.has_version(name):
            continue                                  # never replaces a key that exists: use `rotate`
        g.add(name, PLACEHOLDER if name.endswith("-previous") else generate(name))
        done.append(name)
    return done


def rotate(g: Gcloud, name: str, *, confirm_pseudonyms: bool = False) -> list[str]:
    """Overlap rotation. Returns the operator steps that follow."""
    if name == "pii-hmac-key":
        if not confirm_pseudonyms:
            raise SystemExit("rotating pii-hmac-key changes every customer pseudonym and token; "
                             "re-run with --i-understand-pseudonyms-change and raise CONVOIQ_PII_KEY_VERSION in the same release")
        g.add(name, generate(name))
        return ["raise CONVOIQ_PII_KEY_VERSION by one and redeploy redaction in the same release (the service refuses a changed key "
                "under the old version)", "old tokens stay resolvable only while the old vault entries live; they never equal new ones"]
    if name not in PREVIOUS:
        raise SystemExit(f"unknown key {name}")
    old = g.latest_value(name) if not g.dry else "<current>"
    g.add(PREVIOUS[name], old)           # 1. the retired key stays available for verification / decryption
    g.add(name, generate(name))          # 2. new writes use the new key
    if name == "attestation-key":
        return ["redeploy every service (they read `latest`): all of them now verify old and new, redaction signs with the new key",
                "wait for in-flight payloads to drain (raw topic retention is 1 day), then run `retire attestation-key`"]
    return ["redeploy redaction: it now encrypts with the new key and still decrypts old entries",
            "re-encrypt or let vault entries expire (TTL), then run `retire vault-key`"]


def retire(g: Gcloud, name: str) -> None:
    if name not in PREVIOUS:
        raise SystemExit("only attestation-key and vault-key have an overlap to retire")
    g.add(PREVIOUS[name], PLACEHOLDER)
    # old versions stay DISABLED, not destroyed, for the recovery window (docs/SECRETS.md)


def status(g: Gcloud) -> None:
    for name in ALL:
        print(name)
        print(g.run(["versions", "list", g.sid(name), "--format=table(name,state,createTime)"]) or "  (dry run)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["init", "rotate", "retire", "status"])
    ap.add_argument("key", nargs="?", choices=["pii-hmac-key", "attestation-key", "vault-key"])
    ap.add_argument("--project", required=True)
    ap.add_argument("--env", required=True, choices=["dev", "staging", "prod"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--i-understand-pseudonyms-change", action="store_true")
    a = ap.parse_args(argv)
    g = Gcloud(a.project, a.env, a.dry_run)
    if a.cmd == "init":
        print("created versions for:", ", ".join(init(g)) or "nothing (all keys already exist)")
    elif a.cmd == "rotate":
        if not a.key:
            ap.error("rotate needs a key name")
        for step in rotate(g, a.key, confirm_pseudonyms=a.i_understand_pseudonyms_change):
            print("next:", step)
    elif a.cmd == "retire":
        if not a.key:
            ap.error("retire needs a key name")
        retire(g, a.key)
    else:
        status(g)
    return 0


if __name__ == "__main__":
    sys.exit(main())
