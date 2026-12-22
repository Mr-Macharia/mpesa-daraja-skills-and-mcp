import type { ICredentialTestRequest, ICredentialType, Icon, INodeProperties } from "n8n-workflow";

export class MpesaDarajaApi implements ICredentialType {
  name = "mpesaDarajaApi";
  displayName = "M-Pesa Daraja API";
  icon: Icon = "file:../icons/mpesa.svg";
  documentationUrl = "https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/tree/main/node/packages/n8n-nodes-daraja-mpesa";
  properties: INodeProperties[] = [
    {
      displayName: "Environment", name: "environment", type: "options", default: "sandbox",
      options: [{ name: "Sandbox", value: "sandbox" }, { name: "Production", value: "production" }],
    },
    { displayName: "Consumer Key", name: "consumerKey", type: "string", default: "", required: true, typeOptions: { password: true } },
    { displayName: "Consumer Secret", name: "consumerSecret", type: "string", default: "", required: true, typeOptions: { password: true } },
    { displayName: "Shortcode", name: "shortcode", type: "string", default: "174379", description: "Your Paybill or Till (sandbox: 174379 for STK, 600000 for payouts)" },
    { displayName: "Passkey", name: "passkey", type: "string", default: "", description: "For STK Push", typeOptions: { password: true } },
    { displayName: "Initiator Name", name: "initiatorName", type: "string", default: "", description: "For B2C, B2B, status, balance and reversal" },
    {
      displayName: "Security Credential", name: "securityCredential", type: "string", default: "",
      description: "The initiator password encrypted with Safaricom's certificate (from the Daraja portal)", typeOptions: { password: true },
    },
    {
      displayName: "Allow Live Money Movement", name: "allowLiveMoneyMovement", type: "boolean", default: false,
      description: "Whether production charges and payouts may run. In production everything that moves money is refused until this is on.",
    },
    {
      displayName: "Read Only", name: "readOnly", type: "boolean", default: false,
      description: "Whether to refuse every operation that moves money",
    },
    {
      displayName: "Allowed Recipients", name: "allowedRecipients", type: "string", default: "",
      description: "Comma-separated phones or shortcodes payouts may go to. Empty allows any.",
    },
    {
      displayName: "Approval Threshold (KES)", name: "approvalThreshold", type: "string", default: "",
      description: "Used only when an Idempotency Store is set below and the node's Use Approval Threshold is on: payouts above this need Approved. Otherwise every payout needs Approved.",
    },
    {
      displayName: "Daily Budget (KES)", name: "dailyBudget", type: "string", default: "",
      description: "Whole shillings of B2C, B2B and tax payouts per EAT day. Going over needs Approved. Empty means no limit. Counts payouts saved by earlier executions; parallel executions each hold a copy and can go over (see README Limits).",
    },
    {
      displayName: "Monthly Budget (KES)", name: "monthlyBudget", type: "string", default: "",
      description: "Whole shillings of B2C, B2B and tax payouts per EAT month. Going over needs Approved. Empty means no limit. Counts payouts saved by earlier executions; parallel executions each hold a copy and can go over (see README Limits).",
    },
    {
      displayName: "Idempotency Store URL", name: "idempotencyStoreUrl", type: "string", default: "", placeholder: "https://example.upstash.io",
      description: "Optional. HTTPS URL of a Redis REST API that accepts a JSON command array, such as Upstash. Each payment claims its idempotency key there before it is sent.",
    },
    {
      displayName: "Idempotency Store Token", name: "idempotencyStoreToken", type: "string", default: "",
      description: "Token for the Idempotency Store URL", typeOptions: { password: true },
    },
  ];

  test: ICredentialTestRequest = {
    request: {
      baseURL: '={{$credentials.environment === "production" ? "https://api.safaricom.co.ke" : "https://sandbox.safaricom.co.ke"}}',
      url: "/oauth/v1/generate?grant_type=client_credentials",
      auth: { username: "={{$credentials.consumerKey}}", password: "={{$credentials.consumerSecret}}" },
    },
  };
}
