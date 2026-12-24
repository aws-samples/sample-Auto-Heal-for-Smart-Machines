import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import { SageMakerMlopsStack } from "../lib/sagemaker-mlops-stack";

// Guards for the MLOps roles: no AWS managed full-access policy, no wildcard actions, and
// every resource-scoped action is limited to this stack's pipeline, jobs, model package
// group, buckets and Studio domain.

import { env, vpcFixture } from "./test-env";

const t = Template.fromStack(
  new SageMakerMlopsStack(
    new cdk.App({ context: { ...vpcFixture, "aws:cdk:bundling-stacks": [] } }), "Mlops", { env }
  )
);
type Stmt = { Sid?: string; Action: string | string[]; Resource: unknown; Condition?: unknown };
const asList = <T>(v: T | T[]): T[] => (Array.isArray(v) ? v : [v]);

const roles = t.findResources("AWS::IAM::Role");
const roleId = (name: string) => Object.keys(roles).find((k) => roles[k].Properties.RoleName === name)!;
const PIPELINE_ROLE = roleId("auto-heal-sagemaker-mlops");
const STUDIO_ROLE = roleId("auto-heal-sagemaker-studio");

/** Statements of every managed or inline policy attached to `logicalId`. */
function statementsFor(logicalId: string): Stmt[] {
  const out: Stmt[] = [];
  for (const type of ["AWS::IAM::ManagedPolicy", "AWS::IAM::Policy"]) {
    for (const p of Object.values(t.findResources(type)) as any[]) {
      if (JSON.stringify(p.Properties.Roles ?? []).includes(`"${logicalId}"`)) {
        out.push(...asList(p.Properties.PolicyDocument.Statement as Stmt[]));
      }
    }
  }
  return out;
}
const starActions = (s: Stmt[]) =>
  s.filter((x) => asList(x.Resource as unknown[]).includes("*")).flatMap((x) => asList(x.Action)).sort();

describe("SageMakerMlopsStack roles", () => {
  test("no role carries an AWS managed policy", () => {
    for (const r of Object.values(roles) as any[]) {
      expect(JSON.stringify(r.Properties.ManagedPolicyArns ?? [])).not.toContain("arn:aws:iam::aws:policy");
    }
  });

  test.each([["pipeline", PIPELINE_ROLE], ["studio", STUDIO_ROLE]])("%s role has no wildcard actions", (_n, id) => {
    const actions = statementsFor(id).flatMap((s) => asList(s.Action));
    expect(actions.length).toBeGreaterThan(0);
    expect(actions.filter((a) => a === "*" || a.endsWith(":*"))).toEqual([]);
  });

  test("pipeline role: only actions without resource-level permissions use Resource *", () => {
    expect(starActions(statementsFor(PIPELINE_ROLE))).toEqual(["cloudwatch:PutMetricData", "ecr:GetAuthorizationToken"]);
  });

  test("pipeline role: jobs, registry and PassRole are scoped", () => {
    const s = statementsFor(PIPELINE_ROLE);
    const jobs = s.find((x) => asList(x.Action).includes("sagemaker:CreateTrainingJob"))!;
    expect(JSON.stringify(jobs.Resource)).toContain("training-job/pipelines-*");
    const reg = s.find((x) => asList(x.Action).includes("sagemaker:CreateModelPackage"))!;
    expect(JSON.stringify(reg.Resource)).toContain("model-package-group/auto-heal-cosmos3-planner");
    const pass = s.find((x) => asList(x.Action).includes("iam:PassRole"))!;
    expect(JSON.stringify(pass.Resource)).toContain(PIPELINE_ROLE);
    expect(pass.Condition).toEqual({ StringEquals: { "iam:PassedToService": "sagemaker.amazonaws.com" } });
  });

  test("studio role: runs only this pipeline and approves only planner packages; no job creation or PassRole", () => {
    const s = statementsFor(STUDIO_ROLE);
    const actions = s.flatMap((x) => asList(x.Action));
    expect(actions).not.toContain("iam:PassRole");
    expect(actions).not.toContain("sagemaker:CreateTrainingJob");
    expect(actions).not.toContain("sagemaker:CreateProcessingJob");
    const run = s.find((x) => asList(x.Action).includes("sagemaker:StartPipelineExecution"))!;
    expect(JSON.stringify(run.Resource)).toContain("pipeline/auto-heal-cosmos3-training");
    const approve = s.find((x) => asList(x.Action).includes("sagemaker:UpdateModelPackage"))!;
    expect(JSON.stringify(approve.Resource)).toContain("model-package/auto-heal-cosmos3-planner/*");
    // Resource * only for list/search calls, which have no resource-level permissions.
    expect(starActions(s).every((a) => /^sagemaker:(List|Search|GetSagemakerServicecatalog)/.test(a))).toBe(true);
  });

  test("Studio domain and user profile use the studio role, the pipeline uses the pipeline role", () => {
    const domain = Object.values(t.findResources("AWS::SageMaker::Domain"))[0] as any;
    expect(JSON.stringify(domain.Properties.DefaultUserSettings.ExecutionRole)).toContain(STUDIO_ROLE);
    const profile = Object.values(t.findResources("AWS::SageMaker::UserProfile"))[0] as any;
    expect(JSON.stringify(profile.Properties.UserSettings.ExecutionRole)).toContain(STUDIO_ROLE);
    const cr = Object.values(t.findResources("AWS::CloudFormation::CustomResource"))[0] as any;
    expect(JSON.stringify(cr.Properties.RoleArn)).toContain(PIPELINE_ROLE);
  });
});
