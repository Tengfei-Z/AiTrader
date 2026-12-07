import client from './client';
import type { ApiResponse } from './types';

export type PaperExposure =
  | { kind: 'flat' }
  | {
      kind: 'order' | 'position';
      side: 'long' | 'short';
      contracts: string;
      entry_price: string;
      stop_price: string;
      target_price: string;
    };

export interface PaperStatus {
  runner_alive: boolean;
  profile: string;
  active_profile?: string | null;
  last_bar_ms?: number | null;
  paper_equity?: number | null;
  snapshot_ms?: number | null;
  snapshot_profile?: string | null;
  execution_mode?: 'paper' | 'demo' | 'live' | null;
  base_leverage?: string | null;
  exposure?: PaperExposure | null;
}

export const getPaperStatus = async (): Promise<PaperStatus> => {
  const { data } = await client.get<ApiResponse<PaperStatus>>('/paper/status');
  if (typeof data.data?.runner_alive !== 'boolean' || typeof data.data.profile !== 'string') {
    throw new Error('Invalid paper status');
  }
  return data.data;
};

const asRecord = (value: unknown): Record<string, unknown> | undefined =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;

export const getPaperEvents = async (profile: string, limit = 25) => {
  const { data } = await client.get<ApiResponse<unknown[]>>('/paper/events', {
    params: { profile, limit }
  });
  if (!Array.isArray(data.data)) {
    throw new Error('Invalid paper events');
  }
  return data.data.flatMap((item) => {
    const envelope = asRecord(item);
    const raw = asRecord(envelope?.raw) ?? envelope;
    return raw?.profile === profile && typeof raw.mirror === 'string' ? [raw] : [];
  });
};

export const selectPaperStrategy = async (profile: string): Promise<void> => {
  await client.post('/paper/strategy', { profile });
};
