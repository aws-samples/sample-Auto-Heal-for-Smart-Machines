"""Entry point for the auto-heal IoT Core MQTT MCP Server.

Starts the MCP server on port 8002 with streamable-http transport.
"""

import uvicorn

from server import mcp

if __name__ == "__main__":
    app = mcp.streamable_http_app()
    uvicorn.run(app, host="0.0.0.0", port=8002)  # nosec B104 - container entrypoint; not published outside the VPC
