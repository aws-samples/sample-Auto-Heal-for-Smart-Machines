import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import { KnowledgeBaseStack } from "../lib/knowledge-base-stack";

// Guards for the knowledge base network exposure: the OpenSearch Serverless collection
// is private by default (VPC endpoint only), the dashboard is never exposed, and the
// data access policy lists explicit roles, never the account root.

import { env, vpcFixture } from "./test-env";
const ADMIN = `arn:aws:iam::${env.account}:role/kb-admin`;

const kb = (ctx: Record<string, unknown> = {}) =>
  Template.fromStack(new KnowledgeBaseStack(new cdk.App({ context: { ...vpcFixture, ...ctx } }), "Kb", { env }));

function policyJson(t: Template, type: string): any[] {
  const res = Object.values(t.findResources(type)) as any[];
  const found = res.find((r) => r.Properties.Type === (type.endsWith("AccessPolicy") ? "data" : "network"));
  // Token-bearing policies synthesize to Fn::Join; render them to plain text for assertions.
  const p = found.Properties.Policy;
  const text = typeof p === "string" ? p : p["Fn::Join"][1].map((x: unknown) => (typeof x === "string" ? x : "VPCE")).join("");
  return JSON.parse(text);
}

describe("KnowledgeBaseStack network policy", () => {
  test("default: VPC endpoint only, no public access, no dashboard", () => {
    const t = kb();
    t.resourceCountIs("AWS::OpenSearchServerless::VpcEndpoint", 1);
    t.hasResourceProperties("AWS::OpenSearchServerless::VpcEndpoint", {
      SubnetIds: ["subnet-0ccccccccccccccc3", "subnet-0ddddddddddddddd4"],
    });
    const rules = policyJson(t, "AWS::OpenSearchServerless::SecurityPolicy");
    expect(rules).toHaveLength(1);
    expect(rules[0].AllowFromPublic).toBe(false);
    expect(rules[0].SourceVPCEs).toEqual(["VPCE"]);
    expect(JSON.stringify(rules)).not.toContain("dashboard");
  });

  test("-c kbPublicAccess=true adds a public rule for the collection only", () => {
    const rules = policyJson(kb({ kbPublicAccess: "true" }), "AWS::OpenSearchServerless::SecurityPolicy");
    expect(rules.map((r) => r.AllowFromPublic)).toEqual([false, true]);
    expect(JSON.stringify(rules)).not.toContain("dashboard");
  });
});

describe("KnowledgeBaseStack data access policy", () => {
  test("lists the AgentCore role only, never the account root", () => {
    const [rule] = policyJson(kb(), "AWS::OpenSearchServerless::AccessPolicy");
    expect(rule.Principal).toHaveLength(1);
    expect(rule.Principal[0]).toContain(":role/auto-heal-agentcore-execution-");
    expect(JSON.stringify(rule.Principal)).not.toContain(":root");
  });

  test("-c kbAdminRoleArn adds that role", () => {
    const [rule] = policyJson(kb({ kbAdminRoleArn: ADMIN }), "AWS::OpenSearchServerless::AccessPolicy");
    expect(rule.Principal).toContain(ADMIN);
  });

  test("a malformed kbAdminRoleArn fails synth", () => {
    expect(() => kb({ kbAdminRoleArn: `arn:aws:iam::${env.account}:root` })).toThrow(/kbAdminRoleArn/);
  });

  test("the AgentCore IAM policy reaches only this collection", () => {
    const t = kb();
    const policy = Object.values(t.findResources("AWS::IAM::ManagedPolicy"))
      .find((r: any) => JSON.stringify(r.Properties.ManagedPolicyName).includes("auto-heal-kb-agentcore-access")) as any;
    const aoss = policy.Properties.PolicyDocument.Statement.find((s: any) => s.Sid === "AossDataPlane");
    const collectionId = Object.keys(t.findResources("AWS::OpenSearchServerless::Collection"))[0];
    expect(aoss.Resource).toEqual({ "Fn::GetAtt": [collectionId, "Arn"] });
  });
});
