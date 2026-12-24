import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as cloudwatch_actions from "aws-cdk-lib/aws-cloudwatch-actions";
import * as sns from "aws-cdk-lib/aws-sns";
import * as sns_subscriptions from "aws-cdk-lib/aws-sns-subscriptions";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as iot from "aws-cdk-lib/aws-iot";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as xray from "aws-cdk-lib/aws-xray";
import * as path from "path";
import { Construct } from "constructs";

export interface ObservabilityStackProps extends cdk.StackProps {
  /**
   * Instance id of the WebRTC server host (tag Name=auto-heal-webrtc-server)
   * used ONLY for the EC2 StatusCheckFailed alarm. There is no hardcoded
   * fallback: pass it with `-c webrtcServerInstanceId=<i-...>`. When omitted the
   * webrtc-server EC2 StatusCheckFailed alarm is skipped (the log-based crash-loop
   * alarm still works, since it keys off the log group, not the id). The disk alarm also
   * needs it: the CloudWatch agent's disk metric carries InstanceId as a dimension.
   */
  readonly webrtcServerInstanceId?: string;
  /** Disk device/fstype dimensions of the host's "/" disk metric (defaults nvme0n1p1 / ext4). */
  readonly webrtcServerDiskDevice?: string;
  readonly webrtcServerDiskFstype?: string;
  /**
   * OPTIONAL: an existing AWS DevOps Agent agent space id that investigations are
   * filed against (create-backlog-task). When unset, the DevOps Agent integration
   * (Lambda + SNS subscription) is not created and alarms notify the SNS topic only.
   * Set with `-c devopsAgentSpaceId=<id>`.
   */
  readonly devopsAgentSpaceId?: string;
  /**
   * Region the DevOps Agent agent space lives in (default: this stack's region).
   * The Lambda runs in this stack's region and may call the agent space
   * cross-region. Set with `-c devopsAgentRegion=<region>`.
   */
  readonly devopsAgentRegion?: string;
  /**
   * The agent space's EventChannel association id. create_backlog_task's
   * `reference` requires an associationId; this links the investigation task to
   * the agent space's event channel. Override with `-c devopsEventChannelAssociationId=<id>`.
   */
  readonly devopsEventChannelAssociationId?: string;
  /**
   * Whether to also create the robot's SSM hybrid activation (AWS::SSM::Activation).
   * Defaults to false: that CloudFormation resource type is not supported in every
   * region, so the robot is normally registered with `aws ssm create-activation`
   * using the AutoHeal-SSMServiceRole-<region> role this stack always creates.
   * Set `-c enableRobotSsmActivation=true` only where the resource type exists.
   */
  readonly enableRobotSsmActivation?: boolean;

  // ─── EdgeFullDeployStage comprehensive-monitoring props (all optional) ──────
  // Every id/name below is gated: a missing optional value skips ONLY that
  // alarm, never breaks synth. NONE are region/account literals.

  /**
   * API Gateway WebSocket API id for the agent chat transport (AgenticStack).
   * Default: resolved at deploy time from the SSM parameter
   * /auto-heal/agentic/ws-api-id that AgenticStack publishes. Override with
   * `-c agentWsApiId=<id>`.
   */
  readonly agentWsApiId?: string;
  /**
   * SageMaker endpoint name for the Cosmos 3 planner/detector. Defaults to the
   * live name; override with `-c cosmos3EndpointName=<name>`. The endpoint is
   * deleted nightly for cost, so its alarms treat missing data as NOT breaching.
   */
  readonly cosmos3EndpointName?: string;
  /**
   * Instance id of the coturn TURN-relay host (WebrtcStack) for the EC2
   * StatusCheckFailed alarm. NO default — pass `-c coturnInstanceId=<i-...>` or
   * the coturn status-check alarm is skipped (same pattern as
   * webrtcServerInstanceId).
   */
  readonly coturnInstanceId?: string;
}

/**
 * Build ObservabilityStack props from CDK context — shared by the flat
 * `-c stack=observability` selector and EdgeFullDeployStage so both wire the
 * same flags. DevOps Agent ids default to the existing agent space; instance /
 * API ids have NO default (their alarms are skipped when absent).
 */
export function observabilityPropsFromContext(
  node: Construct["node"],
  overrides: Partial<ObservabilityStackProps> = {}
): Omit<ObservabilityStackProps, keyof cdk.StackProps> {
  const ctx = (k: string) => node.tryGetContext(k) as string | undefined;
  const ssmActivation = node.tryGetContext("enableRobotSsmActivation");
  return {
    devopsAgentSpaceId: ctx("devopsAgentSpaceId"),
    devopsAgentRegion: ctx("devopsAgentRegion"),
    devopsEventChannelAssociationId: ctx("devopsEventChannelAssociationId"),
    webrtcServerInstanceId: ctx("webrtcServerInstanceId"),
    webrtcServerDiskDevice: ctx("webrtcServerDiskDevice"),
    webrtcServerDiskFstype: ctx("webrtcServerDiskFstype"),
    coturnInstanceId: ctx("coturnInstanceId"),
    agentWsApiId: ctx("agentWsApiId"),
    cosmos3EndpointName: ctx("cosmos3EndpointName"),
    enableRobotSsmActivation: ssmActivation === "true" || ssmActivation === true,
    ...overrides,
  };
}

/**
 * ObservabilityStack: Robot + WebRTC-server-host health monitoring, alerting,
 * and automated DevOps Agent investigation.
 *
 * Region/account portable — deploys to any region (e.g. eu-central-1) with no
 * hardcoded region/account/instance ids.
 *
 * - SSM Hybrid Activation for Orin Nano
 * - CloudWatch Log Group + Metric Filters for gst-webrtc-master (robot)
 * - CloudWatch Log Group + crash-loop/disk alarms for the WebRTC server host
 * - IoT Rules forwarding battery/system health to CloudWatch Metrics
 * - EC2 StatusCheckFailed alarm for the WebRTC server host
 * - CloudWatch Alarms with SNS + DevOps Agent Lambda (create-backlog-task) actions
 * - CloudWatch Dashboard for robot health overview
 */
export class ObservabilityStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ObservabilityStackProps) {
    super(scope, id, props);

    const metricNamespace = "AutoHeal/Robot";
    const webrtcNamespace = "AutoHeal/WebRTCServer";

    // ─── SSM Hybrid Activation (robot; region-gated) ─────────────────────────
    // AWS::SSM::Activation is not a CloudFormation-supported type in every region
    // (eu-central-1 rejects it with "Unrecognized resource types"), and the Orin
    // Nano is normally registered via the CLI (see README). So this is created
    // ONLY when explicitly enabled, so the stack deploys in any region.
    // The service role is always created so the robot can be registered from the CLI
    // (`aws ssm create-activation --iam-role AutoHeal-SSMServiceRole-<region>`) in any
    // region. CloudWatchAgentServerPolicy lets the robot's CloudWatch agent ship logs
    // with the activation's credentials.
    const ssmRole = new iam.Role(this, "SSMServiceRole", {
      roleName: `AutoHeal-SSMServiceRole-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("ssm.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "AmazonSSMManagedInstanceCore"
        ),
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "CloudWatchAgentServerPolicy"
        ),
      ],
    });
    new cdk.CfnOutput(this, "RobotSsmServiceRoleName", {
      value: ssmRole.roleName,
      description: "IAM role for `aws ssm create-activation --iam-role` (robot registration)",
    });
    if (props.enableRobotSsmActivation) {

      const activation = new cdk.CfnResource(this, "HybridActivation", {
        type: "AWS::SSM::Activation",
        properties: {
          IamRole: ssmRole.roleName,
          RegistrationLimit: 5,
          DefaultInstanceName: "auto-heal-orin-nano",
        },
      });

      new cdk.CfnOutput(this, "ActivationId", {
        value: activation.getAtt("ActivationId").toString(),
        description: "SSM Hybrid Activation ID",
      });
      new cdk.CfnOutput(this, "ActivationCode", {
        value: activation.getAtt("ActivationCode").toString(),
        description: "SSM Hybrid Activation Code (use immediately)",
      });
    }

    // ─── CloudWatch Log Group ────────────────────────────────────────────────

    const logGroup = new logs.LogGroup(this, "RobotLogGroup", {
      logGroupName: "/auto-heal/robot/gst-webrtc-master",
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ─── Robot log delivery (MQTT → CloudWatch Logs) ─────────────────────────
    // The robot's com.autoheal.LogForwarder (src/edge, 1.1.0) tails
    // gst_webrtc_master.log and publishes batches to auto-heal/logs/webrtc on the
    // ACTIVE backend's IoT Core, using the device certificate (no AWS keys on the
    // robot). This rule lands them in the log group above, where the metric filters
    // below (ICE, MQTT, errors, commands) and their alarms read them. It used to exist
    // only in us-east-2, created by hand, so no other backend received robot logs.
    const iotLogsRole = new iam.Role(this, "IotRobotLogsRole", {
      roleName: `auto-heal-iot-robot-logs-role-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });
    iotLogsRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"],
        resources: [logGroup.logGroupArn, `${logGroup.logGroupArn}:*`],
      })
    );
    new iot.CfnTopicRule(this, "RobotLogsToCloudWatchRule", {
      ruleName: "auto_heal_logs_to_cloudwatch",
      topicRulePayload: {
        sql: "SELECT * FROM 'auto-heal/logs/webrtc'",
        awsIotSqlVersion: "2016-03-23",
        ruleDisabled: false,
        actions: [
          {
            cloudwatchLogs: {
              logGroupName: logGroup.logGroupName,
              roleArn: iotLogsRole.roleArn,
              batchMode: false,
            },
          },
        ],
      },
    });

    // ─── Metric Filters ──────────────────────────────────────────────────────

    const metricFilters: {
      id: string;
      pattern: string;
      metricName: string;
    }[] = [
      {
        id: "ICEConnectionFailed",
        pattern: '"ICE_CONNECTION_STATE_FAILED"',
        metricName: "ICEConnectionFailed",
      },
      {
        id: "ICEConnectionSuccess",
        pattern: '"ICE_CONNECTION_STATE_CONNECTED"',
        metricName: "ICEConnectionSuccess",
      },
      {
        id: "MQTTConnected",
        pattern: '"MQTT: connected"',
        metricName: "MQTTConnected",
      },
      {
        id: "MQTTConnectionFailed",
        pattern: '"MQTT: connection failed" OR "MQTT: connect failed"',
        metricName: "MQTTConnectionFailed",
      },
      {
        id: "WebRTCPipelinePlaying",
        pattern: '"Pipeline PLAYING"',
        metricName: "WebRTCPipelinePlaying",
      },
      {
        id: "PythonErrors",
        pattern: '"Traceback" OR "Error" OR "Exception"',
        metricName: "Errors",
      },
      {
        id: "MoveCommand",
        pattern: '"MQTT move:"',
        metricName: "MoveCommands",
      },
      {
        id: "GraspCommand",
        pattern: '"MQTT grasp:"',
        metricName: "GraspCommands",
      },
      {
        id: "ArmCommand",
        pattern: '"MQTT arm:"',
        metricName: "ArmCommands",
      },
      {
        id: "LogHeartbeat",
        pattern: "",
        metricName: "LogHeartbeat",
      },
    ];

    for (const mf of metricFilters) {
      new logs.MetricFilter(this, `MetricFilter${mf.id}`, {
        logGroup,
        filterPattern: mf.pattern
          ? logs.FilterPattern.literal(mf.pattern)
          : logs.FilterPattern.allEvents(),
        metricNamespace,
        metricName: mf.metricName,
        metricValue: "1",
        defaultValue: 0,
      });
    }

    // ─── WebRTC server host log group ────────────────────────────────────────
    // Ships /var/log/syslog + the webrtc-viewer journald output from the WebRTC
    // server EC2 host (the CloudWatch agent config written in that host's
    // userdata targets this exact log group name). This is the coverage gap that
    // let the 199GB /var/log/syslog disk-fill incident go uncaught: the host had
    // NO cloud log/metric coverage at all.
    // The CloudWatch agent on the WebRTC host creates this group on first boot —
    // usually BEFORE this stack deploys (it is last in the stage) — so CFN cannot
    // own it by name ("already exists"). LogRetention ensures it exists and sets
    // retention whether or not the agent created it first; filters reference it
    // by name. (Previously-owned groups were switched to RETAIN first, so moving
    // off the owned LogGroup never deletes existing logs.)
    const webrtcLogGroupName = "/auto-heal/webrtc-server";
    const webrtcLogRetention = new logs.LogRetention(this, "WebRTCServerLogRetention", {
      logGroupName: webrtcLogGroupName,
      retention: logs.RetentionDays.ONE_WEEK,
    });
    const webrtcLogGroup = logs.LogGroup.fromLogGroupName(
      this,
      "WebRTCServerLogGroupRef",
      webrtcLogGroupName
    );

    // Crash-loop / disk-fill signature: "No space left on device" (the disk is
    // full) OR systemd scheduling a webrtc-viewer restart (the crash loop that
    // fed the log flood).
    const crashLoopFilter = new logs.MetricFilter(this, "WebRTCViewerCrashLoopFilter", {
      logGroup: webrtcLogGroup,
      filterPattern: logs.FilterPattern.literal(
        '"No space left on device" ?"webrtc-viewer.service: Scheduled restart"'
      ),
      metricNamespace: webrtcNamespace,
      metricName: "ViewerCrashLoop",
      metricValue: "1",
      defaultValue: 0,
    });
    crashLoopFilter.node.addDependency(webrtcLogRetention); // group must exist first

    // ─── IoT Rules → CloudWatch Metrics ──────────────────────────────────────

    // Role/dashboard names are account-GLOBAL: region-qualify them so every
    // region's ObservabilityStack can coexist.
    const iotCwRole = new iam.Role(this, "IotCloudWatchRole", {
      roleName: `auto-heal-iot-cloudwatch-role-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });
    iotCwRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
      })
    );

    const iotRules: {
      id: string;
      ruleName: string;
      sql: string;
      metricValue: string;
      metricName: string;
      unit?: string;
    }[] = [
      {
        id: "BatteryRule",
        ruleName: "auto_heal_battery_to_cloudwatch",
        sql: "SELECT * FROM 'auto-heal/battery' WHERE data.data > 0",
        metricValue: "${data.data}",
        metricName: "BatteryVoltage",
      },
      {
        id: "CpuRule",
        ruleName: "auto_heal_cpu_to_cloudwatch",
        sql: "SELECT * FROM 'auto-heal/system/health'",
        metricValue: "${cpu_percent}",
        metricName: "cpu_usage_percent",
        unit: "Percent",
      },
      {
        id: "MemoryRule",
        ruleName: "auto_heal_memory_to_cloudwatch",
        sql: "SELECT * FROM 'auto-heal/system/health'",
        metricValue: "${mem_used_percent}",
        metricName: "mem_used_percent",
        unit: "Percent",
      },
      {
        id: "DiskRule",
        ruleName: "auto_heal_disk_to_cloudwatch",
        sql: "SELECT * FROM 'auto-heal/system/health'",
        metricValue: "${disk_used_percent}",
        metricName: "disk_used_percent",
        unit: "Percent",
      },
      {
        id: "TemperatureRule",
        ruleName: "auto_heal_temperature_to_cloudwatch",
        sql: "SELECT * FROM 'auto-heal/system/health'",
        metricValue: "${temperature_max_c}",
        metricName: "temperature_max_c",
        unit: "None",
      },
    ];

    for (const rule of iotRules) {
      new iot.CfnTopicRule(this, rule.id, {
        ruleName: rule.ruleName,
        topicRulePayload: {
          sql: rule.sql,
          awsIotSqlVersion: "2016-03-23",
          ruleDisabled: false,
          actions: [
            {
              cloudwatchMetric: {
                roleArn: iotCwRole.roleArn,
                metricNamespace: metricNamespace,
                metricName: rule.metricName,
                metricValue: rule.metricValue,
                metricUnit: rule.unit || "None",
                // No metricTimestamp: CloudWatch then stamps the datapoint at ingestion.
                // It was "${timestamp()}", which is MILLISECONDS — the action expects
                // seconds, so every datapoint was ~1000x in the future and rejected
                // ("more than two hours in the future"); these metrics never existed.
              },
            },
          ],
        },
      });
    }

    // ─── SNS Topic ───────────────────────────────────────────────────────────

    const alarmTopic = new sns.Topic(this, "AlarmTopic", {
      topicName: "auto-heal-robot-alarms",
    });

    // ─── DevOps Agent Lambda (create-backlog-task) ───────────────────────────
    // On a CloudWatch alarm this Lambda files an INVESTIGATION backlog task in
    // an existing DevOps Agent agent space (devopsAgentSpaceId) via
    // devops-agent:CreateBacklogTask. This replaces the previous external
    // Bearer-token webhook (no Secrets Manager dependency, no external endpoint).
    // The agent space id + its region are passed as env vars — never hardcoded in
    // the Lambda.
    // Optional: only when an agent space is supplied. Without it, alarms notify the
    // SNS topic only (subscribe your own email/chat/pager endpoint to it).
    const devopsRegion = props.devopsAgentRegion ?? this.region;
    let devopsLambda: lambda.Function | undefined;
    if (props.devopsAgentSpaceId) {
      const devopsLambdaRole = new iam.Role(this, "DevOpsLambdaRole", {
        roleName: `auto-heal-devops-agent-lambda-role-${cdk.Aws.REGION}`,
        assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
        managedPolicies: [
          iam.ManagedPolicy.fromAwsManagedPolicyName(
            "service-role/AWSLambdaBasicExecutionRole"
          ),
          iam.ManagedPolicy.fromAwsManagedPolicyName("CloudWatchReadOnlyAccess"),
        ],
      });
      // Scoped to the specific agent space ARN in its own region/account. The ARN
      // IMPORTANT: the IAM action prefix and ARN service are "aidevops" — NOT the
      // boto3/CLI client name "devops-agent". The agent space ARN is
      // arn:aws:aidevops:<region>:<account>:agentspace/<id> (note: "agentspace",
      // not "agent-space"). Confirmed from the live AccessDenied error.
      const agentSpaceArn = `arn:aws:aidevops:${devopsRegion}:${cdk.Aws.ACCOUNT_ID}:agentspace/${props.devopsAgentSpaceId!}`;
      devopsLambdaRole.addToPolicy(
        new iam.PolicyStatement({
          actions: ["aidevops:CreateBacklogTask"],
          resources: [agentSpaceArn],
        })
      );

      devopsLambda = new lambda.Function(this, "DevOpsAgentWebhook", {
        functionName: "auto-heal-devops-agent-webhook",
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: "index.handler",
        code: lambda.Code.fromAsset(
          path.join(__dirname, "../../src/cloud/observability/lambda")
        ),
        timeout: cdk.Duration.seconds(30),
        memorySize: 128,
        role: devopsLambdaRole,
        environment: {
          DEVOPS_AGENT_SPACE_ID: props.devopsAgentSpaceId!,
          DEVOPS_AGENT_REGION: devopsRegion,
          DEVOPS_EVENT_CHANNEL_ASSOCIATION_ID:
            props.devopsEventChannelAssociationId ?? "",
        },
      });
    }

    // ─── CloudWatch Alarms ───────────────────────────────────────────────────

    const snsAction = new cloudwatch_actions.SnsAction(alarmTopic);
    // The DevOps Agent Lambda is invoked via a SINGLE SNS subscription — NOT a
    // per-alarm LambdaAction. Each per-alarm LambdaAction adds a Lambda resource
    // permission, and with 40 alarms that blew past Lambda's 20480-byte resource
    // policy limit ("The final policy size is bigger than the limit"). Fanning
    // every alarm through SNS (SnsAction) and subscribing the Lambda to the topic
    // once keeps a single permission and is the standard pattern.
    if (devopsLambda) {
      alarmTopic.addSubscription(
        new sns_subscriptions.LambdaSubscription(devopsLambda)
      );
    }

    // ICE Connection Failed: Sum >= 2 in 5min
    const iceFailedAlarm = new cloudwatch.Alarm(this, "ICEConnectionFailed", {
      alarmName: "auto-heal-ice-connection-failed",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "ICEConnectionFailed",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 2,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });
    iceFailedAlarm.addAlarmAction(snsAction);

    // WebRTC Stream Down: ICEConnectionSuccess Sum <= 0 in 10min, missing = breaching
    const streamDownAlarm = new cloudwatch.Alarm(this, "WebRTCStreamDown", {
      alarmName: "auto-heal-webrtc-stream-down",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "ICEConnectionSuccess",
        statistic: "Sum",
        period: cdk.Duration.minutes(10),
      }),
      threshold: 0,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.LESS_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });
    streamDownAlarm.addAlarmAction(snsAction);

    // MQTT Connection Failed: Sum >= 1 in 5min
    const mqttFailedAlarm = new cloudwatch.Alarm(this, "MQTTConnectionFailed", {
      alarmName: "auto-heal-mqtt-connection-failed",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "MQTTConnectionFailed",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });
    mqttFailedAlarm.addAlarmAction(snsAction);

    // High Error Rate: Errors Sum >= 10 in 5min
    const errorRateAlarm = new cloudwatch.Alarm(this, "HighErrorRate", {
      alarmName: "auto-heal-high-error-rate",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "Errors",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 10,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });
    errorRateAlarm.addAlarmAction(snsAction);

    // Robot Offline: cpu_usage_percent Average < 0 in 5min, 2 periods, missing = breaching
    const robotOfflineAlarm = new cloudwatch.Alarm(this, "RobotOffline", {
      alarmName: "auto-heal-robot-offline",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "cpu_usage_percent",
        statistic: "Average",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 0,
      evaluationPeriods: 2,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });
    robotOfflineAlarm.addAlarmAction(snsAction);

    // Disk Space Critical: disk_used_percent Average >= 90 in 5min, 2 periods
    const diskAlarm = new cloudwatch.Alarm(this, "DiskSpaceCritical", {
      alarmName: "auto-heal-disk-space-critical",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "disk_used_percent",
        statistic: "Average",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 90,
      evaluationPeriods: 2,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });
    diskAlarm.addAlarmAction(snsAction);

    // Memory Critical: mem_used_percent Average >= 85 in 5min, 2 periods
    const memoryAlarm = new cloudwatch.Alarm(this, "MemoryCritical", {
      alarmName: "auto-heal-memory-critical",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "mem_used_percent",
        statistic: "Average",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 85,
      evaluationPeriods: 2,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });
    memoryAlarm.addAlarmAction(snsAction);

    // Battery Low: BatteryVoltage Average < 11 in 5min, 2 periods
    const batteryAlarm = new cloudwatch.Alarm(this, "BatteryLow", {
      alarmName: "auto-heal-battery-low",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: "BatteryVoltage",
        statistic: "Average",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 11,
      evaluationPeriods: 2,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
    });
    batteryAlarm.addAlarmAction(snsAction);

    // ─── WebRTC server host alarms ───────────────────────────────────────────
    // These are the gap that let the 199GB disk-fill outage go uncaught.

    // Viewer crash-loop / disk-fill: ViewerCrashLoop Sum >= 3 in 5min.
    const webrtcCrashLoopAlarm = new cloudwatch.Alarm(
      this,
      "WebRTCServerViewerCrashLoop",
      {
        alarmName: "auto-heal-webrtc-server-viewer-crash-loop",
        metric: new cloudwatch.Metric({
          namespace: webrtcNamespace,
          metricName: "ViewerCrashLoop",
          statistic: "Sum",
          period: cdk.Duration.minutes(5),
        }),
        threshold: 3,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      }
    );
    webrtcCrashLoopAlarm.addAlarmAction(snsAction);

    // Disk usage on "/" (reported by the CloudWatch agent on the host): used_percent
    // Average >= 85 in 5min, 2 periods. The agent publishes disk_used_percent with
    // FOUR dimensions — path, InstanceId (append_dimensions), device, fstype — so a
    // metric with only `path` never matched (no data, alarm could not fire). The
    // alarm needs the exact set; without webrtcServerInstanceId it is skipped and the
    // dashboard uses a SEARCH over the namespace instead.
    const webrtcDiskDims = props.webrtcServerInstanceId
      ? {
          path: "/",
          InstanceId: props.webrtcServerInstanceId,
          device: props.webrtcServerDiskDevice ?? "nvme0n1p1",
          fstype: props.webrtcServerDiskFstype ?? "ext4",
        }
      : undefined;
    const webrtcDiskMetric = (period: cdk.Duration): cloudwatch.IMetric =>
      webrtcDiskDims
        ? new cloudwatch.Metric({
            namespace: webrtcNamespace,
            metricName: "disk_used_percent",
            statistic: "Average",
            period,
            dimensionsMap: webrtcDiskDims,
            label: "disk_used_percent /",
          })
        : new cloudwatch.MathExpression({
            expression: `SEARCH('{${webrtcNamespace},InstanceId,device,fstype,path} MetricName="disk_used_percent" path="/"', 'Average', ${period.toSeconds()})`,
            label: "disk_used_percent /",
            period,
          });
    let webrtcDiskAlarm: cloudwatch.Alarm | undefined;
    if (webrtcDiskDims) {
      webrtcDiskAlarm = new cloudwatch.Alarm(this, "WebRTCServerDiskCritical", {
        alarmName: "auto-heal-webrtc-server-disk-critical",
        metric: webrtcDiskMetric(cdk.Duration.minutes(5)),
        threshold: 85,
        evaluationPeriods: 2,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      });
      webrtcDiskAlarm.addAlarmAction(snsAction);
    }

    // EC2 StatusCheckFailed for the WebRTC server host. Requires the instance id
    // (no hardcoded fallback): skipped entirely when not provided.
    let webrtcStatusCheckAlarm: cloudwatch.Alarm | undefined;
    if (props.webrtcServerInstanceId) {
      webrtcStatusCheckAlarm = new cloudwatch.Alarm(
        this,
        "WebRTCServerStatusCheckFailed",
        {
          alarmName: "auto-heal-webrtc-server-status-check-failed",
          metric: new cloudwatch.Metric({
            namespace: "AWS/EC2",
            metricName: "StatusCheckFailed",
            statistic: "Maximum",
            period: cdk.Duration.minutes(1),
            dimensionsMap: { InstanceId: props.webrtcServerInstanceId },
          }),
          threshold: 1,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        }
      );
      webrtcStatusCheckAlarm.addAlarmAction(snsAction);
    }

    // ═══════════════════════════════════════════════════════════════════════
    // EdgeFullDeployStage comprehensive monitoring + tracing (ADDITIVE)
    // ═══════════════════════════════════════════════════════════════════════
    // Covers the 11 stacks deployed by EdgeFullDeployStage — Network, Shared-
    // Storage, Kvs, Greengrass, IotRule, StatusBus, KnowledgeBase, Viewer,
    // Webrtc, Detect, Agentic — by alarming on the live AWS-service metrics they
    // emit (Lambda, API Gateway WS, SageMaker, DynamoDB, EC2, AgentCore logs).
    // All metrics are referenced by cloudwatch.Metric with stable product names
    // (no cross-stack Function/Table imports), so a missing resource never breaks
    // synth. Every alarm fans out to BOTH the SNS topic and the DevOps Agent
    // Lambda, exactly like the alarms above.

    // Collects every new alarm so the dashboard's status widget can show them.
    const edgeAlarms: cloudwatch.IAlarm[] = [];

    // Helper: wire BOTH existing actions onto an alarm and track it.
    const wireAlarm = (alarm: cloudwatch.Alarm): cloudwatch.Alarm => {
      alarm.addAlarmAction(snsAction);
      edgeAlarms.push(alarm);
      return alarm;
    };

    // ─── 1. Lambda health (Errors + Throttles) for the request-path Lambdas ──
    // devops-agent-webhook (this stack's own alarm handler) is deliberately
    // EXCLUDED to avoid an alarm→Lambda→alarm feedback loop.
    const monitoredLambdas = [
      "auto-heal-agent-ws-handler",
      "auto-heal-detect-object",
      "auto-heal-training-verifier",
      "auto-heal-cosmos3-provision",
      "auto-heal-provision-endpoint",
      "auto-heal-frame-proxy",
      `auto-heal-frame-cookie-${this.region}`,
    ];

    const lambdaMetric = (
      fn: string,
      metricName: string,
      statistic = "Sum"
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/Lambda",
        metricName,
        statistic,
        period: cdk.Duration.minutes(5),
        dimensionsMap: { FunctionName: fn },
      });

    // A stable, unique CFN logical id / alarm name slug per function.
    const slug = (fn: string): string =>
      fn
        .replace(/[^a-zA-Z0-9]+/g, " ")
        .trim()
        .split(" ")
        .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
        .join("");

    for (const fn of monitoredLambdas) {
      const s = slug(fn);
      wireAlarm(
        new cloudwatch.Alarm(this, `LambdaErrors${s}`, {
          alarmName: `auto-heal-lambda-errors-${fn}`,
          metric: lambdaMetric(fn, "Errors"),
          threshold: 1,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        })
      );
      wireAlarm(
        new cloudwatch.Alarm(this, `LambdaThrottles${s}`, {
          alarmName: `auto-heal-lambda-throttles-${fn}`,
          metric: lambdaMetric(fn, "Throttles"),
          threshold: 1,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        })
      );
    }

    // ─── 2. API Gateway WebSocket (agent chat transport, AgenticStack) ───────
    // ApiId: -c agentWsApiId, else resolved at deploy time from the SSM parameter
    // AgenticStack publishes (deploy AgenticStack first).
    const agentWsApiId =
      props.agentWsApiId ??
      ssm.StringParameter.valueForStringParameter(this, "/auto-heal/agentic/ws-api-id");
    const apiGwMetric = (
      metricName: string,
      statistic: string
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/ApiGateway",
        metricName,
        statistic,
        period: cdk.Duration.minutes(5),
        dimensionsMap: { ApiId: agentWsApiId },
      });

    wireAlarm(
      new cloudwatch.Alarm(this, "AgentWs5xx", {
        alarmName: "auto-heal-agent-ws-5xx",
        metric: apiGwMetric("5xx", "Sum"),
        threshold: 5,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      })
    );
    // IntegrationError (count) — the integration (Lambda) failing to respond.
    wireAlarm(
      new cloudwatch.Alarm(this, "AgentWsIntegrationError", {
        alarmName: "auto-heal-agent-ws-integration-error",
        metric: apiGwMetric("IntegrationError", "Sum"),
        threshold: 5,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      })
    );
    // IntegrationLatency p99 high (ms) — a slow agent turn.
    wireAlarm(
      new cloudwatch.Alarm(this, "AgentWsIntegrationLatency", {
        alarmName: "auto-heal-agent-ws-integration-latency",
        metric: apiGwMetric("IntegrationLatency", "p99"),
        threshold: 120000,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      })
    );

    // ─── 3. SageMaker endpoint (Cosmos 3 planner/detector) ───────────────────
    // Deleted nightly for cost → missing data must NOT breach.
    const cosmos3EndpointName =
      props.cosmos3EndpointName ?? "cosmos3-nano-realtime";
    const sagemakerMetric = (
      metricName: string,
      statistic: string
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/SageMaker",
        metricName,
        statistic,
        period: cdk.Duration.minutes(5),
        dimensionsMap: {
          EndpointName: cosmos3EndpointName,
          VariantName: "AllTraffic",
        },
      });

    wireAlarm(
      new cloudwatch.Alarm(this, "Cosmos3Invocation5xx", {
        alarmName: "auto-heal-cosmos3-invocation-5xx",
        metric: sagemakerMetric("Invocation5XXErrors", "Sum"),
        threshold: 1,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      })
    );
    wireAlarm(
      new cloudwatch.Alarm(this, "Cosmos3ModelLatency", {
        alarmName: "auto-heal-cosmos3-model-latency",
        // SageMaker ModelLatency is microseconds; 10s = 10_000_000 µs.
        metric: sagemakerMetric("ModelLatency", "p99"),
        threshold: 10_000_000,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      })
    );

    // ─── 4. DynamoDB tables (StatusBus + Agentic) ────────────────────────────
    const monitoredTables = [
      "auto-heal-command-status",
      "auto-heal-latest-sensor",
      "auto-heal-websocket-connections",
    ];
    const ddbMetric = (
      table: string,
      metricName: string,
      operation?: string
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/DynamoDB",
        metricName,
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
        dimensionsMap: operation ? { TableName: table, Operation: operation } : { TableName: table },
      });
    // DynamoDB publishes SystemErrors (and ThrottledRequests) per TableName+Operation, only
    // when they happen, and UserErrors account-wide with NO dimensions. The previous
    // TableName-only metrics for those never matched any data (alarms could not fire).
    const DDB_OPS = ["GetItem", "PutItem", "UpdateItem", "DeleteItem", "Query", "Scan"];
    const ddbId = (table: string) => table.replace(/[^a-z0-9]/gi, "").toLowerCase();
    const ddbSystemErrors = (table: string): cloudwatch.MathExpression => {
      const usingMetrics: Record<string, cloudwatch.IMetric> = {};
      const t = ddbId(table);
      DDB_OPS.forEach((op, i) => (usingMetrics[`se${t}${i}`] = ddbMetric(table, "SystemErrors", op)));
      return new cloudwatch.MathExpression({
        expression: DDB_OPS.map((_, i) => `FILL(se${t}${i}, 0)`).join(" + "),
        usingMetrics, label: `SystemErrors ${table}`, period: cdk.Duration.minutes(5),
      });
    };
    const ddbThrottles = (table: string): cloudwatch.MathExpression => {
      const t = ddbId(table);
      return new cloudwatch.MathExpression({
        expression: `FILL(rt${t}, 0) + FILL(wt${t}, 0)`,
        usingMetrics: { [`rt${t}`]: ddbMetric(table, "ReadThrottleEvents"),
                        [`wt${t}`]: ddbMetric(table, "WriteThrottleEvents") },
        label: `Throttles ${table}`, period: cdk.Duration.minutes(5),
      });
    };
    const ddbUserErrors = new cloudwatch.Metric({
      namespace: "AWS/DynamoDB", metricName: "UserErrors", statistic: "Sum",
      period: cdk.Duration.minutes(5), label: "UserErrors (account, all tables)",
    });

    wireAlarm(
      new cloudwatch.Alarm(this, "DdbUserErrorsAccount", {
        alarmName: "auto-heal-ddb-user-errors",
        metric: ddbUserErrors,
        threshold: 5,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      })
    );
    for (const table of monitoredTables) {
      const s = slug(table);
      wireAlarm(
        new cloudwatch.Alarm(this, `DdbSystemErrors${s}`, {
          alarmName: `auto-heal-ddb-system-errors-${table}`,
          metric: ddbSystemErrors(table),
          threshold: 1,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        })
      );
      wireAlarm(
        new cloudwatch.Alarm(this, `DdbThrottled${s}`, {
          alarmName: `auto-heal-ddb-throttled-${table}`,
          metric: ddbThrottles(table),
          threshold: 5,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        })
      );
    }

    // ─── 5. coturn TURN-relay host EC2 StatusCheckFailed (WebrtcStack) ───────
    // Mirrors the webrtc-server status-check alarm. NO default id — skipped when
    // the prop is absent, same pattern as webrtcServerInstanceId.
    if (props.coturnInstanceId) {
      wireAlarm(
        new cloudwatch.Alarm(this, "CoturnStatusCheckFailed", {
          alarmName: "auto-heal-coturn-status-check-failed",
          metric: new cloudwatch.Metric({
            namespace: "AWS/EC2",
            metricName: "StatusCheckFailed",
            statistic: "Maximum",
            period: cdk.Duration.minutes(1),
            dimensionsMap: { InstanceId: props.coturnInstanceId },
          }),
          threshold: 1,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        })
      );
    }

    // ─── 6. KVS signaling channel (auto-heal-rover-webrtc) — SKIPPED ─────────
    // KVS *signaling channels* (WebRTC) publish NO CloudWatch metric that
    // reliably indicates "channel down": the AWS/KinesisVideo namespace only
    // emits metrics for Kinesis Video *streams* (PutMedia/GetMedia fragment
    // metrics), not for the signaling channel used here. There is no honest
    // channel-health metric to alarm on, so NO KVS alarm is created rather than
    // inventing one. The stream path (if a video stream is added later) would be
    // the place to add PutMedia.Success / GetMedia.Success alarms.

    // ─── 7. AgentCore runtime errors — SKIPPED (log-group name not fixed) ────
    // AgentCore runtime logs land in /aws/bedrock-agentcore/runtimes/<runtime-id>/...
    // The runtime id is created by AgenticStack and only known via SSM
    // (/auto-heal/agentcore/runtime-arn) at runtime — it is NOT a value available
    // at THIS stack's synth time, and a metric filter needs a concrete log-group
    // name (wildcards are not supported). Rather than fabricate a log-group name,
    // the AgentCore error metric-filter alarm is intentionally skipped. To enable
    // it later, pass the concrete runtime log-group name as a prop and add a
    // logs.MetricFilter on logs.LogGroup.fromLogGroupName(...) filtering for
    // "ERROR"/"Traceback"/"fetch failed" (>= 5 in 5 min). Lambda-side errors in
    // the request path are already covered by section 1 above.

    // ─── CloudWatch Dashboard ────────────────────────────────────────────────

    // ─── CloudWatch Transaction Search (account + region setting) ────────────
    // Required for AgentCore observability: X-Ray delivers spans (agent, Claude,
    // Cosmos, robot.command) to CloudWatch Logs (aws/spans) and indexes them for
    // search and trace summaries. Account-wide in this region; trace data for every
    // application here is stored this way once enabled. -c enableTransactionSearch=false
    // skips it (e.g. if another stack in the account already owns this setting).
    const tsCtx = this.node.tryGetContext("enableTransactionSearch");
    if (tsCtx !== "false" && tsCtx !== false) {
      const spansPolicy = new logs.CfnResourcePolicy(this, "XRayTransactionSearchLogsPolicy", {
        policyName: `auto-heal-xray-transaction-search-${cdk.Aws.REGION}`,
        policyDocument: cdk.Fn.sub(JSON.stringify({
          Version: "2012-10-17",
          Statement: [{
            Sid: "TransactionSearchXRayAccess",
            Effect: "Allow",
            Principal: { Service: "xray.amazonaws.com" },
            Action: "logs:PutLogEvents",
            Resource: [
              "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:aws/spans:*",
              "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/application-signals/data:*",
            ],
            Condition: {
              ArnLike: { "aws:SourceArn": "arn:${AWS::Partition}:xray:${AWS::Region}:${AWS::AccountId}:*" },
              StringEquals: { "aws:SourceAccount": "${AWS::AccountId}" },
            },
          }],
        })),
      });
      const indexing = Number(this.node.tryGetContext("xraySpanIndexingPercent") ?? 100);
      const tsConfig = new xray.CfnTransactionSearchConfig(this, "XRayTransactionSearch", {
        indexingPercentage: indexing,
      });
      tsConfig.addDependency(spansPolicy);
    }

    const dashboard = new cloudwatch.Dashboard(this, "RobotHealthDashboard", {
      dashboardName: `AutoHeal-Observability-${cdk.Aws.REGION}`,
    });

    // Row 1: Connection Health
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "ICE Connection Events",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "ICEConnectionSuccess",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "ICEConnectionFailed",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
        ],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "MQTT Connection Events",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "MQTTConnected",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "MQTTConnectionFailed",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
        ],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "WebRTC Pipeline & Heartbeat",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "WebRTCPipelinePlaying",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "LogHeartbeat",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
        ],
        width: 8,
      })
    );

    // Row 2: System Health (IoT metrics)
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "CPU Usage (%)",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "cpu_usage_percent",
            statistic: "Average",
            period: cdk.Duration.minutes(1),
          }),
        ],
        width: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Memory Usage (%)",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "mem_used_percent",
            statistic: "Average",
            period: cdk.Duration.minutes(1),
          }),
        ],
        width: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Disk Usage (%)",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "disk_used_percent",
            statistic: "Average",
            period: cdk.Duration.minutes(1),
          }),
        ],
        width: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Temperature (°C)",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "temperature_max_c",
            statistic: "Average",
            period: cdk.Duration.minutes(1),
          }),
        ],
        width: 6,
      })
    );

    // Row 3: Battery & Commands
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Battery Voltage",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "BatteryVoltage",
            statistic: "Average",
            period: cdk.Duration.minutes(1),
          }),
        ],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Robot Commands",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "MoveCommands",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "GraspCommands",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "ArmCommands",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
        ],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Errors",
        left: [
          new cloudwatch.Metric({
            namespace: metricNamespace,
            metricName: "Errors",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
        ],
        width: 8,
      })
    );

    // Row 4: WebRTC server host health
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "WebRTC Server Disk Usage (%)",
        left: [webrtcDiskMetric(cdk.Duration.minutes(1))],
        width: 12,
      }),
      new cloudwatch.GraphWidget({
        title: "WebRTC Server Viewer Crash-Loop Events",
        left: [
          new cloudwatch.Metric({
            namespace: webrtcNamespace,
            metricName: "ViewerCrashLoop",
            statistic: "Sum",
            period: cdk.Duration.minutes(5),
          }),
        ],
        width: 12,
      })
    );

    // ─── EdgeFullDeployStage dashboard rows (ADDITIVE) ───────────────────────

    // Row: Lambdas — errors, throttles, duration for the 7 request-path Lambdas.
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Lambda Errors (Sum)",
        left: monitoredLambdas.map((fn) => lambdaMetric(fn, "Errors")),
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Lambda Throttles (Sum)",
        left: monitoredLambdas.map((fn) => lambdaMetric(fn, "Throttles")),
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Lambda Duration p99 (ms)",
        left: monitoredLambdas.map((fn) =>
          lambdaMetric(fn, "Duration", "p99")
        ),
        width: 8,
      })
    );

    // Row: Agent transport — API GW WebSocket 5xx/latency + DynamoDB health.
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Agent WS API — 5xx & IntegrationError (Sum)",
        left: [apiGwMetric("5xx", "Sum"), apiGwMetric("IntegrationError", "Sum")],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Agent WS API — IntegrationLatency p99 (ms)",
        left: [apiGwMetric("IntegrationLatency", "p99")],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "DynamoDB — errors & throttles (0 = none) and write activity",
        left: [
          ddbUserErrors,
          ...monitoredTables.flatMap((t) => [ddbSystemErrors(t), ddbThrottles(t)]),
        ],
        right: monitoredTables.map((t) =>
          new cloudwatch.Metric({
            namespace: "AWS/DynamoDB", metricName: "ConsumedWriteCapacityUnits",
            statistic: "Sum", period: cdk.Duration.minutes(5),
            dimensionsMap: { TableName: t }, label: `writes ${t}`,
          })
        ),
        width: 8,
      })
    );

    // Row: Inference — Cosmos 3 SageMaker invocations, latency, 5xx.
    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Cosmos 3 Invocations (Sum)",
        left: [sagemakerMetric("Invocations", "Sum")],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Cosmos 3 ModelLatency p99 (µs)",
        left: [sagemakerMetric("ModelLatency", "p99")],
        width: 8,
      }),
      new cloudwatch.GraphWidget({
        title: "Cosmos 3 Invocation 4XX/5XX (Sum)",
        left: [
          sagemakerMetric("Invocation4XXErrors", "Sum"),
          sagemakerMetric("Invocation5XXErrors", "Sum"),
        ],
        width: 8,
      })
    );

    // Row 5: Alarm Status
    const alarmWidgetList: cloudwatch.IAlarm[] = [
      iceFailedAlarm,
      streamDownAlarm,
      mqttFailedAlarm,
      errorRateAlarm,
      robotOfflineAlarm,
      diskAlarm,
      memoryAlarm,
      batteryAlarm,
      webrtcCrashLoopAlarm,
    ];
    if (webrtcDiskAlarm) {
      alarmWidgetList.push(webrtcDiskAlarm);
    }
    if (webrtcStatusCheckAlarm) {
      alarmWidgetList.push(webrtcStatusCheckAlarm);
    }
    // Append every new EdgeFullDeployStage alarm to the status grid.
    alarmWidgetList.push(...edgeAlarms);
    dashboard.addWidgets(
      new cloudwatch.AlarmStatusWidget({
        title: "Alarm Status",
        alarms: alarmWidgetList,
        width: 24,
      })
    );
  }
}
