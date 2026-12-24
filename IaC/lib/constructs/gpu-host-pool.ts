import * as cdk from "aws-cdk-lib";
import * as autoscaling from "aws-cdk-lib/aws-autoscaling";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Construct } from "constructs";

/**
 * GpuHostPool: ONE long-lived GPU host launched from a priority-ordered pool of
 * instance types, in any AZ of the given subnets.
 *
 * This is the EC2 equivalent of the SageMaker `instancePools` used by
 * Cosmos3SageMakerStack. A single `ec2.Instance` pinned to one type and one AZ
 * rolls the whole stack back on InsufficientInstanceCapacity (ICE). Here an Auto
 * Scaling group of exactly one instance (min = max = desired = 1) uses a launch
 * template plus a mixed instances policy:
 *   - onDemandAllocationStrategy PRIORITIZED: types are tried in list order;
 *   - onDemandPercentageAboveBaseCapacity 100: On-Demand only, never Spot;
 *   - every subnet passed in (one per AZ): on ICE the group retries the next type
 *     and the other AZs by itself.
 *
 * The host is a workstation, not cattle: it is STOPPED every night by the
 * auto-stop Lambda and its root volume holds the user's work. So the group must
 * never replace or rebalance it. After the group is created a custom resource
 * suspends these processes (CloudFormation cannot set suspended processes on
 * AWS::AutoScaling::AutoScalingGroup):
 *   - HealthCheck, ReplaceUnhealthy: a STOPPED instance fails EC2 status checks;
 *     with these running the group would terminate the stopped host and launch a
 *     fresh one, losing everything on its disk;
 *   - AZRebalance: would terminate the host to even out AZs;
 *   - Terminate: no scale-in termination of the host.
 * New instances are also protected from scale-in, and the root volume has
 * DeleteOnTermination=false, so even a terminated host leaves its disk behind
 * (delete it by hand when you no longer need it; see the README, Cleanup).
 * On stack deletion the custom resource resumes the processes first, so
 * CloudFormation can terminate the instance and delete the group.
 *
 * The same custom resource waits for the launched instance and returns its id,
 * launch-time public IP, AZ and chosen instance type for the stack outputs.
 */
export interface GpuHostPoolProps {
  vpc: ec2.IVpc;
  subnets: ec2.ISubnet[];
  securityGroup: ec2.ISecurityGroup;
  role: iam.IRole;
  machineImage: ec2.IMachineImage;
  userData: ec2.UserData;
  /** Instance types in priority order (first = preferred). */
  instanceTypes: string[];
  /** Root (/dev/sda1) gp3 volume size in GiB. */
  rootVolumeGiB: number;
  /** Existing EC2 key pair name (a token such as Fn.ref("KeyPairName") is fine). */
  keyPairName?: string;
  /** Short host name, used for the Name tag: "isaac-sim" | "cosmos-transfer". */
  hostName: string;
  /** Give the instance a public IPv4 address (true for public subnets). @default true */
  associatePublicIpAddress?: boolean;
}

/** Processes suspended on the group; see the class comment for why. */
export const SUSPENDED_PROCESSES = ["HealthCheck", "ReplaceUnhealthy", "AZRebalance", "Terminate"];

const INSTANCE_TYPE_RE = /^[a-z0-9]+\.[a-z0-9]+$/;
const MAX_INSTANCE_TYPES = 20;

/**
 * Read a priority-ordered instance type list from `-c <contextKey>=a,b,c`, or
 * return `defaults`. Fails synth on an empty list, more than 20 entries, or an
 * entry that is not an EC2 instance type name (e.g. g6e.4xlarge).
 */
export function instanceTypesFromContext(
  scope: Construct,
  contextKey: string,
  defaults: string[]
): string[] {
  const raw = scope.node.tryGetContext(contextKey) as string | undefined;
  const types =
    raw === undefined
      ? [...defaults]
      : String(raw)
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
  validateInstanceTypes(contextKey, types);
  return types;
}

export function validateInstanceTypes(label: string, types: string[]): void {
  if (types.length < 1) {
    throw new Error(`${label} must list at least one instance type (e.g. g6e.4xlarge).`);
  }
  if (types.length > MAX_INSTANCE_TYPES) {
    throw new Error(
      `${label} lists ${types.length} instance types; the maximum is ${MAX_INSTANCE_TYPES}.`
    );
  }
  const bad = types.filter((t) => !INSTANCE_TYPE_RE.test(t));
  if (bad.length) {
    throw new Error(
      `${label} has invalid instance type(s): ${bad.join(", ")}. ` +
        "Use EC2 names such as g6e.4xlarge, comma separated, in priority order."
    );
  }
  const dupes = types.filter((t, i) => types.indexOf(t) !== i);
  if (dupes.length) {
    throw new Error(`${label} lists an instance type more than once: ${dupes.join(", ")}.`);
  }
}

export class GpuHostPool extends Construct {
  public readonly autoScalingGroup: autoscaling.AutoScalingGroup;
  public readonly launchTemplate: ec2.LaunchTemplate;
  /** ASG name (token). */
  public readonly asgName: string;
  /** Id of the instance the group launched (token, resolved at deploy time). */
  public readonly instanceIdOutput: string;
  /** Public IPv4 at launch, or "none" (it changes after a stop/start). */
  public readonly publicIpOutput: string;
  /** AZ the instance landed in. */
  public readonly availabilityZoneOutput: string;
  /** Instance type the group picked from the pool. */
  public readonly chosenInstanceType: string;

  constructor(scope: Construct, id: string, props: GpuHostPoolProps) {
    super(scope, id);

    validateInstanceTypes(`${props.hostName} instanceTypes`, props.instanceTypes);
    if (props.subnets.length < 1) {
      throw new Error(`${props.hostName}: GpuHostPool needs at least one subnet.`);
    }

    this.launchTemplate = new ec2.LaunchTemplate(this, "LaunchTemplate", {
      machineImage: props.machineImage,
      userData: props.userData,
      role: props.role,
      securityGroup: props.securityGroup,
      requireImdsv2: true,
      associatePublicIpAddress: props.associatePublicIpAddress ?? true,
      keyPair: props.keyPairName
        ? ec2.KeyPair.fromKeyPairAttributes(this, "KeyPair", { keyPairName: props.keyPairName })
        : undefined,
      blockDevices: [
        {
          deviceName: "/dev/sda1",
          volume: ec2.BlockDeviceVolume.ebs(props.rootVolumeGiB, {
            volumeType: ec2.EbsDeviceVolumeType.GP3,
            encrypted: true,
            // Keep the disk if the instance is ever terminated: it holds the
            // user's work. Retained volumes are listed in the README (Cleanup).
            deleteOnTermination: false,
          }),
        },
      ],
    });
    // Tags on the launch template are written to its TagSpecifications for the
    // INSTANCE (and its volume), so the nightly auto-stop Lambda, which filters
    // and is IAM-scoped on the instance tag auto-stop=yes, finds this host.
    cdk.Tags.of(this.launchTemplate).add("Name", props.hostName);
    cdk.Tags.of(this.launchTemplate).add("auto-stop", "yes");

    this.autoScalingGroup = new autoscaling.AutoScalingGroup(this, "Asg", {
      vpc: props.vpc,
      vpcSubnets: { subnets: props.subnets },
      minCapacity: 1,
      maxCapacity: 1,
      desiredCapacity: 1,
      capacityRebalance: false,
      newInstancesProtectedFromScaleIn: true,
      mixedInstancesPolicy: {
        launchTemplate: this.launchTemplate,
        launchTemplateOverrides: props.instanceTypes.map((t) => ({
          instanceType: new ec2.InstanceType(t),
        })),
        instancesDistribution: {
          onDemandAllocationStrategy: autoscaling.OnDemandAllocationStrategy.PRIORITIZED,
          onDemandBaseCapacity: 0,
          onDemandPercentageAboveBaseCapacity: 100,
        },
      },
    });
    // Resetting desired capacity on every deploy is intended: min = max = 1.
    cdk.Annotations.of(this.autoScalingGroup).acknowledgeWarning(
      "@aws-cdk/aws-autoscaling:desiredCapacitySet",
      "min = max = desired = 1 for a single GPU host; a reset to 1 is the intended state"
    );
    this.asgName = this.autoScalingGroup.autoScalingGroupName;

    const stack = cdk.Stack.of(this);
    const fn = new lambda.Function(this, "HostLookupFn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      timeout: cdk.Duration.minutes(14),
      description: `Suspends replacement on the ${props.hostName} ASG and reports its instance`,
      code: lambda.Code.fromInline(HOST_LOOKUP_HANDLER),
      environment: { SUSPENDED_PROCESSES: SUSPENDED_PROCESSES.join(",") },
    });
    fn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["autoscaling:SuspendProcesses", "autoscaling:ResumeProcesses"],
        resources: [
          stack.formatArn({
            service: "autoscaling",
            resource: "autoScalingGroup",
            resourceName: `*:autoScalingGroupName/${this.asgName}`,
            arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
          }),
        ],
      })
    );
    fn.addToRolePolicy(
      new iam.PolicyStatement({
        // Describe calls do not support resource-level permissions.
        actions: [
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeScalingActivities",
          "ec2:DescribeInstances",
        ],
        resources: ["*"],
      })
    );

    const lookup = new cdk.CustomResource(this, "HostLookup", {
      serviceToken: fn.functionArn,
      resourceType: "Custom::GpuHostLookup",
      properties: {
        AsgName: this.asgName,
        // Re-run (and re-suspend) whenever the pool or launch template changes.
        InstanceTypes: props.instanceTypes.join(","),
        LaunchTemplateVersion: this.launchTemplate.latestVersionNumber,
      },
    });
    lookup.node.addDependency(this.autoScalingGroup);

    this.instanceIdOutput = lookup.getAttString("InstanceId");
    this.publicIpOutput = lookup.getAttString("PublicIp");
    this.availabilityZoneOutput = lookup.getAttString("AvailabilityZone");
    this.chosenInstanceType = lookup.getAttString("InstanceType");
  }
}

// Inline so no asset bundling is needed. Talks to the CloudFormation response URL
// directly (no cfnresponse dependency).
const HOST_LOOKUP_HANDLER = `
import json, os, time, urllib.request
import boto3

asg = boto3.client("autoscaling")
ec2 = boto3.client("ec2")
PROCS = os.environ["SUSPENDED_PROCESSES"].split(",")
GONE = ("Terminating", "Terminating:Wait", "Terminating:Proceed", "Terminated")


def send(event, context, status, data=None, reason=None, physical_id=None):
    body = json.dumps({
        "Status": status,
        "Reason": (reason or "See CloudWatch log stream " + context.log_stream_name)[:3000],
        "PhysicalResourceId": physical_id or event.get("PhysicalResourceId") or event["LogicalResourceId"],
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data or {},
    }).encode()
    req = urllib.request.Request(event["ResponseURL"], data=body, method="PUT",
                                 headers={"Content-Type": "", "Content-Length": str(len(body))})
    urllib.request.urlopen(req, timeout=30)


def last_activity(name):
    try:
        acts = asg.describe_scaling_activities(AutoScalingGroupName=name, MaxRecords=3)["Activities"]
        return " | ".join(a.get("StatusMessage") or a.get("Description", "") for a in acts)
    except Exception as e:  # noqa: BLE001
        return "no scaling activity available (%s)" % e


def handler(event, context):
    print(json.dumps({k: v for k, v in event.items() if k != "ResponseURL"}))
    name = event["ResourceProperties"]["AsgName"]
    try:
        if event["RequestType"] == "Delete":
            # Let CloudFormation terminate the instance when it deletes the group.
            try:
                asg.resume_processes(AutoScalingGroupName=name, ScalingProcesses=PROCS)
            except Exception as e:  # noqa: BLE001  (group may already be gone)
                print("resume skipped:", e)
            send(event, context, "SUCCESS", physical_id=name)
            return

        # Never replace / rebalance the (nightly STOPPED) workstation host.
        asg.suspend_processes(AutoScalingGroupName=name, ScalingProcesses=PROCS)

        deadline = time.time() + context.get_remaining_time_in_millis() / 1000.0 - 60
        iid = None
        while iid is None:
            groups = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[name])["AutoScalingGroups"]
            live = [i for i in (groups[0]["Instances"] if groups else []) if i["LifecycleState"] not in GONE]
            if live:
                iid = live[0]["InstanceId"]
                break
            if time.time() > deadline:
                raise TimeoutError("no instance launched in %s. Latest activity: %s" % (name, last_activity(name)))
            time.sleep(10)

        inst = None
        # The public IP (if any) is assigned while the instance is pending; wait
        # until it shows up or the instance is running (private subnets: none).
        for _ in range(24):
            inst = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
            if inst.get("PublicIpAddress") or inst.get("State", {}).get("Name") == "running":
                break
            time.sleep(5)
        data = {
            "InstanceId": iid,
            "PublicIp": inst.get("PublicIpAddress") or "none",
            "AvailabilityZone": inst["Placement"]["AvailabilityZone"],
            "InstanceType": inst["InstanceType"],
        }
        print("host:", data)
        send(event, context, "SUCCESS", data=data, physical_id=name)
    except Exception as e:  # noqa: BLE001
        print("failed:", e)
        send(event, context, "FAILED", reason=str(e), physical_id=name)
`;
