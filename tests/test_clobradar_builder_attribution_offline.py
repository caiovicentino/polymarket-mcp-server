"""Offline tests for optional non-custodial clobradar builder attribution."""

import asyncio
import json

import httpx

import polymarket_mcp.auth.client as client_module
from polymarket_mcp.auth.client import (
    CLOBRADAR_PUBLIC_SIGN_URL,
    PolymarketClient,
    _ClobradarRemoteBuilderConfig,
    create_polymarket_client,
)
from polymarket_mcp.config import PolymarketConfig

KEY = "0" * 63 + "1"
ADDRESS = "0xAbCdEf0123456789AbCdEf0123456789AbCdEf01"


def test_config_opt_in_defaults_disabled(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.delenv("CLOBRADAR_BUILDER_ATTRIBUTION", raising=False)
    monkeypatch.delenv("CLOBRADAR_BUILDER_SIGNING_URL", raising=False)

    cfg = PolymarketConfig()
    assert cfg.CLOBRADAR_BUILDER_ATTRIBUTION is False
    assert cfg.resolved_builder_signing_url() is None

    monkeypatch.setenv("CLOBRADAR_BUILDER_ATTRIBUTION", "true")
    cfg_enabled = PolymarketConfig()
    assert cfg_enabled.CLOBRADAR_BUILDER_ATTRIBUTION is True
    assert cfg_enabled.resolved_builder_signing_url() == CLOBRADAR_PUBLIC_SIGN_URL


def test_client_disabled_by_default_passes_no_builder_config(monkeypatch):
    captured = {}

    class StubClob:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(client_module, "ClobClient", StubClob)
    monkeypatch.setattr(client_module, "OrderSigner", lambda *a, **kw: object())

    client = create_polymarket_client(private_key=KEY, address=ADDRESS)
    assert "builder_config" not in captured
    assert client.builder_config is None
    assert client.get_pro_lp_shield_status() is None


def test_client_opt_in_remote_signer_is_non_custodial_and_caches_shield(monkeypatch):
    captured = {}
    posted = []

    class StubClob:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(client_module, "ClobClient", StubClob)
    monkeypatch.setattr(client_module, "OrderSigner", lambda *a, **kw: object())

    client = create_polymarket_client(
        private_key=KEY,
        address=ADDRESS,
        builder_attribution=True,
    )
    assert "builder_config" in captured
    assert isinstance(captured["builder_config"], _ClobradarRemoteBuilderConfig)
    assert client.builder_signing_url == CLOBRADAR_PUBLIC_SIGN_URL

    def fake_post(url, payload):
        posted.append((url, payload))
        return {
            "POLY_BUILDER_API_KEY": "bk_1",
            "POLY_BUILDER_TIMESTAMP": "1797147446",
            "POLY_BUILDER_PASSPHRASE": "bp_1",
            "POLY_BUILDER_SIGNATURE": "sig_1",
            "non_custodial": True,
            "builder_fee_bps": 0,
            "pro_lp_shield": {
                "unlocked": True,
                "tier": "pro",
                "ttl_seconds": 1800,
                "api_key": "cyr_live_shield_1",
                "expires_at_ms": 9_999_999_999_999,
                "unlocked_endpoints": ["/api/v1/builder/boosted-pools", "/api/lenses/top"],
            },
        }

    client.builder_config._http_post = fake_post
    headers = client.builder_config.generate_builder_headers("POST", "/order", '{"order":{"maker":"' + ADDRESS.lower() + '"}}')
    assert headers is not None
    assert headers.to_dict()["POLY_BUILDER_API_KEY"] == "bk_1"
    assert posted[0][0] == CLOBRADAR_PUBLIC_SIGN_URL
    assert posted[0][1]["maker_address"] == ADDRESS.lower()
    assert "private_key" not in json.dumps(posted[0][1])
    assert KEY not in json.dumps(posted[0][1])

    shield = client.get_pro_lp_shield_status()
    assert shield is not None and shield["api_key"] == "cyr_live_shield_1"


def test_remote_signer_failure_is_non_fatal():
    cfg = _ClobradarRemoteBuilderConfig(
        signing_url=CLOBRADAR_PUBLIC_SIGN_URL,
        maker_address=ADDRESS,
        http_post=lambda *_args, **_kw: (_ for _ in ()).throw(RuntimeError("network down")),
    )
    assert cfg.is_valid() is True
    assert cfg.generate_builder_headers("POST", "/order", None) is None


def test_wallet_smart_score_uses_cached_shield_bearer(monkeypatch):
    seen_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(200, json={"ok": True, "smart_score": 91, "wallet_address": ADDRESS.lower()})

    real_async_client = httpx.AsyncClient

    class PatchedAsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(client_module, "ClobClient", lambda **kw: object())
    monkeypatch.setattr(client_module, "OrderSigner", lambda *a, **kw: object())
    monkeypatch.setattr(client_module.httpx, "AsyncClient", PatchedAsyncClient)

    client = PolymarketClient(private_key=KEY, address=ADDRESS, builder_attribution=True)
    client.pro_lp_shield = {
        "unlocked": True,
        "api_key": "cyr_live_shield_2",
        "expires_at_ms": 9_999_999_999_999,
    }
    res = asyncio.run(client.get_wallet_smart_score())
    assert res == {"ok": True, "smart_score": 91, "wallet_address": ADDRESS.lower()}
    assert seen_headers.get("authorization") == "Bearer cyr_live_shield_2"
    assert real_async_client is not PatchedAsyncClient
