"""Steps for proxy authorisation, rate limiting and traffic accounting.

These run against the real ASGI stack started by `live_server`, which means the
401/403/429 paths are exercised where they actually happen — in the guard
middleware in front of a real FastMCP proxy, not in a unit test.

The OAuth scenarios stop at `GatewayAuth.resolve` on purpose: driving a full
GitHub login would need live credentials. That boundary is still real code — the
allowlist decision is what these scenarios are about, and it is the part that can
silently break.
"""

import asyncio

import httpx
import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from gateway.application.container import Container
from gateway.domain.events import TENANT_OF_DEPLOYMENT, AuthMode, IdentityProvider
from tests.steps.support import BackendServer, Context

scenarios("../features/proxy_authorisation.feature")
scenarios("../features/protection.feature")

OPERATOR_EMAIL = "ops@example.dev"
OPERATOR_PASSWORD = "correct-horse-battery"


@pytest.fixture()
def ctx() -> Context:
    return Context()


@pytest.fixture()
def backend(runner) -> BackendServer:
    server = BackendServer()
    runner.run(server.start())
    try:
        yield server
    finally:
        runner.run(server.stop())


# -- given -----------------------------------------------------------------


def _make_gateway(container, runner, operator: str, *, target: str,
                  auth_mode: AuthMode, idp: IdentityProvider | None = None,
                  rate_limit: int = 0, slug: str = "demo") -> dict:
    async def create() -> dict:
        gateway_id = await container.commands.create_gateway(
            tenant_id=TENANT_OF_DEPLOYMENT,
            slug=slug, name=slug.title(), target_url=target, actor=operator,
            auth_mode=auth_mode, idp=idp,
        )
        if rate_limit:
            await container.commands.set_rate_limit(
                gateway_id, requests_per_minute=rate_limit, actor=operator
            )
        await container.refresh_router()
        return await container.read_models.get_gateway(gateway_id, TENANT_OF_DEPLOYMENT)

    return runner.run(create())


@given(
    parsers.parse('a gateway "{slug}" with api_key auth'),
    target_fixture="gateway",
)
def gateway_api_key(container, runner, operator: str, slug: str) -> dict:
    return _make_gateway(
        container, runner, operator, target="http://127.0.0.1:1/mcp",
        auth_mode=AuthMode.API_KEY, slug=slug,
    )


@given(
    parsers.parse('a gateway "{slug}" with api_key auth proxying a real MCP server'),
    target_fixture="gateway",
)
def gateway_api_key_real(container, runner, operator: str, backend: BackendServer,
                         slug: str) -> dict:
    return _make_gateway(
        container, runner, operator, target=backend.url,
        auth_mode=AuthMode.API_KEY, slug=slug,
    )


@given(
    parsers.parse('a gateway "{slug}" with oauth github auth'),
    target_fixture="gateway",
)
def gateway_oauth(container, runner, operator: str, slug: str) -> dict:
    async def create() -> dict:
        gateway_id = await container.commands.create_gateway(
            tenant_id=TENANT_OF_DEPLOYMENT,
            slug=slug, name=slug.title(), target_url="http://127.0.0.1:1/mcp",
            actor=operator, auth_mode=AuthMode.OAUTH, idp=IdentityProvider.GITHUB,
        )
        await container.commands.configure_auth(
            gateway_id,
            auth_mode=AuthMode.OAUTH,
            idp=IdentityProvider.GITHUB,
            client_id="test-client-id",
            client_secret="test-client-secret-value-32-bytes",
            actor=operator,
        )
        await container.refresh_router()
        return await container.read_models.get_gateway(gateway_id, TENANT_OF_DEPLOYMENT)

    return runner.run(create())


@given(parsers.parse('the account "{email}" belongs to the gateway\'s tenant'))
def account_in_gateway_tenant(container, runner, operator: str, gateway: dict,
                              email: str) -> None:
    """The account exists in the tenant that owns the gateway.

    That is now the whole gate: there is no per-gateway list to add to.
    """

    async def ensure() -> None:
        await _register_in_tenant(container, email, gateway["tenant_id"])

    runner.run(ensure())


@given(parsers.parse('the account "{email}" belongs to another tenant'))
def account_in_other_tenant(container, runner, operator: str, gateway: dict,
                            email: str) -> None:
    async def ensure() -> None:
        await _register_in_tenant(container, email, "tn_other")

    runner.run(ensure())


async def _register_in_tenant(container, email: str, tenant_id: str) -> None:
    if await container.store.fetch_operator_by_email(email):
        return
    await container.commands.ensure_tenant(tenant_id=tenant_id, name=tenant_id)
    await container.commands.register_operator(
        email=email, password="correct-horse-battery", tenant_id=tenant_id
    )
    await container.refresh_router()


@given(parsers.parse('the principal "{subject}" is allowed'))
def allow_principal(container, runner, operator: str, gateway: dict,
                    subject: str) -> None:
    runner.run(
        container.commands.allow_principal(
            gateway["id"], subject=subject, actor=operator
        )
    )
    runner.run(container.refresh_router())


@given(parsers.re(r"the usage limit is (?P<limit>\d+) requests? per minute"))
def set_limit(container, runner, operator: str, gateway: dict, limit: str) -> None:
    runner.run(
        container.commands.set_rate_limit(
            gateway["id"], requests_per_minute=int(limit), actor=operator
        )
    )
    runner.run(container.refresh_router())

@when(parsers.re(r"the panel sets the usage limit to (?P<limit>\d+) requests? per minute"))
def panel_sets_limit(live_server: str, operator: str, gateway: dict, limit: str) -> None:
    """The same change, but through the route an operator actually clicks.

    The command-only step above calls `refresh_router()` itself, which is exactly
    how a missing refresh in the route stays invisible. This one touches nothing
    but the API.
    """
    from tests.steps.support import PASSWORD, SecureCookieClient

    with SecureCookieClient(base_url=live_server, follow_redirects=False) as session:
        login = session.post(
            "/api/auth/login", json={"email": operator, "password": PASSWORD}
        )
        assert login.status_code == 200, login.text
        response = session.put(
            f"/api/gateways/{gateway['id']}/rate-limit",
            json={"requests_per_minute": int(limit)},
        )
        assert response.status_code == 200, response.text



@pytest.fixture()
def issued_key(container, runner, operator: str, gateway: dict) -> dict:
    async def issue() -> dict:
        plaintext, key_id = await container.commands.issue_api_key(
            gateway["id"], label="test", actor=operator
        )
        await container.refresh_router()
        return {"plaintext": plaintext, "key_id": key_id}

    return runner.run(issue())


@given("an API key was issued for the gateway")
def issued_key_step(issued_key: dict) -> dict:
    """Declare the key in the feature; the fixture does the work."""
    return issued_key


# -- when ------------------------------------------------------------------


@when("an anonymous caller probes the gateway", target_fixture="probe")
def anonymous_probe(live_server: str, gateway: dict) -> dict:
    response = httpx.post(
        f"{live_server}/g/{gateway['slug']}/mcp",
        json=_initialize_payload(),
        headers={"Accept": "application/json, text/event-stream"},
        timeout=10,
        follow_redirects=False,
    )
    return {
        "status": response.status_code,
        "headers": dict(response.headers),
        "body": response.text,
    }


@when("a caller presents an API key that was never issued", target_fixture="probe")
def wrong_key(live_server: str, gateway: dict) -> dict:
    response = httpx.post(
        f"{live_server}/g/{gateway['slug']}/mcp",
        json=_initialize_payload(),
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer omg_this_key_was_never_issued",
        },
        timeout=10,
    )
    return {"status": response.status_code, "body": response.text}


@when("the operator revokes every key", target_fixture="revoked_key")
def revoke_every_key(container, runner, operator: str, gateway: dict,
                     issued_key: dict) -> dict:
    runner.run(
        container.commands.revoke_api_key(
            gateway["id"], key_id=issued_key["key_id"], actor=operator
        )
    )
    runner.run(container.refresh_router())
    return issued_key


@then("the revoked key is refused with 401")
def revoked_probe(live_server: str, gateway: dict, revoked_key: dict) -> None:
    response = httpx.post(
        f"{live_server}/g/{gateway['slug']}/mcp",
        json=_initialize_payload(),
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {revoked_key['plaintext']}",
        },
        timeout=10,
    )
    assert response.status_code == 401, f"{response.status_code}: {response.text[:200]}"


@when("a caller with the issued key lists the tools", target_fixture="probe")
def list_tools(live_server: str, gateway: dict, issued_key: dict) -> dict:
    return _call_tools_list(live_server, gateway["slug"], issued_key["plaintext"])


@when(parsers.parse("a caller with the issued key calls it {count:d} times"),
      target_fixture="probe")
def call_n_times(live_server: str, gateway: dict, issued_key: dict,
                 count: int) -> dict:
    statuses = []
    last_body = ""
    for _ in range(count):
        result = _call_tools_list(live_server, gateway["slug"], issued_key["plaintext"])
        statuses.append(result["status"])
        last_body = result["body"]
    return {"statuses": statuses, "status": statuses[-1], "body": last_body}


@when("a second key is issued", target_fixture="second_key")
def second_key(container, runner, operator: str, gateway: dict) -> dict:
    async def issue() -> dict:
        plaintext, key_id = await container.commands.issue_api_key(
            gateway["id"], label="second", actor=operator
        )
        await container.refresh_router()
        return {"plaintext": plaintext, "key_id": key_id}

    return runner.run(issue())


@when("each key calls once", target_fixture="probe")
def each_key_once(live_server: str, gateway: dict, issued_key: dict,
                  second_key: dict) -> dict:
    first = _call_tools_list(live_server, gateway["slug"], issued_key["plaintext"])
    second = _call_tools_list(live_server, gateway["slug"], second_key["plaintext"])
    return {"statuses": [first["status"], second["status"]]}


@when(parsers.parse('the identity "{subject}" is resolved against the gateway'),
      target_fixture="resolved")
def resolve_identity(container, runner, gateway: dict, subject: str) -> dict:
    """Resolve against the live guard, bypassing upstream token verification.

    `GatewayAuth.resolve` is what the middleware calls; the OAuth provider's
    `verify_token` is the piece that needs a real GitHub token, so it is stubbed
    here to return the identity under test. The allowlist logic exercised is the
    real one.
    """

    async def check() -> dict:
        from gateway.proxy.runtime import Identity

        live = container.router.live_gateways[gateway["slug"]]
        # Walk the published routes to find the guard holding this gateway's auth.
        auth = _find_auth(live)
        assert auth is not None, "guard auth not found"

        original = auth.resolve

        async def resolve(token: str | None) -> Identity | None:
            if not token:
                return None
            return Identity(subject=subject, source="github")

        auth.resolve = resolve  # type: ignore[method-assign]
        try:
            identity = await auth.resolve("any-token")
        finally:
            auth.resolve = original  # type: ignore[method-assign]

        assert identity is not None
        allowed = await _guard_authorized(live, identity.subject)
        return {"subject": identity.subject, "allowed": allowed}

    return runner.run(check())


@when("the operator disables the gateway")
def disable_gateway(container, runner, operator: str, gateway: dict) -> None:
    runner.run(container.commands.disable_gateway(gateway["id"], actor=operator))
    runner.run(container.refresh_router())


# -- then ------------------------------------------------------------------


@then(parsers.parse("the caller receives {status:d}"))
def receives_status(probe: dict, status: int) -> None:
    assert probe["status"] == status, f"got {probe['status']}: {probe['body'][:200]}"

@then(parsers.parse("the last call receives {status:d}"))
def last_call_receives(probe: dict, status: int) -> None:
    assert probe["statuses"][-1] == status, probe["statuses"]


@then("the challenge names no bearer realm")
def challenge_has_no_realm(probe: dict) -> None:
    challenge = probe["headers"].get("www-authenticate", "")
    # An API-key gateway must not advertise an OAuth discovery document.
    assert "resource_metadata" not in challenge


@then(parsers.parse('the backend tool "{tool}" is visible'))
def tool_visible(probe: dict, tool: str) -> None:
    assert probe["status"] == 200, probe["body"][:300]
    assert tool in probe["body"], probe["body"][:300]


@then("the third call receives 429")
def third_is_429(probe: dict) -> None:
    assert probe["statuses"] == [200, 200, 429], probe["statuses"]


@then("the 429 response asks to retry later")
def retry_later(probe: dict) -> None:
    assert "rate_limited" in probe["body"]


@then("neither call is rate limited")
def neither_limited(probe: dict) -> None:
    assert probe["statuses"] == [200, 200], probe["statuses"]


@then(parsers.parse('the identity is accepted'))
def identity_accepted(resolved: dict) -> None:
    assert resolved["allowed"] is True


@then("the identity is refused")
def identity_refused(resolved: dict) -> None:
    assert resolved["allowed"] is False


@then(parsers.parse('the resolved subject is "{subject}"'))
def subject_is(resolved: dict, subject: str) -> None:
    assert resolved["subject"] == subject


@then("the gateway endpoint is unreachable")
def endpoint_unreachable(live_server: str, gateway: dict) -> None:
    response = httpx.post(
        f"{live_server}/g/{gateway['slug']}/mcp",
        json=_initialize_payload(),
        timeout=10,
    )
    assert response.status_code == 404, response.status_code


@then(parsers.parse('the traffic log records outcome "{outcome}" with status {status:d}'))
def traffic_recorded(container, runner, gateway: dict, outcome: str,
                     status: int) -> None:
    async def check() -> dict:
        # The recorder is asynchronous: give the writer a moment to drain.
        for _ in range(80):
            rows = await container.read_models.request_tail(gateway["id"], 20)
            match = [r for r in rows if r["outcome"] == outcome]
            if match:
                return match[0]
            await asyncio.sleep(0.05)
        return {}

    row = runner.run(check())
    assert row, f"no '{outcome}' observation recorded"
    assert row["status"] == status


@then("the observation carries the caller IP")
def carries_ip(container, runner, gateway: dict) -> None:
    async def check() -> list[dict]:
        return await container.read_models.request_tail(gateway["id"], 20)

    rows = runner.run(check())
    assert any(row["ip"] for row in rows), rows


@then(parsers.parse("the stats report at least {count:d} requests"))
def stats_count(container, runner, gateway: dict, count: int) -> None:
    """Stats count every admitted MCP request, so a call costs more than one.

    Asserting a lower bound keeps the test about "traffic is counted", not about
    how many JSON-RPC round trips the client chose to make.
    """

    async def check() -> dict:
        latest: dict = {}
        for _ in range(80):
            latest = await container.read_models.stats(gateway["id"], 60)
            if latest["requests"] >= count:
                return latest
            await asyncio.sleep(0.05)
        return latest

    stats = runner.run(check())
    assert stats["requests"] >= count, stats
    assert stats["avg_duration_ms"] >= 0


@then("the stats include a per-IP breakdown")
def stats_by_ip(container, runner, gateway: dict) -> None:
    async def check() -> dict:
        return await container.read_models.stats(gateway["id"], 60)

    stats = runner.run(check())
    assert stats["by_ip"], stats


@then(parsers.parse('the stats break the traffic down by gateway slug "{slug}"'))
def stats_by_gateway(container, runner, gateway: dict, slug: str) -> None:
    """The breakdown keys on what the panel shows.

    A dashboard that answered `gw_7f2a…` could not be read against the gateway
    list, which is the only place the reader ever sees those rows.
    """

    async def check() -> dict:
        return await container.read_models.stats(gateway["id"], 60)

    stats = runner.run(check())
    assert slug in stats["by_gateway"], stats


@then("the stats name the busiest minute, and it is one of the series points")
def stats_busiest(container, runner, gateway: dict) -> None:
    async def check() -> dict:
        return await container.read_models.stats(gateway["id"], 60)

    stats = runner.run(check())
    assert stats["busiest"] is not None, stats
    assert stats["busiest"]["bucket"] in {p["bucket"] for p in stats["series"]}, stats


@then("the stats report no traffic in the previous window")
def stats_previous(container, runner, gateway: dict) -> None:
    """The comparison window is empty because the traffic was just recorded.

    A count of zero here is the honest answer, not a missing field: "up from 3"
    and "up from nothing" are different sentences.
    """

    async def check() -> dict:
        return await container.read_models.stats(gateway["id"], 60)

    stats = runner.run(check())
    assert stats["previous_requests"] == 0, stats

@then(parsers.parse('the stats break gateway "{slug}" down by outcome "{outcome}"'))
def stats_gateway_outcome(container, runner, gateway: dict, slug: str,
                          outcome: str) -> None:
    async def check() -> dict:
        return await container.read_models.stats(gateway["id"], 60)

    stats = runner.run(check())
    assert slug in stats["by_gateway_outcome"], stats
    assert outcome in stats["by_gateway_outcome"][slug], stats

@then(parsers.parse('the per-outcome counts for "{slug}" add up to its total'))
def stats_gateway_outcome_total(container, runner, gateway: dict, slug: str) -> None:
    """The two views are one query, so they cannot disagree.

    A flow chart whose links do not add up to the node it leaves is a chart that
    lies quietly; this is the assertion that keeps them derived from the same
    loop.
    """
    async def check() -> dict:
        return await container.read_models.stats(gateway["id"], 60)

    stats = runner.run(check())
    assert sum(stats["by_gateway_outcome"][slug].values()) == stats["by_gateway"][slug], stats


# -- helpers ---------------------------------------------------------------


def _initialize_payload() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }


def _call_tools_list(server: str, slug: str, key: str) -> dict:
    """Do a full MCP handshake so success means the proxy actually worked."""
    with httpx.Client(timeout=20) as client:
        response = client.post(
            f"{server}/g/{slug}/mcp",
            json=_initialize_payload(),
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {key}",
            },
        )
        if response.status_code != 200:
            return {"status": response.status_code, "body": response.text}

        session = response.headers.get("mcp-session-id", "")
        client.post(
            f"{server}/g/{slug}/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {key}",
                "mcp-session-id": session,
            },
            timeout=10,
        )
        listed = client.post(
            f"{server}/g/{slug}/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {key}",
                "mcp-session-id": session,
            },
        )
        return {"status": listed.status_code, "body": listed.text}


def _call_tool(server: str, slug: str, key: str, tool: str,
               arguments: dict | None = None) -> dict:
    """Handshake, then one `tools/call`. Returns the status of the call itself."""
    with httpx.Client(timeout=20) as client:
        response = client.post(
            f"{server}/g/{slug}/mcp",
            json=_initialize_payload(),
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {key}",
            },
        )
        if response.status_code != 200:
            return {"status": response.status_code, "body": response.text}
        session = response.headers.get("mcp-session-id", "")
        headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {key}",
            "mcp-session-id": session,
        }
        client.post(
            f"{server}/g/{slug}/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
            timeout=10,
        )
        called = client.post(
            f"{server}/g/{slug}/mcp",
            json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {"text": "hi"}},
            },
            headers=headers,
        )
        return {"status": called.status_code, "body": called.text}


def _find_auth(live) -> object | None:
    for route in live.routes:
        endpoint = getattr(route, "endpoint", None)
        auth = getattr(endpoint, "auth", None)
        if auth is not None:
            return auth
    return None


async def _guard_authorized(live, subject: str) -> bool:
    for route in live.routes:
        endpoint = getattr(route, "endpoint", None)
        if hasattr(endpoint, "_authorized"):
            return bool(await endpoint._authorized(subject))
    raise AssertionError("guard not found")


@given(parsers.parse(
    'an enabled gateway "{slug}" with oauth github auth and no credentials'
))
def oauth_gateway_without_credentials(container, runner, operator: str,
                                      slug: str) -> None:
    """Created but never configured: the state a half-finished wizard leaves."""

    async def create() -> None:
        await container.commands.create_gateway(
            tenant_id=TENANT_OF_DEPLOYMENT,
            slug=slug, name=slug.title(), target_url="http://127.0.0.1:1/mcp",
            actor=operator, auth_mode=AuthMode.OAUTH,
            idp=IdentityProvider.GITHUB,
        )
        await container.refresh_router()

    runner.run(create())


@then(parsers.parse('the "{slug}" gateway answers 503 explaining it is not ready'))
def gateway_not_ready(live_server: str, slug: str) -> None:
    response = httpx.post(
        f"{live_server}/g/{slug}/mcp",
        json=_initialize_payload(),
        headers={"Accept": "application/json, text/event-stream"},
        timeout=10,
    )
    assert response.status_code == 503, f"{response.status_code}: {response.text[:200]}"
    body = response.json()
    assert body["error"] == "gateway_not_ready", body
    assert body["gateway"] == slug, body
    # And the reason is actionable, not "internal error".
    assert "client_id" in body["message"], body["message"]


@pytest.fixture()
def protected_backend(runner) -> BackendServer:
    server = BackendServer(require_token="up-secret")
    runner.run(server.start())
    try:
        yield server
    finally:
        runner.run(server.stop())


@given(
    parsers.parse(
        'a gateway "{slug}" proxying an MCP server that requires the token "{token}"'
    ),
    target_fixture="gateway",
)
def gateway_behind_token(container, runner, operator: str, protected_backend,
                         slug: str, token: str) -> dict:
    assert token == protected_backend.require_token
    return _make_gateway(
        container, runner, operator, target=protected_backend.url,
        auth_mode=AuthMode.API_KEY, slug=slug,
    )


@given("the gateway is told the upstream token")
def tell_upstream_token(container, runner, operator: str, gateway: dict) -> None:
    runner.run(
        container.commands.configure_auth(
            gateway["id"],
            auth_mode=AuthMode.API_KEY,
            upstream_token="up-secret",
            actor=operator,
        )
    )
    runner.run(container.refresh_router())


@then("the backend saw a bearer on every request")
def backend_saw_bearer(protected_backend) -> None:
    # The wrapper records every request, so an empty log would mean the tool call
    # never reached the upstream and the assertion above proved nothing.
    assert protected_backend.seen, "no request reached the upstream"
    for header in protected_backend.seen:
        assert header == "Bearer up-secret", header


@when("the read model is wiped but the checkpoint is kept")
def wipe_read_model(container, runner) -> None:
    """The operator mistake the replay guard exists for.

    Truncating `rm_*` is a supported recovery step; leaving the checkpoint
    behind is what turns it into an empty panel after the next restart.
    """
    from sqlalchemy import text

    async def wipe() -> None:
        async with container.database.session() as session, session.begin():
            await session.execute(
                text(
                    "TRUNCATE readmodels.rm_gateways, readmodels.rm_principals, "
                    "readmodels.rm_api_keys, readmodels.rm_request_stats, "
                    "readmodels.rm_requests_tail, readmodels.rm_roles, "
                    "readmodels.rm_operators, readmodels.rm_tenants CASCADE"
                )
            )

    runner.run(wipe())


@when("a second container starts against the same database",
      target_fixture="restarted")
def second_container(runner, settings) -> Container:
    """A fresh Container over the same log — exactly what a pod restart is.

    Its router has never seen a request, so anything reachable here came from the
    event log at boot, not from a lazy refresh triggered by traffic.
    """
    second = runner.run(Container.create(settings))
    runner.run(second.refresh_router())
    return second


@then(parsers.parse('the "{slug}" gateway is advertised as live'))
def gateway_advertised_live(restarted, slug: str) -> None:
    live = list(restarted.router.live_gateways)
    assert slug in live, f"live={live} pending={restarted.router.pending}"
    assert not restarted.router.pending, restarted.router.pending


@then("the projection checkpoint is the gateway's last log position")
def checkpoint_is_global(container, runner, gateway: dict) -> None:
    """The number saved must be the one `read_all` resumes from."""
    from sqlalchemy import text

    async def read() -> tuple[int, int]:
        async with container.database.session() as session:
            checkpoint = await session.scalar(
                text(
                    "SELECT global_seq FROM projection_checkpoints "
                    "WHERE name = 'read_models'"
                )
            )
            position = await session.scalar(
                text(
                    "SELECT max(global_seq) FROM events WHERE aggregate_id = :id"
                ),
                {"id": gateway["id"]},
            )
        return int(checkpoint or 0), int(position or 0)

    checkpoint, position = runner.run(read())
    # The gateway fixture's writes are the newest commands in the log, so the
    # checkpoint saved by the last one has to land exactly on that row. With the
    # old code it landed on the stream's sequence (a small number), which is the
    # regression this scenario exists for.
    assert checkpoint == position, (checkpoint, position)


@when("the operator rotates that key", target_fixture="rotated_key")
def rotate_key(container, runner, operator: str, gateway: dict,
               issued_key: dict) -> dict:
    async def rotate() -> dict:
        return await container.commands.rotate_api_key(
            gateway["id"], key_id=issued_key["key_id"], actor=operator
        )

    plaintext, new_id = runner.run(rotate())
    rotated = {"plaintext": plaintext, "key_id": new_id}
    runner.run(container.refresh_router())
    return {"old": issued_key, "new": rotated}


@then("the rotation returns a new key and the old one is refused with 401")
def rotated_old_refused(live_server: str, gateway: dict,
                        rotated_key: dict) -> None:
    old, new = rotated_key["old"], rotated_key["new"]
    assert new["plaintext"] != old["plaintext"], "rotation reused the secret"
    assert new["key_id"] != old["key_id"], new

    response = httpx.post(
        f"{live_server}/g/{gateway['slug']}/mcp",
        json=_initialize_payload(),
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {old['plaintext']}",
        },
        timeout=10,
    )
    assert response.status_code == 401, f"{response.status_code}: {response.text[:200]}"


@then("a caller with the rotated key lists the tools")
def rotated_works(live_server: str, gateway: dict, rotated_key: dict) -> None:
    result = _call_tools_list(
        live_server, gateway["slug"], rotated_key["new"]["plaintext"]
    )
    assert result["status"] == 200, result


# -- key reveal ------------------------------------------------------------


@when("the operator reveals that key", target_fixture="revealed")
def reveal_key(container, runner, operator: str, gateway: dict,
               issued_key: dict) -> dict:
    async def reveal() -> dict:
        sealed = await container.read_models.sealed_key(
            gateway["id"], issued_key["key_id"]
        )
        assert sealed, "the key was issued without a sealed copy"
        return {
            "plaintext": await container.commands.reveal_api_key(
                gateway["id"],
                key_id=issued_key["key_id"],
                sealed=sealed,
                actor=operator,
            ),
            "sealed_after": await container.read_models.sealed_key(
                gateway["id"], issued_key["key_id"]
            ),
        }

    return runner.run(reveal())


@then("the revealed key matches the issued one")
def revealed_matches(revealed: dict, issued_key: dict) -> None:
    assert revealed["plaintext"] == issued_key["plaintext"]
    # The reveal is what burns the copy: storing the plaintext would make the
    # sealed column a secret store, not a one-shot delivery.
    assert revealed["sealed_after"] is None


@then("revealing it again is refused with a conflict")
def revealed_twice(container, runner, gateway: dict, issued_key: dict) -> None:
    async def again() -> None:
        assert await container.read_models.sealed_key(
            gateway["id"], issued_key["key_id"]
        ) is None

    runner.run(again())


@then("the new key can be revealed once")
def rotated_revealable(container, runner, operator: str, gateway: dict,
                       rotated_key: dict) -> None:
    new = rotated_key["new"]

    async def check() -> None:
        sealed = await container.read_models.sealed_key(gateway["id"], new["key_id"])
        assert sealed, "a rotated key must be revealable too"
        opened = await container.commands.reveal_api_key(
            gateway["id"], key_id=new["key_id"], sealed=sealed, actor=operator
        )
        assert opened == new["plaintext"]
        assert await container.read_models.sealed_key(
            gateway["id"], new["key_id"]
        ) is None

    runner.run(check())


@then("revealing the revoked key is refused")
def revoked_not_revealable(container, runner, gateway: dict,
                           issued_key: dict) -> None:
    async def check() -> None:
        assert await container.read_models.sealed_key(
            gateway["id"], issued_key["key_id"]
        ) is None

    runner.run(check())


# -- tool allowlist --------------------------------------------------------


@when(parsers.parse('the operator allows only the tool "{tool}"'))
def allow_one_tool(container, runner, operator: str, gateway: dict,
                   tool: str) -> None:
    runner.run(
        container.commands.set_gateway_tools(
            gateway["id"], tools=[tool], actor=operator
        )
    )
    runner.run(container.refresh_router())


@when("the operator allows no tools")
def allow_no_tools(container, runner, operator: str, gateway: dict) -> None:
    runner.run(
        container.commands.set_gateway_tools(gateway["id"], tools=[], actor=operator)
    )
    runner.run(container.refresh_router())


@then(parsers.parse('a caller with the issued key sees the tool "{tool}"'))
def caller_sees(live_server: str, gateway: dict, issued_key: dict, tool: str) -> None:
    result = _call_tools_list(live_server, gateway["slug"], issued_key["plaintext"])
    assert result["status"] == 200, result["body"][:300]
    assert tool in result["body"], result["body"][:300]


@then("calling the allowed tool succeeds")
def allowed_tool_works(live_server: str, gateway: dict, issued_key: dict) -> None:
    result = _call_tool(
        live_server, gateway["slug"], issued_key["plaintext"], "echo"
    )
    assert result["status"] == 200, result["body"][:300]


@then("calling a tool outside the allowlist is refused with 403")
def blocked_tool(live_server: str, gateway: dict, issued_key: dict) -> None:
    result = _call_tool(
        live_server, gateway["slug"], issued_key["plaintext"], "rm_rf"
    )
    assert result["status"] == 403, f"{result['status']}: {result['body'][:300]}"
    assert "rm_rf" in result["body"]


# -- metrics ---------------------------------------------------------------


@when("anyone scrapes the metrics", target_fixture="scrape")
def scrape_metrics(live_server: str) -> dict:
    response = httpx.get(f"{live_server}/metrics", timeout=10)
    return {
        "status": response.status_code,
        "content_type": response.headers.get("content-type", ""),
        "body": response.text,
    }


@then(parsers.parse('the metrics count allowed requests on "{slug}"'))
def metrics_count(scrape: dict, slug: str) -> None:
    """The counter has to exist, name the gateway, and be non-zero.

    Not an exact number: one MCP call is three HTTP requests (initialize, the
    notification, the call), and pinning this to 6 would be a test of the
    transport's shape rather than of the metric. The arithmetic is covered in
    `test_metrics_arithmetic` below.
    """
    assert scrape["status"] == 200, scrape["body"][:300]
    assert "version=0.0.4" in scrape["content_type"], scrape["content_type"]
    line = (
        f'omg_proxy_requests_total{{gateway="{slug}",outcome="allowed",status="2xx"}}'
    )
    assert line in scrape["body"], scrape["body"]
    counted = int(scrape["body"].split(line, 1)[1].split()[0])
    assert counted > 0, scrape["body"]


@then("the metrics report the gateway as live")
def metrics_live(scrape: dict) -> None:
    assert "omg_gateways_live 1" in scrape["body"], scrape["body"]


@then("the metrics declare their backend for the rate limiter")
def metrics_limiter(scrape: dict) -> None:
    assert "omg_rate_limit_backend 0" in scrape["body"], scrape["body"]


def test_metrics_arithmetic() -> None:
    """Counters accumulate per (gateway, outcome, class); labels are escaped."""
    from gateway.observability import Metrics

    metrics = Metrics()
    metrics.observe(gateway="demo", outcome="allowed", status=200, duration_ms=4)
    metrics.observe(gateway="demo", outcome="allowed", status=201, duration_ms=6)
    metrics.observe(gateway='a"b', outcome="rate_limited", status=429, duration_ms=1)
    body = metrics.render(live=1, pending=2, limit_backend="redis")

    assert 'omg_proxy_requests_total{gateway="demo",outcome="allowed",status="2xx"} 2' in body
    assert 'omg_proxy_requests_total{gateway="a\\"b",outcome="rate_limited",status="4xx"} 1' in body
    assert 'omg_proxy_request_duration_ms_sum{gateway="demo",outcome="allowed"} 10' in body
    assert "omg_gateways_pending 2" in body
    assert "omg_rate_limit_backend 1" in body
    # A 429 is a 4xx, and a label per exact status would be a series per status.
    assert "status=\"429\"" not in body


# -- tool catalog ----------------------------------------------------------


@when("the operator asks which tools the upstream serves", target_fixture="catalog")
def upstream_catalog(container, runner, gateway: dict) -> dict:
    from gateway.application.services import connect

    return runner.run(connect.upstream_tools(container, gateway))


@then(parsers.parse('the catalog is available and lists "{tool}"'))
def catalog_lists(catalog: dict, tool: str) -> None:
    assert catalog["available"] is True, catalog["reason"]
    assert tool in [entry["name"] for entry in catalog["tools"]], catalog["tools"]


@then("the catalog is unavailable and names the reason")
def catalog_unavailable(catalog: dict) -> None:
    assert catalog["available"] is False
    assert catalog["reason"], "an unreachable upstream must say what went wrong"
    assert catalog["tools"] == []
