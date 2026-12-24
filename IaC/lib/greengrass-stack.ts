import * as cdk from "aws-cdk-lib";
import * as iot from "aws-cdk-lib/aws-iot";
import * as iam from "aws-cdk-lib/aws-iam";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";

/**
 * GreengrassStack — the robot's Greengrass V2 identity target in ONE account+region.
 *
 * REGION-PORTABLE (multi-backend). The backend-switch feature deploys this stack
 * once PER region backend in the SAME account (e.g. us-east-2 AND eu-central-1).
 * IAM is account-GLOBAL while IoT is REGIONAL, so the two are handled differently:
 *
 *   - The token-exchange IAM role (`GreengrassV2CoreDeviceRole`) and its access
 *     managed policy (`GreengrassV2CoreDeviceRoleAccess`) are GLOBAL and SHARED
 *     across every regional backend. They are created ONCE (by the first region's
 *     deploy, or pre-existing from the original single-region deploy) and only
 *     REFERENCED here — never recreated — so a second region's `cdk deploy` does
 *     not collide with "resource already exists". Set `-c createGreengrassIamRole=true`
 *     on the very first deploy in a brand-new account to create them.
 *
 *   - The role alias, Thing, and IoT policies are REGIONAL and created per backend.
 *     The role alias's ARN is region-specific, so the SHARED role's trust policy
 *     must allow THIS region's role-alias ARN. Because editing the shared role's
 *     trust policy from a second CFN stack would cause cross-stack ownership
 *     conflicts, the trust policy lists all backend regions and is maintained
 *     out-of-band (see README / the one-time `aws iam update-assume-role-policy`
 *     documented for adding a region). This stack asserts the dependency via the
 *     reference below.
 */
export class GreengrassStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // The robot's IoT Thing. Same context key / default as AgenticStack (which lets only this
    // Thing's certificate issue voice commands), so both stacks always agree. deploy.sh passes
    // -c robotThingName=<name> on every call.
    const thingName: string =
      (this.node.tryGetContext("robotThingName") as string | undefined) || "RoverGreengrassCore-19ecdc83368";
    const coreDeviceRoleName = "GreengrassV2CoreDeviceRole";
    const coreDeviceRoleArn = `arn:aws:iam::${cdk.Aws.ACCOUNT_ID}:role/service-role/${coreDeviceRoleName}`;

    // Create the GLOBAL IAM role+policy ONLY on an explicit opt-in (first-ever
    // deploy in a fresh account). Every other deploy — including every additional
    // region backend — REFERENCES the shared role instead, avoiding the global
    // "already exists" collision. Default is to reference.
    // `-c key=true` arrives as the STRING "true" (a strict `=== true` silently never
    // created the role, so a fresh account had no token-exchange role at all).
    const createIamRole = String(this.node.tryGetContext("createGreengrassIamRole")) === "true";

    if (createIamRole) {
      // Token exchange IAM role. The trust policy allows ALL backend regions'
      // role-alias ARNs (ArnLike with a wildcard region segment) so one shared
      // role serves every regional backend.
      const coreDeviceRole = new iam.CfnRole(this, "CoreDeviceRole", {
        roleName: coreDeviceRoleName,
        path: "/service-role/",
        maxSessionDuration: 3600,
        assumeRolePolicyDocument: {
          Version: "2012-10-17",
          Statement: [
            {
              Effect: "Allow",
              Principal: {
                Service: ["iot.amazonaws.com", "credentials.iot.amazonaws.com"],
              },
              Action: "sts:AssumeRole",
              Condition: {
                StringEquals: { "aws:SourceAccount": cdk.Aws.ACCOUNT_ID },
                ArnLike: {
                  // Wildcard region: allow the token-exchange role alias in ANY
                  // region this account runs a backend in (us-east-2, eu-central-1, …).
                  "aws:SourceArn": `arn:aws:iot:*:${cdk.Aws.ACCOUNT_ID}:rolealias/GreengrassV2TokenExchangeCoreDeviceRoleAlias`,
                },
              },
            },
          ],
        },
      });

      // Core device role access policy (CloudWatch Logs) — region-scoped resources
      // so each region's deploy of the policy is additive; created once with the role.
      new iam.CfnManagedPolicy(this, "CoreDeviceRoleAccess", {
        managedPolicyName: "GreengrassV2CoreDeviceRoleAccess",
        path: "/service-role/",
        policyDocument: {
          Version: "2012-10-17",
          Statement: [
            {
              Effect: "Allow",
              Action: [
                "logs:CreateLogStream",
                "logs:PutLogEvents",
                "logs:CreateLogGroup",
                "logs:DescribeLogStreams",
              ],
              Resource: [
                `arn:aws:logs:*:${cdk.Aws.ACCOUNT_ID}:log-group:/aws/greengrass/UserComponent/*`,
                `arn:aws:logs:*:${cdk.Aws.ACCOUNT_ID}:log-group:/aws/greengrass/GreengrassSystemComponent/*`,
              ],
            },
          ],
        },
        roles: [coreDeviceRole.ref],
      });
    }

    // IoT role alias for token exchange (REGIONAL — created per backend, points at
    // the shared global role by ARN).
    new iot.CfnRoleAlias(this, "TokenExchangeRoleAlias", {
      roleAlias: "GreengrassV2TokenExchangeCoreDeviceRoleAlias",
      roleArn: coreDeviceRoleArn,
      credentialDurationSeconds: 3600,
    });

    // IoT Thing
    new iot.CfnThing(this, "GreengrassThing", {
      thingName,
    });

    // Discovery for robot registration (scripts/register-robot.sh reads this, so the robot's
    // identity can be minted without passing the name around).
    new ssm.StringParameter(this, "RobotThingNameParam", {
      parameterName: "/auto-heal/robot/thing-name",
      stringValue: thingName,
      description: "IoT Thing name of the auto-heal robot (GreengrassStack)",
    });

    // IoT policy for the robot's certificate (least privilege).
    //
    // Based on the AWS "Minimal AWS IoT policy for AWS IoT Greengrass V2 core
    // devices", extended with the robot software's own MQTT traffic:
    //   - Connect: the Greengrass Lite nucleus connects as the thing name; the
    //     robot services use "<thing>-<service>" client ids (-webrtc-master,
    //     -rosbridge, -logfwd, -voice, -kvs-overlay); the SystemHealthMonitor
    //     component uses the fixed id "orin-nano-health-monitor".
    //   - Publish/Receive/Subscribe: every robot topic is under auto-heal/, plus
    //     the thing's own $aws/things/<thing>/ topics (Greengrass deployments
    //     through jobs, shadows, health telemetry).
    //   - Greengrass: only the 4 data-plane calls a core device makes. These
    //     actions do not support resource-level permissions, so Resource is "*".
    // When you add a robot service with a new client id or topic prefix, add it here.
    const iotArn = (resource: string) =>
      `arn:${cdk.Aws.PARTITION}:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:${resource}`;
    new iot.CfnPolicy(this, "ThingPolicy", {
      policyName: "GreengrassV2IoTThingPolicy",
      policyDocument: {
        Version: "2012-10-17",
        Statement: [
          {
            Effect: "Allow",
            Action: "iot:Connect",
            Resource: [
              iotArn(`client/${thingName}`),
              iotArn(`client/${thingName}-*`),
              iotArn("client/orin-nano-health-monitor"),
            ],
          },
          {
            Effect: "Allow",
            Action: ["iot:Publish", "iot:Receive"],
            Resource: [
              iotArn("topic/auto-heal/*"),
              iotArn(`topic/$aws/things/${thingName}/*`),
            ],
          },
          {
            Effect: "Allow",
            Action: "iot:Subscribe",
            Resource: [
              iotArn("topicfilter/auto-heal/*"),
              iotArn(`topicfilter/$aws/things/${thingName}/*`),
            ],
          },
          {
            Effect: "Allow",
            Action: [
              "greengrass:GetComponentVersionArtifact",
              "greengrass:ResolveComponentCandidates",
              "greengrass:GetDeploymentConfiguration",
              "greengrass:ListThingGroupsForCoreDevice",
            ],
            Resource: "*",
          },
        ],
      },
    });

    // IoT policy: allows assuming role via role alias
    new iot.CfnPolicy(this, "TokenExchangePolicy", {
      policyName: "GreengrassV2TokenExchangeCoreDeviceRoleAliasPolicy",
      policyDocument: {
        Version: "2012-10-17",
        Statement: [
          {
            Effect: "Allow",
            Action: "iot:AssumeRoleWithCertificate",
            Resource: `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:rolealias/GreengrassV2TokenExchangeCoreDeviceRoleAlias`,
          },
        ],
      },
    });
  }
}
