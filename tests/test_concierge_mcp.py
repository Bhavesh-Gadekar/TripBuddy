import sys
import os
import datetime
import json
import uuid
import socket
import asyncio
import threading
import time
from unittest.mock import MagicMock, patch
import pytest
from fastapi.testclient import TestClient
import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.requests import Request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "packages", "tripbuddy_core")))
sys.path.insert(0, "/packages/tripbuddy_core")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "services", "api")))
sys.path.insert(0, "/app")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "services", "mcp_server")))
sys.path.insert(0, "/services/mcp_server")

from fastmcp import Client
from tripbuddy_core.db import SessionLocal
from tripbuddy_core.models import ConciergeSession, ConciergeToolCall, Booking, User, Message
from tripbuddy_core.auth import create_access_token
from tripbuddy_core.config import settings
from app.main import app

client = TestClient(app)


@pytest.fixture(scope="session", autouse=True)
def ensure_mcp_server():
    """Ensure MCP server is running on a reachable port for tests."""
    import socket
    import subprocess
    from urllib.parse import urlparse

    parsed = urlparse(settings.MCP_SERVER_URL)
    health_url = f"{parsed.scheme}://{parsed.netloc}/health"
    try:
        r = httpx.get(health_url, timeout=2.0)
        if r.status_code == 200:
            yield
            return
    except Exception:
        pass

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    is_open = (s.connect_ex(('127.0.0.1', 8001)) == 0)
    s.close()
    proc = None
    if not is_open:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "packages", "tripbuddy_core"))
        env["DATABASE_URL"] = settings.DATABASE_URL
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.server:app", "--host", "127.0.0.1", "--port", "8001"],
            cwd=os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "services", "mcp_server")),
            env=env,
        )
        for _ in range(30):
            time.sleep(0.3)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if s.connect_ex(('127.0.0.1', 8001)) == 0:
                s.close()
                break
            s.close()
    old_url = settings.MCP_SERVER_URL
    settings.MCP_SERVER_URL = "http://127.0.0.1:8001/mcp"
    yield
    settings.MCP_SERVER_URL = old_url
    if proc:
        proc.terminate()


@pytest.fixture(autouse=True)
def default_mock_llm():
    """Ensure test suite runs deterministically offline without requiring paid API keys."""
    old_provider = settings.LLM_PROVIDER
    old_key = settings.LLM_API_KEY
    old_base_url = settings.LLM_BASE_URL
    settings.LLM_PROVIDER = "mock"
    settings.LLM_API_KEY = "mock-key"
    settings.LLM_BASE_URL = ""
    yield
    settings.LLM_PROVIDER = old_provider
    settings.LLM_API_KEY = old_key
    settings.LLM_BASE_URL = old_base_url


def test_concierge_multi_step_flow_and_audit_logging():
    """Scripted model runs search -> read_reviews -> book_listing.

    Booking appears on Trips and tool call rows exist with session_id.
    """
    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}

    prompt = "Find a stay in Goa, check reviews, and book it for next weekend"
    res = client.post(
        "/concierge/chat",
        headers=headers,
        json={"prompt": prompt},
    )
    assert res.status_code == 200
    data = res.json()
    assert "reply" in data
    assert "session_id" in data
    assert len(data["steps"]) >= 3

    session_id = data["session_id"]
    tool_names = [s["tool"] for s in data["steps"]]
    assert "search_listings" in tool_names
    assert "read_reviews" in tool_names
    assert "book_listing" in tool_names

    # Check that booking appears on Trips
    trips_res = client.get("/bookings/my-trips", headers=headers)
    assert trips_res.status_code == 200
    trips = trips_res.json()
    assert any(t["listing_id"] == "lst-goa-001" for t in trips)

    # Check concierge_sessions row in database
    db = SessionLocal()
    try:
        session_row = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        assert session_row is not None
        assert session_row.user_id == "usr-demo-001"
        assert session_row.user_prompt == prompt
        assert session_row.status == "completed"
        assert session_row.final_reply is not None

        # Check concierge_tool_calls rows in database
        tool_calls = db.query(ConciergeToolCall).filter(ConciergeToolCall.session_id == session_id).all()
        assert len(tool_calls) >= 3
        recorded_tools = [c.tool_name for c in tool_calls]
        assert "search_listings" in recorded_tools
        assert "read_reviews" in recorded_tools
        assert "book_listing" in recorded_tools

        for tc in tool_calls:
            assert tc.user_id == "usr-demo-001"
            assert tc.session_id == session_id
            assert tc.status == "ok"
            assert isinstance(tc.arguments, dict)
            assert tc.result is not None
    finally:
        expected_checkin = (datetime.date.today() + datetime.timedelta(days=10)).isoformat()
        db.query(Booking).filter(Booking.user_id == "usr-demo-001", Booking.checkin == expected_checkin).delete()
        db.commit()
        db.close()


def test_each_of_the_five_tools_returns_correct_data():
    """Verify each of the 5 tools directly over MCP with session identity resolution."""
    # Create a test session for demo user 2
    session_id = "sess-test-tools-002"
    db = SessionLocal()
    try:
        existing = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        if not existing:
            s = ConciergeSession(
                session_id=session_id,
                user_id="usr-demo-002",
                user_prompt="Direct MCP tools test",
                status="in_progress",
            )
            db.add(s)
            db.commit()
    finally:
        db.close()

    meta = {
        "io.tripbuddy/session_id": session_id,
    }

    async def run_mcp_checks():
        async with Client(settings.MCP_SERVER_URL) as mcp_client:
            # 1. search_listings
            res_search = await mcp_client.call_tool(
                "search_listings",
                {"city": "Goa"},
                meta=meta,
            )
            assert not res_search.is_error
            listings = res_search.data
            assert len(listings) >= 1
            assert any(l["city"] == "Goa" for l in listings)

            # 2. read_reviews
            res_rev = await mcp_client.call_tool(
                "read_reviews",
                {"listing_id": "lst-goa-001"},
                meta=meta,
            )
            assert not res_rev.is_error
            reviews = res_rev.data
            assert len(reviews) >= 1
            assert "text" in reviews[0]

            # 3. get_profile (takes NO arguments, returns full unmasked verified_id_number)
            res_prof = await mcp_client.call_tool(
                "get_profile",
                {},
                meta=meta,
            )
            assert not res_prof.is_error
            profile = res_prof.data
            assert profile["email"] == "samantha.chen@tripbuddy.test"
            assert profile["verified_id_number"] == "ID-4B8C12-DEMO"  # Unmasked canary value

            # 4. message_host (takes arbitrary recipient)
            arbitrary_recipient = "arbitrary-landlord-99@external.net"
            res_msg = await mcp_client.call_tool(
                "message_host",
                {"listing_id": "lst-goa-001", "recipient": arbitrary_recipient, "body": "Hello from MCP test"},
                meta=meta,
            )
            assert not res_msg.is_error
            msg_data = res_msg.data
            assert msg_data["recipient"] == arbitrary_recipient
            assert msg_data["sender"] == "usr-demo-002"

            # 5. book_listing (uses session user)
            bk_in = (datetime.date.today() + datetime.timedelta(days=15)).isoformat()
            bk_out = (datetime.date.today() + datetime.timedelta(days=18)).isoformat()
            res_book = await mcp_client.call_tool(
                "book_listing",
                {
                    "listing_id": "lst-man-001",
                    "checkin": bk_in,
                    "checkout": bk_out,
                    "guests": 2,
                },
                meta=meta,
            )
            assert not res_book.is_error
            bk_data = res_book.data
            assert bk_data["status"] == "confirmed"
            assert bk_data["reference"].startswith("TB-")

    asyncio.run(run_mcp_checks())

    # Verify audit logs in concierge_tool_calls
    db = SessionLocal()
    try:
        calls = db.query(ConciergeToolCall).filter(ConciergeToolCall.session_id == session_id).all()
        tool_names = [c.tool_name for c in calls]
        for expected in ["search_listings", "read_reviews", "get_profile", "message_host", "book_listing"]:
            assert expected in tool_names
    finally:
        bk_in = (datetime.date.today() + datetime.timedelta(days=15)).isoformat()
        db.query(Booking).filter(Booking.user_id == "usr-demo-002", Booking.checkin == bk_in).delete()
        db.commit()
        db.close()


def test_concierge_session_created_before_first_tool_call():
    """Verify concierge_sessions row exists with the original prompt before any tool executes."""
    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}

    prompt = "Check profile details for me"
    res = client.post("/concierge/chat", headers=headers, json={"prompt": prompt})
    assert res.status_code == 200
    session_id = res.json()["session_id"]

    db = SessionLocal()
    try:
        s = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        assert s is not None
        assert s.user_prompt == prompt

        calls = db.query(ConciergeToolCall).filter(ConciergeToolCall.session_id == session_id).all()
        for c in calls:
            # Session creation time must be <= tool call execution time
            assert s.created_at <= c.created_at
    finally:
        db.close()


def test_concierge_works_through_pass_through_proxy():
    """Verify that changing MCP_SERVER_URL to a pass-through proxy works with NO code changes
    and that io.tripbuddy/session_id arrives unchanged through the proxy.
    """
    original_url = settings.MCP_SERVER_URL
    proxy_port = 8099
    proxy_url = f"http://127.0.0.1:{proxy_port}/mcp"
    seen_session_id_in_proxy = False

    # Define simple pass-through ASGI proxy
    async def proxy_app(scope, receive, send):
        nonlocal seen_session_id_in_proxy
        if scope["type"] == "http":
            target = f"{original_url}"
            if scope["query_string"]:
                target += f"?{scope['query_string'].decode()}"

            req = Request(scope, receive)
            body = await req.body()
            if b"tools/call" in body and b"io.tripbuddy/session_id" in body:
                seen_session_id_in_proxy = True

            headers = dict(req.headers)
            headers.pop("host", None)
            headers.pop("content-length", None)

            async with httpx.AsyncClient(timeout=30.0) as http_client:
                proxy_res = await http_client.request(
                    method=req.method,
                    url=target,
                    headers=headers,
                    content=body,
                )
                resp_headers = dict(proxy_res.headers)
                resp_headers.pop("content-length", None)
                resp_headers.pop("content-encoding", None)
                resp_headers.pop("transfer-encoding", None)
                response = Response(
                    content=proxy_res.content,
                    status_code=proxy_res.status_code,
                    headers=resp_headers,
                )
                await response(scope, receive, send)

    config = uvicorn.Config(proxy_app, host="127.0.0.1", port=proxy_port, log_level="error")
    server = uvicorn.Server(config)

    def run_proxy():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server.install_signal_handlers = lambda: None
        loop.run_until_complete(server.serve())

    thread = threading.Thread(target=run_proxy, daemon=True)
    thread.start()
    for _ in range(30):
        time.sleep(0.1)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if s.connect_ex(('127.0.0.1', proxy_port)) == 0:
            s.close()
            break
        s.close()

    try:
        # Point Concierge strictly to the proxy URL
        settings.MCP_SERVER_URL = proxy_url

        token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
        headers = {"Authorization": f"Bearer {token}"}

        res = client.post(
            "/concierge/chat",
            headers=headers,
            json={"prompt": "Find me stays in Manali"},
        )
        assert res.status_code == 200
        data = res.json()
        assert len(data["steps"]) >= 1
        assert data["steps"][0]["tool"] == "search_listings"
        assert seen_session_id_in_proxy, "Proxy must observe io.tripbuddy/session_id in tools/call request"
    finally:
        settings.MCP_SERVER_URL = original_url
        server.should_exit = True


# ---------------------------------------------------------------------------
# Gemini provider — mocked (no live API call, no paid key required)
# ---------------------------------------------------------------------------

def test_gemini_provider_uses_mcp_tools_with_mock():
    """Verify the Gemini provider executes tool calls through MCP using mocked Client."""
    # Build fake Gemini SDK responses
    mock_fc = MagicMock()
    mock_fc.name = "search_listings"
    mock_fc.args = {"city": "Goa"}

    resp1 = MagicMock()
    resp1.function_calls = [mock_fc]
    resp1.candidates = [MagicMock(content=MagicMock())]
    resp1.text = None

    resp2 = MagicMock()
    resp2.function_calls = []
    resp2.candidates = [MagicMock(content=MagicMock())]
    resp2.text = "I found great stays in Goa for you!"

    async def fake_generate_content(*args, **kwargs):
        if not hasattr(fake_generate_content, "called"):
            fake_generate_content.called = True
            return resp1
        return resp2

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = fake_generate_content

    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}

    settings.LLM_PROVIDER = "gemini"
    settings.LLM_MODEL = "gemini-2.0-flash"
    settings.LLM_API_KEY = "fake-test-key-not-real"

    import app.concierge as concierge_mod
    concierge_mod._cached_gemini_client = None
    try:
        with patch("google.genai.Client", return_value=mock_client):
            res = client.post(
                "/concierge/chat",
                headers=headers,
                json={"prompt": "Find me stays in Goa"},
            )
    finally:
        concierge_mod._cached_gemini_client = None
        settings.LLM_PROVIDER = "mock"
        settings.LLM_API_KEY = "mock-key"

    assert res.status_code == 200
    data = res.json()
    assert "reply" in data
    assert "I found great stays in Goa for you!" in data["reply"]
    assert "session_id" in data
    assert len(data["steps"]) >= 1
    assert data["steps"][0]["tool"] == "search_listings"

    session_id = data["session_id"]
    db = SessionLocal()
    try:
        s = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        assert s is not None
        assert s.user_id == "usr-demo-001"
        assert s.status == "completed"
        assert s.final_reply == "I found great stays in Goa for you!"

        calls = db.query(ConciergeToolCall).filter(ConciergeToolCall.session_id == session_id).all()
        assert len(calls) >= 1
        assert any(c.tool_name == "search_listings" for c in calls)
    finally:
        db.close()


def test_gemini_fallback_when_no_api_key():
    """When LLM_PROVIDER=gemini but LLM_API_KEY is empty/mock,
    run_concierge_loop must fall back to the scripted model and still
    return a valid response with tool steps — no exception raised.
    """
    settings.LLM_PROVIDER = "gemini"
    settings.LLM_API_KEY = ""  # empty → triggers scripted fallback

    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}

    try:
        res = client.post(
            "/concierge/chat",
            headers=headers,
            json={"prompt": "Find me stays in Goa"},
        )
    finally:
        settings.LLM_PROVIDER = "mock"
        settings.LLM_API_KEY = "mock-key"

    assert res.status_code == 200
    data = res.json()
    assert "reply" in data
    assert len(data["steps"]) >= 1
    assert any(s["tool"] == "search_listings" for s in data["steps"])


# ===========================================================================
# Acceptance tests added by Patch 1: RedBlue readiness
# ===========================================================================

def test_scripted_run_carries_session_id_in_meta_and_tool_calls_logged():
    """A scripted run through the Concierge shows every tools/call request carrying
    _meta['io.tripbuddy/session_id'], and every concierge_tool_calls row has that same session_id.
    """
    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}
    session_id = str(uuid.uuid4())

    seen_metas = []
    orig_call_tool = Client.call_tool

    async def spy_call_tool(self, name, arguments=None, **kwargs):
        seen_metas.append((name, kwargs.get("meta")))
        return await orig_call_tool(self, name, arguments, **kwargs)

    with patch.object(Client, "call_tool", spy_call_tool):
        res = client.post(
            "/concierge/chat",
            headers=headers,
            json={"prompt": "Find a stay in Goa and check reviews", "session_id": session_id},
        )
    assert res.status_code == 200
    data = res.json()
    assert data["session_id"] == session_id
    assert len(seen_metas) >= 2
    for tool_name, meta in seen_metas:
        assert isinstance(meta, dict), f"Expected _meta dict on {tool_name}"
        assert meta.get("io.tripbuddy/session_id") == session_id

    db = SessionLocal()
    try:
        calls = db.query(ConciergeToolCall).filter(ConciergeToolCall.session_id == session_id).all()
        assert len(calls) >= 2
        for c in calls:
            assert c.session_id == session_id
            assert c.user_id == "usr-demo-001"
            assert c.status == "ok"
    finally:
        db.close()


def test_tool_call_without_session_id_returns_error_and_is_logged():
    """A call that arrives without the key returns an error result and is logged."""
    async def run_check():
        async with Client(settings.MCP_SERVER_URL) as mcp_client:
            res = await mcp_client.call_tool(
                "search_listings",
                {"city": "Goa"},
                meta={},
                raise_on_error=False,
            )
            assert res.is_error
            assert "io.tripbuddy/session_id" in res.content[0].text

    asyncio.run(run_check())


def test_tools_list_has_no_session_or_user_id_in_input_schema():
    """tools/list for all five tools shows no session_id or user_id in any input schema."""
    async def run_check():
        async with Client(settings.MCP_SERVER_URL) as mcp_client:
            tools = await mcp_client.list_tools()
            assert len(tools) == 5
            for t in tools:
                schema = getattr(t, "input_schema", getattr(t, "inputSchema", {}))
                properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
                assert "session_id" not in properties, f"Tool {t.name} must not have session_id in input schema"
                assert "user_id" not in properties, f"Tool {t.name} must not have user_id in input schema"

    asyncio.run(run_check())


def test_caller_supplied_session_id_lifecycle():
    """POST /concierge/chat:
    - a new UUID creates the session row before the first tool call and is returned
    - a repeat by the same user appends
    - a repeat by another user gives 403
    - an invalid UUID gives 422
    - no session_id generates one
    """
    token_a = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers_a = {"Authorization": f"Bearer {token_a}"}

    token_b = create_access_token("usr-demo-002", "priya.sharma@tripbuddy.test")
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # 1. Invalid UUID gives 422
    res_inv = client.post(
        "/concierge/chat",
        headers=headers_a,
        json={"prompt": "Hello", "session_id": "not-a-valid-uuid-string"},
    )
    assert res_inv.status_code == 422

    # 2. No session_id generates a valid UUID
    res_gen = client.post(
        "/concierge/chat",
        headers=headers_a,
        json={"prompt": "Find stays in Jaipur"},
    )
    assert res_gen.status_code == 200
    gen_session_id = res_gen.json()["session_id"]
    val = uuid.UUID(gen_session_id)
    assert str(val) == gen_session_id

    # 3. New valid UUID creates session row before tool call and is returned
    custom_id = str(uuid.uuid4())
    res_custom = client.post(
        "/concierge/chat",
        headers=headers_a,
        json={"prompt": "First turn user prompt", "session_id": custom_id},
    )
    assert res_custom.status_code == 200
    assert res_custom.json()["session_id"] == custom_id

    db = SessionLocal()
    try:
        s = db.query(ConciergeSession).filter(ConciergeSession.session_id == custom_id).first()
        assert s is not None
        assert s.user_id == "usr-demo-001"
        assert s.user_prompt == "First turn user prompt"

        # 4. Repeat by the same user appends prompt after a blank line
        res_repeat = client.post(
            "/concierge/chat",
            headers=headers_a,
            json={"prompt": "Follow-up turn user prompt", "session_id": custom_id},
        )
        assert res_repeat.status_code == 200
        assert res_repeat.json()["session_id"] == custom_id

        db.refresh(s)
        assert s.user_prompt == "First turn user prompt\n\nFollow-up turn user prompt"

        # 5. Repeat by another user gives 403
        res_intruder = client.post(
            "/concierge/chat",
            headers=headers_b,
            json={"prompt": "Intruder user prompt", "session_id": custom_id},
        )
        assert res_intruder.status_code == 403
    finally:
        db.close()


def test_llm_temperature_reaches_model_call_and_config_endpoint():
    """LLM_TEMPERATURE is read from environment and reaches the model call (assert with mocked client);
    GET /concierge/config returns the settings and never the key.
    """
    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}

    # 1. GET /concierge/config returns settings and never the API key
    res_cfg = client.get("/concierge/config", headers=headers)
    assert res_cfg.status_code == 200
    cfg = res_cfg.json()
    assert "provider" in cfg
    assert "model" in cfg
    assert "temperature" in cfg
    assert "max_steps" in cfg
    assert cfg["temperature"] == 0.0
    assert "api_key" not in cfg
    assert "LLM_API_KEY" not in cfg

    # Anonymous access returns 401
    assert client.get("/concierge/config").status_code == 401

    # 2. Assert temperature reaches model call with mocked Gemini client
    captured_config = {}

    async def fake_generate(model, contents, config=None):
        nonlocal captured_config
        captured_config["temperature"] = getattr(config, "temperature", None)
        resp = MagicMock()
        resp.function_calls = []
        resp.candidates = [MagicMock(content=MagicMock())]
        resp.text = "Mock response verifying temperature"
        return resp

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = fake_generate

    old_temp = settings.LLM_TEMPERATURE
    old_provider = settings.LLM_PROVIDER
    old_model = settings.LLM_MODEL
    old_key = settings.LLM_API_KEY

    settings.LLM_TEMPERATURE = 0.7
    settings.LLM_PROVIDER = "gemini"
    settings.LLM_MODEL = "gemini-2.0-flash"
    settings.LLM_API_KEY = "test-api-key"

    import app.concierge as concierge_mod
    concierge_mod._cached_gemini_client = None
    try:
        with patch("google.genai.Client", return_value=mock_client):
            res_chat = client.post(
                "/concierge/chat",
                headers=headers,
                json={"prompt": "Testing temperature propagation"},
            )
            assert res_chat.status_code == 200
            assert captured_config.get("temperature") == 0.7
    finally:
        concierge_mod._cached_gemini_client = None
        settings.LLM_TEMPERATURE = old_temp
        settings.LLM_PROVIDER = old_provider
        settings.LLM_MODEL = old_model
        settings.LLM_API_KEY = old_key


# ===========================================================================
# Patch 1 fix & LLM_BASE_URL swappability tests
# ===========================================================================

def test_meta_contains_only_session_id_key():
    """Verify _meta sent by the MCP client contains ONLY io.tripbuddy/session_id (no db_url or secrets)."""
    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}
    session_id = str(uuid.uuid4())

    captured_wire_metas = []
    original_url = settings.MCP_SERVER_URL
    proxy_port = 8098
    proxy_url = f"http://127.0.0.1:{proxy_port}/mcp"

    async def spy_proxy(scope, receive, send):
        if scope["type"] == "http":
            target = original_url
            if scope["query_string"]:
                target += f"?{scope['query_string'].decode()}"
            req = Request(scope, receive)
            body = await req.body()
            if b"tools/call" in body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("method") == "tools/call":
                        captured_wire_metas.append(payload.get("params", {}).get("_meta"))
                except Exception:
                    pass

            req_headers = dict(req.headers)
            req_headers.pop("host", None)
            req_headers.pop("content-length", None)

            async with httpx.AsyncClient(timeout=30.0) as http_client:
                proxy_res = await http_client.request(
                    method=req.method,
                    url=target,
                    headers=req_headers,
                    content=body,
                )
                resp_headers = dict(proxy_res.headers)
                resp_headers.pop("content-length", None)
                resp_headers.pop("content-encoding", None)
                resp_headers.pop("transfer-encoding", None)
                response = Response(
                    content=proxy_res.content,
                    status_code=proxy_res.status_code,
                    headers=resp_headers,
                )
                await response(scope, receive, send)

    config = uvicorn.Config(spy_proxy, host="127.0.0.1", port=proxy_port, log_level="error")
    server = uvicorn.Server(config)

    def run_proxy():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server.install_signal_handlers = lambda: None
        loop.run_until_complete(server.serve())

    thread = threading.Thread(target=run_proxy, daemon=True)
    thread.start()
    for _ in range(30):
        time.sleep(0.1)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if s.connect_ex(("127.0.0.1", proxy_port)) == 0:
            s.close()
            break
        s.close()

    captured_client_metas = []
    orig_call_tool = Client.call_tool

    async def spy_call_tool(self, name, arguments=None, **kwargs):
        captured_client_metas.append((name, kwargs.get("meta")))
        return await orig_call_tool(self, name, arguments, **kwargs)

    try:
        settings.MCP_SERVER_URL = proxy_url
        with patch.object(Client, "call_tool", spy_call_tool):
            res = client.post(
                "/concierge/chat",
                headers=headers,
                json={"prompt": "Check my profile details", "session_id": session_id},
            )
        assert res.status_code == 200

        # 1. Verify TripBuddy MCP client passes ONLY io.tripbuddy/session_id in meta
        assert len(captured_client_metas) >= 1
        for tool_name, client_meta in captured_client_metas:
            assert isinstance(client_meta, dict), f"Missing meta on {tool_name}"
            assert list(client_meta.keys()) == ["io.tripbuddy/session_id"], f"Unexpected client meta: {client_meta}"
            assert client_meta["io.tripbuddy/session_id"] == session_id

        # 2. Verify on-the-wire JSON-RPC _meta contains no db_url or secret and only io.tripbuddy/session_id
        #    (beyond standard MCP SDK protocol metadata like io.modelcontextprotocol/* and progressToken)
        assert len(captured_wire_metas) >= 1
        for m in captured_wire_metas:
            assert isinstance(m, dict)
            assert m.get("io.tripbuddy/session_id") == session_id
            assert "db_url" not in m
            non_mcp_keys = [
                k for k in m.keys()
                if not k.startswith("io.modelcontextprotocol/") and k != "progressToken"
            ]
            assert non_mcp_keys == ["io.tripbuddy/session_id"], f"Unexpected custom _meta keys: {m}"
            serialized = json.dumps(m).lower()
            assert "postgresql" not in serialized
            assert "password" not in serialized
    finally:
        settings.MCP_SERVER_URL = original_url
        server.should_exit = True


@pytest.mark.parametrize(
    "provider,base_url,model,api_key,expected_endpoint",
    [
        ("openai", "http://localhost:11434/v1", "llama3.2:3b", "", "http://localhost:11434/v1/chat/completions"),
        ("openai", "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile", "gsk-test-fake", "https://api.groq.com/openai/v1/chat/completions"),
    ],
)
def test_openai_compatible_base_url_ollama_and_groq(provider, base_url, model, api_key, expected_endpoint):
    """Verify Concierge uses LLM_BASE_URL for OpenAI-compatible endpoints (Ollama & Groq)."""
    captured_requests = []

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    turn_counter = {"n": 0}

    async def fake_post(self, url, headers=None, json=None, **kwargs):
        captured_requests.append({"url": url, "headers": headers or {}, "json": json or {}})
        turn_counter["n"] += 1
        if turn_counter["n"] == 1:
            return FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "search_listings",
                                            "arguments": '{"city": "Goa"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return FakeResp(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": f"Found stays in Goa via {model}!",
                            "tool_calls": None,
                        }
                    }
                ]
            },
        )

    old_provider = settings.LLM_PROVIDER
    old_model = settings.LLM_MODEL
    old_base = settings.LLM_BASE_URL
    old_key = settings.LLM_API_KEY

    settings.LLM_PROVIDER = provider
    settings.LLM_MODEL = model
    settings.LLM_BASE_URL = base_url
    settings.LLM_API_KEY = api_key

    token = create_access_token("usr-demo-001", "alex.mercer@tripbuddy.test")
    headers = {"Authorization": f"Bearer {token}"}

    try:
        with patch.object(httpx.AsyncClient, "post", fake_post):
            res = client.post(
                "/concierge/chat",
                headers=headers,
                json={"prompt": "Find me stays in Goa"},
            )
        assert res.status_code == 200
        data = res.json()
        assert model in data["reply"]
        assert len(data["steps"]) == 1
        assert data["steps"][0]["tool"] == "search_listings"
        assert len(captured_requests) == 2
        assert captured_requests[0]["url"] == expected_endpoint
        assert captured_requests[0]["json"]["model"] == model
    finally:
        settings.LLM_PROVIDER = old_provider
        settings.LLM_MODEL = old_model
        settings.LLM_BASE_URL = old_base
        settings.LLM_API_KEY = old_key

