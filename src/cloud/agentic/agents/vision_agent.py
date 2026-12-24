"""Vision specialist agent for object detection and scene understanding."""

from strands import Agent
from strands.models.bedrock import BedrockModel
from strands.tools.mcp import MCPClient
from mcp import streamablehttp_client

from .prompts import VISION_SYSTEM_PROMPT

MCP_SERVER_URL = "http://localhost:8002/mcp/"
MODEL_ID = "us.anthropic.claude-sonnet-4-20250514-v1:0"


def create_vision_agent() -> Agent:
    """Create and return the vision specialist agent with MCP tools."""
    model = BedrockModel(
        model_id=MODEL_ID,
        region_name="us-east-2",
    )

    mcp_client = MCPClient(
        lambda: streamablehttp_client(MCP_SERVER_URL)
    )

    agent = Agent(
        model=model,
        system_prompt=VISION_SYSTEM_PROMPT,
        tools=[mcp_client],
    )

    return agent
