import * as cdk from "aws-cdk-lib";
import * as connect from "aws-cdk-lib/aws-connect";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import * as path from "path";

// ==============================================================================
// SmartHomeContactCenterStack: the human side of the customer-service handoff
// (spec docs/superpowers/specs/2026-10-02-customer-service-agent-design.md §2.4).
//
// One Amazon Connect instance, chat only, with one queue and one routing profile
// per brand, and ONE inbound chat flow for all of them. The flow does not know any
// brand: it sends the chat to whichever queue the `queueArn` contact attribute
// names, and the backend that calls StartChatContact takes that ARN from the brand
// registry row (`supportQueueArn`, written by scripts/setup-contact-center.py). So
// adding a brand is a registry row plus a queue, never a flow edit.
//
// When a chat ends, Connect publishes a DISCONNECTED contact event; the rule below
// sends it to the support-events Lambda, which finds the ticket by `contactId`
// (GSI on the `smarthome-support` table, which the MAIN stack owns) and marks it
// `agent_closed`. That is why this stack depends on SmartHomeAssistantStack
// (bin/app.ts): the table exists first, and `cdk deploy --all` keeps the main
// stack first in cdk-outputs.json, where ~20 scripts read `next(iter(outputs))`.
//
// The instance's id, ARN, chat flow id and CCP URL reach the admin API through
// DynamoDB (`("__support__", "__connect__")` in smarthome-skills), never through
// Lambda environment variables: the admin Lambda's environment is reset whenever
// its CDK-declared environment changes.
// ==============================================================================

export interface SupportBrand {
  /** Brand id as in the brand registry (`("__brand__", <id>)`). */
  readonly id: string;
  /** Used in Connect resource names, e.g. "AWS-A Support". */
  readonly displayName: string;
}

export const SUPPORT_BRANDS: SupportBrand[] = [
  { id: "aws-a", displayName: "AWS-A" },
  { id: "aws-b", displayName: "AWS-B" },
];

/** Created by the main stack (SmartHomeAssistantStack); referenced here by name. */
export const SUPPORT_TABLE_NAME = "smarthome-support";
/** GSI on SUPPORT_TABLE_NAME whose partition key is the top-level `contactId`. */
export const SUPPORT_CONTACT_INDEX = "contactId";

/** What the flow tells the customer when the chat cannot be queued. */
export const AGENT_UNAVAILABLE_TEXT =
  "人工客服暂时不可用，请稍后再试。\nA human agent is not available right now. Please try again later.";

/** The contact attribute StartChatContact must set to the brand's queue ARN. */
export const QUEUE_ARN_ATTRIBUTE = "queueArn";

export interface ContactCenterStackProps extends cdk.StackProps {
  readonly brands?: SupportBrand[];
  readonly supportTableName?: string;
  readonly contactIndexName?: string;
}

// Connect's InstanceAlias: 1-45 characters, letters, digits and hyphens, and not
// starting with "d-" (that prefix is a Directory Service id). It is also the
// subdomain of <alias>.my.connect.aws, so it is globally unique: derive it from
// the account AND region, so a second region of the same account cannot collide.
const ALIAS_PATTERN = /^(?!d-)([\da-zA-Z]+)([-]*[\da-zA-Z])*$/;

export function instanceAlias(account: string, region: string): string {
  const alias = `smarthome-${account}-${region}`;
  if (!cdk.Token.isUnresolved(alias) && (alias.length > 45 || !ALIAS_PATTERN.test(alias))) {
    throw new Error(`Connect instance alias ${alias} is not valid (1-45 chars, [A-Za-z0-9-], no "d-" prefix)`);
  }
  return alias;
}

/** "aws-a" -> "AwsA": a stable logical-id fragment per brand. */
function pascal(id: string): string {
  return id.split(/[^A-Za-z0-9]+/).filter(Boolean)
    .map((p) => p[0].toUpperCase() + p.slice(1)).join("");
}

/**
 * The inbound chat flow, in Connect flow language (Version 2019-10-30).
 *
 *   enable-flow-logs -> set-brand-queue -> transfer-to-queue
 *                            | error             | at capacity / error
 *                            v                   v
 *                       agent-unavailable (message) -> disconnect
 *
 * Shapes match flows published by the Connect console (DescribeContactFlow):
 * TransferContactToQueue carries a NextAction even though a successful transfer
 * ends the flow (the contact is in the queue; the customer queue flow takes over),
 * DisconnectParticipant has empty Transitions, and `QueueId` is a single JSONPath,
 * which the action accepts as a queue id or a queue ARN.
 */
export function chatInboundFlow(): Record<string, unknown> {
  const ids = {
    logs: "enable-flow-logs",
    setQueue: "set-brand-queue",
    transfer: "transfer-to-queue",
    unavailable: "agent-unavailable",
    disconnect: "disconnect",
  };
  return {
    Version: "2019-10-30",
    StartAction: ids.logs,
    Metadata: {
      entryPointPosition: { x: 40, y: 40 },
      ActionMetadata: {
        [ids.logs]: { position: { x: 160, y: 40 } },
        [ids.setQueue]: { position: { x: 400, y: 40 }, useDynamic: true },
        [ids.transfer]: { position: { x: 640, y: 40 } },
        [ids.unavailable]: { position: { x: 640, y: 280 } },
        [ids.disconnect]: { position: { x: 880, y: 280 } },
      },
    },
    Actions: [
      {
        // Flow logs go to the /aws/connect/<alias> log group (instance attribute
        // ContactflowLogs), which is where a failed queue lookup shows up.
        Identifier: ids.logs,
        Type: "UpdateFlowLoggingBehavior",
        Parameters: { FlowLoggingBehavior: "Enabled" },
        Transitions: { NextAction: ids.setQueue },
      },
      {
        Identifier: ids.setQueue,
        Type: "UpdateContactTargetQueue",
        Parameters: { QueueId: `$.Attributes.${QUEUE_ARN_ATTRIBUTE}` },
        Transitions: {
          NextAction: ids.transfer,
          Errors: [{ NextAction: ids.unavailable, ErrorType: "NoMatchingError" }],
          Conditions: [],
        },
      },
      {
        Identifier: ids.transfer,
        Type: "TransferContactToQueue",
        Parameters: {},
        Transitions: {
          NextAction: ids.unavailable,
          Errors: [
            { NextAction: ids.unavailable, ErrorType: "QueueAtCapacity" },
            { NextAction: ids.unavailable, ErrorType: "NoMatchingError" },
          ],
          Conditions: [],
        },
      },
      {
        Identifier: ids.unavailable,
        Type: "MessageParticipant",
        Parameters: { Text: AGENT_UNAVAILABLE_TEXT },
        Transitions: {
          NextAction: ids.disconnect,
          Errors: [{ NextAction: ids.disconnect, ErrorType: "NoMatchingError" }],
          Conditions: [],
        },
      },
      {
        Identifier: ids.disconnect,
        Type: "DisconnectParticipant",
        Parameters: {},
        Transitions: {},
      },
    ],
  };
}

const DAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"];

export class SmartHomeContactCenterStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ContactCenterStackProps = {}) {
    super(scope, id, props);

    const brands = props.brands ?? SUPPORT_BRANDS;
    const tableName = props.supportTableName ?? SUPPORT_TABLE_NAME;
    const indexName = props.contactIndexName ?? SUPPORT_CONTACT_INDEX;
    const alias = instanceAlias(this.account, this.region);

    // ========================
    // Instance: Connect-managed users, chat only
    // ========================
    // Chat (and tasks) are always on for an instance; only the voice channels are
    // attributes. Replacing this resource (an alias change does) burns one of the
    // account's instance create/delete attempts, which Connect limits per 30 days.
    const instance = new connect.CfnInstance(this, "Instance", {
      identityManagementType: "CONNECT_MANAGED",
      instanceAlias: alias,
      attributes: {
        inboundCalls: false,
        outboundCalls: false,
        contactflowLogs: true,
      },
    });

    // 00:00 to 00:00 is a full day: the same shape as the "Basic Hours" Connect
    // creates with every instance.
    const hours = new connect.CfnHoursOfOperation(this, "AlwaysOpenHours", {
      instanceArn: instance.attrArn,
      name: "SmartHome Support 24x7",
      description: "Support chat is staffed around the clock",
      timeZone: "UTC",
      config: DAYS.map((day) => ({
        day,
        startTime: { hours: 0, minutes: 0 },
        endTime: { hours: 0, minutes: 0 },
      })),
    });

    // ========================
    // Per brand: a queue and a routing profile that serves only that queue
    // ========================
    // An agent sees a chat only if their routing profile lists its queue, so an
    // AWS-A agent never receives an AWS-B chat. CHAT concurrency 2: one agent can
    // hold two customers at once.
    const brandSupport: Record<string, { queueArn: string; routingProfileArn: string }> = {};
    for (const brand of brands) {
      const key = pascal(brand.id);
      const queue = new connect.CfnQueue(this, `Queue${key}`, {
        instanceArn: instance.attrArn,
        name: `${brand.displayName} Support`,
        description: `Support chats handed off from the ${brand.displayName} assistant`,
        hoursOfOperationArn: hours.attrHoursOfOperationArn,
        status: "ENABLED",
      });
      const routingProfile = new connect.CfnRoutingProfile(this, `RoutingProfile${key}`, {
        instanceArn: instance.attrArn,
        name: `${brand.displayName} Support`,
        description: `${brand.displayName} support agents: chats from the ${brand.displayName} queue only`,
        defaultOutboundQueueArn: queue.attrQueueArn,
        mediaConcurrencies: [{ channel: "CHAT", concurrency: 2 }],
        queueConfigs: [{
          delay: 0,
          priority: 1,
          queueReference: { channel: "CHAT", queueArn: queue.attrQueueArn },
        }],
      });
      brandSupport[brand.id] = {
        queueArn: queue.attrQueueArn,
        routingProfileArn: routingProfile.attrRoutingProfileArn,
      };
    }

    // ========================
    // The one inbound chat flow
    // ========================
    const chatFlow = new connect.CfnContactFlow(this, "ChatInboundFlow", {
      instanceArn: instance.attrArn,
      name: "SmartHome Support Chat",
      description: "Queues a support chat on the brand queue named by the queueArn contact attribute",
      type: "CONTACT_FLOW",
      state: "ACTIVE",
      content: JSON.stringify(chatInboundFlow()),
    });
    // arn:aws:connect:<region>:<account>:instance/<instanceId>/contact-flow/<flowId>
    const chatFlowId = cdk.Fn.select(3, cdk.Fn.split("/", chatFlow.attrContactFlowArn));

    // ========================
    // Chat ended -> ticket agent_closed
    // ========================
    const eventsLogGroup = new logs.LogGroup(this, "SupportEventsLogs", {
      logGroupName: "/aws/lambda/smarthome-support-events",
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const supportEvents = new lambda.Function(this, "SupportEventsLambda", {
      functionName: "smarthome-support-events",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset(path.join(__dirname, "../lambda/support-events"), {
        exclude: ["tests", "__pycache__"],
      }),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      environment: {
        SUPPORT_TABLE_NAME: tableName,
        SUPPORT_CONTACT_INDEX: indexName,
      },
      logGroup: eventsLogGroup,
      description: "Marks a support ticket agent_closed when its Connect chat disconnects",
    });

    // By name, not by a cross-stack reference: an Fn::ImportValue would pin the
    // main stack's export for as long as this stack exists. Query only on the
    // contactId index; UpdateItem and DescribeTable (the Lambda reads the key
    // schema rather than hard-coding the sort key's name) only on the table.
    const tableArn = cdk.Stack.of(this).formatArn({
      service: "dynamodb", resource: "table", resourceName: tableName,
    });
    supportEvents.addToRolePolicy(new iam.PolicyStatement({
      actions: ["dynamodb:Query"],
      resources: [`${tableArn}/index/${indexName}`],
    }));
    supportEvents.addToRolePolicy(new iam.PolicyStatement({
      actions: ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DescribeTable"],
      resources: [tableArn],
    }));

    // Event shape: Connect contact events on the default bus, source aws.connect,
    // detail.eventType / detail.channel / detail.contactId. The docs spell the
    // detail-type both ways since the "Connect Customer" rename, so both match.
    // The channel is compared case-insensitively (one doc sample has "Voice").
    // No instance filter: the docs' sample ARNs are malformed ("arn:aws::connect"),
    // and a contact this deployment did not start is a no-op in the Lambda anyway.
    new events.Rule(this, "ChatDisconnectedRule", {
      ruleName: "smarthome-support-chat-disconnected",
      description: "Amazon Connect chat disconnects into the support-events Lambda",
      eventPattern: {
        source: ["aws.connect"],
        detailType: ["Amazon Connect Contact Event", "Connect Customer Contact Event"],
        detail: {
          eventType: ["DISCONNECTED"],
          channel: events.Match.equalsIgnoreCase("CHAT"),
        },
      },
      targets: [new targets.LambdaFunction(supportEvents, { retryAttempts: 2 })],
    });

    // ========================
    // Outputs (read by scripts/setup-contact-center.py from cdk-outputs.json)
    // ========================
    new cdk.CfnOutput(this, "ConnectInstanceId", { value: instance.attrId });
    new cdk.CfnOutput(this, "ConnectInstanceArn", { value: instance.attrArn });
    new cdk.CfnOutput(this, "ConnectInstanceAlias", { value: alias });
    new cdk.CfnOutput(this, "ConnectRegion", { value: this.region });
    new cdk.CfnOutput(this, "ChatFlowId", { value: chatFlowId });
    new cdk.CfnOutput(this, "ChatFlowArn", { value: chatFlow.attrContactFlowArn });
    new cdk.CfnOutput(this, "BrandSupport", {
      description: "{brandId: {queueArn, routingProfileArn}} as JSON",
      value: cdk.Stack.of(this).toJsonString(brandSupport),
    });
    new cdk.CfnOutput(this, "SupportEventsLambdaArn", { value: supportEvents.functionArn });
  }
}
