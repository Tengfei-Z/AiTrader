import client from './client';
import type { ApiResponse } from './types';

export interface PaperStatus {
  runnerAlive: boolean;
  profile: string;
  lastBarMs?: number;
  paperEquity?: number;
  eventCount: number;
}

export interface PaperEvent {
  raw: Record<string, unknown>;
}

export const getPaperStatus = async (): Promise<PaperStatus> => {
  const { data } = await client.get<ApiResponse<PaperStatus>>('/paper/status');
  return data.data;
};

export const getPaperEvents = async (limit = 30): Promise<PaperEvent[]> => {
  const { data } = await client.get<ApiResponse<PaperEvent[]>>('/paper/events', {
    params: { limit }
  });
  return data.data;
};

export const getPaperStrategy = async (): Promise<{ profile: string }> => {
  const { data } = await client.get<ApiResponse<{ profile: string }>>('/paper/strategy');
  return data.data;
};

export const selectPaperStrategy = async (
  profile: string
): Promise<{ profile: string; restarted: boolean }> => {
  const { data } = await client.post<ApiResponse<{ profile: string; restarted: boolean }>>(
    '/paper/strategy',
    { profile }
  );
  return data.data;
};
