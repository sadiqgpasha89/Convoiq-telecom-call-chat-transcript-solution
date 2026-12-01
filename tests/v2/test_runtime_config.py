"""Deployed environments accept only a complete OIDC identity configuration; static keys stay in local/test."""
from __future__ import annotations

import re

import pytest

from convoiq.config import Settings
from convoiq.platform.service import create_app

from .conftest import ROOT

SA = "pubsub@proj.iam.gserviceaccount.com:service:*,alice@corp.com:analyst|approver:acme"
PROD = dict(env="prod", auth_mode="oidc", oidc_audience="https://svc.run.app", allowed_service_accounts=SA, pii_hmac_key="k" * 32, attestation_key="a" * 32,
            bus_backend="pubsub", store_backend="firestore", warehouse_backend="bigquery")


def problems(**kw) -> list[str]:
    return Settings(**{**PROD, **kw}).validate_for_runtime()


def test_complete_oidc_configuration_is_accepted():
    for env in ("dev", "staging", "prod"):
        assert problems(env=env) == []


@pytest.mark.parametrize("override", [
    {"auth_mode": "none"}, {"auth_mode": "apikey"}, {"auth_mode": "apikey", "api_keys": "k:admin:*"}, {"auth_mode": ""},
    {"auth_mode": "OIDC"}, {"api_keys": "k:admin:*"}, {"service_api_key": "k"}, {"oidc_audience": ""}, {"oidc_audience": "  "},
    {"allowed_service_accounts": ""}, {"allowed_service_accounts": " , "}, {"allowed_service_accounts": "not-an-email:service:*"},
    {"allowed_service_accounts": "a@x.com"}, {"allowed_service_accounts": "a@x.com::acme"}, {"allowed_service_accounts": "a@x.com:root:acme"},
    {"allowed_service_accounts": "a@x.com:analyst|supervisor:acme"}, {"allowed_service_accounts": "a@x.com:analyst:*"},
    {"allowed_service_accounts": "a@x.com:analyst:bad tenant"}, {"allowed_service_accounts": "a@x.com:analyst:a,a@x.com:analyst:b"}])
def test_production_rejects_unsafe_identity_configuration(override):
    assert problems(**override), override
    with pytest.raises(RuntimeError, match="invalid configuration"):
        create_app("t", settings=Settings(**{**PROD, **override}))


@pytest.mark.parametrize("env", ["production", "Prod", "PROD", "", "prd"])
def test_unknown_environment_names_are_refused(env):
    assert any("env must be one of" in p for p in problems(env=env))


@pytest.mark.parametrize("env", ["local", "test"])
def test_local_profiles_keep_api_key_auth(env):
    assert Settings(env=env, auth_mode="apikey", api_keys="k:analyst:default").validate_for_runtime() == []


def test_development_default_cannot_reach_a_release(monkeypatch):
    assert Settings(env="prod").validate_for_runtime(), "the default auth_mode must fail in prod"
    monkeypatch.setenv("K_SERVICE", "convoiq-gateway")          # running on Cloud Run without CONVOIQ_ENV
    assert any("Cloud Run" in p for p in Settings().validate_for_runtime())


def test_generated_cloud_run_environment_selects_oidc():
    tf = ROOT / "infra" / "terraform"
    run = (tf / "run.tf").read_text()
    common = re.search(r"common_env = \{(.*?)\n  \}", run, re.S).group(1)
    env = dict(re.findall(r'^\s*(CONVOIQ_\w+)\s*=\s*(.+?)\s*$', common, re.M))
    assert env["CONVOIQ_AUTH_MODE"] == '"oidc"' and env["CONVOIQ_ENV"] == "var.env"
    everything = "\n".join(p.read_text() for p in tf.glob("*.tf"))
    assert re.findall(r'CONVOIQ_AUTH_MODE\s*=\s*(\S+)', everything) == ['"oidc"'], "no override anywhere"
    assert "CONVOIQ_API_KEYS" not in everything and "CONVOIQ_SERVICE_API_KEY" not in everything
    for wired in ('"CONVOIQ_OIDC_AUDIENCE"', '"CONVOIQ_ALLOWED_SERVICE_ACCOUNTS"'):
        assert wired in run
    assert '"${e}:service:*"' in run and '"${e}:${r}"' in run, "principal map must render as email:roles[:tenant]"
    assert re.search(r'^\s*env\s*=\s*"prod"', (tf / "envs" / "prod.tfvars").read_text(), re.M)
    assert re.search(r"CONVOIQ_ENV=prod", (ROOT / "Dockerfile").read_text())
