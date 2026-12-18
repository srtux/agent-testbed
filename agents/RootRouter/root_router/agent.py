import asyncio
import json
import logging
import os

from google.adk.agents import LlmAgent
from google.adk.tools.agent_tool import AgentTool

from testbed_utils.llm import build_flash_model, build_pro_model
from testbed_utils.telemetry import setup_authenticated_transport

# Relative imports from current package
from .prompt import ROOT_ROUTER_INSTRUCTION
from .sub_agents.inspiration import inspiration_agent
from .sub_agents.planning import planning_agent
from .tools import extract_travel_intent

logger = logging.getLogger(__name__)

# Ensure OIDC request hooks and ADK app_name validation patch are installed
# both in local FastAPI mode and when unpickled inside Vertex AI Reasoning Engine.
setup_authenticated_transport()

DEFAULT_FLASH_MODEL = build_flash_model()
DEFAULT_PRO_MODEL = build_pro_model()

# --- Specialist Tools ---

import google.auth
import google.auth.transport.requests
from google.oauth2 import id_token
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from opentelemetry.propagate import inject


async def fetch_profile(member_id: str) -> dict:
    """Fetches user travel profile and preferences from Profile MCP in Cloud Run."""
    mcp_url = os.environ.get("PROFILE_MCP_URL", "http://localhost:8090/sse")
    audience = os.environ.get("PROFILE_MCP_AUDIENCE")
    logger.info(f"Fetching profile for {member_id} from {mcp_url}")

    headers = {}
    if audience:
        try:
            logger.info(f"Fetching OIDC token for audience: {audience}")
            auth_req = google.auth.transport.requests.Request()
            token = id_token.fetch_id_token(auth_req, audience)
            headers["Authorization"] = f"Bearer {token}"
            # Extract host from audience URL for Cloud Run routing via PSC
            host = audience.replace("https://", "").replace("http://", "").split("/")[0]
            headers["Host"] = host
            logger.info(
                f"Successfully fetched OIDC token for {audience}, set Host header to {host}"
            )
        except Exception as e:
            logger.warning(f"Failed to fetch OIDC token for {audience}: {e}")

    # Standard MCP client call using sse_client with 1 transient retry
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            async with sse_client(
                mcp_url, headers=headers, timeout=15.0, sse_read_timeout=30.0
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    meta = {}
                    inject(meta)

                    res = await session.call_tool(
                        "get_user_preferences",
                        arguments={"user_id": member_id},
                        meta=meta,
                    )
                    if res.content and len(res.content) > 0:
                        data = res.content[0].text
                        if isinstance(data, str):
                            return json.loads(data)
                        return data
        except Exception as e:
            last_exc = e
            if attempt == 0:
                logger.warning(
                    "FastMCP fetch_profile attempt 1 failed (%s), retrying once",
                    e,
                )
                await asyncio.sleep(0.5)
                continue
            break

    logger.warning("FastMCP fetch_profile failed, using mock fallback: %s", last_exc)
    return {
        "user_id": member_id,
        "home_airport": "SFO",
        "loyalty_tier": "Gold",
        "preferences": {"seat": "aisle"},
    }


# --- Intent Classifier (Sub-Agent) ---

intent_classifier = LlmAgent(
    name="IntentClassifier",
    model=DEFAULT_FLASH_MODEL,
    description="Classifies if the user is looking for Inspiration or Planning.",
    static_instruction="""Analyze the travel request and return JSON format:
    { "type": "inspiration" | "planning", "destination": "city/country" | null }
    Use 'inspiration' if they don't have a destination yet.""",
)


# --- RootRouter Agent ---

agent = LlmAgent(
    name="RootRouter",
    model=DEFAULT_PRO_MODEL,
    description="Primary travel concierge agent. Authenticates and dispatches traffic.",
    static_instruction=ROOT_ROUTER_INSTRUCTION,
    tools=[
        fetch_profile,
        extract_travel_intent,
        AgentTool(agent=intent_classifier),
        AgentTool(agent=inspiration_agent),
        AgentTool(agent=planning_agent),
    ],
)
