# Agentic Workflow Architecture

## Overview

An AI-powered orchestration layer that enables natural language control of the robot.
Operators type goals like "move the tennis ball 1 meter to the right" and the system
decomposes, plans, and executes the goal autonomously via a swarm of specialized agents.

## Architecture Diagram

```
┌──────────────────────────────────────────────────────────────────────────────────┐
│  Operator (Browser)                                                              │
│                                                                                  │
│  ┌─────────────────────────────────────────────────────────────────────┐         │
│  │  Web Viewer (existing) + Chat Panel (new)                            │         │
│  │  - Chat input: natural language goals                                │         │
│  │  - Real-time streaming: Plan → Act → Reflect steps                   │         │
│  │  - Agent thinking visualization                                      │         │
│  └────────┬─────────────────────────────────────────────────────────────┘         │
│           │ WebSocket (bidirectional streaming)                                   │
└───────────┼──────────────────────────────────────────────────────────────────────┘
            │
┌───────────┼──────────────────────────────────────────────────────────────────────┐
│  AWS Cloud│(us-east-2)                                                           │
│           ▼                                                                      │
│  ┌──────────────────────────────────────────────────────────────────────┐        │
│  │  API Gateway WebSocket                                                │        │
│  │  wss://xxx.execute-api.us-east-2.amazonaws.com/prod                   │        │
│  └────────┬──────────────────────────────────────────────────────────────┘        │
│           │                                                                      │
│           ▼                                                                      │
│  ┌──────────────────────────────────────────────────────────────────────┐        │
│  │  AgentCore Runtime (Strands Agents SDK)                               │        │
│  │                                                                       │        │
│  │  ┌────────────────────────────────────────────────────────────────┐   │        │
│  │  │  ORCHESTRATOR AGENT (Plan → Act → Reflect)                      │   │        │
│  │  │  - System prompt: interleaved thinking                          │   │        │
│  │  │  - Decomposes operator goals into sub-tasks                     │   │        │
│  │  │  - Coordinates swarm of specialist agents                       │   │        │
│  │  │  - Streams thinking/execution steps back to UI                  │   │        │
│  │  └───────┬─────────────────────────────────────────────────────────┘   │        │
│  │          │ Swarm handoffs                                              │        │
│  │          ▼                                                             │        │
│  │  ┌─────────────────┐  ┌──────────────────┐  ┌────────────────────┐   │        │
│  │  │  VISION AGENT    │  │  NAVIGATION AGENT │  │  MANIPULATION AGENT│   │        │
│  │  │  - Detect objects│  │  - Plan path      │  │  - Arm control     │   │        │
│  │  │  - Identify pos  │  │  - Drive commands │  │  - Grasp/release   │   │        │
│  │  │  - Scene analysis│  │  - Obstacle avoid │  │  - Pick and place  │   │        │
│  │  └─────────────────┘  └──────────────────┘  └────────────────────┘   │        │
│  │          │                    │                       │                │        │
│  └──────────┼────────────────────┼───────────────────────┼────────────────┘        │
│             │                    │                       │                         │
│             ▼                    ▼                       ▼                         │
│  ┌──────────────────────────────────────────────────────────────────────┐        │
│  │  IoT Core MQTT MCP Server (Streamable HTTP)                           │        │
│  │                                                                       │        │
│  │  Tools exposed:                                                       │        │
│  │  - detect_objects() → publishes to auto-heal/detect/target            │        │
│  │  - move_to_object(label) → publishes to auto-heal/detect/move         │        │
│  │  - grasp_object() → publishes to auto-heal/detect/grasp               │        │
│  │  - drive(direction, duration) → publishes to auto-heal/drive          │        │
│  │  - arm_control(action) → publishes to auto-heal/arm/command            │        │
│  │  - get_sensor_data(topic) → subscribes auto-heal/{topic}              │        │
│  │  - get_camera_frame() → pulls from KVS                                │        │
│  └──────────────────────────────────────────────────────────────────────┘        │
│                                              │                                    │
│                                              │ MQTT publish                       │
│                                              ▼                                    │
│  ┌────────────────────┐                                                          │
│  │  IoT Core MQTT     │                                                          │
│  │  auto-heal/#       │                                                          │
│  └────────┬───────────┘                                                          │
└───────────┼──────────────────────────────────────────────────────────────────────┘
            │ MQTT
            ▼
┌───────────────────────────────────────────────────────────────────────────────────┐
│  Orin Nano (Robot Edge)                                                           │
│  - KVS Streamer (camera + overlay)                                                │
│  - ROS MQTT Bridge (sensors)                                                      │
│  - Drive/Arm control via MQTT                                                     │
└───────────────────────────────────────────────────────────────────────────────────┘
```

## Orchestrator: Plan → Act → Reflect Loop

The orchestrator uses interleaved thinking with three phases:

1. **PLAN**: Analyze the goal, understand current state, decompose into steps
2. **ACT**: Execute steps via sub-agents and tools
3. **REFLECT**: Evaluate results, decide if goal is achieved or needs iteration

Each phase is streamed to the UI in real-time so the operator sees the agent's reasoning.

## Technology Stack

| Component | Technology |
|---|---|
| Agent framework | Strands Agents SDK (Python) |
| Multi-agent pattern | Swarm (autonomous handoffs) |
| Agent hosting | Amazon Bedrock AgentCore Runtime |
| Model | Claude Sonnet via Amazon Bedrock |
| Robot interface | IoT Core MQTT via MCP Server |
| Chat transport | API Gateway WebSocket + Lambda |
| Auth | Cognito (existing) |
| Frontend | Existing web viewer + chat panel |
