import { supabase } from "./client.js";

// ── Types ──────────────────────────────────────────────────────────────────

export interface DbUser {
  id: string;
  telegram_id: number;
  username: string | null;
  tier: "free" | "pro" | "whale";
  created_at: string;
}

export interface DbAlert {
  id: string;
  user_id: string;
  market_id: string;
  condition: "above" | "below" | "volume_spike";
  threshold: number;
  triggered: boolean;
  created_at: string;
}

export interface DbMarketCache {
  id: string;
  source: "polymarket" | "bayse";
  question: string;
  probability: number | null;
  volume: number | null;
  last_price: number | null;
  end_date: string | null;
  category: string | null;
  url: string | null;
  updated_at: string;
  raw_data: unknown;
}

// ── Users ──────────────────────────────────────────────────────────────────

export async function upsertUser(telegramId: number, username?: string): Promise<DbUser> {
  const { data, error } = await supabase
    .rpc("upsert_user", { p_telegram_id: telegramId, p_username: username ?? null });
  if (error) throw error;
  return data as DbUser;
}

export async function getUserByTelegramId(telegramId: number): Promise<DbUser | null> {
  const { data, error } = await supabase
    .from("users")
    .select("*")
    .eq("telegram_id", telegramId)
    .single();
  if (error && error.code !== "PGRST116") throw error;
  return (data as DbUser) ?? null;
}

export async function getUsersByTier(tiers: Array<DbUser["tier"]>): Promise<DbUser[]> {
  const { data, error } = await supabase
    .from("users")
    .select("*")
    .in("tier", tiers);
  if (error) throw error;
  return (data ?? []) as DbUser[];
}

// ── Markets Cache ──────────────────────────────────────────────────────────

export async function upsertMarketCache(market: Omit<DbMarketCache, "updated_at">): Promise<void> {
  const { error } = await supabase
    .from("markets_cache")
    .upsert({ ...market, updated_at: new Date().toISOString() }, { onConflict: "id" });
  if (error) throw error;
}

// ── Alerts ─────────────────────────────────────────────────────────────────

export async function createAlert(alert: {
  user_id: string;
  market_id: string;
  condition: DbAlert["condition"];
  threshold: number;
}): Promise<DbAlert> {
  const { data, error } = await supabase
    .from("alerts")
    .insert(alert)
    .select()
    .single();
  if (error) throw error;
  return data as DbAlert;
}

export async function getActiveAlerts(): Promise<DbAlert[]> {
  const { data, error } = await supabase
    .from("alerts")
    .select("*")
    .eq("triggered", false);
  if (error) throw error;
  return (data ?? []) as DbAlert[];
}

export interface DbAlertWithUser extends DbAlert {
  telegram_id: number;
  user_tier: DbUser["tier"];
}

export async function getActiveAlertsWithUsers(): Promise<DbAlertWithUser[]> {
  const { data, error } = await supabase
    .from("alerts")
    .select("*, users(telegram_id, tier)")
    .eq("triggered", false);
  if (error) throw error;

  return (data ?? []).map((row) => {
    const r = row as DbAlert & { users: { telegram_id: number; tier: string } | null };
    return {
      id: r.id,
      user_id: r.user_id,
      market_id: r.market_id,
      condition: r.condition,
      threshold: r.threshold,
      triggered: r.triggered,
      created_at: r.created_at,
      telegram_id: r.users?.telegram_id ?? 0,
      user_tier: (r.users?.tier ?? "free") as DbUser["tier"],
    };
  });
}

export async function getUserAlerts(userId: string): Promise<DbAlert[]> {
  const { data, error } = await supabase
    .from("alerts")
    .select("*")
    .eq("user_id", userId)
    .order("created_at", { ascending: false });
  if (error) throw error;
  return (data ?? []) as DbAlert[];
}

export async function markAlertTriggered(alertId: string): Promise<void> {
  const { error } = await supabase
    .from("alerts")
    .update({ triggered: true })
    .eq("id", alertId);
  if (error) throw error;
}

export async function deleteAlert(userId: string, alertId: string): Promise<void> {
  const { error } = await supabase
    .from("alerts")
    .delete()
    .eq("id", alertId)
    .eq("user_id", userId);
  if (error) throw error;
}
