/**
 * Injected by esbuild into the bundle (see the build script). n8n's community-node rules ban the
 * timer, process and console globals; the bundled mpesa-daraja library uses them, so the bundle gets these
 * stand-ins instead. Not part of the library's browser or Node builds.
 */
import { sleep } from "n8n-workflow";

// The simulator schedules callbacks with setTimeout and only optionally calls unref() on the result.
export function setTimeout(fn: () => unknown, ms = 0): void {
  void sleep(ms).then(fn);
}

// Only Daraja.fromEnv reads process.env, and the nodes configure Daraja from the credential instead.
export const process = { env: {} as Record<string, string | undefined> };

// The library warns only about results flagged by verifyAbove, which the nodes never set.
export const console = { warn: (..._args: unknown[]): void => {} };
