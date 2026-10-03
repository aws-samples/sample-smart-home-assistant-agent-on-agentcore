#!/usr/bin/env node
import "source-map-support/register";
import * as cdk from "aws-cdk-lib";
import { SmartHomeStack } from "../lib/smarthome-stack";
import { SmartHomeContactCenterStack } from "../lib/contact-center-stack";
import { SmartHomeUserFilesStack } from "../lib/user-files-stack";

const app = new cdk.App();

// Region resolution must match scripts/0[1-7]-*.sh and scripts/*.py, which all
// use AWS_DEFAULT_REGION -> AWS_REGION -> us-west-2. CDK_DEFAULT_REGION is
// deliberately NOT consulted: the CDK CLI derives it from the full credential
// chain, which includes EC2 instance metadata. On an EC2 host outside us-west-2
// that silently sent the CDK stack to the instance's own region while the
// AgentCore/Cognito scripts still targeted us-west-2, splitting one deployment
// across two regions. Set AWS_DEFAULT_REGION to deploy elsewhere.
const region =
  process.env.AWS_DEFAULT_REGION || process.env.AWS_REGION || "us-west-2";

const mainStack = new SmartHomeStack(app, "SmartHomeAssistantStack", {
  env: {
    account: process.env.CDK_DEFAULT_ACCOUNT,
    region,
  },
  description: "Smart Home Assistant - IoT Device Simulator with AI Agent",
});

// Amazon Connect for the customer-service human handoff. A dependency, not a
// cross-stack reference (the support table is referenced by name): it orders
// `cdk deploy --all` so the main stack, which creates the `smarthome-support`
// table, deploys first, and so stays the FIRST key in cdk-outputs.json, which
// most scripts read as `outputs[next(iter(outputs))]`.
const contactCenterStack = new SmartHomeContactCenterStack(app, "SmartHomeContactCenterStack", {
  env: {
    account: process.env.CDK_DEFAULT_ACCOUNT,
    region,
  },
  description: "Smart Home Assistant - Amazon Connect chat contact center for human handoff",
});
contactCenterStack.addDependency(mainStack, "support-events Lambda writes the smarthome-support table");

// Each user's long-lived file space on Amazon S3 Files, and the VPC its one
// file-handling sub-agent runs in. It references the main stack (the chatbot's
// origin, for the bucket's CORS rule), which also keeps the main stack first in
// cdk-outputs.json.
new SmartHomeUserFilesStack(app, "SmartHomeUserFilesStack", {
  env: {
    account: process.env.CDK_DEFAULT_ACCOUNT,
    region,
  },
  description: "Smart Home Assistant - per-user file space on Amazon S3 Files",
  chatbotOrigin: mainStack.chatbotOrigin,
});
