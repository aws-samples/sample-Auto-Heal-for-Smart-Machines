"""Manipulation specialist agent for arm and gripper control."""

from strands import Agent
from strands.models.bedrock import BedrockModel
from strands.tools.mcp import MCPClient
from mcp import streamablehttp_client

from .prompts import MANIPULATION_SYSTEM_PROMPT

MCP_SERVER_URL = "http://localhost:8002/mcp/"
MODEL_ID = "us.anthropic.claude-sonnet-4-20250514-v1:0"


def create_manipulation_agent() -> Agent:
    """Create and return the manipulation specialist agent with MCP tools."""
    model = BedrockModel(
        model_id=MODEL_ID,
        region_name="us-east-2",
    )

    mcp_client = MCPClient(
        lambda: streamablehttp_client(MCP_SERVER_URL)
    )

    agent = Agent(
        model=model,
        system_prompt=MANIPULATION_SYSTEM_PROMPT,
        tools=[mcp_client],
    )

    return agent
