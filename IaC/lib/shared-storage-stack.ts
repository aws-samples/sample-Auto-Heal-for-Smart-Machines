import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

export class SharedStorageStack extends cdk.Stack {
  public readonly bucket: s3.Bucket;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // Server access logs for the shared bucket (who read or wrote sensor data and when).
    // Kept with the data bucket (RETAIN) so the audit trail survives a stack deletion.
    const accessLogs = new s3.Bucket(this, "SharedBucketAccessLogs", {
      bucketName: `auto-heal-shared-logs-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      lifecycleRules: [{ expiration: cdk.Duration.days(90) }],
    });

    this.bucket = new s3.Bucket(this, "SharedBucket", {
      bucketName: `auto-heal-shared-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}`,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      encryption: s3.BucketEncryption.S3_MANAGED,
      // The operator viewer (served from CloudFront) reads lidar scan objects
      // directly from this bucket via browser fetch (ListObjectsV2 + GetObject on
      // iot-data/auto-heal/scan*). Those are cross-origin requests, so the bucket
      // must return CORS headers or the browser blocks them. Allow GET/HEAD (and
      // the list query) from any origin — the data is non-sensitive sensor telemetry
      // and access is still gated by the caller's IAM (the Cognito authenticated
      // role is scoped to the iot-data/auto-heal/* prefix).
      cors: [
        {
          allowedMethods: [s3.HttpMethods.GET, s3.HttpMethods.HEAD],
          allowedOrigins: ["*"],
          allowedHeaders: ["*"],
          exposedHeaders: ["ETag", "x-amz-request-id"],
          maxAge: 3000,
        },
      ],
    });

    // S3 delivers the access logs under a bucket policy (no ACLs on the log bucket),
    // limited to this account's shared bucket.
    (this.bucket.node.defaultChild as s3.CfnBucket).loggingConfiguration = {
      destinationBucketName: accessLogs.bucketName,
      logFilePrefix: "shared/",
    };
    accessLogs.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: "S3ServerAccessLogsPolicy",
        principals: [new iam.ServicePrincipal("logging.s3.amazonaws.com")],
        actions: ["s3:PutObject"],
        resources: [accessLogs.arnForObjects("shared/*")],
        conditions: {
          ArnLike: { "aws:SourceArn": this.bucket.bucketArn },
          StringEquals: { "aws:SourceAccount": cdk.Aws.ACCOUNT_ID },
        },
      })
    );

    new cdk.CfnOutput(this, "BucketName", {
      value: this.bucket.bucketName,
    });
  }
}
