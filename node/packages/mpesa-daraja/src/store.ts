/**
 * Where sent requests (for idempotency) and received callbacks (results) are kept.
 *
 * MemoryStore is fine for tests and single-process scripts. In production, implement
 * Store on your database so a restart never forgets what was already paid.
 */

import type { Parsed } from "./helpers.ts";

/**
 * reserve() writes SENDING before a request leaves the process; the reply moves it on. Only FAILED may be
 * re-sent under the same idempotency key: ACCEPTED, UNKNOWN and SENDING (a crash between send and save)
 * might still complete. Callers never see SENDING: it reads as UNKNOWN.
 */
export type Status = "ACCEPTED" | "SUCCESS" | "FAILED" | "UNKNOWN" | "SENDING";
export const OPEN_STATUSES: readonly Status[] = ["ACCEPTED", "UNKNOWN", "SENDING"];

/** Statuses a saved reply may overwrite. */
export const WAITING: readonly Status[] = ["SENDING", "ACCEPTED"];

export interface RequestRecord {
  key: string;
  kind: string;
  status: Status;
  response: Record<string, any>;
  ids: string[];
}

export interface Store {
  /** By idempotency key, or by any Daraja ID saved with the request. */
  getRequest(keyOrId: string): Promise<RequestRecord | undefined>;
  /**
   * Claim a key for one send, atomically: a new key is stored as SENDING, a FAILED key is re-armed to
   * SENDING, and both return undefined (the caller may send). Any other key returns its record unchanged.
   */
  reserve(key: string, kind: string): Promise<RequestRecord | undefined>;
  saveRequest(record: RequestRecord): Promise<void>;
  /** Record a result and move any matching open request to its final status. */
  addResult(correlationIds: string[], status: Status, parsed: Parsed): Promise<void>;
  /** The most recent result stored under any of these IDs. */
  latestResult(ids: string[]): Promise<{ status: Status; parsed: Parsed } | undefined>;
}

export class MemoryStore implements Store {
  private requests = new Map<string, RequestRecord>();
  private index = new Map<string, string>();
  private results: { id: string; status: Status; parsed: Parsed }[] = [];

  async getRequest(keyOrId: string) {
    const rec = this.requests.get(keyOrId) ?? this.requests.get(this.index.get(keyOrId) ?? "");
    return rec && structuredClone(rec);
  }

  async reserve(key: string, kind: string) {
    // No await between the check and the write, so this is atomic on one event loop.
    const prev = this.requests.get(key);
    if (prev && prev.status !== "FAILED") return structuredClone(prev);
    this.requests.set(key, { key, kind, status: "SENDING", response: prev?.response ?? {}, ids: prev?.ids ?? [] });
    return undefined;
  }

  async saveRequest(record: RequestRecord) {
    const prev = this.requests.get(record.key);
    const ids = [...new Set([...(prev?.ids ?? []), ...record.ids.filter(Boolean)])];
    // Only a request still waiting takes the new status: a callback that arrived first keeps its result.
    const status = prev && !WAITING.includes(prev.status) ? prev.status : record.status;
    this.requests.set(record.key, structuredClone({ ...record, status, ids }));
    // A callback that arrived before this reply was saved could not find the request then.
    const early = await this.latestResult(ids);
    const saved = this.requests.get(record.key)!;
    if (early && OPEN_STATUSES.includes(saved.status)) saved.status = early.status;
    for (const id of ids) this.index.set(id, record.key);
  }

  async addResult(correlationIds: string[], status: Status, parsed: Parsed) {
    for (const id of new Set(correlationIds.filter(Boolean))) {
      this.results.push({ id, status, parsed: structuredClone(parsed) });
      const rec = this.requests.get(this.index.get(id) ?? "");
      if (rec && OPEN_STATUSES.includes(rec.status)) rec.status = status;
    }
  }

  async latestResult(ids: string[]) {
    const wanted = new Set(ids.filter(Boolean));
    for (let i = this.results.length - 1; i >= 0; i--) {
      const r = this.results[i];
      if (wanted.has(r.id)) return { status: r.status, parsed: structuredClone(r.parsed) };
    }
    return undefined;
  }
}
