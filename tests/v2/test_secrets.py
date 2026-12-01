"""Key material stays out of Terraform state, services get only their keys, and rotation overlaps instead of breaking."""
from __future__ import annotations

import asyncio
import json
import re

import pytest
from cryptography.fernet import Fernet, InvalidToken

from convoiq.config import Settings
from convoiq.platform.store import MemoryStore
from convoiq.privacy.keyguard import PiiKeyMismatch, check_pii_key
from convoiq.privacy.tokenizer import Tokenizer
from convoiq.privacy.vault import SqliteVault

from .conftest import ROOT

TF = ROOT / "infra" / "terraform"


def tf_text() -> str:
    return "\n".join(p.read_text() for p in sorted(TF.glob("*.tf")))


# ----------------------------------------------------------------------------------------------------- Terraform
def test_terraform_cannot_generate_or_hold_key_material():
    t = tf_text()
    assert not re.search(r'resource\s+"(random_password|random_id|random_string|tls_private_key)"', t)
    assert "secret_data" not in t, "a secret version with a value would put the value into state"
    assert "random" not in (TF / "versions.tf").read_text()
    # only the key *containers* are managed; the values are added by scripts/provision_secrets.py
    assert re.search(r'resource\s+"google_secret_manager_secret"\s+"s"', t)
    assert not re.search(r'resource\s+"google_secret_manager_secret_version"', t)
    assert not re.search(r'data\s+"google_secret_manager_secret_version"', t), "reading a value into Terraform stores it in state"


def secret_access_pairs() -> set[tuple[str, str]]:
    """(service, secret) pairs granted by the secret_access local, evaluated from the HCL text."""
    t = (TF / "data.tf").read_text()
    block = t[t.index("secret_access = merge("):t.index("resource \"google_secret_manager_secret_iam_member\" \"access\"")]
    pairs = set()
    for m in re.finditer(r'\{ for s in local\.services : "\$\{s\}\|(\S+?)" =>', block):
        pairs.add(("*", m.group(1)))
    for m in re.finditer(r'"(\w[\w-]*)\|([\w-]+)"\s*=\s*\{ svc = "([\w-]+)", secret = "([\w-]+)"', block):
        pairs.add((m.group(3), m.group(4)))
    return pairs


def test_vault_key_is_readable_only_by_redaction():
    pairs = secret_access_pairs()
    assert ("redaction", "vault-key") in pairs
    assert sorted(p for p in pairs if p[1].startswith("vault-key")) == [("redaction", "vault-key"), ("redaction", "vault-key-previous")]
    run = (TF / "run.tf").read_text()
    # the container env that mounts the vault key is gated on the redaction service
    gate = re.search(r'each\.key == "redaction" \? \{ (CONVOIQ_VAULT_KEY = "vault-key", CONVOIQ_VAULT_KEY_PREVIOUS = "vault-key-previous") \}', run)
    assert gate
    assert "VAULT_KEY" not in run.replace(gate.group(1), "")


def test_no_project_wide_secret_access_is_granted():
    t = tf_text()
    for forbidden in ("roles/secretmanager.admin", "roles/owner", "roles/editor", "google_project_iam_member\" \"secret"):
        assert forbidden not in t
    # accessor grants are per secret, never at project level
    for m in re.finditer(r'role\s*=\s*"roles/secretmanager\.secretAccessor"', t):
        before = t[:m.start()].rsplit("resource ", 1)[1]
        assert before.startswith('"google_secret_manager_secret_iam_member"'), before[:60]


def test_key_lifecycle_is_documented_and_scripted():
    doc = (ROOT / "docs" / "SECRETS.md").read_text()
    for needle in ("rotation", "break-glass", "compromise", "overlap", "backup", "revoke"):
        assert needle in doc.lower(), needle
    assert (ROOT / "scripts" / "provision_secrets.py").exists() and (ROOT / "scripts" / "scan_secrets.py").exists()


# ------------------------------------------------------------------------------------------- scanner
def test_scanner_finds_planted_key_material_and_ignores_clean_output(tmp_path):
    from scripts.scan_secrets import scan_text

    fernet = Fernet.generate_key().decode()
    hexkey = "9f" * 32
    assert scan_text(f'secret_data = "{fernet}"', "plan.json")
    assert scan_text(json.dumps({"values": {"secret_data": "x" * 8, "k": hexkey}}), "state.json")
    assert scan_text(f"CONVOIQ_VAULT_KEY={fernet}", "build.log")
    assert scan_text("-----BEGIN PRIVATE KEY-----\nabc", "x")
    clean = (TF / "run.tf").read_text() + (TF / "data.tf").read_text()
    assert scan_text(clean, "tf") == []
    # known values passed on the command line are matched exactly, wherever they appear
    assert scan_text("..." + "s3cr3t-value-0123456789" + "...", "log", known=["s3cr3t-value-0123456789"])


# ------------------------------------------------------------------------------------------- rotation
def test_attestation_rotation_keeps_in_flight_payloads_valid():
    old, new = "o" * 32, "n" * 32
    signer_old = Tokenizer("p" * 32, attestation_keys=[old])
    in_flight = signer_old.sign("abc", "i-1")

    verifier = Tokenizer("p" * 32, attestation_keys=[new, old])           # step 1: verifiers learn the new key
    assert verifier.verify("abc", "i-1", in_flight)
    signer_new = Tokenizer("p" * 32, attestation_keys=[new, old])         # step 2: signers switch
    fresh = signer_new.sign("abc", "i-2")
    assert verifier.verify("abc", "i-2", fresh) and fresh != signer_old.sign("abc", "i-2")
    retired = Tokenizer("p" * 32, attestation_keys=[new])                 # step 3: drop the old key
    assert retired.verify("abc", "i-2", fresh) and not retired.verify("abc", "i-1", in_flight)
    assert not retired.verify("abc", "i-2", None) and not retired.verify("abc", "i-3", fresh)


def test_attestation_key_is_independent_of_the_tokenisation_key():
    a = Tokenizer("p" * 32, attestation_keys=["a" * 32])
    b = Tokenizer("q" * 32, attestation_keys=["a" * 32])
    assert a.verify("d", "i", b.sign("d", "i"))                           # rotating the PII key does not break attestations
    assert a.for_tenant("acme").verify("d", "i", a.sign("d", "i"))        # tenant tokenisers keep the attestation keys
    assert not Tokenizer("b" * 32).verify("d", "i", a.sign("d", "i"))


def test_vault_rotation_decrypts_old_and_encrypts_new(tmp_path):
    old, new = Fernet.generate_key(), Fernet.generate_key()
    path = str(tmp_path / "v.db")
    tk = Tokenizer("p" * 32)
    t1, t2 = tk.token("PHONE", "5551234567"), tk.token("PHONE", "5559876543")
    SqliteVault(old, path).put(t1, "PHONE", "5551234567", "s1")
    v2 = SqliteVault([new, old], path)                                    # overlap: new first, old still decrypts
    assert v2.get(t1, "svc", "test") == "5551234567"
    v2.put(t2, "PHONE", "5559876543", "s2")
    v3 = SqliteVault([new], path)                                         # old key dropped
    assert v3.get(t2, "svc", "test") == "5559876543"
    with pytest.raises(InvalidToken):                                     # an entry still under the dropped key is unreadable
        v3.get(t1, "svc", "test")


def test_settings_expose_key_lists_current_first():
    s = Settings(attestation_key="new", attestation_key_previous="old1, old2", vault_key="v1", vault_key_previous="v0")
    assert s.attestation_keys == ["new", "old1", "old2"] and s.vault_keys == ["v1", "v0"]
    assert Settings(pii_hmac_key="p").attestation_keys == ["p"]           # dev fallback only
    s = Settings(attestation_key="new", attestation_key_previous="-", vault_key="v", vault_key_previous="-")
    assert s.attestation_keys == ["new"] and s.vault_keys == ["v"]        # "-" = no retired key


def test_prod_requires_distinct_keys():
    base = dict(env="prod", auth_mode="oidc", oidc_audience="https://x.run.app", bus_backend="pubsub", store_backend="firestore",
                warehouse_backend="bigquery", allowed_service_accounts="p@proj.iam.gserviceaccount.com:service:*")
    assert any("attestation_key must be set" in p for p in Settings(**base, pii_hmac_key="k" * 32).validate_for_runtime())
    assert any("must differ" in p for p in Settings(**base, pii_hmac_key="k" * 32, attestation_key="k" * 32).validate_for_runtime())
    assert not Settings(**base, pii_hmac_key="k" * 32, attestation_key="a" * 32).validate_for_runtime()


# ------------------------------------------------------------------------------------ pseudonym guard
def test_changed_pii_key_without_a_version_bump_refuses_to_start():
    async def go():
        st = MemoryStore()
        assert await check_pii_key(st, "k" * 32, 1) == "first-run"
        assert await check_pii_key(st, "k" * 32, 1) == "unchanged"
        with pytest.raises(PiiKeyMismatch):
            await check_pii_key(st, "z" * 32, 1)                          # swapped key, same version: would silently re-pseudonymise
        assert await check_pii_key(st, "z" * 32, 2) == "rotated"          # deliberate rotation
        assert await check_pii_key(st, "z" * 32, 2) == "unchanged"
        with pytest.raises(PiiKeyMismatch):
            await check_pii_key(st, "k" * 32, 1)                          # rolling back to the retired version is refused too
        doc = await st.get("convoiq_meta", "pii_key")
        assert "z" * 32 not in json.dumps(doc)                            # only a one-way fingerprint is stored
    asyncio.run(go())
