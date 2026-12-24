import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import { Cosmos3SageMakerStack } from "../lib/cosmos3-sagemaker-stack";
import { CosmosTransferStack } from "../lib/cosmos-transfer-stack";
import { DetectStack } from "../lib/detect-stack";
import { GreengrassStack } from "../lib/greengrass-stack";
import { IsaacSimStack } from "../lib/isaac-sim-stack";
import { SageMakerODStack } from "../lib/sagemaker-od-stack";
import { SharedStorageStack } from "../lib/shared-storage-stack";

// Guards for the security-scan fixes (docs/security-scan-exceptions.md):
// no mutating SageMaker / EC2 action on Resource "*" (P0-2), no greengrass:* or
// MQTT on "*" in the robot's IoT policy (P0-3), no s3:* on the sim hosts (P1-1).

import { env, vpcFixture } from "./test-env";

type Statement = { Action: string | string[]; Resource: unknown; Effect?: string };

const asList = <T>(v: T | T[]): T[] => (Array.isArray(v) ? v : [v]);

/** Every statement of every IAM policy (inline and managed) in the template. */
function iamStatements(t: Template): Statement[] {
  const out: Statement[] = [];
  for (const type of ["AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"]) {
    for (const r of Object.values(t.findResources(type))) {
      out.push(...asList((r as any).Properties.PolicyDocument.Statement as Statement[]));
    }
  }
  return out;
}

const isStar = (resource: unknown) => asList(resource as unknown[]).some((r) => r === "*");

const MUTATING = [
  "sagemaker:CreateEndpoint",
  "sagemaker:UpdateEndpoint",
  "sagemaker:DeleteEndpoint",
  "sagemaker:CreateEndpointConfig",
  "sagemaker:DeleteEndpointConfig",
  "ec2:StartInstances",
  "ec2:StopInstances",
];

function mutatingOnStar(t: Template): string[] {
  return iamStatements(t)
    .filter((s) => isStar(s.Resource))
    .flatMap((s) => asList(s.Action))
    .filter((a) => MUTATING.includes(a) || a.endsWith(":*"));
}

describe("P0-2: no mutating SageMaker / EC2 actions on Resource *", () => {
  const app = () => new cdk.App({ context: { ...vpcFixture } });

  test("Cosmos3SageMakerStack", () => {
    const t = Template.fromStack(new Cosmos3SageMakerStack(app(), "C3", { env }));
    expect(mutatingOnStar(t)).toEqual([]);
    // The lifecycle Lambda may only manage the one endpoint.
    const endpointStmt = iamStatements(t).find((s) =>
      asList(s.Action).includes("sagemaker:DeleteEndpoint")
    )!;
    expect(JSON.stringify(endpointStmt.Resource)).toContain("endpoint/cosmos3-nano-realtime");
  });

  test("DetectStack", () => {
    const t = Template.fromStack(new DetectStack(app(), "Det", { env }));
    expect(mutatingOnStar(t)).toEqual([]);
    const start = iamStatements(t).find((s) => asList(s.Action).includes("ec2:StartInstances"))!;
    expect((start as any).Condition).toEqual({
      StringEquals: { "aws:ResourceTag/Name": ["auto-heal-webrtc-server", "coturn-relay"] },
    });
  });

  test("IsaacSimStack (nightly auto-stop)", () => {
    const t = Template.fromStack(new IsaacSimStack(app(), "Isaac", { env }));
    expect(mutatingOnStar(t)).toEqual([]);
  });
});

describe("P0-3: least-privilege Greengrass IoT thing policy", () => {
  const t = Template.fromStack(
    new GreengrassStack(new cdk.App({ context: { robotThingName: "test-robot" } }), "Gg", { env })
  );
  const doc = Object.values(t.findResources("AWS::IoT::Policy")).find(
    (r: any) => r.Properties.PolicyName === "GreengrassV2IoTThingPolicy"
  ) as any;
  const statements: Statement[] = doc.Properties.PolicyDocument.Statement;

  test("no greengrass:* and no wildcard IoT actions", () => {
    const actions = statements.flatMap((s) => asList(s.Action));
    expect(actions).not.toContain("greengrass:*");
    expect(actions.filter((a) => a.endsWith(":*"))).toEqual([]);
  });

  test("MQTT actions are never on Resource *", () => {
    for (const s of statements) {
      if (asList(s.Action).some((a) => a.startsWith("iot:"))) {
        expect(isStar(s.Resource)).toBe(false);
      }
    }
  });

  test("connect is limited to the robot's client ids", () => {
    const connect = statements.find((s) => asList(s.Action).includes("iot:Connect"))!;
    const res = JSON.stringify(connect.Resource);
    expect(res).toContain("client/test-robot");
    expect(res).toContain("client/test-robot-*");
    expect(res).toContain("client/orin-nano-health-monitor");
  });

  test("only the 4 Greengrass core-device data-plane actions use Resource *", () => {
    const star = statements.filter((s) => isStar(s.Resource)).flatMap((s) => asList(s.Action));
    expect(star.sort()).toEqual([
      "greengrass:GetComponentVersionArtifact",
      "greengrass:GetDeploymentConfiguration",
      "greengrass:ListThingGroupsForCoreDevice",
      "greengrass:ResolveComponentCandidates",
    ]);
  });
});

describe("P1-1: sim hosts have no s3:*", () => {
  test.each([
    ["IsaacSimStack", IsaacSimStack],
    ["CosmosTransferStack", CosmosTransferStack],
  ] as const)("%s", (_name, cls) => {
    const t = Template.fromStack(new cls(new cdk.App({ context: { ...vpcFixture } }), "Sim", { env }));
    const actions = iamStatements(t).flatMap((s) => asList(s.Action));
    expect(actions).not.toContain("s3:*");
    expect(actions).toEqual(expect.arrayContaining(["s3:ListBucket", "s3:GetObject", "s3:PutObject"]));
  });
});

describe("P1-1: endpoint execution roles have no AmazonSageMakerFullAccess", () => {
  const managedArns = (t: Template) =>
    JSON.stringify(Object.values(t.findResources("AWS::IAM::Role")).map((r: any) => r.Properties.ManagedPolicyArns ?? []));

  test("Cosmos3SageMakerStack pulls only its own NIM repository and reads only nim-peft/", () => {
    const t = Template.fromStack(new Cosmos3SageMakerStack(new cdk.App({ context: { ...vpcFixture } }), "C3r", { env }));
    expect(managedArns(t)).not.toContain("AmazonSageMakerFullAccess");
    const stmts = iamStatements(t);
    const pull = stmts.find((s) => asList(s.Action).includes("ecr:BatchGetImage"))!;
    expect(JSON.stringify(pull.Resource)).toContain("repository/auto-heal/cosmos3-nim-sagemaker");
    expect(isStar(pull.Resource)).toBe(false);
    const read = stmts.find((s) => asList(s.Action).includes("s3:GetObject") && JSON.stringify(s.Resource).includes("nim-peft"))!;
    expect(JSON.stringify(read.Resource)).toContain("/nim-peft/*");
    const logs = stmts.find((s) => JSON.stringify(s.Resource).includes("/aws/sagemaker/Endpoints/cosmos3-nano-realtime"));
    expect(logs).toBeDefined();
    // The NGC key is read by the container at runtime, never rendered into the model.
    const model = Object.values(t.findResources("AWS::SageMaker::Model"))[0] as any;
    const envJson = JSON.stringify(model.Properties.PrimaryContainer.Environment);
    expect(envJson).not.toContain("NGC_API_KEY\"");
    expect(envJson).not.toContain("resolve:secretsmanager");
    expect(model.Properties.PrimaryContainer.Environment.NGC_API_KEY_SECRET_ID).toBe("auto-heal/ngc-api-key");
    const secretRead = stmts.find((s) => asList(s.Action).includes("secretsmanager:GetSecretValue"))!;
    expect(JSON.stringify(secretRead.Resource)).toContain("secret:auto-heal/ngc-api-key-");
  });

  test("SageMakerODStack pulls only its DLC repository and writes only its endpoint logs", () => {
    const t = Template.fromStack(new SageMakerODStack(new cdk.App(), "Ep", { env }));
    expect(managedArns(t)).not.toContain("AmazonSageMakerFullAccess");
    const stmts = iamStatements(t);
    const actions = stmts.flatMap((s) => asList(s.Action));
    expect(actions.filter((a) => a.endsWith(":*"))).toEqual([]);
    const pull = stmts.find((s) => asList(s.Action).includes("ecr:BatchGetImage"))!;
    expect(JSON.stringify(pull.Resource)).toContain("763104351884:repository/pytorch-inference");
    const logs = stmts.find((s) => asList(s.Action).includes("logs:PutLogEvents"))!;
    expect(JSON.stringify(logs.Resource)).toContain("/aws/sagemaker/Endpoints/auto-heal-object-detection");
    // Only the two actions without resource-level permissions may use "*".
    const star = stmts.filter((s) => isStar(s.Resource)).flatMap((s) => asList(s.Action));
    expect(star.sort()).toEqual(["cloudwatch:PutMetricData", "ecr:GetAuthorizationToken"]);
  });
});

describe("Shared bucket server access logging", () => {
  test("SharedStorageStack logs the shared bucket to a private, TLS-only log bucket", () => {
    const t = Template.fromStack(new SharedStorageStack(new cdk.App(), "Storage", { env }));
    const buckets = t.findResources("AWS::S3::Bucket");
    const [logsId] = Object.keys(buckets).filter((k) => k.startsWith("SharedBucketAccessLogs"));
    const shared = Object.entries(buckets).find(([k]) => !k.startsWith("SharedBucketAccessLogs"))![1] as any;
    expect(shared.Properties.LoggingConfiguration).toEqual({
      DestinationBucketName: { Ref: logsId },
      LogFilePrefix: "shared/",
    });
    expect((buckets[logsId] as any).Properties.AccessControl).toBeUndefined();
    const delivery = Object.values(t.findResources("AWS::S3::BucketPolicy")).flatMap((p: any) =>
      p.Properties.PolicyDocument.Statement.filter((s: any) => s.Principal?.Service === "logging.s3.amazonaws.com")
    );
    expect(delivery).toHaveLength(1);
    expect(delivery[0].Condition.StringEquals["aws:SourceAccount"]).toBeDefined();
    expect((buckets[logsId] as any).Properties.PublicAccessBlockConfiguration).toEqual({
      BlockPublicAcls: true,
      BlockPublicPolicy: true,
      IgnorePublicAcls: true,
      RestrictPublicBuckets: true,
    });
    const tlsDeny = Object.values(t.findResources("AWS::S3::BucketPolicy")).flatMap((p: any) =>
      p.Properties.PolicyDocument.Statement.filter(
        (s: any) => s.Effect === "Deny" && s.Condition?.Bool?.["aws:SecureTransport"] === "false"
      )
    );
    expect(tlsDeny.length).toBeGreaterThan(0);
  });
});
