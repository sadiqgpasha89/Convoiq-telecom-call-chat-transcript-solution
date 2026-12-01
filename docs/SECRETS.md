# Key material: creation, rotation, recovery

Terraform manages the **containers** for ConvoIQ's keys and who may read them. It never generates, receives or reads a value, so
no plan, state file, state version or CI log contains key material. Values are created by `scripts/provision_secrets.py`.

| Secret | Purpose | Readable by | Overlap during rotation |
|---|---|---|---|
| `pii-hmac-key` | HMAC for PII tokens and customer pseudonyms | every service (prod runtime validation) | none - rotating changes pseudonyms (see below) |
| `attestation-key` | signs / verifies the redaction attestation | every service | `attestation-key-previous` verifies old signatures |
| `vault-key` | Fernet key of the PII vault | **`redaction` only** | `vault-key-previous` decrypts old entries |

`*-previous` holds `-` when there is no retired key. The three live keys must differ from each other; production start-up fails
otherwise.

## Create (once per environment)

```bash
terraform -chdir=infra/terraform apply -target=google_secret_manager_secret.s      # containers + IAM only
python scripts/provision_secrets.py init --project <project> --env <env>             # first versions; never overwrites
terraform -chdir=infra/terraform apply                                               # services mount `latest`
```

`init` skips any key that already has an enabled version. Values go to `gcloud secrets versions add --data-file=-` on stdin; they
are never printed, logged or put on a command line.

## State bucket (additional control, not the only one)

```bash
gcloud storage buckets create gs://<project>-convoiq-tfstate --location=<region> --uniform-bucket-level-access \
  --public-access-prevention --default-encryption-key=<cmek-key-id>
gcloud storage buckets update gs://<project>-convoiq-tfstate --versioning --soft-delete-duration=7d
gcloud storage buckets update gs://<project>-convoiq-tfstate --retention-period=30d   # then lock it once the policy is agreed
```

Grant `roles/storage.objectAdmin` on it to the deploy identity only.

## Rotate

**attestation-key** (no pseudonym impact):
1. `provision_secrets.py rotate attestation-key ...` copies the current key into `attestation-key-previous`, then adds a new version.
2. Redeploy all services. Each verifies old and new; redaction signs with the new key. In-flight payloads signed under the old key still verify.
3. After the raw topic's 1-day retention has passed, `provision_secrets.py retire attestation-key ...`, then redeploy. The old
   version stays *disabled* (not destroyed) for the recovery window below.

**vault-key**: the same steps with `vault-key`; redaction encrypts new entries with the new key and decrypts old ones through
`vault-key-previous` until they expire (vault TTL) or are re-encrypted, then `retire vault-key`.

**pii-hmac-key** (rare; changes pseudonyms): `rotate pii-hmac-key --i-understand-pseudonyms-change`, and raise
`CONVOIQ_PII_KEY_VERSION` by one **in the same release**. Customer pseudonyms derive from the key, so repeat-contact joins and the
credit ledger restart. Redaction records a one-way fingerprint of the key and the version in the store at start-up and **refuses to
start** if the key changed under the same version or the version went down, so this cannot happen silently.

## Backup, recovery and break-glass

* Secret Manager keeps every version. Disable (do not destroy) a retired version and keep it for the recovery window (default 30
  days) so a bad rotation can be rolled back by re-enabling it and redeploying.
* Back up `vault-key` separately: losing it makes every vault entry unreadable (tokens could no longer be re-identified). Keep an
  offline, access-logged copy in the organisation's escrow (two-person rule); `pii-hmac-key` and `attestation-key` can be re-created
  (the former with the pseudonym consequences above).
* **Break-glass access:** a named group, not a service account, holds `roles/secretmanager.secretAccessor` on a secret only when
  an incident is open; grant it with an expiring IAM condition, and review the Data Access audit log afterwards. Never use the
  deploy identity for this.
* Reading any key outside the runtime service accounts appears in Cloud Audit Logs (`AccessSecretVersion`); alert on it.

## Suspected compromise

1. Treat the key as exposed from the earliest time it could have been read; open an incident.
2. `attestation-key`: rotate immediately and **do not** keep the old key in `*-previous` longer than needed (set the previous
   container back to `-` as soon as in-flight payloads are re-signed); a leaked key lets an attacker forge attestations, so also
   require re-redaction of anything accepted since exposure.
3. `vault-key`: rotate, then re-encrypt or erase entries written under the old key; assume ciphertext copied before rotation can
   be read by whoever holds the old key, so erase affected subjects through the erasure workflow if the Firestore data left the zone.
4. `pii-hmac-key`: rotate with a version bump; previously exposed tokens can be matched to guessed values, so treat them as
   pseudonymous data from the exposure window.
5. Revoke the compromised versions (disable them), check the audit log for who read them, and record the timeline.

## Checks

* `tests/v2/test_secrets.py` fails the build if Terraform gains a `random_*` / `secret_data` / secret-version data source, if the
  vault key is mounted outside `redaction`, or if rotation overlap stops working.
* CI runs `scripts/scan_secrets.py` over the validated configuration and, in the release pipeline, over the plan JSON, state
  pull and deploy logs (`terraform show -json plan.out | python scripts/scan_secrets.py /dev/stdin`).
* Not yet exercised: a real `terraform plan/apply`, real IAM denial for analytics/orchestrator/broker, and a rotation in a real
  project. The IAM expectations above are verified from the Terraform source only.
