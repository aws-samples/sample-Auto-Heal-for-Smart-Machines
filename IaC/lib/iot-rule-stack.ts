import * as cdk from "aws-cdk-lib";
import * as iot from "aws-cdk-lib/aws-iot";
import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

export class IotRuleStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    const bucket = s3.Bucket.fromBucketName(
      this,
      "SharedBucket",
      `auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`
    );

    const role = new iam.Role(this, "IotRuleS3Role", {
      // Region-qualified: IAM role names are account-GLOBAL, so a bare
      // "auto-heal-iot-rule-s3-role" collides when this stack is deployed to a
      // second region in the same account (the backend-switch multi-region model).
      // The role is referenced only by this stack's IoT rule in the same region,
      // so suffixing the region is safe and has no external/robot-facing impact.
      roleName: `auto-heal-iot-rule-s3-role-${cdk.Aws.REGION}`,
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
    });

    bucket.grantPut(role);

    new iot.CfnTopicRule(this, "AutoHealToS3Rule", {
      ruleName: "auto_heal_to_s3",
      topicRulePayload: {
        sql: "SELECT *, topic() as mqtt_topic, timestamp() as ts FROM 'auto-heal/#'",
        awsIotSqlVersion: "2016-03-23",
        ruleDisabled: false,
        actions: [
          {
            s3: {
              bucketName: bucket.bucketName,
              key: "iot-data/${topic()}/${timestamp()}.json",
              roleArn: role.roleArn,
              cannedAcl: "private",
            },
          },
        ],
      },
    });
  }
}
