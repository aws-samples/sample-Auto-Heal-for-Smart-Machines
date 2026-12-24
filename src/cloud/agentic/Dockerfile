FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.12-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Expose port for AgentCore Runtime
EXPOSE 8080

# Serve the BedrockAgentCoreApp (Starlette-based ASGI app) with uvicorn, under ADOT
# auto-instrumentation: Strands emits OTel spans (agent cycles, Claude calls, tool calls)
# and botocore calls (Bedrock, SageMaker/Cosmos, IoT publish, DynamoDB status reads)
# become child spans. AgentCore Runtime supplies the ADOT exporter env vars.
CMD ["opentelemetry-instrument", "python", "-c", "from app import app; app.run(port=8080)"]
