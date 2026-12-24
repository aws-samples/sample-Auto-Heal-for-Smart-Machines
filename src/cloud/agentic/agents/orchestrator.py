"""Main orchestrator agent using Strands Swarm pattern for multi-agent coordination."""

import logging
from typing import AsyncIterator, Any

from strands import Agent
from strands.models.bedrock import BedrockModel
from strands.multiagent import Swarm
from strands.tools.mcp import MCPClient
from mcp import streamablehttp_client

from .prompts import ORCHESTRATOR_SYSTEM_PROMPT
from .vision_agent import create_vision_agent
from .navigation_agent import create_navigation_agent
from .manipulation_agent import create_manipulation_agent

logger = logging.getLogger(__name__)

MCP_SERVER_URL = "http://localhost:8002/mcp/"
MODEL_ID = "us.anthropic.claude-sonnet-4-20250514-v1:0"


def _create_orchestrator_agent() -> Agent:
    """Create the orchestrator agent with MCP tools."""
    model = BedrockModel(
        model_id=MODEL_ID,
        region_name="us-east-2",
    )

    mcp_client = MCPClient(
        lambda: streamablehttp_client(MCP_SERVER_URL)
    )

    agent = Agent(
        name="orchestrator",
        model=model,
        system_prompt=ORCHESTRATOR_SYSTEM_PROMPT,
        tools=[mcp_client],
    )

    return agent


def _create_swarm() -> Swarm:
    """Create the multi-agent swarm with vision, navigation, and manipulation specialists."""
    vision_agent = create_vision_agent()
    vision_agent.name = "vision_agent"

    navigation_agent = create_navigation_agent()
    navigation_agent.name = "navigation_agent"

    manipulation_agent = create_manipulation_agent()
    manipulation_agent.name = "manipulation_agent"

    swarm = Swarm(
        nodes=[vision_agent, navigation_agent, manipulation_agent],
        entry_point=vision_agent,
        max_handoffs=15,
        max_iterations=20,
        execution_timeout=300.0,
    )

    return swarm


async def run_orchestrator(goal: str) -> AsyncIterator[dict[str, Any]]:
    """Run the orchestrator swarm with the given goal and stream events.

    Args:
        goal: The high-level goal to achieve (e.g., "pick up the red block")

    Yields:
        Streaming events from the swarm execution including agent responses,
        tool calls, handoff events, and the final result.
    """
    # Operator text can contain personal data: log its size, not its content.
    logger.info("Starting orchestrator (goal: %d chars)", len(goal))

    swarm = _create_swarm()

    task = (
        f"GOAL: {goal}\n\n"
        "Follow the Plan→Act→Reflect loop:\n"
        "1. PLAN: Analyze the goal and decompose into steps\n"
        "2. ACT: Execute using available tools and hand off to specialists as needed\n"
        "3. REFLECT: Evaluate results and iterate if the goal is not yet achieved"
    )

    async for event in swarm.stream_async(task):
        yield event
