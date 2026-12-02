import json
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
import pytest
from mcp.client.auth import OAuthClientProvider, OAuthTokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from zero_dte.market import RobinhoodData

ISSUER = "https://agent.robinhood.com/mcp/trading"
METADATA = "https://agent.robinhood.com/.well-known/oauth-authorization-server/mcp/trading"
RESOURCE = "https://agent.robinhood.com/.well-known/oauth-protected-resource/mcp/trading"
TOKEN = "https://api.robinhood.com/oauth2/token/"


async def saved_provider(path):
    provider = RobinhoodData(path)
    await provider.auth.context.storage.set_client_info(OAuthClientInformationFull(
        client_id="test-client", issuer=ISSUER, token_endpoint_auth_method="none",
        redirect_uris=["http://localhost:8765/callback"]))
    await provider.auth.context.storage.set_tokens(OAuthToken(
        access_token="expired-access", refresh_token="saved-refresh", token_type="Bearer",
        expires_in=60, scope="internal"))
    return provider


@pytest.mark.parametrize("rotate", [False, True])
async def test_saved_grant_refreshes_after_401_without_browser_and_survives_restart(tmp_path, rotate):
    provider = await saved_provider(tmp_path)
    calls = []
    redirects = AsyncMock(side_effect=AssertionError("No browser login expected"))
    provider.auth.context.redirect_handler = redirects

    def handle(request):
        calls.append(request)
        url = str(request.url)
        if url == ISSUER:
            if request.headers.get("authorization") == "Bearer renewed-access":
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(401, headers={"www-authenticate": f'Bearer resource_metadata="{RESOURCE}"'})
        if url == RESOURCE:
            return httpx.Response(200, json={"resource": ISSUER,
                "authorization_servers": [ISSUER], "scopes_supported": ["internal"]})
        if url == METADATA:
            return httpx.Response(200, json={"issuer": ISSUER, "authorization_endpoint": "https://robinhood.com/oauth",
                "token_endpoint": TOKEN, "scopes_supported": ["internal"]})
        assert url == TOKEN
        fields = parse_qs(request.content.decode())
        assert fields["grant_type"] == ["refresh_token"]
        assert fields["refresh_token"] == ["saved-refresh"]
        assert fields["client_id"] == ["test-client"]
        result = {"access_token": "renewed-access", "token_type": "Bearer", "expires_in": 3600}
        if rotate:
            result["refresh_token"] = "rotated-refresh"
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(auth=provider.auth, transport=httpx.MockTransport(handle)) as client:
        response = await client.post(ISSUER, json={"read": "fixture"})
        assert response.json() == {"ok": True}
    assert provider.auth.context.token_expiry_time > time.time()
    redirects.assert_not_called()
    restored = RobinhoodData(tmp_path)
    stored = await restored.auth.context.storage.get_tokens()
    assert stored.refresh_token == ("rotated-refresh" if rotate else "saved-refresh")
    assert stored.scope == "internal"
    count = len(calls)
    async with httpx.AsyncClient(auth=restored.auth, transport=httpx.MockTransport(handle)) as client:
        assert (await client.post(ISSUER)).status_code == 200
    assert len(calls) == count+1
    assert (tmp_path/"secrets/robinhood-oauth.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure", ["rejected", "malformed", "untrusted", "empty", "expired"])
async def test_failed_or_untrusted_renewal_never_leaks_tokens_or_overwrites_grant(tmp_path, caplog, failure):
    provider = await saved_provider(tmp_path)
    secret = "response-secret-must-not-be-logged"
    before = (tmp_path/"secrets/robinhood-oauth.json").read_bytes()
    token_calls = []

    def handle(request):
        url = str(request.url)
        if url == ISSUER:
            return httpx.Response(401, headers={"www-authenticate": f'Bearer resource_metadata="{RESOURCE}"'})
        if url == RESOURCE:
            return httpx.Response(200, json={"resource": ISSUER, "authorization_servers": [ISSUER],
                "scopes_supported": ["internal"]})
        if url == METADATA:
            return httpx.Response(200, json={"issuer": ISSUER, "authorization_endpoint": "https://robinhood.com/oauth",
                "token_endpoint": "https://untrusted.example/token" if failure == "untrusted" else TOKEN,
                "scopes_supported": ["internal"]})
        assert url == TOKEN  # The saved refresh token must never reach a different host.
        token_calls.append(request)
        if failure == "rejected":
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": secret})
        if failure in {"empty", "expired"}:
            return httpx.Response(200, json={"access_token": "" if failure == "empty" else "new-access",
                "token_type": "Bearer", "expires_in": 0 if failure == "expired" else 3600})
        return httpx.Response(200, json={"access_token": {"secret": secret}})

    with pytest.raises(OAuthTokenError) as error:
        async with httpx.AsyncClient(auth=provider.auth, transport=httpx.MockTransport(handle)) as client:
            await client.post(ISSUER)
    assert secret not in str(error.value) and secret not in caplog.text
    assert "saved-refresh" not in caplog.text and "expired-access" not in caplog.text
    assert (tmp_path/"secrets/robinhood-oauth.json").read_bytes() == before
    assert bool(token_calls) is (failure != "untrusted")


@pytest.mark.parametrize("reason", ["interactive", "scope_change", "no_refresh_token"])
async def test_new_consent_keeps_authorization_code_flow(tmp_path, reason):
    provider = await saved_provider(tmp_path)
    await provider.auth._initialize()
    if reason == "interactive":
        provider.auth.interactive = True
    elif reason == "scope_change":
        provider.auth.context.client_metadata.scope = "another-scope"
    else:
        provider.auth.context.current_tokens.refresh_token = None
    request = httpx.Request("POST", TOKEN)
    with patch.object(OAuthClientProvider, "_perform_authorization", AsyncMock(return_value=request)) as grant:
        assert await provider.auth._perform_authorization() is request
    grant.assert_awaited_once()


async def test_proactive_refresh_preserves_unrotated_refresh_token_and_scope(tmp_path):
    provider = await saved_provider(tmp_path)
    await provider.auth._initialize()
    assert await provider.auth._handle_refresh_response(httpx.Response(200, json={
        "access_token": "new-access", "token_type": "Bearer", "expires_in": 3600}))
    saved = json.loads((tmp_path/"secrets/robinhood-oauth.json").read_text())["tokens"]
    assert saved["refresh_token"] == "saved-refresh" and saved["scope"] == "internal"
