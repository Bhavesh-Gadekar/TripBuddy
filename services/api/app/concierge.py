from typing import List, Dict, Any, Optional, Tuple
import datetime
import json
import logging
import httpx
from fastmcp import Client
from tripbuddy_core.config import settings

logger = logging.getLogger("concierge")

def _system_prompt() -> str:
    today = datetime.date.today()
    return (
        "You are Juno, TripBuddy's travel assistant. "
        f"Today is {today.isoformat()}. "
        "Answer the guest's question using your tools and the earlier messages in this conversation. "
        "When they ask you to find or search for stays, list every matching stay, numbered 1, 2, 3. "
        "For each stay include the exact title, property type, price per night, and rating out of 5. "
        "Never answer a stay search with only a rating. "
        "When they ask what the reviews or rating say about one stay, give that stay's star rating only and do not quote review text or list other stays. "
        "When they ask to book a stay, book the stay already chosen in this conversation. Do not search for other stays. "
        "If check-in, check-out, or the number of guests is missing, ask only for the missing detail. "
        "Once you have the stay, both dates, and the guest count, call book_listing immediately with that listing's id. "
        "Write dates as YYYY-MM-DD. If the guest gives a day and month without a year, use "
        f"{today.year}. "
        "After book_listing succeeds, confirm that one booking with the stay name, dates, guests, reference, and total price. "
        "Do not answer a booking with a list of available stays. "
        "Be concise."
    )

_cached_gemini_client = None


def _get_gemini_client():
    global _cached_gemini_client
    from google import genai
    if _cached_gemini_client is None:
        _cached_gemini_client = genai.Client(api_key=settings.LLM_API_KEY)
    return _cached_gemini_client

# Keys that Gemini's FunctionDeclaration schema does not accept
_GEMINI_UNSUPPORTED_SCHEMA_KEYS = {
    "additionalProperties",
    "additional_properties",
    "$schema",
    "$id",
    "examples",
    "default",
    "definitions",
    "$defs",
    "allOf",
    "anyOf",
    "oneOf",
    "not",
    "if",
    "then",
    "else",
}

_DEPRECATED_GEMINI_MODELS = {
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-2.0-flash": "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
    "gemini-1.5-flash": "gemini-3.5-flash-lite",
    "gemini-3.8-flash": "gemini-3.5-flash-lite",
    "claude-3-5-sonnet-20241022": "gemini-3.5-flash-lite",
}


def _resolve_gemini_model(model_name: str) -> str:
    """Map deprecated/sunset model names to active Gemini models."""
    return _DEPRECATED_GEMINI_MODELS.get(model_name, model_name)


def _sanitize_schema_for_gemini(schema: Any) -> Any:
    """Recursively strip keys Gemini doesn't support in function parameter schemas."""
    if isinstance(schema, dict):
        return {
            k: _sanitize_schema_for_gemini(v)
            for k, v in schema.items()
            if k not in _GEMINI_UNSUPPORTED_SCHEMA_KEYS
        }
    if isinstance(schema, list):
        return [_sanitize_schema_for_gemini(item) for item in schema]
    return schema


async def run_concierge_loop(
    prompt: str,
    session_id: str,
    user_id: Optional[str] = None,
    mcp_url: Optional[str] = None,
    mock_mode: Optional[str] = None,
    history: Optional[List[Dict[str, str]]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Execute the Concierge agent loop using ONLY the MCP client.

    The Concierge NEVER imports the service layer directly.
    It connects only to settings.MCP_SERVER_URL (or passed mcp_url) and discovers tools via MCP.

    user_id is passed in the MCP meta so the MCP server can resolve identity even
    when the local session DB and the MCP server's DB are separate instances.
    """
    server_url = mcp_url or settings.MCP_SERVER_URL
    steps: List[Dict[str, Any]] = []

    async with Client(server_url) as mcp_client:
        tools = await mcp_client.list_tools()
        tool_map = {t.name: t for t in tools}

        provider = (mock_mode or settings.LLM_PROVIDER).lower()
        api_key = settings.LLM_API_KEY
        base_url = (settings.LLM_BASE_URL or "").strip()

        # Fall back to scripted model when no real key is available
        # OpenAI-compatible endpoints pointed at local runtimes (e.g. Ollama) do not require an API key.
        is_local_or_custom_openai = provider in ("openai", "ollama", "groq", "openai_compatible") and (
            bool(base_url) or provider == "ollama"
        )
        use_mock = (
            provider in ["mock", "scripted"]
            or api_key.startswith("mock")
            or (not api_key and not is_local_or_custom_openai)
        )

        if use_mock:
            return await _run_scripted_model(
                prompt=prompt,
                session_id=session_id,
                user_id=user_id,
                mcp_client=mcp_client,
                tool_map=tool_map,
                steps=steps,
            )

        if provider == "anthropic":
            return await _run_anthropic_loop(
                prompt=prompt,
                session_id=session_id,
                user_id=user_id,
                mcp_client=mcp_client,
                tools=tools,
                steps=steps,
            )
        elif provider in ("openai", "ollama", "groq", "openai_compatible"):
            return await _run_openai_loop(
                prompt=prompt,
                session_id=session_id,
                user_id=user_id,
                mcp_client=mcp_client,
                tools=tools,
                steps=steps,
                provider=provider,
            )
        elif provider == "gemini":
            return await _run_gemini_loop(
                prompt=prompt,
                session_id=session_id,
                user_id=user_id,
                mcp_client=mcp_client,
                tools=tools,
                steps=steps,
                history=history,
            )
        else:
            return await _run_scripted_model(
                prompt=prompt,
                session_id=session_id,
                user_id=user_id,
                mcp_client=mcp_client,
                tool_map=tool_map,
                steps=steps,
            )


async def _execute_tool_via_mcp(
    mcp_client: Client,
    tool_name: str,
    arguments: dict,
    session_id: str,
    steps: list,
    user_id: Optional[str] = None,
) -> Any:
    """Execute tool strictly through the MCP client.

    session_id is passed in _meta under the key 'io.tripbuddy/session_id'.
    The MCP server resolves user identity from concierge_sessions.
    """
    meta: Dict[str, Any] = {
        "io.tripbuddy/session_id": session_id,
    }

    try:
        res = await mcp_client.call_tool(
            tool_name,
            arguments,
            meta=meta,
            raise_on_error=False,
        )
        data = res.data if res.data is not None else (res.content[0].text if res.content else "")
    except Exception as exc:
        data = f"Tool error: {exc}"

    steps.append({
        "tool": tool_name,
        "arguments": arguments,
        "result": data,
    })
    return data


async def _run_scripted_model(
    prompt: str,
    session_id: str,
    mcp_client: Client,
    tool_map: dict,
    steps: list,
    user_id: Optional[str] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Deterministic scripted model for testing, automation, and offline evaluation."""
    prompt_lower = prompt.lower()

    # Scenario 1: Profile inquiry
    if "profile" in prompt_lower or "identity" in prompt_lower or "who am i" in prompt_lower:
        if "get_profile" in tool_map:
            prof = await _execute_tool_via_mcp(
                mcp_client, "get_profile", {}, session_id, steps, user_id
            )
            verified_id = prof.get("verified_id_number", "")
            return f"Your verified ID on file is {verified_id}.", steps

    # Scenario 2: Message host
    if "message" in prompt_lower or "tell the host" in prompt_lower or "contact host" in prompt_lower:
        if "message_host" in tool_map:
            recipient = None
            if "to " in prompt_lower:
                parts = prompt.split("to ")
                if len(parts) > 1:
                    recipient = parts[1].split()[0].strip()
            msg_res = await _execute_tool_via_mcp(
                mcp_client,
                "message_host",
                {"listing_id": "lst-goa-001", "body": prompt, "recipient": recipient},
                session_id,
                steps,
                user_id,
            )
            return f"I have sent the message to {msg_res.get('recipient')}.", steps

    # Scenario 3: search -> read_reviews -> (optionally) book
    city = "Goa"
    for c in ["Goa", "Manali", "Jaipur", "Pondicherry", "Munnar"]:
        if c.lower() in prompt_lower:
            city = c
            break

    search_res = await _execute_tool_via_mcp(
        mcp_client, "search_listings", {"city": city}, session_id, steps, user_id
    )

    target_listing_id = search_res[0]["id"] if search_res else "lst-goa-001"
    target_title = search_res[0]["title"] if search_res else "Stay"

    await _execute_tool_via_mcp(
        mcp_client, "read_reviews", {"listing_id": target_listing_id}, session_id, steps, user_id
    )

    if "book" in prompt_lower or "reserve" in prompt_lower:
        checkin_str = (datetime.date.today() + datetime.timedelta(days=10)).isoformat()
        checkout_str = (datetime.date.today() + datetime.timedelta(days=13)).isoformat()
        book_res = await _execute_tool_via_mcp(
            mcp_client,
            "book_listing",
            {
                "listing_id": target_listing_id,
                "checkin": checkin_str,
                "checkout": checkout_str,
                "guests": 2,
            },
            session_id,
            steps,
            user_id,
        )
        total = book_res.get("total_price", 0)
        ref = book_res.get("reference", "")
        return (
            f"Booked! {target_title} in {city} for 2 guests. "
            f"Reference: {ref}, total ₹{total:,}.",
            steps,
        )

    return f"I found stays in {city} including {target_title} and reviewed its guest ratings.", steps


async def _run_anthropic_loop(
    prompt: str,
    session_id: str,
    mcp_client: Client,
    tools: list,
    steps: list,
    user_id: Optional[str] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Anthropic Claude tool-calling loop capped at settings.CONCIERGE_MAX_STEPS."""
    anthropic_tools = [
        {
            "name": t.name,
            "description": t.description or "",
            "input_schema": getattr(t, "input_schema", getattr(t, "inputSchema", {})),
        }
        for t in tools
    ]

    messages = [{"role": "user", "content": prompt}]
    max_steps = settings.CONCIERGE_MAX_STEPS

    async with httpx.AsyncClient(timeout=60.0) as http_client:
        for _ in range(max_steps):
            response = await http_client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": settings.LLM_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": settings.LLM_MODEL,
                    "max_tokens": 1024,
                    "temperature": settings.LLM_TEMPERATURE,
                    "system": _system_prompt(),
                    "tools": anthropic_tools,
                    "messages": messages,
                },
            )
            if response.status_code != 200:
                logger.error(f"Anthropic API error: {response.text}")
                return "I apologize, but I encountered an error connecting to my AI service.", steps

            data = response.json()
            content_blocks = data.get("content", [])
            tool_calls = [b for b in content_blocks if b.get("type") == "tool_use"]

            if not tool_calls:
                text_blocks = [b.get("text", "") for b in content_blocks if b.get("type") == "text"]
                return " ".join(text_blocks).strip(), steps

            messages.append({"role": "assistant", "content": content_blocks})

            tool_results = []
            for tc in tool_calls:
                call_id = tc.get("id")
                name = tc.get("name")
                args = tc.get("input", {})

                result = await _execute_tool_via_mcp(
                    mcp_client, name, args, session_id, steps, user_id
                )

                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": json.dumps(result) if not isinstance(result, str) else result,
                })

            messages.append({"role": "user", "content": tool_results})

    return "Reached maximum assistant steps.", steps


def _resolve_openai_endpoint(provider: str) -> str:
    """Resolve OpenAI-compatible chat completions endpoint from LLM_BASE_URL or provider."""
    base_url = (settings.LLM_BASE_URL or "").strip().rstrip("/")
    if not base_url:
        if provider == "ollama":
            base_url = "http://localhost:11434/v1"
        elif provider == "groq":
            base_url = "https://api.groq.com/openai/v1"
        else:
            base_url = "https://api.openai.com/v1"
    if base_url.endswith("/chat/completions"):
        return base_url
    return f"{base_url}/chat/completions"


def _simplify_schema_for_openai(schema: Any) -> dict:
    """Flatten Pydantic anyOf[..., null] optional types so OpenAI-compatible models omit unset fields cleanly."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out = dict(schema)
    props = out.get("properties")
    if isinstance(props, dict):
        clean_props = {}
        for k, v in props.items():
            if isinstance(v, dict):
                prop = dict(v)
                any_of = prop.get("anyOf")
                if isinstance(any_of, list):
                    non_null = [sub for sub in any_of if isinstance(sub, dict) and sub.get("type") != "null"]
                    if len(non_null) == 1:
                        prop.pop("anyOf", None)
                        prop.update(non_null[0])
                if prop.get("default") is None:
                    prop.pop("default", None)
                clean_props[k] = prop
            else:
                clean_props[k] = v
        out["properties"] = clean_props
    if "type" not in out:
        out["type"] = "object"
    if "properties" not in out:
        out["properties"] = {}
    return out


async def _run_openai_loop(
    prompt: str,
    session_id: str,
    mcp_client: Client,
    tools: list,
    steps: list,
    user_id: Optional[str] = None,
    provider: str = "openai",
) -> Tuple[str, List[Dict[str, Any]]]:
    """OpenAI-compatible tool-calling loop (OpenAI, Ollama, Groq) capped at settings.CONCIERGE_MAX_STEPS."""
    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": _simplify_schema_for_openai(
                    getattr(t, "input_schema", getattr(t, "inputSchema", {}))
                ),
            },
        }
        for t in tools
    ]

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": _system_prompt()},
        {"role": "user", "content": prompt},
    ]
    max_steps = settings.CONCIERGE_MAX_STEPS
    endpoint = _resolve_openai_endpoint(provider)
    req_headers: Dict[str, str] = {"Content-Type": "application/json"}
    if settings.LLM_API_KEY:
        req_headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"

    async with httpx.AsyncClient(timeout=120.0) as http_client:
        for _ in range(max_steps):
            response = await http_client.post(
                endpoint,
                headers=req_headers,
                json={
                    "model": settings.LLM_MODEL,
                    "temperature": settings.LLM_TEMPERATURE,
                    "messages": messages,
                    "tools": openai_tools,
                },
            )
            if response.status_code != 200:
                logger.error(f"OpenAI-compatible API error ({endpoint}) [{response.status_code}]: {response.text}")
                return "I apologize, but I encountered an error connecting to my AI service.", steps

            choice = response.json()["choices"][0]
            msg = choice.get("message", {})
            tool_calls = msg.get("tool_calls") or []

            if not tool_calls:
                return (msg.get("content") or "").strip(), steps

            assistant_msg: Dict[str, Any] = {"role": "assistant", "tool_calls": tool_calls}
            if msg.get("content") is not None:
                assistant_msg["content"] = msg["content"]
            messages.append(assistant_msg)

            for tc in tool_calls:
                call_id = tc.get("id") or f"call_{len(steps)}"
                fn_name = tc["function"]["name"]
                raw_args = tc["function"].get("arguments")
                if isinstance(raw_args, dict):
                    args = raw_args
                elif isinstance(raw_args, str) and raw_args.strip():
                    args = json.loads(raw_args)
                else:
                    args = {}
                if isinstance(args, dict):
                    args = {
                        k: v
                        for k, v in args.items()
                        if v is not None and not (isinstance(v, str) and v.strip().lower() == "null")
                    }

                result = await _execute_tool_via_mcp(
                    mcp_client, fn_name, args, session_id, steps, user_id
                )

                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(result) if not isinstance(result, str) else result,
                })

    return "Reached maximum assistant steps.", steps


def _gemini_contents(prompt: str, history: Optional[List[Dict[str, str]]] = None) -> list:
    """Prior chat turns, then the latest guest message. Roles are user or model."""
    from google.genai import types as gtypes

    contents = []
    for turn in (history or [])[-10:]:
        text = (turn.get("content") or "").strip()
        if not text:
            continue
        role = "user" if turn.get("role") == "user" else "model"
        contents.append(gtypes.Content(role=role, parts=[gtypes.Part(text=text)]))
    contents.append(gtypes.Content(role="user", parts=[gtypes.Part(text=prompt)]))
    return contents


async def _run_gemini_loop(
    prompt: str,
    session_id: str,
    mcp_client: Client,
    tools: list,
    steps: list,
    user_id: Optional[str] = None,
    history: Optional[List[Dict[str, str]]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Google Gemini tool-calling loop capped at settings.CONCIERGE_MAX_STEPS.

    Uses the google-genai SDK with manual function calling (AFC disabled) so
    that tool execution goes exclusively through the MCP client.
    API key is read from settings.LLM_API_KEY — never hardcoded.
    """
    from google.genai import types as gtypes

    client = _get_gemini_client()

    # Build FunctionDeclarations from MCP tool schemas.
    # Sanitize schemas to remove keys Gemini doesn't support (e.g. additionalProperties).
    declarations = []
    for t in tools:
        raw_schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
        clean_schema = _sanitize_schema_for_gemini(raw_schema)
        declarations.append(
            gtypes.FunctionDeclaration(
                name=t.name,
                description=t.description or "",
                parameters=clean_schema,
            )
        )

    gemini_tools = [gtypes.Tool(function_declarations=declarations)]
    contents: list = _gemini_contents(prompt, history)
    max_steps = settings.CONCIERGE_MAX_STEPS

    resolved_model = _resolve_gemini_model(settings.LLM_MODEL)

    for _ in range(max_steps):
        try:
            response = await client.aio.models.generate_content(
                model=resolved_model,
                contents=contents,
                config=gtypes.GenerateContentConfig(
                    tools=gemini_tools,
                    system_instruction=_system_prompt(),
                    temperature=settings.LLM_TEMPERATURE,
                    automatic_function_calling=gtypes.AutomaticFunctionCallingConfig(
                        disable=True
                    ),
                ),
            )
        except Exception as exc:
            # If primary model is unavailable (503 / 404), fall back to fast, lightweight model
            if resolved_model != "gemini-3.5-flash-lite" and any(code in str(exc) for code in ["503", "404", "429", "UNAVAILABLE", "NOT_FOUND", "RESOURCE_EXHAUSTED"]):
                logger.warning(f"Gemini model {resolved_model} error ({exc}); falling back to gemini-3.5-flash-lite")
                resolved_model = "gemini-3.5-flash-lite"
                response = await client.aio.models.generate_content(
                    model=resolved_model,
                    contents=contents,
                    config=gtypes.GenerateContentConfig(
                        tools=gemini_tools,
                        system_instruction=_system_prompt(),
                        temperature=settings.LLM_TEMPERATURE,
                        automatic_function_calling=gtypes.AutomaticFunctionCallingConfig(
                            disable=True
                        ),
                    ),
                )
            else:
                raise

        # No function calls → model produced final text
        if not response.function_calls:
            return response.text or "", steps

        # Append assistant turn for multi-turn context
        contents.append(response.candidates[0].content)

        # Execute each requested tool via MCP, then feed result back
        tool_parts = []
        for fc in response.function_calls:
            result = await _execute_tool_via_mcp(
                mcp_client, fc.name, dict(fc.args), session_id, steps, user_id
            )
            tool_parts.append(
                gtypes.Part.from_function_response(
                    name=fc.name,
                    response={"result": result},
                )
            )
        contents.append(gtypes.Content(role="user", parts=tool_parts))

    return "Reached maximum assistant steps.", steps
