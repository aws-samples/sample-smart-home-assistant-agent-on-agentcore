import * as cdk from "aws-cdk-lib";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as iot from "aws-cdk-lib/aws-iot";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as cr from "aws-cdk-lib/custom-resources";
import * as logs from "aws-cdk-lib/aws-logs";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as apigw from "aws-cdk-lib/aws-apigateway";
import * as scheduler from "aws-cdk-lib/aws-scheduler";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as kms from "aws-cdk-lib/aws-kms";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { Construct } from "constructs";
import { userFilesBucketName } from "./user-files-stack";
import * as path from "path";

export class SmartHomeStack extends cdk.Stack {
  /** The chatbot's https origin; the user-files bucket allows browser uploads from it. */
  public readonly chatbotOrigin: string;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // ========================
    // Cognito User Pool
    // ========================
    const userPool = new cognito.UserPool(this, "SmartHomeUserPool", {
      userPoolName: "smarthome-assistant-users",
      selfSignUpEnabled: true,
      signInAliases: { email: true },
      autoVerify: { email: true },
      passwordPolicy: {
        minLength: 8,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: false,
      },
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const userPoolClient = userPool.addClient("SmartHomeAppClient", {
      userPoolClientName: "smarthome-app-client",
      authFlows: { userPassword: true, userSrp: true },
      oAuth: {
        flows: { authorizationCodeGrant: true, implicitCodeGrant: true },
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.PROFILE],
        callbackUrls: ["http://localhost:3000/callback", "https://localhost/callback"],
        logoutUrls: ["http://localhost:3000/", "https://localhost/"],
      },
    });

    const userPoolDomain = userPool.addDomain("SmartHomeDomain", {
      cognitoDomain: { domainPrefix: `smarthome-${cdk.Aws.ACCOUNT_ID}` },
    });
    const platformHostedUi = `${userPoolDomain.domainName}.auth.${cdk.Aws.REGION}.amazoncognito.com`;

    // ========================
    // Brand AWS-B: its own account system, federated into the platform pool
    // ========================
    // Several brands share this one pool, the agent and the gateways. Brand AWS-A
    // signs users in with platform accounts through `SmartHomeAppClient`; brand
    // AWS-B keeps its OWN account system and federates it in over OIDC, so its
    // users never migrate and the agent still sees a single token issuer (each
    // AgentCore authorizer trusts exactly one discovery URL). The pool below plays
    // AWS-B's IdP in this demo; in production it is the brand's existing IdP.
    const awsBIdpPool = new cognito.UserPool(this, "AwsBIdpUserPool", {
      userPoolName: "aws-b-idp",
      selfSignUpEnabled: false,
      signInAliases: { email: true },
      autoVerify: { email: true },
      passwordPolicy: { minLength: 8, requireLowercase: true, requireUppercase: true,
                        requireDigits: true, requireSymbols: false },
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    // Cognito refuses a domain prefix containing "aws", "amazon" or "cognito"
    // ("Invalid request provided" — it does not say which rule).
    awsBIdpPool.addDomain("AwsBIdpDomain", {
      cognitoDomain: { domainPrefix: `brandb-idp-${cdk.Aws.ACCOUNT_ID}` },
    });
    const awsBIdpClient = awsBIdpPool.addClient("AwsBIdpFederationClient", {
      userPoolClientName: "smarthome-platform-federation",
      generateSecret: true,
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
        callbackUrls: [`https://${platformHostedUi}/oauth2/idpresponse`],
      },
      supportedIdentityProviders: [cognito.UserPoolClientIdentityProvider.COGNITO],
    });
    // The brand hands the platform an OIDC client secret; it lives in Secrets
    // Manager and reaches the identity provider as a dynamic reference.
    const awsBIdpClientSecret = new secretsmanager.Secret(this, "AwsBIdpClientSecret", {
      secretName: "smarthome/brands/aws-b/oidc-client-secret",
      description: "OIDC client secret the AWS-B identity provider issued to the platform",
      secretStringValue: awsBIdpClient.userPoolClientSecret,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const awsBIdentityProvider = new cognito.UserPoolIdentityProviderOidc(this, "AwsBIdentityProvider", {
      userPool,
      name: "AWS-B",
      clientId: awsBIdpClient.userPoolClientId,
      clientSecret: awsBIdpClientSecret.secretValue.unsafeUnwrap(),
      issuerUrl: `https://cognito-idp.${cdk.Aws.REGION}.amazonaws.com/${awsBIdpPool.userPoolId}`,
      scopes: ["openid", "email", "profile"],
      attributeMapping: { email: cognito.ProviderAttribute.other("email") },
      attributeRequestMethod: cognito.OidcAttributeRequestMethod.GET,
    });
    // AWS-B's app client on the PLATFORM pool: managed login, authorization code +
    // PKCE, and only the AWS-B IdP — so it cannot be used with a platform password.
    // Callback URLs are set once the CloudFront domains exist (below).
    const awsBAppClient = userPool.addClient("AwsBAppClient", {
      userPoolClientName: "aws-b-app",
      generateSecret: false,
      authFlows: {},
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
        callbackUrls: ["http://localhost:3000/"],
        logoutUrls: ["http://localhost:3000/"],
      },
      supportedIdentityProviders: [cognito.UserPoolClientIdentityProvider.custom("AWS-B")],
    });
    awsBAppClient.node.addDependency(awsBIdentityProvider);

    // ========================
    // Cognito Identity Pool (for IoT device simulator)
    // ========================
    const identityPool = new cognito.CfnIdentityPool(this, "SmartHomeIdentityPool", {
      identityPoolName: "smarthome_identity_pool",
      // No guest identities. Every client signs in first, and a guest role is a
      // standing grant to anyone holding the pool id (which ships in config.js).
      allowUnauthenticatedIdentities: false,
      // Every brand's app client: the device simulator federates whichever
      // client its user signed in through.
      cognitoIdentityProviders: [userPoolClient, awsBAppClient].map((c) => ({
        clientId: c.userPoolClientId,
        providerName: userPool.userPoolProviderName,
      })),
    });

    // `.withSessionTags()` adds sts:TagSession to the trust policy. Required: the
    // Identity Pool now passes the User Pool `sub` as the session tag `usersub`
    // (below), and AssumeRoleWithWebIdentity with tags fails for every user,
    // console and chatbot included, if the role does not allow tagging.
    const authRole = new iam.Role(this, "CognitoAuthRole", {
      assumedBy: new iam.FederatedPrincipal("cognito-identity.amazonaws.com", {
        StringEquals: { "cognito-identity.amazonaws.com:aud": identityPool.ref },
        "ForAnyValue:StringLike": { "cognito-identity.amazonaws.com:amr": "authenticated" },
      }, "sts:AssumeRoleWithWebIdentity").withSessionTags(),
    });

    // Per-user MQTT isolation. The topic scheme is `smarthome/<User Pool sub>/...`,
    // but the obvious policy variable, `cognito-identity.amazonaws.com:sub`, is the
    // IDENTITY POOL id, not that sub — which is why every user used to get `*`.
    // Principal tags close the gap: the Identity Pool copies the token's `sub`
    // claim into the session tag `usersub`, and the policy keys every MQTT
    // resource on `${aws:PrincipalTag/usersub}`. A user can now connect only as
    // `<own sub>-*`, and subscribe, receive and publish only under their own
    // prefix; another user's `/command`, `/state` and `/history` are out of reach.
    // The iot-control Lambda (the agent's path) is unaffected: it has its own role.
    new cognito.CfnIdentityPoolPrincipalTag(this, "IdentityPoolPrincipalTags", {
      identityPoolId: identityPool.ref,
      identityProviderName: userPool.userPoolProviderName,
      principalTags: { usersub: "sub" },
      useDefaults: false,
    });
    const iotArn = (kind: string, rest: string) =>
      `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:${kind}/${rest}`;
    authRole.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Connect"],
      resources: [iotArn("client", "${aws:PrincipalTag/usersub}-*")],
    }));
    authRole.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Subscribe"],
      resources: [iotArn("topicfilter", "smarthome/${aws:PrincipalTag/usersub}/*")],
    }));
    authRole.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:Receive", "iot:Publish"],
      resources: [iotArn("topic", "smarthome/${aws:PrincipalTag/usersub}/*")],
    }));

    new cognito.CfnIdentityPoolRoleAttachment(this, "IdentityPoolRoles", {
      identityPoolId: identityPool.ref,
      roles: { authenticated: authRole.roleArn },
    });

    // ========================
    // IoT Core
    // ========================
    const iotEndpoint = new cr.AwsCustomResource(this, "IoTEndpoint", {
      onCreate: {
        service: "Iot",
        action: "describeEndpoint",
        parameters: { endpointType: "iot:Data-ATS" },
        physicalResourceId: cr.PhysicalResourceId.fromResponse("endpointAddress"),
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: cr.AwsCustomResourcePolicy.ANY_RESOURCE }),
    });
    const iotEndpointAddress = iotEndpoint.getResponseField("endpointAddress");

    for (const deviceType of ["led_matrix", "rice_cooker", "fan", "oven"]) {
      new iot.CfnThing(this, `IoTThing-${deviceType}`, { thingName: `smarthome-${deviceType}` });
    }

    // AWS IoT Core, even for SigV4 WebSocket MQTT, enforces authorization
    // via an IoT *Policy* (distinct from IAM) — this is a long-standing quirk
    // of connecting authenticated Cognito users. The device-simulator attaches
    // this policy to each user's Cognito identity at login via iot:AttachPolicy.
    // For an authenticated Cognito identity the effective permission is the
    // INTERSECTION of this policy and the role's IAM policy, so the per-user
    // scoping lives in the IAM statements above and this one can stay broad.
    new iot.CfnPolicy(this, "DeviceSimClientPolicy", {
      policyName: "smarthome-device-sim-client",
      policyDocument: {
        Version: "2012-10-17",
        Statement: [
          { Effect: "Allow", Action: ["iot:Connect", "iot:Subscribe", "iot:Receive", "iot:Publish"], Resource: "*" },
        ],
      },
    });
    // Allow the authenticated users to self-attach the policy above to their
    // own Cognito identity. iot:AttachPolicy's resource policy binds against
    // both the policy ARN AND the target identity, and the target is a
    // transient `cognito-identity.amazonaws.com:sub` that can't be enumerated
    // in advance, so we use `*` here. The policy document itself
    // (smarthome-device-sim-client) is the least-privileged MQTT policy,
    // limiting blast radius even if someone forced an attach.
    authRole.addToPolicy(new iam.PolicyStatement({
      actions: ["iot:AttachPolicy", "iot:ListAttachedPolicies"],
      resources: ["*"],
    }));

    // ========================
    // Lambda - IoT Control (AgentCore Gateway target)
    // ========================
    const iotControlLambda = new lambda.Function(this, "IoTControlLambda", {
      functionName: "smarthome-iot-control",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/iot-control")),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      environment: { IOT_ENDPOINT: iotEndpointAddress, AWS_IOT_REGION: cdk.Aws.REGION },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    iotControlLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["iot:Publish"],
      resources: [`arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:topic/smarthome/*`],
    }));

    iotControlLambda.addPermission("AgentCoreGatewayInvoke", {
      principal: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
    });

    // ========================
    // Lambda - IoT Discovery (AgentCore Gateway target)
    // ========================
    const iotDiscoveryLambda = new lambda.Function(this, "IoTDiscoveryLambda", {
      functionName: "smarthome-iot-discovery",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/iot-discovery")),
      timeout: cdk.Duration.seconds(10),
      memorySize: 128,
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    iotDiscoveryLambda.addPermission("AgentCoreGatewayInvoke", {
      principal: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
    });

    // ========================
    // DynamoDB - Device State
    // The cloud-side copy of what the simulator is currently showing. The link
    // used to be one-way (agent -> MQTT -> browser), so device state lived only
    // in React state and nothing could answer "is that light on".
    //
    // ttl is 24h: a simulator closed for a day should read as absent rather
    // than serving a stale state the agent would report as current.
    // ========================
    const deviceStateTable = new dynamodb.Table(this, "DeviceStateTable", {
      tableName: "smarthome-device-state",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "deviceId", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ========================
    // DynamoDB - Sensor History
    // Time series for the sensor metrics, so "the temperature over the last 24
    // hours" has something to read.
    //
    // The partition key includes the METRIC, not just user+device: all four
    // metrics of a sensor are sampled at the same instant, so keying on
    // (device, ts) alone would make them collide and only the last write of
    // each timestamp would survive. One metric per partition also keeps the
    // numeric `ts` sort key usable for a plain range query.
    // ========================
    const sensorHistoryTable = new dynamodb.Table(this, "SensorHistoryTable", {
      tableName: "smarthome-sensor-history",
      partitionKey: { name: "metricKey", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "ts", type: dynamodb.AttributeType.NUMBER },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ========================
    // IoT Topic Rules - device state and sensor history -> DynamoDB
    //
    // The rule writes straight to DynamoDB with no Lambda in the path: fewer
    // moving parts, no cold start, and no per-message compute cost.
    //
    // Both rules extract the user and device from the topic itself
    // (`smarthome/{sub}/{deviceId}/state`) rather than trusting the payload, so
    // a client cannot report state on another user's behalf — the topic is what
    // IoT authorised, the body is not.
    //
    // NOTE: a rule whose SQL does not match, or whose role cannot write, drops
    // the message silently. There is no error surface, which is why the deploy
    // runbook publishes a test message and checks the table.
    // ========================
    const topicRuleRole = new iam.Role(this, "DeviceStateRuleRole", {
      assumedBy: new iam.ServicePrincipal("iot.amazonaws.com"),
      description: "Lets IoT topic rules write device state and sensor history",
    });
    deviceStateTable.grantWriteData(topicRuleRole);
    sensorHistoryTable.grantWriteData(topicRuleRole);

    new iot.CfnTopicRule(this, "DeviceStateRule", {
      ruleName: "smarthome_device_state",
      topicRulePayload: {
        // dynamoDBv2 writes each selected field as its own column, so the table's
        // key attributes have to come out of the SELECT. userId and deviceId are
        // taken from the TOPIC (`smarthome/{sub}/{deviceId}/state`, hence
        // topic(2)/topic(3)) rather than the payload: the topic is what IoT
        // authorised, so a client cannot report state as another user by putting
        // a different id in the body.
        //
        // `+` matches exactly one segment, which keeps this off /command traffic.
        // ttl matches the table's 24h intent — a simulator closed for a day
        // should read as absent rather than serve stale state as current.
        sql:
          "SELECT topic(2) as userId, topic(3) as deviceId, state, online, " +
          "reportedAt, (timestamp() / 1000) + 86400 as ttl " +
          "FROM 'smarthome/+/+/state'",
        awsIotSqlVersion: "2016-03-23",
        ruleDisabled: false,
        actions: [
          {
            dynamoDBv2: {
              roleArn: topicRuleRole.roleArn,
              putItem: { tableName: deviceStateTable.tableName },
            },
          },
        ],
      },
    });

    // Sensor history needs a Lambda where device state does not: dynamoDBv2
    // writes one item per message, but seeding 24h of 5-minute samples is ~288
    // points per metric, so the simulator sends one message carrying an array
    // and this expands it with BatchWriteItem.
    const historyIngestLambda = new lambda.Function(this, "IoTHistoryIngestLambda", {
      functionName: "smarthome-iot-history-ingest",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/iot-history-ingest")),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      environment: { SENSOR_HISTORY_TABLE: sensorHistoryTable.tableName },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });
    sensorHistoryTable.grantWriteData(historyIngestLambda);

    new iot.CfnTopicRule(this, "SensorHistoryRule", {
      ruleName: "smarthome_sensor_history",
      topicRulePayload: {
        // `topic()` is selected explicitly: the ingest Lambda derives the user
        // and device from the topic rather than the body, so a client cannot
        // write history into another user's partition.
        sql: "SELECT *, topic() as topic FROM 'smarthome/+/+/history'",
        awsIotSqlVersion: "2016-03-23",
        ruleDisabled: false,
        actions: [{ lambda: { functionArn: historyIngestLambda.functionArn } }],
      },
    });

    historyIngestLambda.addPermission("IoTRuleInvoke", {
      principal: new iam.ServicePrincipal("iot.amazonaws.com"),
      sourceArn: `arn:aws:iot:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:rule/smarthome_sensor_history`,
    });

    // ========================
    // Lambda - IoT Query (AgentCore Gateway target)
    // The read half: current device state and sensor history.
    // ========================
    const iotQueryLambda = new lambda.Function(this, "IoTQueryLambda", {
      functionName: "smarthome-iot-query",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/iot-query")),
      timeout: cdk.Duration.seconds(15),
      memorySize: 256,
      environment: {
        DEVICE_STATE_TABLE: deviceStateTable.tableName,
        SENSOR_HISTORY_TABLE: sensorHistoryTable.tableName,
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    deviceStateTable.grantReadData(iotQueryLambda);
    sensorHistoryTable.grantReadData(iotQueryLambda);

    iotQueryLambda.addPermission("AgentCoreGatewayInvoke", {
      principal: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
    });

    // ========================
    // Lambda - Navigation DeepLink (AgentCore Gateway target)
    //
    // A keyword-to-URL lookup, so it needs no IAM permissions, no table and no
    // caller identity. It is a Gateway target rather than an in-process agent
    // tool so that it lands in Cedar and on the Admin Console's Tool Policy
    // page like every other tool — see the Lambda's docstring for why a tool
    // outside the control plane is not acceptable here.
    // ========================
    const navDeepLinkLambda = new lambda.Function(this, "NavDeepLinkLambda", {
      functionName: "smarthome-nav-deeplink",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/nav-deeplink"), {
        exclude: ["tests", "__pycache__", "*.pyc"],
      }),
      timeout: cdk.Duration.seconds(10),
      memorySize: 128,
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    navDeepLinkLambda.addPermission("AgentCoreGatewayInvoke", {
      principal: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
    });

    // ========================
    // Cognito Admin Group + Default Admin User
    // ========================
    const adminGroup = new cognito.CfnUserPoolGroup(this, "AdminGroup", {
      userPoolId: userPool.userPoolId,
      groupName: "admin",
      description: "Administrators who can manage agent skills",
    });

    const adminUsername = "admin@smarthome.local";

    // The admin password is GENERATED, not written down. It used to be a literal
    // here and a stack output, so every template, every cdk-outputs.json and every
    // deploy log carried a working admin credential for every deployment of this
    // reference solution. Secrets Manager now generates it, under a dedicated KMS
    // key with rotation on, and only the bootstrap function below can read it.
    // Operators fetch it from Secrets Manager when they need to sign in; scripts
    // read it at run time and never print it (scripts/admin_credentials.py).
    const adminSecretKey = new kms.Key(this, "AdminSecretKey", {
      alias: "alias/smarthome-admin-secret",
      description: "Encrypts the generated platform admin password",
      enableKeyRotation: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const adminSecret = new secretsmanager.Secret(this, "AdminPasswordSecret", {
      secretName: "smarthome/admin-password",
      description: "Generated password of the platform administrator (Admin Console)",
      encryptionKey: adminSecretKey,
      generateSecretString: {
        secretStringTemplate: JSON.stringify({ username: adminUsername }),
        generateStringKey: "password",
        passwordLength: 24,
        // Characters that break shells, JSON or URLs when an operator pastes it.
        excludeCharacters: "\"'`\\/@ :;&$|<>{}[]()",
        requireEachIncludedType: true,
      },
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // Creates the admin if missing and sets the secret's password as permanent,
    // on Create AND Update — so an existing deployment moves off the old literal
    // at its next deploy. See cdk/lambda/admin-bootstrap/index.py.
    const adminBootstrapFn = new lambda.Function(this, "AdminBootstrapLambda", {
      functionName: "smarthome-admin-bootstrap",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/admin-bootstrap"), {
        exclude: ["tests", "__pycache__"],
      }),
      timeout: cdk.Duration.seconds(30),
    });
    adminSecret.grantRead(adminBootstrapFn);
    adminBootstrapFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["cognito-idp:AdminGetUser", "cognito-idp:AdminCreateUser",
                "cognito-idp:AdminSetUserPassword", "cognito-idp:AdminAddUserToGroup"],
      resources: [userPool.userPoolArn],
    }));
    const adminBootstrap = new cdk.CustomResource(this, "PlatformAdmin", {
      serviceToken: new cr.Provider(this, "AdminBootstrapProvider", {
        onEventHandler: adminBootstrapFn,
      }).serviceToken,
      properties: {
        UserPoolId: userPool.userPoolId,
        SecretArn: adminSecret.secretArn,
        GroupName: "admin",
        // Bumped to force a re-apply (e.g. after rotating the secret by hand).
        Revision: "1",
      },
    });
    adminBootstrap.node.addDependency(adminSecret, adminGroup);

    // ========================
    // DynamoDB - Skills Table
    // ========================
    const skillsTable = new dynamodb.Table(this, "SkillsTable", {
      tableName: `smarthome-skills`,
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "skillName", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // The three device tools serve each caller their BRAND's catalog: they read
    // the caller's binding (<sub>, "__brand__") and the brand registry
    // ("__brand__", <id>) to learn the brand's `deviceIds`, and refuse when they
    // cannot (shared/device_catalog.py). Wired here rather than in their own
    // blocks because those are declared before this table exists. GetItem and
    // Query only: no Scan and no writes, since this table also holds the
    // permission and prompt rows that govern the agents.
    for (const deviceTool of [iotControlLambda, iotDiscoveryLambda, iotQueryLambda]) {
      deviceTool.addEnvironment("SKILLS_TABLE_NAME", skillsTable.tableName);
      deviceTool.addToRolePolicy(new iam.PolicyStatement({
        actions: ["dynamodb:GetItem", "dynamodb:Query"],
        resources: [skillsTable.tableArn],
      }));
    }

    // ========================
    // DynamoDB - Scenarios Table
    // Scene definitions and reusable templates for the task-management
    // agent: a trigger, a list of device actions, and whether it is active.
    //
    // A separate table rather than more prefixes on skillsTable. That table
    // already carries eleven reserved `skillName` prefixes (__settings__,
    // __permissions__, __prompt_*__, __a2a_permissions__, __tenant_env_*__,
    // __opt_*__, __policy_engine__, __tool_policy_*__, __erp_owner__), and the
    // decisive reason is authorization rather than tidiness: the scenario agent
    // needs WRITE access, and writing to skillsTable would let it edit the
    // permission and prompt rows that govern it. That is a privilege escalation,
    // not a schema preference.
    //
    // TemplateIndex exists so listing templates is a Query. The predecessor
    // design scanned a table with no GSI and filtered client-side, which is the
    // kind of thing that works at demo scale and quietly does not later.
    // ========================
    const scenariosTable = new dynamodb.Table(this, "ScenariosTable", {
      tableName: "smarthome-scenarios",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "scenarioKey", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    scenariosTable.addGlobalSecondaryIndex({
      indexName: "TemplateIndex",
      // A constant partition key ("template") so every template lives in one
      // partition and can be listed newest-first by the sort key. The row count
      // is bounded by the template library, not by user count, so the usual
      // hot-partition objection to a constant PK does not apply here.
      partitionKey: { name: "templateScope", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "updatedAt", type: dynamodb.AttributeType.STRING },
    });

    // ========================
    // DynamoDB - Browser Sessions Table
    // Tracks live AgentCore browser sessions so the chatbot can surface
    // liveViewUrl and status. ttl auto-evicts stale rows after 1h.
    // ========================
    const browserSessionsTable = new dynamodb.Table(this, "BrowserSessionsTable", {
      tableName: "smarthome-browser-sessions",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sessionId", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ========================
    // DynamoDB - Code Interpreter Sessions Table
    // The execute_python tool appends one row per code-execution run with the
    // submitted code, streamed stdout/stderr, and chart paths; the chatbot
    // polls /sessions?action=code-active to render the CodeInterpreter tab
    // live. Same shape/lifecycle as the browser-sessions table (ttl 1h).
    // ========================
    const codeSessionsTable = new dynamodb.Table(this, "CodeSessionsTable", {
      tableName: "smarthome-code-sessions",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sessionId", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ========================
    // DynamoDB - Runtime Sessions Table
    // Tracks every AgentCore Runtime session (text + voice) per user. The
    // sort key embeds the sessionId so each new per-login session adds a row
    // instead of overwriting the last one — the admin Sessions tab renders
    // the full history from this table.
    // ========================
    const runtimeSessionsTable = new dynamodb.Table(this, "RuntimeSessionsTable", {
      tableName: "smarthome-runtime-sessions",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sessionKey", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ========================
    // DynamoDB - User Feedback Table
    // Real thumbs up/down from the chatbot. Before this table the Overview
    // dashboard's satisfaction card was hardcoded mock data, because the only
    // feedback path was the `user-feedback` skill writing JSON files into a
    // runtime's /mnt/workspace/feedback/ — readable one at a time through
    // Remote Shell, never aggregatable into a number.
    //
    // The sort key embeds the turn id so a user can change their vote on a turn
    // (overwrite) while each turn keeps its own row. Sorting by `ts` first is
    // what makes the dashboard's per-day trend a range query instead of a scan
    // with a client-side filter.
    // ========================
    const feedbackTable = new dynamodb.Table(this, "FeedbackTable", {
      tableName: "smarthome-feedback",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "feedbackKey", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // AWS Agent Registry record transitions, as delivered by the EventBridge rule
    // below and enriched by the admin API. The Registry itself only keeps a record's
    // CURRENT status plus one statusReason, overwritten on the next change; this is
    // where "who submitted what, when, and what happened to it" survives long enough
    // for an admin to see it. Keyed by registry so one query is the whole feed, and
    // by time#eventId so a redelivered event overwrites itself. 30-day TTL, set by
    // the writer.
    const registryEventsTable = new dynamodb.Table(this, "RegistryEventsTable", {
      tableName: "smarthome-registry-events",
      partitionKey: { name: "registryId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "eventKey", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "ttl",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // ========================
    // DynamoDB - Support Table
    // After-sales tickets and purchase dates (shared/support_model.py). The
    // customer-service sub-agent writes them, the admin API starts the hand-off
    // to Amazon Connect and lists them for the console, and the Connect event
    // Lambda closes a ticket when the agent's chat ends.
    //
    // Its own table for the reason scenarios have one: the agent WRITES, and
    // write access to skillsTable would let it edit the permission and prompt
    // rows that govern it. Keyed by the Cognito sub, so "only your own tickets"
    // is the partition key rather than a filter. SK is `ticket#<id>` or
    // `purchase#<deviceId>`.
    //
    // Both indexes are sparse by design: a purchase row has no `updatedAt`, so
    // it never lists among a brand's tickets; `brand` is omitted for a caller
    // with none (an empty string is not a valid index key); `contactId` exists
    // only once a hand-off has started. The sub-agent's IAM grant is applied by
    // a2a-agent-registry/deploy.py, not here, like the scenarios table's.
    // ========================
    const supportTable = new dynamodb.Table(this, "SupportTable", {
      tableName: "smarthome-support",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    // The console's Support Tickets page: one brand's tickets, newest first.
    supportTable.addGlobalSecondaryIndex({
      indexName: "brand-updatedAt",
      partitionKey: { name: "brand", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "updatedAt", type: dynamodb.AttributeType.STRING },
    });
    // A Connect contact event names only the contact, so this is how it finds
    // the ticket it belongs to.
    supportTable.addGlobalSecondaryIndex({
      indexName: "contactId",
      partitionKey: { name: "contactId", type: dynamodb.AttributeType.STRING },
    });
    new cdk.CfnOutput(this, "SupportTableName", { value: supportTable.tableName });

    // ========================
    // S3 - Skill Files (scripts, references, assets)
    // ========================
    const skillFilesBucket = new s3.Bucket(this, "SkillFilesBucket", {
      bucketName: `smarthome-skill-files-${cdk.Aws.ACCOUNT_ID}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      cors: [
        {
          allowedMethods: [s3.HttpMethods.GET, s3.HttpMethods.PUT],
          allowedOrigins: ["*"],
          allowedHeaders: ["*"],
          maxAge: 3600,
        },
      ],
    });

    // ========================
    // Lambda - Admin API
    // ========================
    const adminLambda = new lambda.Function(this, "AdminLambda", {
      functionName: "smarthome-admin-api",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/admin-api")),
      // 60s (not 30s) so the ops dashboard's Logs Insights polling has headroom;
      // the effective ceiling is API Gateway's hard 29s integration timeout,
      // which dashboard.py stays inside via SPANS_QUERY_BUDGET_SECONDS.
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      environment: {
        SKILLS_TABLE_NAME: skillsTable.tableName,
        SKILL_FILES_BUCKET: skillFilesBucket.bucketName,
        AGENT_RUNTIME_ARN: "PLACEHOLDER_SET_BY_SETUP_SCRIPT",
        COGNITO_USER_POOL_ID: userPool.userPoolId,
        // The app client a sub-agent's authorizer must name in `allowedAudience`.
        // The conformance check reports a runtime pointed at a different one, which
        // refuses a fully granted user with a message about `client_id`.
        COGNITO_APP_CLIENT_ID: userPoolClient.userPoolClientId,
        BROWSER_SESSIONS_TABLE_NAME: browserSessionsTable.tableName,
        CODE_SESSIONS_TABLE_NAME: codeSessionsTable.tableName,
        RUNTIME_SESSIONS_TABLE_NAME: runtimeSessionsTable.tableName,
        FEEDBACK_TABLE_NAME: feedbackTable.tableName,
        REGISTRY_EVENTS_TABLE_NAME: registryEventsTable.tableName,
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });
    skillsTable.grantReadWriteData(adminLambda);
    skillFilesBucket.grantReadWrite(adminLambda);
    browserSessionsTable.grantReadData(adminLambda);
    codeSessionsTable.grantReadData(adminLambda);
    runtimeSessionsTable.grantReadWriteData(adminLambda);
    feedbackTable.grantReadWriteData(adminLambda);
    registryEventsTable.grantReadWriteData(adminLambda);

    // ========================
    // Lambda - User Init (Cognito Post-Confirmation trigger)
    // Binds a new user to the brand of the app they signed up through. It grants
    // no tools: the brand layer's Cedar permit covers every user of the brand
    // (shared/tool_grants.py), so it needs no policy-engine or gateway permissions,
    // and creates no knowledge-base folder, so it needs no bucket access either.
    // Separate Lambda to avoid circular dependency with admin API's Cognito authorizer.
    // ========================
    const userInitLambda = new lambda.Function(this, "UserInitLambda", {
      functionName: "smarthome-user-init",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/user-init")),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      environment: {
        SKILLS_TABLE_NAME: skillsTable.tableName,
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });
    skillsTable.grantReadWriteData(userInitLambda);

    userPool.addTrigger(cognito.UserPoolOperation.POST_CONFIRMATION, userInitLambda);

    // ========================
    // Lambda - pre token generation (GLOBAL A2A grants -> cognito:groups claim)
    // ========================
    //
    // Global grants are not materialised as memberships. "Everyone may reach this
    // sub-agent" written once per user is a constant written a million times, and
    // Cognito's `UserUpdate` category caps the writes at 25 RPS account-wide and is
    // NOT adjustable — plus 100 groups per user, plus one billable MAU per
    // membership change. See cdk/lambda/pre-token/index.py.
    //
    // V1 (`PRE_TOKEN_GENERATION`), not V2: V1 is available on every user pool
    // feature plan and can already override `cognito:groups` in the ID token, which
    // is the token we send to a sub-agent. V2 would only add access-token
    // customisation, which nothing here needs.
    const preTokenLambda = new lambda.Function(this, "PreTokenLambda", {
      functionName: "smarthome-pre-token",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/pre-token")),
      // This runs on the sign-in path, so the timeout is a user-visible latency
      // ceiling rather than a safety net. Two DynamoDB gets plus a per-minute
      // cached Registry read; 10s leaves room for a cold start without letting a
      // hung call hold up authentication.
      timeout: cdk.Duration.seconds(10),
      memorySize: 256,
      environment: {
        SKILLS_TABLE_NAME: skillsTable.tableName,
        REGISTRY_ID: "PLACEHOLDER_SET_BY_SETUP_SCRIPT",
      },
    });
    // Read for grants and brands; write ONLY to bind a federated user to their
    // IdP's brand on first sign-in (brands.bind, conditional, never overwrites).
    skillsTable.grantReadWriteData(preTokenLambda);
    // Registry left the `bedrock-agentcore` namespace at GA and the broad grant no
    // longer covers it, so these are named explicitly. Read-only: this Lambda
    // decides what a token may claim and must never be able to change a record.
    preTokenLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "agent-registry:ListRegistryRecords",
        "agent-registry:GetRegistryRecord",
      ],
      resources: ["*"],
    }));
    userPool.addTrigger(cognito.UserPoolOperation.PRE_TOKEN_GENERATION,
                        preTokenLambda);

    // ========================
    // Lambda - pre authentication (an account signs in only through its own brand)
    // ========================
    // The pool is shared, so nothing else stops a password user of one brand from
    // presenting their credentials to another brand's app client. Fails open on
    // its own errors: the brand claim never comes from the client, so a sign-in
    // let through still carries the user's own brand. See lambda/pre-auth.
    const preAuthLambda = new lambda.Function(this, "PreAuthLambda", {
      functionName: "smarthome-pre-auth",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/pre-auth"), {
        exclude: ["tests", "__pycache__"],
      }),
      timeout: cdk.Duration.seconds(5),
      memorySize: 256,
      environment: { SKILLS_TABLE_NAME: skillsTable.tableName },
    });
    skillsTable.grantReadData(preAuthLambda);
    userPool.addTrigger(cognito.UserPoolOperation.PRE_AUTHENTICATION, preAuthLambda);

    // ========================
    // API Gateway - Admin API
    // ========================
    const adminApi = new apigw.RestApi(this, "AdminApi", {
      restApiName: "smarthome-admin-api",
      defaultCorsPreflightOptions: {
        allowOrigins: apigw.Cors.ALL_ORIGINS,
        allowMethods: apigw.Cors.ALL_METHODS,
        allowHeaders: ["Content-Type", "Authorization"],
      },
    });

    const cognitoAuthorizer = new apigw.CognitoUserPoolsAuthorizer(this, "AdminAuthorizer", {
      cognitoUserPools: [userPool],
    });
    const authMethodOptions: apigw.MethodOptions = {
      authorizer: cognitoAuthorizer,
      authorizationType: apigw.AuthorizationType.COGNITO,
    };

    // `allowTestInvoke: false` halves the Lambda resource policy by skipping
    // the /test-invoke-stage/* permission. Without this the admin API sits
    // within ~250 bytes of the 20 KB Lambda resource-policy cap (AWS quota),
    // and a fresh cold deploy can fail with "The final policy size is bigger
    // than the limit (20480)".
    const adminIntegration = new apigw.LambdaIntegration(adminLambda, {
      allowTestInvoke: false,
    });

    // /users (Cognito users)
    const usersApiResource = adminApi.root.addResource("users");
    usersApiResource.addMethod("GET", adminIntegration, authMethodOptions);
    // POST /users — action-based dispatch (create user | add-to-admin); piggybacks
    // on the existing /users resource to avoid new API Gateway methods (20KB cap).
    usersApiResource.addMethod("POST", adminIntegration, authMethodOptions);

    // /users/{userId}/permissions
    const userIdPermResource = usersApiResource.addResource("{userId}");
    const permissionsResource = userIdPermResource.addResource("permissions");
    permissionsResource.addMethod("GET", adminIntegration, authMethodOptions);
    permissionsResource.addMethod("PUT", adminIntegration, authMethodOptions);

    // /tools (Gateway tools)
    const toolsResource = adminApi.root.addResource("tools");
    toolsResource.addMethod("GET", adminIntegration, authMethodOptions);

    // /memories
    const memoriesResource = adminApi.root.addResource("memories");
    memoriesResource.addMethod("GET", adminIntegration, authMethodOptions);

    // /memories/{actorId}
    const memoryActorResource = memoriesResource.addResource("{actorId}");
    memoryActorResource.addMethod("GET", adminIntegration, authMethodOptions);

    // /skills
    const skillsResource = adminApi.root.addResource("skills");
    skillsResource.addMethod("GET", adminIntegration, authMethodOptions);
    skillsResource.addMethod("POST", adminIntegration, authMethodOptions);

    // /skills/users
    const skillUsersResource = skillsResource.addResource("users");
    skillUsersResource.addMethod("GET", adminIntegration, authMethodOptions);

    // /skills/{userId}/{skillName}
    const userIdResource = skillsResource.addResource("{userId}");
    const skillNameResource = userIdResource.addResource("{skillName}");
    skillNameResource.addMethod("GET", adminIntegration, authMethodOptions);
    skillNameResource.addMethod("PUT", adminIntegration, authMethodOptions);
    skillNameResource.addMethod("DELETE", adminIntegration, authMethodOptions);

    // /skills/{userId}/{skillName}/files
    const filesResource = skillNameResource.addResource("files");
    filesResource.addMethod("GET", adminIntegration, authMethodOptions);
    filesResource.addMethod("DELETE", adminIntegration, authMethodOptions);

    // /skills/{userId}/{skillName}/files/upload-url
    const uploadUrlResource = filesResource.addResource("upload-url");
    uploadUrlResource.addMethod("POST", adminIntegration, authMethodOptions);

    // /skills/{userId}/{skillName}/files/download-url
    const downloadUrlResource = filesResource.addResource("download-url");
    downloadUrlResource.addMethod("POST", adminIntegration, authMethodOptions);

    // /settings/{userId}
    const settingsResource = adminApi.root.addResource("settings").addResource("{userId}");
    settingsResource.addMethod("GET", adminIntegration, authMethodOptions);
    settingsResource.addMethod("PUT", adminIntegration, authMethodOptions);

    // NOTE: Per-user & global system prompt overrides for text / voice agents
    // are stored in the existing skills DynamoDB table under reserved sort
    // keys (skillName = "__prompt_text__" / "__prompt_voice__") and served
    // through the EXISTING /skills routes — no new API Gateway methods were
    // added here because the admin Lambda's resource-policy is at the 20 KB
    // cap. The Lambda recognises the reserved sort keys in list/get/put/delete
    // paths and enforces the 16 KB promptBody limit in-line.

    // /sessions
    const sessionsResource = adminApi.root.addResource("sessions");
    sessionsResource.addMethod("GET", adminIntegration, authMethodOptions);
    // POST /sessions?action=feedback — end-user thumbs up/down. Dispatched by
    // action inside the Lambda, ahead of the admin gate, because the users doing
    // the voting are not admins.
    sessionsResource.addMethod("POST", adminIntegration, authMethodOptions);

    // /sessions/{sessionId}/stop
    const sessionIdResource = sessionsResource.addResource("{sessionId}");
    const stopResource = sessionIdResource.addResource("stop");
    stopResource.addMethod("POST", adminIntegration, authMethodOptions);

    // /knowledge-bases (consolidated: action-based dispatch to avoid Lambda policy size limit)
    const kbResource = adminApi.root.addResource("knowledge-bases");
    kbResource.addMethod("GET", adminIntegration, authMethodOptions);
    kbResource.addMethod("POST", adminIntegration, authMethodOptions);

    // Optimization routes — see docs/superpowers/specs/2026-05-14-agentcore-optimization-design.md.
    // Uses plain apigw.Integration + ONE wildcard lambda:InvokeFunction
    // permission on /optimization/* so the admin Lambda's resource policy
    // grows by ~800 bytes total (not ~5-7 KB for per-method auto-permissions).
    // See §8.10 for the 20 KB cap background.
    const optIntegration = new apigw.Integration({
      type: apigw.IntegrationType.AWS_PROXY,
      integrationHttpMethod: "POST",
      uri: `arn:aws:apigateway:${this.region}:lambda:path/2015-03-31/functions/${adminLambda.functionArn}/invocations`,
    });
    adminLambda.addPermission("AdminApiOptimizationInvoke", {
      principal: new iam.ServicePrincipal("apigateway.amazonaws.com"),
      sourceArn: `arn:aws:execute-api:${this.region}:${this.account}:${adminApi.restApiId}/*/*/optimization/*`,
    });

    const optRoot = adminApi.root.addResource("optimization");
    const recsRes = optRoot.addResource("recommendations");
    recsRes.addMethod("GET", optIntegration, authMethodOptions);
    recsRes.addMethod("POST", optIntegration, authMethodOptions);
    const recIdRes = recsRes.addResource("{recId}");
    recIdRes.addMethod("GET", optIntegration, authMethodOptions);
    recIdRes.addMethod("DELETE", optIntegration, authMethodOptions);
    recIdRes.addResource("apply").addMethod("POST", optIntegration, authMethodOptions);

    const bundlesRes = optRoot.addResource("bundles");
    bundlesRes.addMethod("GET", optIntegration, authMethodOptions);
    bundlesRes.addMethod("POST", optIntegration, authMethodOptions);
    const bundleArnRes = bundlesRes.addResource("{bundleArn}");
    bundleArnRes.addMethod("GET", optIntegration, authMethodOptions);
    bundleArnRes.addMethod("DELETE", optIntegration, authMethodOptions);

    const abRes = optRoot.addResource("ab-tests");
    abRes.addMethod("GET", optIntegration, authMethodOptions);
    abRes.addMethod("POST", optIntegration, authMethodOptions);
    const abIdRes = abRes.addResource("{testId}");
    abIdRes.addMethod("GET", optIntegration, authMethodOptions);
    abIdRes.addResource("stop").addMethod("POST", optIntegration, authMethodOptions);

    // Global A/B routing toggle — see spec
    // 2026-05-17-agentcore-optimization-target-based-design.md §4.1.
    const abToggleRes = optRoot.addResource("ab-toggle");
    abToggleRes.addMethod("GET", optIntegration, authMethodOptions);
    abToggleRes.addMethod("PUT", optIntegration, authMethodOptions);

    // Overview ops dashboard — GET /dashboard (spec 2026-07-29 §4).
    // Reuses the same plain-Integration + single wildcard-permission trick as
    // /optimization/* above: the admin Lambda's auto-generated resource policy
    // is at the 20 KB cap, so a per-method auto-permission would break deploys.
    const dashboardIntegration = new apigw.Integration({
      type: apigw.IntegrationType.AWS_PROXY,
      integrationHttpMethod: "POST",
      uri: `arn:aws:apigateway:${this.region}:lambda:path/2015-03-31/functions/${adminLambda.functionArn}/invocations`,
    });
    adminLambda.addPermission("AdminApiDashboardInvoke", {
      principal: new iam.ServicePrincipal("apigateway.amazonaws.com"),
      sourceArn: `arn:aws:execute-api:${this.region}:${this.account}:${adminApi.restApiId}/*/*/dashboard`,
    });
    adminApi.root
      .addResource("dashboard")
      .addMethod("GET", dashboardIntegration, authMethodOptions);

    // The brand registry for the console's scope pickers and Brands page —
    // GET /brands. Same plain-Integration trick, one wildcard permission: the
    // resource policy read back at 12.4 KB over 30 statements (2026-10-02).
    adminLambda.addPermission("AdminApiBrandsInvoke", {
      principal: new iam.ServicePrincipal("apigateway.amazonaws.com"),
      sourceArn: `arn:aws:execute-api:${this.region}:${this.account}:${adminApi.restApiId}/*/*/brands`,
    });
    const brandsResource = adminApi.root.addResource("brands");
    brandsResource.addMethod("GET", dashboardIntegration, authMethodOptions);
    // PUT /brands: a brand's quota, monthly token budget and device subset; a quota
    // change also applies the gateways' rate limits (IAM below). No new Lambda
    // permission: the `*/*/brands` source ARN above already names every method.
    brandsResource.addMethod("PUT", dashboardIntegration, authMethodOptions);

    // After-sales support (spec 2026-10-02-customer-service-agent-design.md §2.5).
    // GET /support/tickets is the console's Support Tickets page. Same plain-
    // Integration trick and ONE wildcard permission (`*/*/support/*`), so a later
    // /support/* method costs the 20 KB resource policy nothing more. The user's
    // own hand-off routes ride on /sessions (?action=support-handoffs,
    // ?action=support-handoff-start) and need no method here.
    adminLambda.addPermission("AdminApiSupportInvoke", {
      principal: new iam.ServicePrincipal("apigateway.amazonaws.com"),
      sourceArn: `arn:aws:execute-api:${this.region}:${this.account}:${adminApi.restApiId}/*/*/support/*`,
    });
    adminApi.root
      .addResource("support")
      .addResource("tickets")
      .addMethod("GET", dashboardIntegration, authMethodOptions);

    // The ticket table, by name rather than through its construct, so this grant
    // does not depend on where the table is declared. Exactly what
    // support_tickets.py calls: GetItem and Query for the hand-off and the
    // console list, UpdateItem for `awaiting_agent -> with_agent`. No Put, Delete
    // or Scan: the admin API never creates, removes or sweeps tickets.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:UpdateItem",
      ],
      resources: [
        `arn:aws:dynamodb:${this.region}:${this.account}:table/smarthome-support`,
        `arn:aws:dynamodb:${this.region}:${this.account}:table/smarthome-support/index/*`,
      ],
    }));

    // StartChatContact for the hand-off. The instance lives in
    // SmartHomeContactCenterStack and its ids reach this Lambda through a
    // DynamoDB row, not this stack, so the grant is every instance and contact
    // flow of this account and region. contact-flow is the resource the call is
    // made against; the instance pattern is listed too in case it is authorized
    // at that level as well (it also covers the flow ARN, so this is the
    // effective scope). Nothing else in Connect is granted.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["connect:StartChatContact"],
      resources: [
        `arn:aws:connect:${this.region}:${this.account}:instance/*`,
        `arn:aws:connect:${this.region}:${this.account}:instance/*/contact-flow/*`,
      ],
    }));

    // The brand quota is enforced as AgentCore Gateway customer rate limits on the
    // tool gateway and the A2A gateway (shared/brand_quotas.py). Create/Get/Update/
    // Delete/List names were checked against the AWS::BedrockAgentCore::
    // GatewayRateLimit resource schema's handler permissions (2026-10-02);
    // BatchPutGatewayRateLimits is not in that schema and is unverified (unused
    // today, granted for a batch apply). ListGateways is how the admin Lambda finds
    // the A2A gateway by name; it was not granted before, so that lookup failed.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "bedrock-agentcore:CreateGatewayRateLimit",
        "bedrock-agentcore:UpdateGatewayRateLimit",
        "bedrock-agentcore:GetGatewayRateLimit",
        "bedrock-agentcore:ListGatewayRateLimits",
        "bedrock-agentcore:DeleteGatewayRateLimit",
        "bedrock-agentcore:BatchPutGatewayRateLimits",
        "bedrock-agentcore:ListGateways",
      ],
      resources: ["*"],
    }));

    // NOTE: Browser-session + workspace-file probing does NOT get its own
    // API Gateway path because the admin Lambda's auto-generated resource
    // policy is already at the 20 KB cap (see the similar note for prompt
    // routes near the top of the Skill section). We piggyback on the
    // existing `GET /sessions` route and dispatch by `?action=browser-*`
    // inside the admin Lambda. No new method = no new Lambda permission.

    // Grant admin Lambda permission to stop runtime sessions and read memory
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "bedrock-agentcore:StopRuntimeSession",
        "bedrock-agentcore:ListActors",
        "bedrock-agentcore:ListMemoryRecords",
        // Short-term memory, for the chatbot's "your recent conversation" on
        // login (GET /sessions?action=history). ListMemoryRecords above reads the
        // LONG-term extractions (facts, preferences, summaries); the raw
        // transcript is events, which is a different pair of APIs.
        "bedrock-agentcore:ListSessions",
        "bedrock-agentcore:ListEvents",
      ],
      resources: ["*"],
    }));

    // AgentCore Optimization (preview) — recommendations, configuration bundles, A/B tests.
    // Resource-level conditions are not yet supported by the preview service; tighten when GA ships.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "bedrock-agentcore:StartRecommendation",
        "bedrock-agentcore:GetRecommendation",
        "bedrock-agentcore:ListRecommendations",
        "bedrock-agentcore:DeleteRecommendation",
        "bedrock-agentcore:CreateABTest",
        "bedrock-agentcore:GetABTest",
        "bedrock-agentcore:UpdateABTest",
        "bedrock-agentcore:ListABTests",
        "bedrock-agentcore:DeleteABTest",
        "bedrock-agentcore-control:CreateConfigurationBundle",
        "bedrock-agentcore-control:UpdateConfigurationBundle",
        "bedrock-agentcore-control:GetConfigurationBundle",
        "bedrock-agentcore-control:GetConfigurationBundleVersion",
        "bedrock-agentcore-control:ListConfigurationBundles",
        "bedrock-agentcore-control:ListConfigurationBundleVersions",
        "bedrock-agentcore-control:DeleteConfigurationBundle",
        "bedrock-agentcore-control:UpdateGatewayTarget",
      ],
      resources: ["*"],
    }));

    // Grant admin Lambda CloudWatch Logs Insights access on the AgentCore GenAI
    // span groups. Used for the Sessions tab's per-session token totals and the
    // Overview page's TTFT / token-split cards.
    //
    // TWO resources, because AgentCore moved where spans are written. They used
    // to land in the account-wide `aws/spans` group; since 2026-08-05 each
    // runtime writes its own (`/aws/bedrock-agentcore/runtimes/{id}-DEFAULT`,
    // `spans` stream). Both are granted: the old group still holds history a 30d
    // dashboard range reaches back into, and the new ones hold everything since.
    //
    // The runtime groups are wildcarded rather than enumerated. The A2A
    // specialists' runtime ids are not known to this stack — they are deployed
    // separately by a2a-agent-registry/deploy.py and arrive via
    // DASHBOARD_EXTRA_RUNTIME_ARNS — so naming them here would mean a stack
    // deploy every time a specialist is redeployed, and the read would fail
    // silently until it happened. Scoped to the AgentCore runtime path, so this
    // is not a grant over all log groups in the account.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "logs:StartQuery",
        "logs:StopQuery",
      ],
      resources: [
        `arn:aws:logs:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:log-group:aws/spans:*`,
        `arn:aws:logs:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:log-group:/aws/bedrock-agentcore/runtimes/*`,
      ],
    }));
    // DescribeLogGroups so the dashboard can skip a group that no longer exists.
    // Necessary, not tidiness: StartQuery rejects the whole request if ANY named
    // group is missing, so one torn-down specialist runtime still listed in
    // DASHBOARD_EXTRA_RUNTIME_ARNS would otherwise take down every spans card.
    // The API does not support resource-level scoping.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["logs:DescribeLogGroups"],
      resources: ["*"],
    }));
    // GetQueryResults doesn't support resource-level scoping.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["logs:GetQueryResults"],
      resources: ["*"],
    }));

    // Overview ops dashboard (spec 2026-07-29). CloudWatch metric reads back
    // the health + evaluation cards; CloudTrail supplies endpoint version
    // change history; the AgentCore control reads supply live version/endpoint
    // state. Note ListABTests + Logs Insights are already granted above.
    // None of these APIs support resource-level scoping.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "cloudwatch:GetMetricData",
        "cloudwatch:ListMetrics",
        "cloudtrail:LookupEvents",
        // NOTE: these two authorize under the `bedrock-agentcore:` prefix even
        // though the SDK exposes them on the `bedrock-agentcore-control`
        // client. Granting the -control prefix alone yields AccessDenied
        // (verified against the live runtime), so both are listed.
        "bedrock-agentcore:ListAgentRuntimeEndpoints",
        "bedrock-agentcore:ListAgentRuntimeVersions",
        "bedrock-agentcore-control:ListAgentRuntimeEndpoints",
        "bedrock-agentcore-control:ListAgentRuntimeVersions",
      ],
      resources: ["*"],
    }));

    // Grant admin Lambda S3 read for gateway tool schemas (stored in CDK assets bucket)
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["s3:GetObject"],
      resources: [`arn:aws:s3:::cdk-*-assets-${cdk.Aws.ACCOUNT_ID}-${cdk.Aws.REGION}/*`],
    }));

    // Grant admin Lambda permissions for Cognito user listing + management
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "cognito-idp:ListUsers",
        "cognito-idp:AdminListGroupsForUser",
        "cognito-idp:AdminCreateUser",
        // Set the user's password as Permanent right after AdminCreateUser
        // so they can sign in directly without a forced password change.
        "cognito-idp:AdminSetUserPassword",
        "cognito-idp:AdminAddUserToGroup",
        "cognito-idp:AdminRemoveUserFromGroup",
        "cognito-idp:AdminDeleteUser",
        // SubAgent Policy materialises A2A grants into `a2a-*` groups, which are
        // what each sub-agent Runtime's authorizer checks (see §9.5.1). CreateGroup
        // because a grant on a newly approved sub-agent has no group yet.
        "cognito-idp:CreateGroup",
        "cognito-idp:GetGroup",
        "cognito-idp:ListGroups",
        // The revocation sweep works from the GROUP side — a deleted Registry
        // record cannot be read, so its card name and skills are gone and no group
        // name can be derived from it. It lists the pool's `a2a-` groups and then
        // the holders of the ones whose agent may no longer be granted. Without
        // this the sweep reports per-group errors instead of revoking anything.
        "cognito-idp:ListUsersInGroup",
        // Revoking a grant otherwise does nothing until the user's token expires,
        // because group membership is baked in at issue time.
        "cognito-idp:AdminUserGlobalSignOut",
      ],
      resources: [userPool.userPoolArn],
    }));

    // Grant admin Lambda permissions for AgentCore Gateway tools and policy management
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "bedrock-agentcore:CreatePolicyEngine",
        "bedrock-agentcore:GetPolicyEngine",
        "bedrock-agentcore:ListPolicyEngines",
        "bedrock-agentcore:CreatePolicy",
        "bedrock-agentcore:UpdatePolicy",
        "bedrock-agentcore:DeletePolicy",
        "bedrock-agentcore:ListPolicies",
        "bedrock-agentcore:GetPolicy",
        "bedrock-agentcore:ManageAdminPolicy",
        "bedrock-agentcore:ManageResourceScopedPolicy",
        "bedrock-agentcore:GetGateway",
        "bedrock-agentcore:UpdateGateway",
        "bedrock-agentcore:ListGatewayTargets",
        "bedrock-agentcore:GetGatewayTarget",
        // Creates a passthrough target for a newly APPROVED agent, so a third-party
        // team does not need a platform engineer to front them on the A2A gateway
        // (`?action=a2a-gateway-reconcile&apply=true`). No Delete counterpart on
        // purpose: an orphaned target is dead weight, not an open door — the
        // revocation sweep is what closes access — and deleting one would break any
        // card still pointing at it.
        "bedrock-agentcore:CreateGatewayTarget",
        // Reads each sub-agent runtime's `authorizerConfiguration` for the
        // conformance check: registering a card makes an agent discoverable, but
        // whether it is callable — and by whom — is decided by that config, which
        // lives with whoever deployed the runtime. Read-only. Also the approval
        // GATE now, so a non-conformant agent cannot be published by clicking
        // Approve.
        "bedrock-agentcore:GetAgentRuntime",
        // CreatePolicy/UpdatePolicy fail silently without it (policy ->
        // UPDATE_FAILED, gateway serves 0 tools, API still 200): the policy
        // engine calls back into the gateway while attaching a policy. This is
        // why only 5 of 30 users once had working tool permissions.
        "bedrock-agentcore:InvokeGateway",
      ],
      resources: ["*"],
    }));

    // UpdateGateway requires iam:PassRole; gateway role needs policy engine permissions
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["iam:PassRole", "iam:PutRolePolicy"],
      resources: ["*"],
      conditions: {
        StringEquals: {
          "iam:PassedToService": "bedrock-agentcore.amazonaws.com",
        },
      },
    }));
    // iam:PutRolePolicy without condition (for granting gateway role policy engine access)
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["iam:PutRolePolicy"],
      resources: ["arn:aws:iam::*:role/AgentCore-*"],
    }));

    // ========================
    // Knowledge Base Infrastructure (S3 Vectors + S3 docs + Bedrock KB)
    // ========================
    //
    // Vector storage moved from OpenSearch Serverless → S3 Vectors. AOSS has a
    // ~$350/month floor; S3 Vectors is pay-per-vector serverless. The S3 vector
    // bucket + index are created imperatively by setup-agentcore.py (no L1 CDK
    // construct for s3vectors exists yet).

    // S3 bucket for KB documents (organized by scope prefix: __shared__/, user@example.com/)
    const kbDocsBucket = new s3.Bucket(this, "KBDocsBucket", {
      bucketName: `smarthome-kb-docs-${cdk.Aws.ACCOUNT_ID}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      cors: [
        {
          allowedMethods: [s3.HttpMethods.GET, s3.HttpMethods.PUT],
          allowedOrigins: ["*"],
          allowedHeaders: ["*"],
          maxAge: 3600,
        },
      ],
    });

    // IAM Role for Bedrock Knowledge Base service
    const kbServiceRole = new iam.Role(this, "KBServiceRole", {
      assumedBy: new iam.ServicePrincipal("bedrock.amazonaws.com"),
    });
    kbServiceRole.addToPolicy(new iam.PolicyStatement({
      actions: ["s3:GetObject", "s3:ListBucket"],
      resources: [kbDocsBucket.bucketArn, `${kbDocsBucket.bucketArn}/*`],
    }));
    kbServiceRole.addToPolicy(new iam.PolicyStatement({
      // S3 Vectors permissions for the Bedrock KB service role. Bedrock writes
      // vectors via PutVectors during ingestion and reads via QueryVectors
      // during Retrieve / RetrieveAndGenerate.
      actions: [
        "s3vectors:PutVectors",
        "s3vectors:QueryVectors",
        "s3vectors:GetVectors",
        "s3vectors:DeleteVectors",
        "s3vectors:ListVectors",
        "s3vectors:GetIndex",
        "s3vectors:ListIndexes",
        "s3vectors:GetVectorBucket",
      ],
      resources: ["*"],
    }));
    kbServiceRole.addToPolicy(new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel"],
      resources: [`arn:aws:bedrock:${cdk.Aws.REGION}::foundation-model/cohere.embed-multilingual-v3`],
    }));

    // Lambda - KB Query (AgentCore Gateway target for agent to query knowledge base)
    const kbQueryLambda = new lambda.Function(this, "KBQueryLambda", {
      functionName: "smarthome-kb-query",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/kb-query")),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      environment: {
        SKILLS_TABLE_NAME: skillsTable.tableName,
        AWS_KB_REGION: cdk.Aws.REGION,
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });
    skillsTable.grantReadData(kbQueryLambda);
    kbQueryLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock:Retrieve", "bedrock:RetrieveAndGenerate"],
      resources: ["*"],
    }));
    kbQueryLambda.addPermission("AgentCoreGatewayInvoke", {
      principal: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
    });

    // Grant admin Lambda KB-related permissions
    adminLambda.addEnvironment("KB_DOCS_BUCKET", kbDocsBucket.bucketName);
    adminLambda.addEnvironment("KB_SERVICE_ROLE_ARN", kbServiceRole.roleArn);
    kbDocsBucket.grantReadWrite(adminLambda);

    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "bedrock:CreateKnowledgeBase",
        "bedrock:DeleteKnowledgeBase",
        "bedrock:GetKnowledgeBase",
        "bedrock:ListKnowledgeBases",
        "bedrock:CreateDataSource",
        "bedrock:DeleteDataSource",
        "bedrock:GetDataSource",
        "bedrock:StartIngestionJob",
        "bedrock:GetIngestionJob",
        "bedrock:ListIngestionJobs",
      ],
      resources: ["*"],
    }));

    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["iam:PassRole"],
      resources: [kbServiceRole.roleArn],
    }));

    // Live model catalog for the Models page (cdk/lambda/admin-api/model_catalog.py).
    // ListInferenceProfiles as well as ListFoundationModels, because the id you can
    // actually invoke for a newer Claude model is the cross-region profile id, not
    // the base model id — offering the bare id produces "on-demand throughput isn't
    // supported" at invoke time. Read-only: nothing here can invoke a model or
    // change configuration. Bedrock Mantle needs its own grants and is not
    // integrated in this build (see agent/model_provider.py).
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "bedrock:ListFoundationModels",
        "bedrock:GetFoundationModel",
        "bedrock:ListInferenceProfiles",
      ],
      resources: ["*"],
    }));

    // The Skill scanner's semantic tier (cdk/lambda/admin-api/skill_scan.py, invoked
    // from index.py `_semantic_judge`). Static pattern rules cannot see the risk that
    // has no code signature at all — a skill whose prose collects far more than its
    // description admits — so the scan reads the SKILL.md with a model as well.
    //
    // Guardrails would be the obvious alternative and is NOT available in us-west-2,
    // where this deployment lives, so this is an InvokeModel call rather than a
    // guardrail policy.
    //
    // Deliberately an IAM-only change: adding a CDK-DECLARED environment variable to
    // this Lambda makes CloudFormation rewrite its whole Environment table, which wipes
    // the ~15 variables the setup scripts patch in afterwards. The scanner reads the
    // deployment's existing MODEL_ID instead of declaring one.
    //
    // Cross-region inference profiles are what is actually invocable for a current
    // Claude model, and a profile fans the call out to the regional model ARNs, so both
    // the profile and the foundation model have to be allowed.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel"],
      resources: [
        `arn:aws:bedrock:*::foundation-model/anthropic.claude-*`,
        `arn:aws:bedrock:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:inference-profile/*`,
      ],
    }));

    // user-init has no access to the KB docs bucket: it no longer creates a folder
    // per user (shared/kb_scopes.py; a user's prefix appears with their first
    // document).

    // ========================
    // S3 + CloudFront - Device Simulator
    // ========================
    const deviceSimBucket = new s3.Bucket(this, "DeviceSimBucket", {
      bucketName: `smarthome-device-sim-${cdk.Aws.ACCOUNT_ID}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    });
    const deviceSimOAI = new cloudfront.OriginAccessIdentity(this, "DeviceSimOAI");
    deviceSimBucket.grantRead(deviceSimOAI);

    const deviceSimDistribution = new cloudfront.Distribution(this, "DeviceSimDistribution", {
      defaultBehavior: {
        origin: new origins.S3Origin(deviceSimBucket, { originAccessIdentity: deviceSimOAI }),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      },
      defaultRootObject: "index.html",
      errorResponses: [{ httpStatus: 404, responsePagePath: "/index.html", responseHttpStatus: 200 }],
    });

    // ========================
    // S3 + CloudFront - Chatbot
    // ========================
    const chatbotBucket = new s3.Bucket(this, "ChatbotBucket", {
      bucketName: `smarthome-chatbot-${cdk.Aws.ACCOUNT_ID}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    });
    const chatbotOAI = new cloudfront.OriginAccessIdentity(this, "ChatbotOAI");
    chatbotBucket.grantRead(chatbotOAI);

    const chatbotDistribution = new cloudfront.Distribution(this, "ChatbotDistribution", {
      defaultBehavior: {
        origin: new origins.S3Origin(chatbotBucket, { originAccessIdentity: chatbotOAI }),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      },
      defaultRootObject: "index.html",
      errorResponses: [{ httpStatus: 404, responsePagePath: "/index.html", responseHttpStatus: 200 }],
    });
    this.chatbotOrigin = `https://${chatbotDistribution.distributionDomainName}`;

    // ========================
    // Lambda - Skill ERP API (user-scoped CRUD for AgentCore Registry records)
    // ========================
    const skillErpLambda = new lambda.Function(this, "SkillErpLambda", {
      functionName: "smarthome-skill-erp-api",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/skill-erp-api")),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      environment: {
        SKILLS_TABLE_NAME: skillsTable.tableName,
        REGISTRY_ID: "PLACEHOLDER_SET_BY_SETUP_SCRIPT",
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });
    skillsTable.grantReadWriteData(skillErpLambda);
    // AWS Agent Registry actions carry the `agent-registry:` prefix since GA.
    // The old `bedrock-agentcore:` prefix no longer authorises Registry, and it
    // fails as an authorisation error rather than an unknown-action error, so a
    // stale prefix looks like a permissions misconfiguration.
    skillErpLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "agent-registry:CreateRegistryRecord",
        "agent-registry:GetRegistryRecord",
        "agent-registry:ListRegistryRecords",
        "agent-registry:UpdateRegistryRecord",
        "agent-registry:DeleteRegistryRecord",
        "agent-registry:SubmitRegistryRecordForApproval",
        "agent-registry:GetRegistry",
      ],
      resources: ["*"],
    }));

    // API Gateway - Skill ERP API (separate API so admin and end-user surfaces
    // stay isolated and we can give skill-erp Cognito users their own scope).
    const skillErpApi = new apigw.RestApi(this, "SkillErpApi", {
      restApiName: "smarthome-skill-erp-api",
      defaultCorsPreflightOptions: {
        allowOrigins: apigw.Cors.ALL_ORIGINS,
        allowMethods: apigw.Cors.ALL_METHODS,
        allowHeaders: ["Content-Type", "Authorization"],
      },
    });
    const skillErpAuthorizer = new apigw.CognitoUserPoolsAuthorizer(this, "SkillErpAuthorizer", {
      cognitoUserPools: [userPool],
    });
    const skillErpAuthOpts: apigw.MethodOptions = {
      authorizer: skillErpAuthorizer,
      authorizationType: apigw.AuthorizationType.COGNITO,
    };
    const skillErpIntegration = new apigw.LambdaIntegration(skillErpLambda);
    const mySkillsResource = skillErpApi.root.addResource("my-skills");
    mySkillsResource.addMethod("GET", skillErpIntegration, skillErpAuthOpts);
    mySkillsResource.addMethod("POST", skillErpIntegration, skillErpAuthOpts);
    const mySkillRecordResource = mySkillsResource.addResource("{recordId}");
    mySkillRecordResource.addMethod("GET", skillErpIntegration, skillErpAuthOpts);
    mySkillRecordResource.addMethod("PUT", skillErpIntegration, skillErpAuthOpts);
    mySkillRecordResource.addMethod("DELETE", skillErpIntegration, skillErpAuthOpts);

    const myA2aResource = skillErpApi.root.addResource("my-a2a-agents");
    myA2aResource.addMethod("GET", skillErpIntegration, skillErpAuthOpts);
    myA2aResource.addMethod("POST", skillErpIntegration, skillErpAuthOpts);
    const myA2aRecordResource = myA2aResource.addResource("{recordId}");
    myA2aRecordResource.addMethod("GET", skillErpIntegration, skillErpAuthOpts);
    myA2aRecordResource.addMethod("PUT", skillErpIntegration, skillErpAuthOpts);
    myA2aRecordResource.addMethod("DELETE", skillErpIntegration, skillErpAuthOpts);

    // Grant admin Lambda AWS Agent Registry access (Skills tab "Import from
    // Registry", and the A2A records listing). `agent-registry:` prefix since GA —
    // see the note on the Skill ERP statement above. The admin Lambda's Gateway and
    // Policy Engine grants elsewhere keep `bedrock-agentcore:`; those services did
    // not move.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        "agent-registry:CreateRegistry",
        "agent-registry:GetRegistry",
        "agent-registry:ListRegistries",
        "agent-registry:UpdateRegistry",
        "agent-registry:GetRegistryRecord",
        "agent-registry:ListRegistryRecords",
        "agent-registry:UpdateRegistryRecordStatus",
        // Approving a DRAFT record takes TWO calls, and this is the first of them:
        // DRAFT's only transition to APPROVED goes through PENDING_APPROVAL, so
        // `approve_record` submits and then sets the status. Without this action the
        // console could approve a PENDING_APPROVAL record and 500 on a DRAFT one —
        // which stayed invisible because the Skill ERP submits on publish, so the
        // review queue never held a DRAFT. Every AGENT record starts as one, and so
        // does every APPROVED record knocked back by a version bump.
        "agent-registry:SubmitRegistryRecordForApproval",
      ],
      resources: ["*"],
    }));
    adminLambda.addEnvironment("REGISTRY_ID", "PLACEHOLDER_SET_BY_SETUP_SCRIPT");

    // API Gateway routes for Registry import (admin-only)
    const registryResource = adminApi.root.addResource("registry");
    const registryRecordsResource = registryResource.addResource("records");
    registryRecordsResource.addMethod("GET", adminIntegration, authMethodOptions);
    // POST on the same resource is the skill review action (approve / reject /
    // deprecate). Sharing the resource rather than adding a path: the admin
    // Lambda's auto-generated API Gateway resource policy is near the 20 KB cap,
    // which is the same reason the fleet and scenario reads ride on GET here.
    registryRecordsResource.addMethod("POST", adminIntegration, authMethodOptions);
    const registryImportResource = registryResource.addResource("import");
    registryImportResource.addMethod("POST", adminIntegration, authMethodOptions);
    // A2A agents listing reuses the existing /registry/records GET with an
    // ?action=a2a-list query param — adding a new resource would exceed the
    // admin Lambda's 20KB resource-policy cap.

    // ========================
    // S3 + CloudFront - Admin Console
    // ========================
    const adminBucket = new s3.Bucket(this, "AdminConsoleBucket", {
      bucketName: `smarthome-admin-console-${cdk.Aws.ACCOUNT_ID}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    });
    const adminOAI = new cloudfront.OriginAccessIdentity(this, "AdminConsoleOAI");
    adminBucket.grantRead(adminOAI);

    const adminDistribution = new cloudfront.Distribution(this, "AdminConsoleDistribution", {
      defaultBehavior: {
        origin: new origins.S3Origin(adminBucket, { originAccessIdentity: adminOAI }),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      },
      defaultRootObject: "index.html",
      errorResponses: [{ httpStatus: 404, responsePagePath: "/index.html", responseHttpStatus: 200 }],
    });

    // ========================
    // S3 + CloudFront - Skill ERP (user-facing Registry publisher)
    // ========================
    const skillErpBucket = new s3.Bucket(this, "SkillErpBucket", {
      bucketName: `smarthome-skill-erp-${cdk.Aws.ACCOUNT_ID}`,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    });
    const skillErpOAI = new cloudfront.OriginAccessIdentity(this, "SkillErpOAI");
    skillErpBucket.grantRead(skillErpOAI);

    const skillErpDistribution = new cloudfront.Distribution(this, "SkillErpDistribution", {
      defaultBehavior: {
        origin: new origins.S3Origin(skillErpBucket, { originAccessIdentity: skillErpOAI }),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      },
      defaultRootObject: "index.html",
      errorResponses: [{ httpStatus: 404, responsePagePath: "/index.html", responseHttpStatus: 200 }],
    });

    // Update Cognito callback URLs with CloudFront (chatbot + skill-erp)
    const cfnClient = userPoolClient.node.defaultChild as cognito.CfnUserPoolClient;
    cfnClient.callbackUrLs = [
      "http://localhost:3000/callback",
      "http://localhost:3003/callback",
      `https://${chatbotDistribution.distributionDomainName}/callback`,
      `https://${skillErpDistribution.distributionDomainName}/callback`,
    ];
    cfnClient.logoutUrLs = [
      "http://localhost:3000/",
      "http://localhost:3003/",
      `https://${chatbotDistribution.distributionDomainName}/`,
      `https://${skillErpDistribution.distributionDomainName}/`,
    ];
    // AWS-B returns to the app origin itself (the SPA handles `?code=`).
    const awsBAppUrls = [
      "http://localhost:3000/",
      "http://localhost:3001/",
      `https://${chatbotDistribution.distributionDomainName}/`,
      `https://${deviceSimDistribution.distributionDomainName}/`,
    ];
    const cfnAwsBClient = awsBAppClient.node.defaultChild as cognito.CfnUserPoolClient;
    cfnAwsBClient.callbackUrLs = awsBAppUrls;
    cfnAwsBClient.logoutUrLs = awsBAppUrls;
    // Refresh only. Left unset, Cognito defaults to SRP and custom auth too, which
    // would let a platform PASSWORD sign in through AWS-B's client; the browser
    // never needs them here (sign-in is managed login, sessions refresh with
    // REFRESH_TOKEN_AUTH). The pre-authentication trigger is the second fence.
    cfnAwsBClient.explicitAuthFlows = ["ALLOW_REFRESH_TOKEN_AUTH"];

    // ========================
    // Config injection
    // ========================
    const deviceSimConfig = `window.__CONFIG__ = {
  iotEndpoint: "${iotEndpointAddress}",
  region: "${cdk.Aws.REGION}",
  cognitoIdentityPoolId: "${identityPool.ref}",
  cognitoUserPoolId: "${userPool.userPoolId}",
  cognitoClientId: "${userPoolClient.userPoolClientId}"
};`;

    new cr.AwsCustomResource(this, "WriteDeviceSimConfig", {
      onCreate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: deviceSimBucket.bucketName, Key: "config.js", Body: deviceSimConfig, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("device-sim-config"),
      },
      onUpdate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: deviceSimBucket.bucketName, Key: "config.js", Body: deviceSimConfig, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("device-sim-config"),
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: [`${deviceSimBucket.bucketArn}/*`] }),
    });

    // Chatbot config.js placeholder — updated by scripts/setup-agentcore.py with runtime ARN
    const chatbotPlaceholder = `window.__CONFIG__ = {
  cognitoUserPoolId: "${userPool.userPoolId}",
  cognitoClientId: "${userPoolClient.userPoolClientId}",
  cognitoDomain: "${userPoolDomain.domainName}.auth.${cdk.Aws.REGION}.amazoncognito.com",
  cognitoIdentityPoolId: "${identityPool.ref}",
  agentRuntimeArn: "PLACEHOLDER_SET_BY_SETUP_SCRIPT",
  region: "${cdk.Aws.REGION}"
};`;

    new cr.AwsCustomResource(this, "WriteChatbotConfig", {
      onCreate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: chatbotBucket.bucketName, Key: "config.js", Body: chatbotPlaceholder, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("chatbot-config"),
      },
      onUpdate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: chatbotBucket.bucketName, Key: "config.js", Body: chatbotPlaceholder, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("chatbot-config"),
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: [`${chatbotBucket.bucketArn}/*`] }),
    });

    // Admin Console config.js
    const adminConsoleConfig = `window.__CONFIG__ = {
  cognitoUserPoolId: "${userPool.userPoolId}",
  cognitoClientId: "${userPoolClient.userPoolClientId}",
  adminApiUrl: "${adminApi.url}",
  region: "${cdk.Aws.REGION}"
};`;

    new cr.AwsCustomResource(this, "WriteAdminConsoleConfig", {
      onCreate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: adminBucket.bucketName, Key: "config.js", Body: adminConsoleConfig, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("admin-console-config"),
      },
      onUpdate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: adminBucket.bucketName, Key: "config.js", Body: adminConsoleConfig, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("admin-console-config"),
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: [`${adminBucket.bucketArn}/*`] }),
    });

    // Skill ERP config.js
    const skillErpConfig = `window.__CONFIG__ = {
  cognitoUserPoolId: "${userPool.userPoolId}",
  cognitoClientId: "${userPoolClient.userPoolClientId}",
  erpApiUrl: "${skillErpApi.url}",
  region: "${cdk.Aws.REGION}"
};`;

    new cr.AwsCustomResource(this, "WriteSkillErpConfig", {
      onCreate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: skillErpBucket.bucketName, Key: "config.js", Body: skillErpConfig, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("skill-erp-config"),
      },
      onUpdate: {
        service: "S3", action: "putObject",
        parameters: { Bucket: skillErpBucket.bucketName, Key: "config.js", Body: skillErpConfig, ContentType: "application/javascript" },
        physicalResourceId: cr.PhysicalResourceId.of("skill-erp-config"),
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({ resources: [`${skillErpBucket.bucketArn}/*`] }),
    });

    // ========================
    // Deploy static assets
    // ========================
    // prune:false preserves config.js — that file is written by a sibling
    // AwsCustomResource and would otherwise be deleted on every deploy
    // because it's not part of the dist/ sources below.
    new s3deploy.BucketDeployment(this, "DeployDeviceSim", {
      sources: [s3deploy.Source.asset(path.join(__dirname, "../../device-simulator/dist"))],
      destinationBucket: deviceSimBucket,
      distribution: deviceSimDistribution,
      distributionPaths: ["/*"],
      prune: false,
    });

    new s3deploy.BucketDeployment(this, "DeployChatbot", {
      sources: [s3deploy.Source.asset(path.join(__dirname, "../../chatbot/dist"))],
      destinationBucket: chatbotBucket,
      distribution: chatbotDistribution,
      distributionPaths: ["/*"],
      prune: false,
    });

    new s3deploy.BucketDeployment(this, "DeployAdminConsole", {
      sources: [s3deploy.Source.asset(path.join(__dirname, "../../admin-console/dist"))],
      destinationBucket: adminBucket,
      distribution: adminDistribution,
      distributionPaths: ["/*"],
      prune: false,
    });

    new s3deploy.BucketDeployment(this, "DeploySkillErp", {
      sources: [s3deploy.Source.asset(path.join(__dirname, "../../skill-erp/dist"))],
      destinationBucket: skillErpBucket,
      distribution: skillErpDistribution,
      distributionPaths: ["/*"],
      prune: false,
    });

    // ========================
    // Outputs (consumed by scripts/setup-agentcore.py)
    // ========================
    new cdk.CfnOutput(this, "IoTEndpointOutput", { value: iotEndpointAddress });
    new cdk.CfnOutput(this, "UserPoolId", { value: userPool.userPoolId });
    new cdk.CfnOutput(this, "UserPoolClientId", { value: userPoolClient.userPoolClientId });
    // Read by scripts/runtime_inbound.client_ids_from_outputs: every
    // `BrandAppClientId*` output joins the runtimes' and gateways' allowedAudience.
    new cdk.CfnOutput(this, "BrandAppClientIdAwsB", { value: awsBAppClient.userPoolClientId });
    new cdk.CfnOutput(this, "AwsBIdpUserPoolId", { value: awsBIdpPool.userPoolId });
    new cdk.CfnOutput(this, "IdentityPoolId", { value: identityPool.ref });
    new cdk.CfnOutput(this, "CognitoDomain", {
      value: `${userPoolDomain.domainName}.auth.${cdk.Aws.REGION}.amazoncognito.com`,
    });
    new cdk.CfnOutput(this, "IoTControlLambdaArn", { value: iotControlLambda.functionArn });
    new cdk.CfnOutput(this, "IoTDiscoveryLambdaArn", { value: iotDiscoveryLambda.functionArn });
    new cdk.CfnOutput(this, "IoTQueryLambdaArn", { value: iotQueryLambda.functionArn });
    new cdk.CfnOutput(this, "NavDeepLinkLambdaArn", { value: navDeepLinkLambda.functionArn });
    new cdk.CfnOutput(this, "ChatbotBucketName", { value: chatbotBucket.bucketName });
    new cdk.CfnOutput(this, "ChatbotDistributionId", { value: chatbotDistribution.distributionId });
    new cdk.CfnOutput(this, "DeviceSimBucketName", { value: deviceSimBucket.bucketName });
    new cdk.CfnOutput(this, "DeviceSimDistributionId", { value: deviceSimDistribution.distributionId });
    new cdk.CfnOutput(this, "DeviceSimulatorUrl", {
      value: `https://${deviceSimDistribution.distributionDomainName}`,
    });
    new cdk.CfnOutput(this, "ChatbotUrl", {
      value: `https://${chatbotDistribution.distributionDomainName}`,
    });
    new cdk.CfnOutput(this, "AdminApiUrl", { value: adminApi.url });
    new cdk.CfnOutput(this, "SkillsTableName", { value: skillsTable.tableName });
    new cdk.CfnOutput(this, "RuntimeSessionsTableName", { value: runtimeSessionsTable.tableName });
    new cdk.CfnOutput(this, "AdminConsoleBucketName", { value: adminBucket.bucketName });
    new cdk.CfnOutput(this, "AdminConsoleDistributionId", { value: adminDistribution.distributionId });
    new cdk.CfnOutput(this, "AdminConsoleUrl", {
      value: `https://${adminDistribution.distributionDomainName}`,
    });
    new cdk.CfnOutput(this, "SkillFilesBucketName", { value: skillFilesBucket.bucketName });
    new cdk.CfnOutput(this, "AdminUsername", { value: adminUsername });
    // The ARN, never the value: `aws secretsmanager get-secret-value` with this
    // id is how an operator signs in for the first time.
    new cdk.CfnOutput(this, "AdminPasswordSecretArn", { value: adminSecret.secretArn });
    new cdk.CfnOutput(this, "KBDocsBucketName", { value: kbDocsBucket.bucketName });
    new cdk.CfnOutput(this, "KBQueryLambdaArn", { value: kbQueryLambda.functionArn });
    new cdk.CfnOutput(this, "KBServiceRoleArn", { value: kbServiceRole.roleArn });
    new cdk.CfnOutput(this, "CognitoAuthRoleArn", { value: authRole.roleArn });
    new cdk.CfnOutput(this, "SkillErpBucketName", { value: skillErpBucket.bucketName });
    new cdk.CfnOutput(this, "SkillErpDistributionId", { value: skillErpDistribution.distributionId });
    new cdk.CfnOutput(this, "SkillErpUrl", {
      value: `https://${skillErpDistribution.distributionDomainName}`,
    });
    // ========================
    // Scenario runner — makes a saved scene an automation
    //
    // EventBridge Scheduler invokes this: one schedule per time-triggered scene,
    // plus one recurring sweep for the condition-triggered ones (a sensor
    // threshold has no clock to fire on).
    //
    // The important thing about this Lambda is what it CANNOT do. It holds no IoT
    // permission. It authenticates as the scene's owner and applies each action
    // through the Gateway, so Cedar authorises it exactly as it authorises the
    // same command typed into the chatbot. Calling iot-control directly would
    // have been simpler and would have made scheduled scenes the one device path
    // the Admin Console cannot govern: revoking a user's control_device in Tool
    // Policy would stop their chat commands and not their 07:30 automation.
    // ========================
    const scenarioRunner = new lambda.Function(this, "ScenarioRunnerLambda", {
      functionName: "smarthome-scenario-runner",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/scenario-runner")),
      // A sweep can touch several users' scenes, each needing a token exchange
      // and a Gateway handshake; 15s would time out mid-run and leave half a
      // scene applied.
      timeout: cdk.Duration.seconds(120),
      memorySize: 512,
      environment: {
        SCENARIOS_TABLE_NAME: scenariosTable.tableName,
        DEVICE_STATE_TABLE: deviceStateTable.tableName,
        SENSOR_HISTORY_TABLE: sensorHistoryTable.tableName,
        USER_POOL_CLIENT_ID: userPoolClient.userPoolClientId,
        SCENARIO_SECRET_PREFIX: "smarthome/scenario-tokens/",
        // The Gateway URL is not known at synth time (setup-agentcore.py creates
        // the gateway), so it is patched in afterwards like the runtime's own
        // gateway env vars.
        SCENARIO_GATEWAY_URL: "",
      },
      logRetention: logs.RetentionDays.ONE_WEEK,
    });

    scenariosTable.grantReadWriteData(scenarioRunner);
    // The admin API reads scenes for the operator view, reconciles Scheduler
    // against them, and — since scenes-as-code (spec 5 S6) — writes them on import.
    //
    // Write was added deliberately and narrowly. Read-only was right while the
    // agent was the only author; JSON import makes the console an author too, and
    // an import that validated all six scenes and then failed every PutItem with
    // AccessDenied is exactly what read-only produced. `grantWriteData` rather
    // than a hand-written policy so the index ARNs come along, which is what the
    // reconcile Query needs.
    scenariosTable.grantReadWriteData(adminLambda);
    adminLambda.addEnvironment("SCENARIOS_TABLE_NAME", scenariosTable.tableName);
    adminLambda.addEnvironment("SCENARIO_SCHEDULE_GROUP", "smarthome-scenarios");
    adminLambda.addEnvironment("SCENARIO_RUNNER_ARN", scenarioRunner.functionArn);
    deviceStateTable.grantReadData(scenarioRunner);
    sensorHistoryTable.grantReadData(scenarioRunner);

    // Read the per-user scheduling credential, and nothing else. Scoped to the
    // prefix so this role cannot read any other secret in the
    // account — the refresh tokens are a real credential at rest and this is the
    // only principal that needs them.
    scenarioRunner.addToRolePolicy(new iam.PolicyStatement({
      actions: ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
      resources: [
        `arn:aws:secretsmanager:${this.region}:${this.account}:secret:smarthome/scenario-tokens/*`,
      ],
      conditions: { Bool: { "aws:SecureTransport": "true" } },
    }));
    // The secrets are encrypted with a dedicated customer-managed key, so the
    // Secrets Manager grant above is not sufficient on its own — GetSecretValue
    // fails with AccessDeniedException from KMS, which surfaces as "no usable
    // scheduling credential" and looks like a missing secret rather than a missing
    // permission. Scoped by `kms:ViaService` so this role cannot use the key for
    // anything except decrypting through Secrets Manager.
    scenarioRunner.addToRolePolicy(new iam.PolicyStatement({
      actions: ["kms:Decrypt", "kms:DescribeKey"],
      resources: [`arn:aws:kms:${this.region}:${this.account}:key/*`],
      conditions: {
        StringEquals: {
          "kms:ViaService": `secretsmanager.${this.region}.amazonaws.com`,
        },
      },
    }));
    // cognito-idp:InitiateAuth with REFRESH_TOKEN_AUTH is an unauthenticated API
    // — it needs no IAM permission — so there is deliberately no Cognito grant
    // here. The credential IS the refresh token, which is why it is the thing
    // being protected.

    // ========================
    // Scheduler — a group to hold the per-scenario schedules, and the role it
    // assumes to invoke the runner. The admin API creates and deletes the
    // schedules themselves, because a scene is created at runtime by an agent.
    // ========================
    const scheduleGroup = new scheduler.CfnScheduleGroup(this, "ScenarioScheduleGroup", {
      name: "smarthome-scenarios",
    });

    const schedulerRole = new iam.Role(this, "ScenarioSchedulerRole", {
      roleName: "smarthome-scenario-scheduler",
      assumedBy: new iam.ServicePrincipal("scheduler.amazonaws.com", {
        conditions: {
          // Confused-deputy guard: only this account's schedules may assume it.
          StringEquals: { "aws:SourceAccount": this.account },
        },
      }),
      description: "Lets EventBridge Scheduler invoke the scenario runner",
    });
    schedulerRole.addToPolicy(new iam.PolicyStatement({
      actions: ["lambda:InvokeFunction"],
      resources: [scenarioRunner.functionArn],
    }));

    // The condition sweep: one schedule for every sensor and device-state
    // trigger in the deployment. Five minutes is the sampling period of the
    // simulator's sensor, so a shorter interval would re-evaluate the same
    // reading, and a longer one would miss a threshold crossing that reverses.
    new scheduler.CfnSchedule(this, "ScenarioConditionSweep", {
      name: "smarthome-scenario-sweep",
      groupName: scheduleGroup.name,
      flexibleTimeWindow: { mode: "OFF" },
      scheduleExpression: "rate(5 minutes)",
      target: {
        arn: scenarioRunner.functionArn,
        roleArn: schedulerRole.roleArn,
        input: JSON.stringify({ mode: "sweep" }),
      },
    });

    // The solar recompute. A sunrise trigger's clock time moves a minute or two a
    // day and depends on the owner's coordinates, so its schedule has to be
    // rewritten rather than declared once.
    //
    // 00:10 UTC, not midnight: a schedule at exactly 00:00 competes with every
    // other cron in the account for Scheduler's attention, and ten minutes of
    // slack costs nothing here because the earliest sunrise it could affect is
    // hours away. Declared in CDK rather than created by the admin API because
    // unlike a per-scene schedule this one is infrastructure — it exists whether
    // or not any solar scene does.
    new scheduler.CfnSchedule(this, "ScenarioSolarRecompute", {
      name: "smarthome-scenario-solar",
      groupName: scheduleGroup.name,
      flexibleTimeWindow: { mode: "OFF" },
      scheduleExpression: "cron(10 0 * * ? *)",
      scheduleExpressionTimezone: "UTC",
      target: {
        arn: scenarioRunner.functionArn,
        roleArn: schedulerRole.roleArn,
        input: JSON.stringify({ mode: "solar" }),
      },
    });

    // Registry record transitions into the admin API. AWS Agent Registry publishes
    // every approval-workflow state change to the account's default bus; before this
    // rule, a submission from the Skill ERP was only visible to an admin who happened
    // to open the review modal or the A2A inventory. The handler
    // (`ingest_registry_event`) enriches each event with one GetRegistryRecord and
    // stores it in registryEventsTable; the console's Integration Registry tab polls
    // the stored rows and links each pending one to its approval surface.
    //
    // The pattern does not name a registryId: at deploy time REGISTRY_ID is still the
    // placeholder the setup script overwrites, so the Lambda does that filter. Only
    // record events are matched (the detail-type prefix); registry lifecycle events
    // carry nothing an admin acts on. Two retries, because the failure mode worth
    // retrying — a throttled DynamoDB write — clears in seconds, and a dropped event
    // is a submission nobody hears about.
    //
    // This is the one target on the admin Lambda that uses a resource-policy
    // statement rather than a scheduler role, so it costs ~300 bytes of the 20 KB
    // Lambda policy cap; `allowTestInvoke: false` above left room for it.
    new events.Rule(this, "RegistryRecordEvents", {
      ruleName: "smarthome-registry-record-events",
      description: "AWS Agent Registry record state changes into the admin API for the console activity panel",
      eventPattern: {
        source: ["aws.agent-registry"],
        detailType: events.Match.prefix("Registry Record State changed to"),
      },
      targets: [new targets.LambdaFunction(adminLambda, { retryAttempts: 2 })],
    });

    // The A2A revocation sweep. Registry status is enforced above the platform (the
    // orchestrator's tool list, the console's catalog); the real door is a Cognito
    // group matched by each sub-agent's own authorizer, which knows nothing about
    // Registry status. This is what makes a rejected or deprecated record actually
    // uncallable — see `sweep_a2a_revocations` in the admin API.
    //
    // On a schedule as well as inline on our own write paths, because the approval
    // flow itself happens in the AgentCore Registry console: the most common status
    // change of all is one the admin API never sees. Five minutes matches the
    // scenario sweep, and the steady state costs one ListGroups and no writes.
    const a2aSweepRole = new iam.Role(this, "A2ASweepSchedulerRole", {
      roleName: "smarthome-a2a-sweep-scheduler",
      assumedBy: new iam.ServicePrincipal("scheduler.amazonaws.com", {
        conditions: { StringEquals: { "aws:SourceAccount": this.account } },
      }),
      description: "Lets EventBridge Scheduler run the A2A grant revocation sweep",
    });
    a2aSweepRole.addToPolicy(new iam.PolicyStatement({
      actions: ["lambda:InvokeFunction"],
      resources: [adminLambda.functionArn],
    }));
    new scheduler.CfnSchedule(this, "A2AGrantSweep", {
      name: "smarthome-a2a-grant-sweep",
      groupName: scheduleGroup.name,
      flexibleTimeWindow: { mode: "OFF" },
      scheduleExpression: "rate(5 minutes)",
      target: {
        arn: adminLambda.functionArn,
        roleArn: a2aSweepRole.roleArn,
        // No HTTP envelope. `_dispatch` keys on this field explicitly rather than
        // on `source == "aws.events"`, so the trigger is greppable from the handler.
        input: JSON.stringify({ task: "a2a-sweep" }),
      },
    });

    // The runner needs to WRITE schedules for the solar recompute above — the one
    // thing it does that is not "apply a scene's actions". Scoped to the same group
    // and, unlike the admin API's grant, without DeleteSchedule: this pass moves
    // existing schedules and creates missing ones, and reconciliation (which is
    // what deleting is for) stays the admin API's job. A runner that could delete
    // schedules could disable a user's automation from inside the execution path.
    scenarioRunner.addToRolePolicy(new iam.PolicyStatement({
      actions: ["scheduler:CreateSchedule", "scheduler:UpdateSchedule",
                "scheduler:GetSchedule"],
      resources: [
        `arn:aws:scheduler:${this.region}:${this.account}:schedule/smarthome-scenarios/*`,
        `arn:aws:scheduler:${this.region}:${this.account}:schedule-group/smarthome-scenarios`,
      ],
    }));
    scenarioRunner.addToRolePolicy(new iam.PolicyStatement({
      actions: ["iam:PassRole"],
      resources: [schedulerRole.roleArn],
      conditions: { StringEquals: { "iam:PassedToService": "scheduler.amazonaws.com" } },
    }));
    scenarioRunner.addEnvironment("SCENARIO_SCHEDULE_GROUP", scheduleGroup.name!);
    // Composed from the literal function name rather than `scenarioRunner.functionArn`.
    // Passing the token makes the function's own definition depend on its own ARN,
    // which CloudFormation rejects as a circular dependency — and it does so by
    // naming every resource in the cycle (about eighty of them here), which points
    // at the API Gateway methods rather than at the one line that caused it.
    scenarioRunner.addEnvironment(
      "SCENARIO_RUNNER_ARN",
      `arn:aws:lambda:${this.region}:${this.account}:function:smarthome-scenario-runner`,
    );
    scenarioRunner.addEnvironment("SCENARIO_SCHEDULER_ROLE_ARN", schedulerRole.roleArn);
    // The owner's coordinates live on their `__settings__` row. Read-only, and the
    // runner has no reason to write anything in the skills table — that table also
    // holds the permission and prompt rows that govern the agents.
    skillsTable.grantReadData(scenarioRunner);
    scenarioRunner.addEnvironment("SKILLS_TABLE_NAME", skillsTable.tableName);
    // Reading that row needs the owner's EMAIL, and a scene row carries their
    // Cognito SUB — the two key spaces this deployment has always had (see
    // shared/user_settings.py). ListUsers with a `sub = "..."` filter bridges them.
    // Read-only on the one pool: this cannot create, disable or modify a user.
    scenarioRunner.addToRolePolicy(new iam.PolicyStatement({
      actions: ["cognito-idp:ListUsers"],
      resources: [userPool.userPoolArn],
    }));
    scenarioRunner.addEnvironment("COGNITO_USER_POOL_ID", userPool.userPoolId);

    // Scheduler management, scoped to the one group. The admin API creates a
    // schedule per time-triggered scene; it has no reason to touch schedules
    // anywhere else in the account.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["scheduler:CreateSchedule", "scheduler:UpdateSchedule",
                "scheduler:DeleteSchedule", "scheduler:GetSchedule"],
      resources: [
        `arn:aws:scheduler:${this.region}:${this.account}:schedule/smarthome-scenarios/*`,
        `arn:aws:scheduler:${this.region}:${this.account}:schedule-group/smarthome-scenarios`,
      ],
    }));
    // ListSchedules authorizes against `schedule/*/*` even when the call passes
    // GroupName — it is a list operation, so the resource is the collection rather
    // than any one schedule. Scoping it to the group is rejected with
    // AccessDeniedException naming `schedule/*/*`, so it gets its own statement.
    // Read-only, and the group filter still limits what comes back.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["scheduler:ListSchedules", "scheduler:ListScheduleGroups"],
      resources: [`arn:aws:scheduler:${this.region}:${this.account}:schedule/*/*`],
    }));
    // Creating a schedule means handing Scheduler a role to assume, and IAM
    // requires the caller to be allowed to pass it. Scoped to that one role, so
    // this cannot be used to pass a more privileged one.
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["iam:PassRole"],
      resources: [schedulerRole.roleArn],
      conditions: { StringEquals: { "iam:PassedToService": "scheduler.amazonaws.com" } },
    }));
    adminLambda.addEnvironment("SCENARIO_SCHEDULER_ROLE_ARN", schedulerRole.roleArn);

    new cdk.CfnOutput(this, "ScenarioRunnerLambdaArn", { value: scenarioRunner.functionArn });
    new cdk.CfnOutput(this, "ScenarioScheduleGroupName", { value: scheduleGroup.name! });
    new cdk.CfnOutput(this, "ScenarioSchedulerRoleArn", { value: schedulerRole.roleArn });

    new cdk.CfnOutput(this, "SkillErpApiUrl", { value: skillErpApi.url });

    // ========================
    // AgentCore Memory: the role the household-profile strategy runs as
    // ========================
    // A built-in strategy with overrides runs OUR extraction and consolidation
    // prompts on a model we choose, billed to this account, so AgentCore needs a
    // role that may invoke that model. The memory itself is created by the
    // agentcore CLI, whose config has no field for an override strategy or its
    // role; scripts/setup-memory-strategies.py sets this role on the memory and
    // converges the strategy.
    const memoryExtractionModel = "anthropic.claude-haiku-4-5-20251001-v1:0";
    const memoryExtractionRole = new iam.Role(this, "MemoryExtractionRole", {
      roleName: `smarthome-memory-extraction-${this.region}`,
      assumedBy: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com", {
        conditions: {
          // Confused-deputy guard: only this account's memories may assume it.
          StringEquals: { "aws:SourceAccount": this.account },
        },
      }),
      description: "Lets AgentCore Memory run the household-profile extraction model",
    });
    memoryExtractionRole.addToPolicy(new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      resources: [
        // The `us.` inference profile routes to any US region's foundation model.
        `arn:aws:bedrock:*::foundation-model/${memoryExtractionModel}`,
        `arn:aws:bedrock:${this.region}:${this.account}:inference-profile/us.${memoryExtractionModel}`,
      ],
    }));
    new cdk.CfnOutput(this, "MemoryExtractionRoleArn", { value: memoryExtractionRole.roleArn });

    // ========================
    // The admin API's half of the user-files space (SmartHomeUserFilesStack)
    // ========================
    // The self-service routes list a user's own prefix and presign downloads and
    // uploads under it (shared/file_space.py). Named, not referenced: the bucket
    // lives in the user-files stack, which depends on this one for the chatbot
    // origin, and its name is derived the same way on both sides.
    const userFilesBucketArn = `arn:aws:s3:::${userFilesBucketName(this.account, this.region)}`;
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["s3:ListBucket"],
      resources: [userFilesBucketArn],
      conditions: { StringLike: { "s3:prefix": ["users/*"] } },
    }));
    adminLambda.addToRolePolicy(new iam.PolicyStatement({
      actions: ["s3:GetObject", "s3:PutObject"],
      resources: [`${userFilesBucketArn}/users/*`],
    }));
  }
}
