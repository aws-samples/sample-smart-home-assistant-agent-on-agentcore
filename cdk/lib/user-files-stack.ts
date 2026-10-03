import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

// ==============================================================================
// SmartHomeUserFilesStack: each user's long-lived file space, on Amazon S3 Files
// (spec docs/superpowers/specs/2026-10-03-user-files-s3-files-design.md).
//
// One bucket, one S3 Files file system on it, and one access point whose root is
// `/users`. The `user-files` A2A sub-agent mounts that access point at
// /mnt/userfiles (a2a-agent-registry/deploy.py); the browser reaches the same
// objects through the S3 API with presigned URLs the admin API issues. Both sides
// confine a user to `users/<brand>/<sub>/` (shared/file_space.py): a runtime mount
// is shared by every session, so there is no per-user access point to lean on.
//
// The VPC exists for that one runtime. S3 Files mounts only into a VPC-mode
// runtime, and a failed mount fails the whole invocation (HTTP 424), so the
// orchestrator stays PUBLIC and only the file agent pays the VPC's cost. Its
// subnets are in usw2-az1/az2, both on AgentCore's supported list; it needs a NAT
// for Bedrock, Cognito's JWKS, DynamoDB, Memory and its logs.
//
// The bucket name is derived, not exported to the admin Lambda's environment: the
// admin Lambda computes it from its own account and region, because its
// environment is reset whenever CDK's declaration of it changes.
// ==============================================================================

export interface UserFilesStackProps extends cdk.StackProps {
  /** The chatbot's origin, the only one allowed to upload from a browser. */
  readonly chatbotOrigin: string;
}

export function userFilesBucketName(account: string, region: string): string {
  return `smarthome-user-files-${account}-${region}`;
}

export class SmartHomeUserFilesStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: UserFilesStackProps) {
    super(scope, id, props);

    // AgentCore supports VPC mode only in certain AZ IDs (us-west-2: usw2-az1/2/3),
    // and AZ NAMES map to IDs differently in every account: here us-west-2a/2b are
    // usw2-az1/az2, elsewhere 2a may be usw2-az4. Check with
    // `aws ec2 describe-availability-zones` and pass the names with
    // `-c userFilesAzs=us-west-2a,us-west-2b` when the first two are not supported.
    const azs = (this.node.tryGetContext("userFilesAzs") as string | undefined)
      ?.split(",").map((s) => s.trim()).filter(Boolean);
    const vpc = new ec2.Vpc(this, "FilesVpc", {
      ...(azs && azs.length ? { availabilityZones: azs } : { maxAzs: 2 }),
      natGateways: 1,
      subnetConfiguration: [
        { name: "public", subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        { name: "private", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS, cidrMask: 22 },
      ],
    });

    const bucket = new s3.Bucket(this, "UserFilesBucket", {
      bucketName: userFilesBucketName(this.account, this.region),
      versioned: true, // S3 Files requires versioning
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      lifecycleRules: [{ noncurrentVersionExpiration: cdk.Duration.days(30) }],
      cors: [{
        allowedOrigins: [props.chatbotOrigin],
        allowedMethods: [s3.HttpMethods.GET, s3.HttpMethods.POST],
        allowedHeaders: ["*"],
        maxAge: 3600,
      }],
    });

    // The role S3 Files assumes to keep the file system and the bucket in sync
    // (Amazon S3 User Guide, "Prerequisites for S3 Files").
    const syncRole = new iam.Role(this, "S3FilesSyncRole", {
      assumedBy: new iam.ServicePrincipal("elasticfilesystem.amazonaws.com", {
        conditions: {
          StringEquals: { "aws:SourceAccount": this.account },
          ArnLike: { "aws:SourceArn": `arn:aws:s3files:${this.region}:${this.account}:file-system/*` },
        },
      }),
      description: "Lets S3 Files synchronize the user-files file system with its bucket",
    });
    syncRole.addToPolicy(new iam.PolicyStatement({
      actions: ["s3:ListBucket", "s3:ListBucketVersions"],
      resources: [bucket.bucketArn],
      conditions: { StringEquals: { "aws:ResourceAccount": this.account } },
    }));
    syncRole.addToPolicy(new iam.PolicyStatement({
      actions: ["s3:AbortMultipartUpload", "s3:DeleteObject*", "s3:GetObject*", "s3:List*", "s3:PutObject*"],
      resources: [bucket.arnForObjects("*")],
      conditions: { StringEquals: { "aws:ResourceAccount": this.account } },
    }));
    syncRole.addToPolicy(new iam.PolicyStatement({
      actions: ["events:DeleteRule", "events:DisableRule", "events:EnableRule",
                "events:PutRule", "events:PutTargets", "events:RemoveTargets"],
      resources: [`arn:aws:events:*:*:rule/DO-NOT-DELETE-S3-Files*`],
      conditions: { StringEquals: { "events:ManagedBy": "elasticfilesystem.amazonaws.com" } },
    }));
    syncRole.addToPolicy(new iam.PolicyStatement({
      actions: ["events:DescribeRule", "events:ListRuleNamesByTarget", "events:ListRules",
                "events:ListTargetsByRule"],
      resources: [`arn:aws:events:*:*:rule/*`],
    }));

    // aws-cdk-lib 2.247 has no aws_s3files module yet, so the three resources are
    // declared by CloudFormation type.
    const fileSystem = new cdk.CfnResource(this, "UserFilesFileSystem", {
      type: "AWS::S3Files::FileSystem",
      properties: { Bucket: bucket.bucketArn, RoleArn: syncRole.roleArn, AcceptBucketWarning: true },
    });
    fileSystem.node.addDependency(syncRole);
    const fileSystemId = fileSystem.getAtt("FileSystemId").toString();
    const fileSystemArn = fileSystem.getAtt("FileSystemArn").toString();

    // The runtime's ENIs use runtimeSg; the mount targets accept NFS from it only.
    const runtimeSg = new ec2.SecurityGroup(this, "FilesRuntimeSg", {
      vpc,
      description: "user-files agent runtime ENIs",
      allowAllOutbound: true,
    });
    const mountSg = new ec2.SecurityGroup(this, "FilesMountTargetSg", {
      vpc,
      description: "S3 Files mount targets for the user-files agent",
      allowAllOutbound: false,
    });
    mountSg.addIngressRule(runtimeSg, ec2.Port.tcp(2049), "NFS from the user-files runtime");

    const mountTargets = vpc.privateSubnets.map((subnet, i) => new cdk.CfnResource(this, `UserFilesMountTarget${i}`, {
      type: "AWS::S3Files::MountTarget",
      properties: { FileSystemId: fileSystemId, SubnetId: subnet.subnetId, SecurityGroups: [mountSg.securityGroupId] },
    }));

    // Root `/users`: the mount shows nothing of the bucket outside `users/`.
    const accessPoint = new cdk.CfnResource(this, "UserFilesAccessPoint", {
      type: "AWS::S3Files::AccessPoint",
      properties: {
        FileSystemId: fileSystemId,
        PosixUser: { Uid: "1000", Gid: "1000" },
        RootDirectory: {
          Path: "/users",
          CreationPermissions: { OwnerUid: "1000", OwnerGid: "1000", Permissions: "750" },
        },
      },
    });
    mountTargets.forEach((mt) => accessPoint.node.addDependency(mt));

    new cdk.CfnOutput(this, "UserFilesBucketName", { value: bucket.bucketName });
    new cdk.CfnOutput(this, "UserFilesFileSystemId", { value: fileSystemId });
    new cdk.CfnOutput(this, "UserFilesFileSystemArn", { value: fileSystemArn });
    new cdk.CfnOutput(this, "UserFilesAccessPointArn", { value: accessPoint.getAtt("AccessPointArn").toString() });
    new cdk.CfnOutput(this, "UserFilesSubnetIds", {
      value: vpc.privateSubnets.map((s) => s.subnetId).join(","),
    });
    new cdk.CfnOutput(this, "UserFilesRuntimeSecurityGroupId", { value: runtimeSg.securityGroupId });
  }
}
