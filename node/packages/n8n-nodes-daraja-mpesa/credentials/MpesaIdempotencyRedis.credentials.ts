import type { ICredentialTestRequest, ICredentialType, INodeProperties } from "n8n-workflow";

/** Optional: a Redis REST endpoint (e.g. Upstash) where payouts claim their idempotency key before the send. */
export class MpesaIdempotencyRedis implements ICredentialType {
  name = "mpesaIdempotencyRedis";
  displayName = "M-Pesa Idempotency Store (Redis REST)";
  documentationUrl = "https://github.com/Mr-Macharia/mpesa-daraja-skills-and-mcp/tree/main/node/packages/n8n-nodes-daraja-mpesa#idempotency-store";
  properties: INodeProperties[] = [
    {
      displayName: "REST URL", name: "url", type: "string", default: "", required: true, placeholder: "https://example.upstash.io",
      description: "HTTPS URL of a Redis REST API that accepts a JSON command array, such as Upstash",
    },
    { displayName: "Token", name: "token", type: "string", default: "", required: true, typeOptions: { password: true } },
  ];

  test: ICredentialTestRequest = {
    request: {
      baseURL: "={{$credentials.url}}",
      url: "",
      method: "POST",
      headers: { Authorization: "=Bearer {{$credentials.token}}" },
      body: ["PING"],
    },
  };
}
