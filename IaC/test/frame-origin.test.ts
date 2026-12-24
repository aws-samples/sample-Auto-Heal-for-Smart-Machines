import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { ViewerStack } from "../lib/viewer-stack";
import { WebrtcStack } from "../lib/webrtc-stack";

// Guards for the CloudFront -> frame ALB path (docs/security-scan-exceptions.md, P0-4):
// the ALB is internal and reached only through a CloudFront VPC origin, and the hop is
// HTTPS-only when a domain and certificate are given.

import { env, vpcFixture } from "./test-env";
const CERT = `arn:aws:acm:us-east-1:${env.account}:certificate/00000000-0000-0000-0000-000000000000`;
const NO_BUNDLING = { "aws:cdk:bundling-stacks": [] };

const webrtc = (ctx: Record<string, unknown> = {}) =>
  Template.fromStack(
    new WebrtcStack(new cdk.App({ context: { ...vpcFixture, ...NO_BUNDLING, ...ctx } }), "Webrtc", { env })
  );

describe("WebrtcStack frame ALB", () => {
  test("is internal, in the private subnets, with no ingress from the internet", () => {
    const t = webrtc();
    t.hasResourceProperties("AWS::ElasticLoadBalancingV2::LoadBalancer", {
      Scheme: "internal",
      Subnets: Match.arrayWith(["subnet-0ccccccccccccccc3", "subnet-0ddddddddddddddd4"]),
    });
    const sgs = t.findResources("AWS::EC2::SecurityGroup");
    const ingress = Object.values(t.findResources("AWS::EC2::SecurityGroupIngress"))
      .map((r: any) => r.Properties)
      .concat(Object.values(sgs).flatMap((r: any) => r.Properties.SecurityGroupIngress ?? []));
    const albSgId = Object.keys(sgs).find((k) => k.startsWith("FrameAlbSg"))!;
    const albIngress = Object.values(sgs[albSgId].Properties.SecurityGroupIngress ?? []) as any[];
    expect(albIngress).toEqual([
      expect.objectContaining({ CidrIp: "10.0.0.0/16", FromPort: 80, ToPort: 80 }),
    ]);
    expect(ingress.filter((r: any) => r.CidrIp === "0.0.0.0/0" && [80, 443].includes(r.FromPort))).toEqual([]);
  });

  test("without a certificate: HTTP listener, HTTP-only VPC origin, published id and DNS", () => {
    const t = webrtc();
    t.hasResourceProperties("AWS::ElasticLoadBalancingV2::Listener", { Port: 80, Protocol: "HTTP" });
    t.hasResourceProperties("AWS::CloudFront::VpcOrigin", {
      VpcOriginEndpointConfig: Match.objectLike({ OriginProtocolPolicy: "http-only" }),
    });
    t.hasResourceProperties("AWS::SSM::Parameter", { Name: "/auto-heal/viewer/frame-vpc-origin-id" });
    t.hasResourceProperties("AWS::SSM::Parameter", { Name: "/auto-heal/viewer/frame-alb-dns" });
  });

  test("with -c frameDomain and -c frameCertArn: HTTPS only, no port 80", () => {
    const t = webrtc({ frameDomain: "frames.example.com", frameCertArn: CERT });
    const listeners = Object.values(t.findResources("AWS::ElasticLoadBalancingV2::Listener")).map(
      (r: any) => r.Properties
    );
    expect(listeners).toEqual([
      expect.objectContaining({ Port: 443, Protocol: "HTTPS", Certificates: [{ CertificateArn: CERT }] }),
    ]);
    t.hasResourceProperties("AWS::CloudFront::VpcOrigin", {
      VpcOriginEndpointConfig: Match.objectLike({ OriginProtocolPolicy: "https-only" }),
    });
    t.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/auto-heal/viewer/frame-alb-dns",
      Value: "frames.example.com",
    });
  });

  test("frameDomain without frameCertArn fails synth", () => {
    expect(() => webrtc({ frameDomain: "frames.example.com" })).toThrow(/frameDomain and -c frameCertArn/);
  });
});

describe("ViewerStack /frame* origin", () => {
  const viewer = (ctx: Record<string, unknown>) =>
    Template.fromStack(new ViewerStack(new cdk.App({ context: { ...NO_BUNDLING, ...ctx } }), "Viewer", { env }));

  test("uses the VPC origin, never a custom (public) HTTP origin", () => {
    const t = viewer({ frameAlbDns: "internal-frame.example.com", frameVpcOriginId: "vo_0123456789abcdef" });
    const dist = Object.values(t.findResources("AWS::CloudFront::Distribution"))[0] as any;
    const frameOrigin = dist.Properties.DistributionConfig.Origins.find(
      (o: any) => o.DomainName === "internal-frame.example.com"
    );
    expect(frameOrigin.VpcOriginConfig.VpcOriginId).toBe("vo_0123456789abcdef");
    expect(frameOrigin.CustomOriginConfig).toBeUndefined();
    expect(frameOrigin.OriginCustomHeaders).toEqual([
      expect.objectContaining({ HeaderName: "X-Origin-Verify" }),
    ]);
  });

  // The header is a dynamic reference, never the value; a pinned version makes a rotated
  // secret a template change so CloudFormation re-resolves it.
  test.each([
    [{}, /^\{\{resolve:secretsmanager:.*:SecretString:::\}\}$/],
    [{ originVerifyVersionId: "11111111-2222-3333-4444-555555555555" }, /:SecretString:::11111111-2222-3333-4444-555555555555\}\}$/],
  ])("sends X-Origin-Verify as a Secrets Manager reference (%o)", (ctx, ref) => {
    const t = viewer({ frameAlbDns: "internal-frame.example.com", frameVpcOriginId: "vo_0123456789abcdef", ...ctx });
    const dist = Object.values(t.findResources("AWS::CloudFront::Distribution"))[0] as any;
    const frameOrigin = dist.Properties.DistributionConfig.Origins.find(
      (o: any) => o.DomainName === "internal-frame.example.com"
    );
    const value = frameOrigin.OriginCustomHeaders[0].HeaderValue;
    const rendered = typeof value === "string" ? value
      : value["Fn::Join"][1].map((x: any) => (typeof x === "string" ? x : "<ref>")).join("");
    expect(rendered).toMatch(ref);
  });

  test("omits /frame* when the VPC origin id is unknown", () => {
    const t = viewer({ frameAlbDns: "internal-frame.example.com" });
    const dist = Object.values(t.findResources("AWS::CloudFront::Distribution"))[0] as any;
    expect(dist.Properties.DistributionConfig.CacheBehaviors ?? []).toEqual([]);
  });
});
