/**
 * Replaces node:net in the bundle (see the build script): n8n bans Node built-ins in community nodes.
 * Only the library's callbackIps allowlist uses it, which the nodes never set. If they ever did, isIP
 * returning 0 makes every allowlist entry an error, so nothing is accepted by mistake.
 */
export const isIP = (_ip: string): number => 0;

export class BlockList {
  addAddress(): void {}
  addSubnet(): void {}
  check(): boolean { return false; }
}
