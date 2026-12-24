"""
Auto-Heal DevOps Agent investigation trigger.

CloudWatch alarm (state = ALARM) -> this Lambda -> AWS DevOps Agent
`create-backlog-task` (taskType=INVESTIGATION) in the EXISTING us-east-1 agent
space. This replaces the previous external Bearer-token webhook: the native
programmatic API is strictly better (no secret, no external endpoint) and is the
documented investigation-trigger path (CfnTrigger only supports TIME_BASED).

NO hardcoded region/account/instance IDs:
  - The agent space id comes from the DEVOPS_AGENT_SPACE_ID env var (set in CDK).
  - The DevOps Agent region comes from the DEVOPS_AGENT_REGION env var (the agent
    space lives in us-east-1; the Lambda itself runs in another region and calls
    cross-region).
  - The alarm's own region/account are derived from the event, not hardcoded.
"""

import json
import os
import boto3

# The agent space lives in a specific region (us-east-1); the Lambda may run in
# another region and call it cross-region. Both come from the environment.
AGENT_SPACE_ID = os.environ["DEVOPS_AGENT_SPACE_ID"]
AGENT_REGION = os.environ["DEVOPS_AGENT_REGION"]
# The agent space's EventChannel association id. create_backlog_task's `reference`
# requires both referenceUrl and associationId; this links the task to the agent
# space's event channel (same association the existing tasks use).
EVENT_CHANNEL_ASSOCIATION_ID = os.environ.get("DEVOPS_EVENT_CHANNEL_ASSOCIATION_ID", "")

_client = None


def _devops_client():
    global _client
    if _client is None:
        _client = boto3.client("devops-agent", region_name=AGENT_REGION)
    return _client


def _extract_alarm(event):
    """Return a normalized alarm dict regardless of delivery path.

    Alarms reach this Lambda via SNS (CloudWatch alarm -> SNS topic -> Lambda
    subscription), so the real payload is a JSON string at
    event["Records"][0]["Sns"]["Message"] in CloudWatch's SNS alarm format
    (AlarmName / NewStateValue / NewStateReason / AWSAccountId / Region /
    Trigger.*). We also tolerate a direct EventBridge alarm event (alarmData.*)
    as a fallback so the Lambda works under either wiring.
    """
    # SNS envelope
    records = event.get("Records")
    if records and records[0].get("Sns"):
        msg = json.loads(records[0]["Sns"]["Message"])
        trigger = msg.get("Trigger", {}) or {}
        dims = trigger.get("Dimensions", []) or []
        log_group = next(
            (d.get("value") for d in dims if d.get("name") in ("LogGroup", "LogGroupName")),
            "",
        )
        ns = trigger.get("Namespace", "")
        mn = trigger.get("MetricName", "")
        return {
            "name": msg.get("AlarmName", "Unknown"),
            "state": msg.get("NewStateValue", "ALARM"),
            "reason": msg.get("NewStateReason", ""),
            "timestamp": msg.get("StateChangeTime", ""),
            "description": msg.get("AlarmDescription") or "",
            "account": msg.get("AWSAccountId", ""),
            # SNS "Region" is a display name (e.g. "EU (Frankfurt)"); prefer the
            # region parsed from the AlarmArn, which is the real region code.
            "region": _region_from_arn(msg.get("AlarmArn", "")) or msg.get("Region", ""),
            "metric": f"{ns}/{mn}" if (ns or mn) else "",
            "log_group": log_group,
        }
    # EventBridge-native fallback (alarmData.*)
    ad = event.get("alarmData", {})
    st = ad.get("state", {})
    cfg = ad.get("configuration", {})
    metric_info = ""
    log_group = ""
    metrics = cfg.get("metrics", [])
    if metrics:
        m = metrics[0].get("metricStat", {}).get("metric", {})
        metric_info = f"{m.get('namespace','')}/{m.get('name','')}"
        log_group = (m.get("dimensions", {}) or {}).get("LogGroup", "")
    return {
        "name": ad.get("alarmName", "Unknown"),
        "state": st.get("value", "ALARM"),
        "reason": st.get("reason", ""),
        "timestamp": st.get("timestamp", ""),
        "description": cfg.get("description") or "",
        "region": event.get("region", ""),
        "account": event.get("accountId", ""),
        "metric": metric_info,
        "log_group": log_group,
    }


def _region_from_arn(arn):
    # arn:aws:cloudwatch:<region>:<acct>:alarm:<name>
    parts = arn.split(":")
    return parts[3] if len(parts) > 3 else ""


def handler(event, context):
    print(f"Received event: {json.dumps(event)}")

    a = _extract_alarm(event)
    alarm_name = a["name"]
    new_state = a["state"]
    reason = a["reason"]
    timestamp = a["timestamp"]
    alarm_description = a["description"]
    region = a["region"]
    account_id = a["account"]
    metric_info = a["metric"]
    log_group = a["log_group"]

    if new_state != "ALARM":
        return {"statusCode": 200, "body": f"Not in ALARM state (state={new_state})"}

    title = f"Auto-Heal alarm: {alarm_name}"

    description = (
        f"CloudWatch alarm '{alarm_name}' entered ALARM.\n"
        f"Account: {account_id}\n"
        f"Region: {region}\n"
        f"State reason: {reason}\n"
        f"Alarm description: {alarm_description}\n"
        f"Metric: {metric_info}\n"
        f"Log group: {log_group}\n"
        f"Timestamp: {timestamp}\n\n"
        f"Investigate the breaching metric, correlate CloudWatch logs for the "
        f"affected auto-heal component, and recommend remediation."
    )

    # NOTE: `reference` is intentionally OMITTED. It is optional on
    # create_backlog_task, and its `system` field is a constrained enum of known
    # data-plane service names ("CloudWatch" is rejected with "Unknown data plane
    # service name"), while including it also forces referenceUrl + associationId.
    # All the alarm context the investigation needs is already in `description`
    # (including the CloudWatch console deep link below), so we skip `reference`
    # rather than depend on an undocumented enum.
    if region:
        description += (
            f"\nCloudWatch console: "
            f"https://{region}.console.aws.amazon.com/cloudwatch/home"
            f"?region={region}#alarmsV2:alarm/{alarm_name}"
        )

    request = {
        "agentSpaceId": AGENT_SPACE_ID,
        "taskType": "INVESTIGATION",
        "title": title,
        "description": description,
        "priority": "HIGH",
    }

    print(f"create_backlog_task request: {json.dumps(request)}")
    resp = _devops_client().create_backlog_task(**request)
    # Strip anything non-serialisable before logging.
    printable = {k: v for k, v in resp.items() if k != "ResponseMetadata"}
    print(f"create_backlog_task response: {json.dumps(printable, default=str)}")

    return {"statusCode": 200, "body": "Investigation backlog task created"}
