"""Checks for expiring-token migration on the target authenticator."""

import json
import logging
from types import SimpleNamespace

import requests
from hotglue_singer_sdk.helpers._util import utc_now

from target_shopify_v2.auth import ShopifyOAuthAuthenticator, uses_expiring_token
from target_shopify_v2.graphql_client import shopifyGraphQLV2Sink
from target_shopify_v2.target import TargetTargetShopifyV2


def test_migrate_flag_uses_authenticator_without_refresh_token():
    assert uses_expiring_token({"refresh_token": None, "migrate_to_expiring_token": True})
    assert not uses_expiring_token({"refresh_token": None})
    assert uses_expiring_token({"refresh_token": "shprt-existing"})


def test_migrate_flag_fetches_fresh_token_from_hotglue_api():
    """Flagged legacy config asks the access token API once, then reuses that token."""
    config = {
        "shop": "acme",
        "access_token": "shpat-legacy",
        "refresh_token": None,
        "expires_in": None,
        "migrate_to_expiring_token": True,
    }
    target = SimpleNamespace(
        name="target-shopify-v2",
        plugin_version="test",
        _config=config,
        config=config,
        _config_file_path=None,
        logger=logging.getLogger("test"),
        access_token_support=TargetTargetShopifyV2.access_token_support,
    )
    sink = object.__new__(shopifyGraphQLV2Sink)
    sink._config = config
    sink._target = target

    fetches = {"count": 0}

    def fake_hg_fetch():
        fetches["count"] += 1
        config["access_token"] = "shpua-fresh"
        config["expires_in"] = 3600
        authenticator.access_token = "shpua-fresh"
        authenticator.expires_in = 3600
        authenticator.last_refreshed = utc_now()

    authenticator = sink.authenticator
    assert isinstance(authenticator, ShopifyOAuthAuthenticator)
    authenticator._update_access_token_via_hg_api = fake_hg_fetch

    headers = sink.get_http_headers()
    assert headers["X-Shopify-Access-Token"] == "shpua-fresh"
    assert fetches["count"] == 1

    headers = sink.get_http_headers()
    assert headers["X-Shopify-Access-Token"] == "shpua-fresh"
    assert fetches["count"] == 1


def test_local_fallback_exchanges_legacy_token():
    """When the Hotglue API is unavailable, local refresh exchanges the legacy token."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-legacy",
        "refresh_token": None,
        "expires_in": None,
        "migrate_to_expiring_token": True,
        "_refresh_token_via_hg_api": False,
    }
    target = SimpleNamespace(
        name="target-shopify-v2",
        plugin_version="test",
        _config=config,
        config=config,
        _config_file_path=None,
        logger=logging.getLogger("test"),
        access_token_support=TargetTargetShopifyV2.access_token_support,
    )
    sink = object.__new__(shopifyGraphQLV2Sink)
    sink._config = config
    sink._target = target

    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(
        {
            "access_token": "shpua-fresh",
            "refresh_token": "shprt-new",
            "expires_in": 3600,
        }
    ).encode()
    posted = {}

    def fake_post(url, data=None, timeout=None):
        posted["url"] = url
        posted["data"] = data
        return response

    original_post = requests.post
    requests.post = fake_post
    try:
        headers = sink.get_http_headers()
    finally:
        requests.post = original_post
    assert headers["X-Shopify-Access-Token"] == "shpua-fresh"
    assert posted["url"] == "https://acme.myshopify.com/admin/oauth/access_token"
    assert posted["data"] == {
        "client_id": "cid",
        "client_secret": "sec",
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "shpat-legacy",
        "subject_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "expiring": "1",
    }
    assert config["refresh_token"] == "shprt-new"
