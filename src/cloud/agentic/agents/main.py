"""AgentCore Runtime entrypoint - HTTP protocol contract.

Handles POST /invoke with {"prompt": "..."} payload.
Streams responses back as NDJSON events, passing through the Strands
multi-agent swarm events organized by Plan/Act/Reflect phases.
"""

import json
import logging
from typing import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from orchestrator import run_orchestrator

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="AutoHeal Agent", version="1.0.0")


async def stream_agent_response(prompt: str) -> AsyncGenerator[str, None]:
    """Stream agent response events from the orchestrator swarm.

    Maps Strands swarm events to the UI-friendly event format:
    - phase_start / phase_complete for Plan/Act/Reflect
    - agent_thinking for model reasoning text
    - tool_call for tool invocations
    - handoff for agent-to-agent transitions
    - complete for final result
    """
    # Emit plan phase start
    yield json.dumps({
        "event": "phase_start",
        "phase": "Plan",
        "message": "Analyzing goal and creating execution plan...",
    }) + "\n"

    plan_emitted = False
    current_phase = "Plan"

    try:
        async for event in run_orchestrator(prompt):
            event_type = event.get("type", "")

            # Node starting execution
            if event_type == "multiagent_node_start":
                node_id = event.get("node_id", "unknown")

                # First agent start moves us from Plan to Act
                if not plan_emitted:
                    yield json.dumps({
                        "event": "phase_complete",
                        "phase": "Plan",
                        "result": f"Plan created. Starting execution with {node_id}.",
                    }) + "\n"
                    yield json.dumps({
                        "event": "phase_start",
                        "phase": "Act",
                        "message": f"Executing with agent: {node_id}",
                    }) + "\n"
                    plan_emitted = True
                    current_phase = "Act"

                yield json.dumps({
                    "event": "agent_start",
                    "phase": current_phase,
                    "agent": node_id,
                }) + "\n"

            # Streaming text/tool events from an agent
            elif event_type == "multiagent_node_stream":
                inner = event.get("event", {})
                if "data" in inner:
                    yield json.dumps({
                        "event": "agent_thinking",
                        "phase": current_phase,
                        "text": inner["data"],
                    }) + "\n"

            # Agent handoff
            elif event_type == "multiagent_handoff":
                from_nodes = event.get("from_node_ids", [])
                to_nodes = event.get("to_node_ids", [])
                yield json.dumps({
                    "event": "handoff",
                    "phase": current_phase,
                    "from": from_nodes,
                    "to": to_nodes,
                }) + "\n"

            # Final swarm result
            elif event_type == "multiagent_result":
                result = event.get("result", {})
                # Move to Reflect phase
                yield json.dumps({
                    "event": "phase_complete",
                    "phase": "Act",
                    "message": "All actions executed.",
                }) + "\n"
                yield json.dumps({
                    "event": "phase_start",
                    "phase": "Reflect",
                    "message": "Evaluating results...",
                }) + "\n"

                status = getattr(result, "status", "COMPLETED") if result else "COMPLETED"
                yield json.dumps({
                    "event": "phase_complete",
                    "phase": "Reflect",
                    "result": f"Execution status: {status}",
                }) + "\n"

    except Exception as e:
        logger.exception("Orchestrator error")
        yield json.dumps({
            "event": "error",
            "phase": current_phase,
            "message": str(e),
        }) + "\n"

    # Final completion
    yield json.dumps({
        "event": "complete",
        "message": "Agent execution finished.",
    }) + "\n"


@app.post("/invoke")
async def invoke(request: Request):
    """Handle POST /invoke with {"prompt": "..."} payload.

    Returns a streaming NDJSON response with events for each phase.
    """
    body = await request.json()
    prompt = body.get("prompt", "")

    if not prompt:
        return {"error": "prompt is required"}

    logger.info("Received invoke: prompt %d chars", len(prompt))

    return StreamingResponse(
        stream_agent_response(prompt),
        media_type="application/x-ndjson",
        headers={"X-Agent-Name": "AutoHealAgent"},
    )


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "healthy", "agent": "AutoHealAgent", "version": "1.0.0"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)  # nosec B104 - container entrypoint; AgentCore reaches it inside the VPC
