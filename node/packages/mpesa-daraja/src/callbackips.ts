/**
 * DARAJA_CALLBACK_IPS: only accept callbacks from listed IPs or CIDR ranges.
 * The same rules as mpesa_mcp/receiver.py, checked by shared/fixtures/callback_ips.json.
 */
import { BlockList, isIP } from "node:net";

/** A callback came from an address outside DARAJA_CALLBACK_IPS: reply 403 and store nothing. */
export class CallbackSourceError extends Error {
  override name = "CallbackSourceError";
  readonly statusCode = 403;
}

const family = (ip: string) => (isIP(ip) === 6 ? "ipv6" : "ipv4");

function cleanIp(text: string | undefined): string | undefined {
  let ip = (text ?? "").trim();
  if (/^::ffff:\d+\.\d+\.\d+\.\d+$/i.test(ip)) ip = ip.slice(7); // IPv4-mapped IPv6 matches IPv4 rules
  return isIP(ip) ? ip : undefined;
}

/** Parse the allowlist text; undefined when empty (no check). Throws on an entry that isn't an IP or CIDR range. */
export function parseCallbackIps(text: string | undefined): BlockList | undefined {
  const list = new BlockList();
  let any = false;
  for (const raw of (text ?? "").split(",")) {
    const entry = raw.trim();
    if (!entry) continue;
    const [addr, bitsText, extra] = entry.split("/");
    const ip = cleanIp(addr);
    const mapped = ip !== undefined && isIP(addr.trim()) === 6 && isIP(ip) === 4; // ::ffff:a.b.c.d/n covers IPv4 /(n-96)
    const bits = bitsText === undefined ? undefined : Number(bitsText) - (mapped ? 96 : 0);
    const max = ip && isIP(ip) === 6 ? 128 : 32;
    if (!ip || extra !== undefined || (bitsText !== undefined && !(/^\d+$/.test(bitsText) && bits! >= 0 && bits! <= max))) {
      throw new Error(`DARAJA_CALLBACK_IPS: not an IP or CIDR range: '${entry}'`);
    }
    if (bits === undefined) list.addAddress(ip, family(ip));
    else list.addSubnet(ip, bits, family(ip));
    any = true;
  }
  return any ? list : undefined;
}

const PRIVATE = new BlockList();
for (const [net, bits] of [["10.0.0.0", 8], ["172.16.0.0", 12], ["192.168.0.0", 16], ["127.0.0.0", 8]] as const) {
  PRIVATE.addSubnet(net, bits, "ipv4");
}
PRIVATE.addSubnet("fc00::", 7, "ipv6");
PRIVATE.addAddress("::1", "ipv6");

/**
 * The caller's address. X-Forwarded-For counts only from a loopback or private peer (your own proxy),
 * and only its last entry, the one that proxy added; anyone else could forge it.
 */
export function callbackSource(peer: string | undefined, forwardedFor?: string | null): string | undefined {
  const ip = cleanIp(peer);
  if (ip && forwardedFor && PRIVATE.check(ip, family(ip))) return cleanIp(forwardedFor.split(",").pop());
  return ip;
}

export function callbackSourceAllowed(allow: BlockList | undefined, peer: string | undefined, forwardedFor?: string | null): boolean {
  if (!allow) return true;
  const ip = callbackSource(peer, forwardedFor);
  return ip !== undefined && allow.check(ip, family(ip));
}
