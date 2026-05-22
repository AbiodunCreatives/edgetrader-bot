import { redis } from "../utils/rateLimit.js";
import type { MarketData } from "../services/markets/types.js";

const TTL = 3600;

async function get<T>(key: string): Promise<T | null> {
  const raw = await redis.get(key);
  if (!raw) return null;
  try { return JSON.parse(raw) as T; } catch { return null; }
}

async function set(key: string, value: unknown, ttl = TTL): Promise<void> {
  await redis.set(key, JSON.stringify(value), "EX", ttl);
}

export async function saveSearchResults(userId: number, markets: MarketData[]): Promise<void> {
  await set(`sess:search:${userId}`, markets);
}

export async function getSearchResults(userId: number): Promise<MarketData[] | null> {
  return get<MarketData[]>(`sess:search:${userId}`);
}

export async function saveActiveMarket(userId: number, market: MarketData): Promise<void> {
  await set(`sess:market:${userId}`, market);
}

export async function getActiveMarket(userId: number): Promise<MarketData | null> {
  return get<MarketData>(`sess:market:${userId}`);
}

export interface AlertFlowState {
  marketId: string;
  marketQuestion: string;
  condition?: "above" | "below";
}

export async function saveAlertState(userId: number, state: AlertFlowState): Promise<void> {
  await set(`sess:alert:${userId}`, state);
}

export async function getAlertState(userId: number): Promise<AlertFlowState | null> {
  return get<AlertFlowState>(`sess:alert:${userId}`);
}

export async function clearAlertState(userId: number): Promise<void> {
  await redis.del(`sess:alert:${userId}`);
}
