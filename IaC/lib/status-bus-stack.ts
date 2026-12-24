import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iot from "aws-cdk-lib/aws-iot";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";

/**
 * StatusBusStack — event-driven robot→agent status correlation.
 *
 * PROBLEM it removes: the agent's motion tools (pick/move/place) used to learn the
 * robot's terminal outcome by SLEEPING for the worst case, then POLLING S3
 * (ListObjectsV2 + GetObject every ~2s) for the latest status object written by the
 * generic auto_heal_to_s3 IoT rule. That added many seconds of dead time per step and
 * occasionally MISSED the status entirely (S3 list is eventually consistent).
 *
 * REPLACEMENT (push, correlated by command_id):
 *   robot publishes auto-heal/<x>/status { command_id, status, ... }
 *     -> IoT Rule "auto_heal_status_to_ddb" (SELECT ... FROM 'auto-heal/+/status')
 *     -> native DynamoDBv2 action: PutItem keyed by command_id (one item per status)
 *     -> the waiting tool does a strongly-consistent GetItem(command_id) on a tight
 *        (~250ms) interval until its timeout — returning the instant the status lands.
 *
 * The table item carries the full status JSON as top-level attributes (DynamoDBv2
 * maps every message field to an attribute), plus a TTL so items self-expire ~5 min
 * after the command — no janitor, no unbounded growth.
 *
 * No Lambda: the IoT Rule writes to DynamoDB directly. The agent (AgentCore) role is
 * granted GetItem on this table in AgenticStack.
 *
 * REGION/ACCOUNT PORTABLE: table name + rule are region-scoped; the generic
 * auto_heal_to_s3 rule (IotRuleStack) still runs in parallel for the S3 telemetry
 * sink and the backward-compatible fallback path, so this is additive and safe to
 * deploy before the robot firmware echoes command_id.
 */
export class StatusBusStack extends cdk.Stack {
  /** Well-known table name consumers resolve (also published for discovery). */
  public static readonly TABLE_NAME = "auto-heal-command-status";
  /** Latest-value sensor table (lidar scans), keyed by sensor name. */
  public static readonly SENSOR_TABLE_NAME = "auto-heal-latest-sensor";

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Correlation store: PK = command_id (string). On-demand billing (per-task
    // volume is tiny). TTL attribute auto-expires items ~5 min after write.
    const table = new dynamodb.Table(this, "CommandStatusTable", {
      tableName: StatusBusStack.TABLE_NAME,
      partitionKey: { name: "command_id", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      // The data is transient correlation state; destroy with the stack.
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // IoT rule role: write to the status table only.
    const ruleRole = new iam.Role(this, "StatusRuleRole", {
      // Region-qualified (IAM names are account-global; the multi-region backend
      // model deploys this stack per region).
      roleName: `auto-heal-status-rule-role-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });
    table.grantWriteData(ruleRole);

    // SELECT the full status payload plus a computed `ttl` (now + 300s, epoch
    // seconds — the format DynamoDB TTL expects). timestamp() is epoch MILLIS, so
    // divide by 1000. Only messages on an .../status topic are captured.
    new iot.CfnTopicRule(this, "StatusToDdbRule", {
      ruleName: "auto_heal_status_to_ddb",
      topicRulePayload: {
        sql:
          "SELECT *, (timestamp() / 1000) + 300 AS ttl, topic() AS mqtt_topic " +
          "FROM 'auto-heal/+/status'",
        awsIotSqlVersion: "2016-03-23",
        ruleDisabled: false,
        actions: [
          {
            // DynamoDBv2: maps each top-level message field to a table attribute.
            // The message's `command_id` becomes the partition key attribute.
            dynamoDBv2: {
              putItem: { tableName: table.tableName },
              roleArn: ruleRole.roleArn,
            },
          },
        ],
      },
    });

    new cdk.CfnOutput(this, "StatusTableName", {
      value: table.tableName,
      description: "DynamoDB table correlating robot status by command_id",
    });

    // Robot depth replies (auto-heal/depth/response, answering auto-heal/depth/request
    // with per-pixel camera depth). Keyed by the request's request_id so the agent's
    // planner can read the measured depth of each detection with the same GetItem poll
    // it uses for command status. No robot change: the robot already publishes these.
    new iot.CfnTopicRule(this, "DepthToDdbRule", {
      ruleName: "auto_heal_depth_to_ddb",
      topicRulePayload: {
        sql:
          "SELECT *, request_id AS command_id, (timestamp() / 1000) + 300 AS ttl, " +
          "topic() AS mqtt_topic FROM 'auto-heal/depth/response'",
        awsIotSqlVersion: "2016-03-23",
        ruleDisabled: false,
        actions: [
          {
            dynamoDBv2: {
              putItem: { tableName: table.tableName },
              roleArn: ruleRole.roleArn,
            },
          },
        ],
      },
    });

    // --- Latest-sensor table (lidar) -------------------------------------------
    // Lidar is a CONTINUOUS stream (not a command/response), so it is not keyed by
    // command_id. Instead the robot publishes each scan (every ~2s) and an IoT rule
    // OVERWRITES a single fixed-key item per lidar (sensor = "scan0" | "scan1"). The
    // agent's wheel-move safety gate then reads those two keys with a strongly-
    // consistent GetItem — replacing the old S3 ListObjectsV2+GetObject-per-gate on a
    // 30s window (two S3 round-trips before every move). The latest scan always
    // overwrites the same key, so there is never a listing and never a stale-object
    // scan. DynamoDB TTL deletion is LAZY (minutes to days), so it does NOT make a dead feed
    // disappear: the consumer (agentic app.py) must reject a scan older than its max age,
    // computed from ttl - 15s, and fail closed.
    const sensorTable = new dynamodb.Table(this, "LatestSensorTable", {
      tableName: StatusBusStack.SENSOR_TABLE_NAME,
      partitionKey: { name: "sensor", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const sensorRuleRole = new iam.Role(this, "SensorRuleRole", {
      roleName: `auto-heal-sensor-rule-role-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });
    sensorTable.grantWriteData(sensorRuleRole);

    // One rule per lidar. Each SELECT pins a constant `sensor` partition key and a
    // short ttl (now + 15s, epoch seconds); timestamp() is epoch millis. The whole
    // scan payload (topic/timestamp/data) is mapped to attributes by DynamoDBv2.
    for (const scan of ["scan0", "scan1"]) {
      new iot.CfnTopicRule(this, `Sensor_${scan}_Rule`, {
        ruleName: `auto_heal_${scan}_to_ddb`,
        topicRulePayload: {
          sql:
            `SELECT *, '${scan}' AS sensor, (timestamp() / 1000) + 15 AS ttl ` +
            `FROM 'auto-heal/${scan}'`,
          awsIotSqlVersion: "2016-03-23",
          ruleDisabled: false,
          actions: [
            {
              dynamoDBv2: {
                putItem: { tableName: sensorTable.tableName },
                roleArn: sensorRuleRole.roleArn,
              },
            },
          ],
        },
      });
    }

    new cdk.CfnOutput(this, "SensorTableName", {
      value: sensorTable.tableName,
      description: "DynamoDB table holding the latest lidar scan per sensor",
    });
  }
}
