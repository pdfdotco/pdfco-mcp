import asyncio
import base64
import contextlib
import json
import logging
import time
from collections.abc import Sequence
from contextlib import asynccontextmanager
from importlib import resources

from fastmcp import FastMCP
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import UpstreamTokenSet
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from fastmcp.server.auth.ssrf import SSRFError, SSRFFetchError, ssrf_safe_fetch_response
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.transforms import GetToolNext, Transform, Visibility
from fastmcp.server.transforms.tool_transform import ToolTransform
from fastmcp.tools import Tool
from fastmcp.tools.tool_transform import ArgTransformConfig, ToolTransformConfig
from fastmcp.utilities.versions import VersionSpec
from key_value.aio.protocols import AsyncKeyValue
from mcp.server.auth.provider import AuthorizationCode, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.types import Icon
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from pdfco.mcp.hosted.activation import Activation, ActivationMiddleware
from pdfco.mcp.hosted.client_auth import (
    TokenAssertionMiddleware,
    token_request_has_assertion,
)
from pdfco.mcp.hosted.links import (
    DEFAULT_BUCKETS,
    LINK_PATH,
    ResultLinkMiddleware,
    ResultLinks,
)
from pdfco.mcp.hosted.limits import (
    MCP_REQUESTS_PER_MINUTE,
    REGISTRATIONS_PER_MINUTE,
    TOKEN_REFRESHES_PER_MINUTE,
    FixedWindowCounter,
    RateLimited,
)
from pdfco.mcp.hosted.middleware import (
    BackendUnavailableMiddleware,
    is_rate_limited,
    log_token_error_response,
    mark_rate_limited,
)
from pdfco.mcp.hosted.request_log import (
    RequestLogMiddleware,
    TokenRefusalLogMiddleware,
    ToolCallLogMiddleware,
)
from pdfco.mcp.hosted.settings import HostedSettings
from pdfco.mcp.hosted.store import MAX_ENTRY_SECONDS, Storage, build_storage
from pdfco.mcp.hosted.verifier import UserinfoVerifier
from pdfco.mcp.server import mcp as local_mcp
from pdfco.mcp.tools.apis.job import (
    HOSTED_MAX_TIMEOUT_SECONDS,
    HOSTED_MIN_INTERVAL_SECONDS,
)

logger = logging.getLogger(__name__)

# Shown on the OAuth consent page and sent to clients as server info. The icons
# are embedded as data URIs so the page never depends on another site's file;
# the consent page's CSP allows `img-src https: data:`. The consent page shows
# the first icon, the SVG; the PNG of the same symbol is for clients that do not
# draw SVG.
HOSTED_NAME = "PDF.co"
HOSTED_WEBSITE = "https://pdf.co"


def _asset_icon(name: str, mime_type: str, sizes: list[str]) -> Icon:
    data = resources.files("pdfco.mcp.hosted").joinpath("assets", name).read_bytes()
    return Icon(
        src=f"data:{mime_type};base64,{base64.b64encode(data).decode()}",
        mimeType=mime_type,
        sizes=sizes,
    )


HOSTED_ICONS = [
    _asset_icon("pdfco-symbol.svg", "image/svg+xml", ["any"]),
    _asset_icon("pdfco-symbol.png", "image/png", ["174x256"]),
]

MCP_PATH = "/mcp"

# Where an authorization code may be delivered. Claude's hosted
# apps, ChatGPT's two callback forms, and loopback for desktop clients.
OPENAI_APPS_CHALLENGE_PATH = "/.well-known/openai-apps-challenge"

ALLOWED_CLIENT_REDIRECT_URIS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    "http://localhost:*/*",
    "http://127.0.0.1:*/*",
]

ACCESS_TOKEN_SECONDS = 3600
# Claude waits 10 s for a token response; the library's own default is 30 s.
UPSTREAM_TIMEOUT_SECONDS = 5.0
REFRESH_TOKEN_SECONDS = MAX_ENTRY_SECONDS
# A DCR record whose client completed a sign-in lives as long as a refresh
# token, so a returning user never holds a valid refresh token for a client
# the server has forgotten.
USED_CLIENT_SECONDS = REFRESH_TOKEN_SECONDS
# How long a token response may wait for that lifetime write. The tokens are
# already issued by then, so a slow store must not hold them back past the
# client's timeout (Claude waits 10 s for /token).
KEEP_CLIENT_SECONDS = 2.0
# How long the token endpoint methods a CIMD document lists are reused before
# it is read again, and how many documents are remembered.
CIMD_METHODS_SECONDS = 300
CIMD_METHODS_ENTRIES = 256
# The limits fastmcp's own CIMD fetcher uses (CIMDFetcher in fastmcp 4.2).
CIMD_MAX_BYTES = 5120
CIMD_TIMEOUT_SECONDS = 10.0

# Local-only tools. upload_file opens a path on the machine the server runs on,
# which in hosted mode is the container.
HOSTED_EXCLUDED_TOOLS = {"upload_file"}


# Arguments no hosted tool offers. The key comes from the caller's OAuth session,
# and the key resolver ignores the argument as well. The HTTP credentials belong
# to the host of the source file, a third-party service, and the Claude directory
# does not list servers whose tools ask for those. `password`, `owner_password`
# and `user_password` protect the PDF itself, so they stay.
HOSTED_HIDDEN_ARGUMENTS = ("api_key", "httpusername", "httppassword")


class HideArguments(Transform):
    """Removes HOSTED_HIDDEN_ARGUMENTS from every tool that has any of them."""

    def _apply(self, tool: Tool) -> Tool:
        properties = tool.parameters.get("properties", {})
        hidden = {
            name: ArgTransformConfig(hide=True)
            for name in HOSTED_HIDDEN_ARGUMENTS
            if name in properties
        }
        return ToolTransformConfig(arguments=hidden).apply(tool) if hidden else tool

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self._apply(tool) for tool in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return None if tool is None else self._apply(tool)


# Set on a request once its session has been counted, so the hook below,
# which the library may call several times in one request, counts it once.
_COUNTED = "pdfco_session_counted"


class PdfcoOAuthProxy(OAuthProxy):
    """OAuthProxy with limits, DCR record lifetimes and a short upstream timeout.

    A slow upstream answers 503 before the client stops waiting. A session over
    its limit is refused before any call to the account service. Failed token
    responses are logged with their status. A DCR record starts with the
    store's 24-hour default and gets 90 days each time a sign-in or refresh
    through it succeeds; reading it never extends it.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mcp_limit = FixedWindowCounter(MCP_REQUESTS_PER_MINUTE)
        self.refresh_limit = FixedWindowCounter(TOKEN_REFRESHES_PER_MINUTE)
        self.register_limit = FixedWindowCounter(REGISTRATIONS_PER_MINUTE)
        self._cimd_methods: dict[str, tuple[float, frozenset[str]]] = {}

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """Let a CIMD client use `none` when its document lists it and it sends no assertion.

        A CIMD document may give a preferred method in token_endpoint_auth_method
        and every method it can use in token_endpoint_auth_methods_supported.
        fastmcp keeps only the first, so ChatGPT, which prefers private_key_jwt
        but lists none as well and signs in without an assertion, is refused.
        The CIMD draft and OpenAI's documentation ask the server to accept any
        method in the list that it supports; this server supports none and
        private_key_jwt. A token request that carries an assertion keeps
        private_key_jwt, so fastmcp still verifies it. Anything else, including
        a document that cannot be read again, leaves the client as fastmcp
        resolved it.

        Temporary: remove this override and pdfco.mcp.hosted.client_auth once
        fastmcp chooses the method from token_endpoint_auth_methods_supported.
        """
        client = await super().get_client(client_id)
        if (
            client is None
            or getattr(client, "cimd_document", None) is None
            or client.token_endpoint_auth_method != "private_key_jwt"
            or token_request_has_assertion.get() is not False
        ):
            return client
        if "none" not in await self._listed_auth_methods(client_id):
            return client
        return client.model_copy(update={"token_endpoint_auth_method": "none"})

    async def _listed_auth_methods(self, client_id: str) -> frozenset[str]:
        """The token_endpoint_auth_methods_supported of a CIMD document, or none."""
        now = time.monotonic()
        cached = self._cimd_methods.get(client_id)
        if cached is not None and now < cached[0]:
            return cached[1]
        try:
            response = await ssrf_safe_fetch_response(
                client_id,
                require_path=True,
                max_size=CIMD_MAX_BYTES,
                timeout=CIMD_TIMEOUT_SECONDS,
                overall_timeout=CIMD_TIMEOUT_SECONDS,
            )
            document = json.loads(response.content)
        except (SSRFError, SSRFFetchError, ValueError) as e:
            logger.warning("Could not read the auth methods of %s: %s", client_id, e)
            return frozenset()
        methods = frozenset()
        if isinstance(document, dict) and document.get("client_id") == client_id:
            listed = document.get("token_endpoint_auth_methods_supported")
            if isinstance(listed, list):
                methods = frozenset(m for m in listed if isinstance(m, str))
        self._cimd_methods.pop(client_id, None)
        self._cimd_methods[client_id] = (now + CIMD_METHODS_SECONDS, methods)
        while len(self._cimd_methods) > CIMD_METHODS_ENTRIES:
            del self._cimd_methods[next(iter(self._cimd_methods))]
        return methods

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        retry_after = self.register_limit.hit("all")
        if retry_after is not None:
            raise RateLimited(retry_after)
        await super().register_client(client_info)

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        token = await super().exchange_authorization_code(client, authorization_code)
        await self._keep_client(client.client_id)
        return token

    def _get_verification_token(
        self, upstream_token_set: UpstreamTokenSet
    ) -> str | None:
        # Called after the JWT signature check and before userinfo, so forged
        # tokens never reach the counter and an over-limit request never
        # reaches userinfo. Returning None makes the library answer 401, which
        # the middleware turns into 429.
        try:
            state = get_http_request().state
        except RuntimeError:
            return super()._get_verification_token(upstream_token_set)
        if not getattr(state, _COUNTED, False):
            setattr(state, _COUNTED, True)
            retry_after = self.mcp_limit.hit(upstream_token_set.upstream_token_id)
            if retry_after is not None:
                mark_rate_limited(retry_after)
        if is_rate_limited(state):
            return None
        return super()._get_verification_token(upstream_token_set)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        session = await self._session_of(refresh_token.token)
        if session is not None:
            retry_after = self.refresh_limit.hit(session)
            if retry_after is not None:
                raise RateLimited(retry_after)
        token = await super().exchange_refresh_token(client, refresh_token, scopes)
        await self._keep_client(client.client_id)
        return token

    async def _keep_client(self, client_id: str | None) -> None:
        """Give a stored DCR record 90 days from now.

        Only a record that exists is written back: CIMD clients and the
        synthesized upstream client are never stored, and must not be.
        The tokens are already issued (and on refresh the old refresh token is
        already gone), so a failed or slow write is logged, not raised, and
        never holds the response longer than KEEP_CLIENT_SECONDS: the record
        keeps its previous lifetime and the next refresh tries again.
        """
        if client_id is None:
            return
        try:
            async with asyncio.timeout(KEEP_CLIENT_SECONDS):
                stored = await self._client_store.get(key=client_id)
                if stored is None or stored.cimd_document is not None:
                    return
                await self._client_store.put(
                    key=client_id, value=stored, ttl=USED_CLIENT_SECONDS
                )
        except TimeoutError:
            logger.warning(
                "Gave up extending the lifetime of client %s after %s s",
                client_id,
                KEEP_CLIENT_SECONDS,
            )
        except Exception:
            logger.exception("Could not extend the lifetime of client %s", client_id)

    async def _session_of(self, refresh_token: str) -> str | None:
        """The upstream_token_id behind a refresh token, as the library finds it."""
        try:
            payload = self.jwt_issuer.verify_token(
                refresh_token, expected_token_use="refresh"
            )
        except Exception:
            # The library rejects it with invalid_grant right after.
            return None
        mapping = await self._jti_mapping_store.get(key=payload["jti"])
        return mapping.upstream_token_id if mapping else None

    def _create_upstream_oauth_client(self) -> AsyncOAuth2Client:
        default = super()._create_upstream_oauth_client()
        client = AsyncOAuth2Client(
            client_id=default.client_id,
            client_secret=default.client_secret,
            token_endpoint_auth_method=default.token_endpoint_auth_method,
            timeout=UPSTREAM_TIMEOUT_SECONDS,
        )
        # The client takes no hook option; _client is its httpx2 client.
        client._client.event_hooks = {"response": [log_token_error_response]}
        return client


def build_auth(settings: HostedSettings, client_storage: AsyncKeyValue) -> OAuthProxy:
    upstream = settings.upstream_url
    return PdfcoOAuthProxy(
        upstream_authorization_endpoint=f"{upstream}/oauth/authorize",
        upstream_token_endpoint=f"{upstream}/oauth/token",
        upstream_client_id=settings.upstream_client_id,
        upstream_client_secret=settings.upstream_client_secret,
        token_verifier=UserinfoVerifier(upstream),
        base_url=settings.base_url,
        allowed_client_redirect_uris=ALLOWED_CLIENT_REDIRECT_URIS,
        client_storage=client_storage,
        jwt_signing_key=settings.jwt_signing_key,
        fastmcp_access_token_expiry_seconds=ACCESS_TOKEN_SECONDS,
        fallback_refresh_token_expiry_seconds=REFRESH_TOKEN_SECONDS,
        # Refresh upstream only after expiry; Claude refreshes ahead of expiry
        # itself and a second refresher would race it for the rotating token.
        token_expiry_threshold_seconds=0,
    )


def build_hosted_server(
    auth: OAuthProxy,
    storage: Storage | None = None,
    activation: Activation = Activation(),
    openai_apps_challenge: str | None = None,
    result_links: ResultLinks | None = None,
) -> FastMCP:
    lifespan = None
    if storage is not None:

        @asynccontextmanager
        async def lifespan(_server):
            # Fails startup when the table is missing or not readable, so a
            # bad deployment never serves a request.
            await storage.backend.setup()
            reporter = None
            if storage.counts_dcr_records:
                from pdfco.mcp.hosted.dcr_metric import report_hourly, report_once

                # The first count is part of startup, so every task reports
                # at least once however briefly it runs; a failure only logs.
                await report_once(storage.backend)
                reporter = asyncio.create_task(report_hourly(storage.backend))
            try:
                yield {}
            finally:
                if reporter is not None:
                    reporter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await reporter
                await storage.backend.close()

    hosted = FastMCP(
        HOSTED_NAME,
        auth=auth,
        lifespan=lifespan,
        icons=HOSTED_ICONS,
        website_url=HOSTED_WEBSITE,
    )
    hosted.mount(local_mcp)
    hosted.add_transform(HideArguments())
    hosted.add_transform(Visibility(False, names=HOSTED_EXCLUDED_TOOLS))
    # The tool enforces these bounds in a hosted session; the schema shows them.
    hosted.add_transform(
        ToolTransform(
            {
                "wait_job_completion": ToolTransformConfig(
                    arguments={
                        "interval": ArgTransformConfig(
                            default=HOSTED_MIN_INTERVAL_SECONDS
                        ),
                        "timeout": ArgTransformConfig(
                            default=HOSTED_MAX_TIMEOUT_SECONDS
                        ),
                    }
                )
            }
        )
    )
    # Added first, so it is outermost and also logs calls the activation refuses.
    hosted.add_middleware(ToolCallLogMiddleware())
    hosted.add_middleware(ActivationMiddleware(activation))
    if result_links is not None:
        hosted.add_middleware(ResultLinkMiddleware(result_links))
        hosted.custom_route(
            f"{LINK_PATH}/{{link}}", methods=["GET"], include_in_schema=False
        )(result_links.redirect)
    logger.info("Hosted server is %s", activation.describe())

    @hosted.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    if openai_apps_challenge:
        # OpenAI's plugin portal verifies the domain by fetching this path and
        # expects the token alone, as plain text.
        @hosted.custom_route(
            OPENAI_APPS_CHALLENGE_PATH, methods=["GET"], include_in_schema=False
        )
        async def openai_apps_challenge_token(_: Request) -> PlainTextResponse:
            return PlainTextResponse(openai_apps_challenge)

    return hosted


def build_http_app(hosted: FastMCP):
    # Passed to http_app, the middleware sits inside the authentication
    # middleware, so it sees the 401 the /mcp route produces and the errors
    # the OAuth routes raise.
    app = hosted.http_app(
        path=MCP_PATH,
        stateless_http=True,
        middleware=[Middleware(BackendUnavailableMiddleware)],
    )
    # Added after the app is built, so they wrap everything else. The assertion
    # marker sits innermost of these, next to the token route it informs. The request
    # log goes on last, so it is outermost: it logs every response and sets the
    # request id the token refusal line carries.
    app.add_middleware(TokenAssertionMiddleware)
    app.add_middleware(TokenRefusalLogMiddleware)
    app.add_middleware(RequestLogMiddleware)
    return app


def build_hosted_app(settings: HostedSettings):
    storage = build_storage(settings)
    logger.info("PDF.co API: %s", settings.api_url)
    activation = Activation.parse(settings.allowed_users)
    return build_http_app(
        build_hosted_server(
            build_auth(settings, storage.store),
            storage,
            activation,
            openai_apps_challenge=settings.openai_apps_challenge,
            result_links=ResultLinks(
                settings.base_url,
                settings.jwt_signing_key,
                settings.result_link_buckets or DEFAULT_BUCKETS,
            ),
        )
    )
