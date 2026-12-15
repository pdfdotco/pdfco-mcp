"""The token OpenAI's plugin portal fetches to verify the domain."""

import httpx

from pdfco.mcp.hosted.app import (
    OPENAI_APPS_CHALLENGE_PATH,
    build_hosted_server,
    build_http_app,
)
from pdfco.mcp.hosted.settings import HostedSettings

from .flow import BASE_URL
from .test_hosted_startup import ENV


async def get_challenge(proxy, activation, token):
    app = build_http_app(
        build_hosted_server(proxy, activation=activation, openai_apps_challenge=token)
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as http:
            return await http.get(OPENAI_APPS_CHALLENGE_PATH)


async def test_the_token_is_served_alone_as_plain_text(proxy, activation):
    response = await get_challenge(proxy, activation, "challenge-token-123")
    assert response.status_code == 200
    assert response.text == "challenge-token-123"
    assert response.headers["content-type"].startswith("text/plain")


async def test_without_a_token_the_path_does_not_exist(proxy, activation):
    response = await get_challenge(proxy, activation, None)
    assert response.status_code == 404


def test_token_is_read_from_environment_and_trimmed():
    env = {**ENV, "PDFCO_MCP_OPENAI_APPS_CHALLENGE": " challenge-token-123\n"}
    assert HostedSettings.from_env(env).openai_apps_challenge == "challenge-token-123"


def test_token_is_optional():
    assert HostedSettings.from_env(ENV).openai_apps_challenge is None
