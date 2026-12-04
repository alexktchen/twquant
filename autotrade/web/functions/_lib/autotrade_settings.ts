// 交易設定同步到網站（autotrade A-027）：電腦上的指令中繼在交易設定檔一變時，把重點寫進 web.autotrade_settings（一種模式一列）。
// 網站只讀，跟桌面程式讀的是同一份設定檔。這裡沒有、也不可以加改設定的動作。
import type { sql } from './db.ts'

type Db = ReturnType<typeof sql>

/** 跟 autotrade/src/autotrade/settings_sync.py 的 SETTINGS_DDL 一字不差（兩邊各有測試守著）。網站不建表，只在這裡對照。 */
export const SETTINGS_DDL = [
  'CREATE SCHEMA IF NOT EXISTS web',
  "CREATE TABLE IF NOT EXISTS web.autotrade_settings (mode text PRIMARY KEY CHECK (mode IN ('sim', 'live')), payload jsonb NOT NULL, updated_at timestamptz NOT NULL)",
  'ALTER TABLE web.autotrade_settings ENABLE ROW LEVEL SECURITY',
] as const

/** 兩種模式的設定，組成 {"sim": {...}, "live": {...}} 的 JSON 文字（沒有的模式不出現）。表還沒建由呼叫端的 readRows 當成沒有。 */
export const settingsView = (db: Db) =>
  db<{ body: string | null }[]>`
    SELECT jsonb_object_agg(mode, payload || jsonb_build_object('age_s', extract(epoch FROM now() - updated_at)::float8))::text AS body
    FROM web.autotrade_settings`
