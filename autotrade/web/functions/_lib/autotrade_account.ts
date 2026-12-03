// 元大帳戶的餘額（autotrade A-026）：電腦上的 agent 定時登入元大查權益數與未平倉，中繼程式寫進 web.autotrade_account（一個帳號一列，
// 帳號只留末三碼）。網站只讀。這裡沒有、也不可以加任何下單或改帳戶的動作。
import type { sql } from './db.ts'

type Db = ReturnType<typeof sql>

/** 跟 autotrade/src/autotrade/account.py 的 ACCOUNT_DDL 一字不差（兩邊各有測試守著）。網站不建表，只在這裡對照。 */
export const ACCOUNT_DDL = [
  'CREATE SCHEMA IF NOT EXISTS web',
  'CREATE TABLE IF NOT EXISTS web.autotrade_account (account text PRIMARY KEY, payload jsonb NOT NULL, updated_at timestamptz NOT NULL)',
  'ALTER TABLE web.autotrade_account ENABLE ROW LEVEL SECURITY',
] as const

/** 最新的那一份帳戶檔，加上資料庫算的「幾秒以前寫的」（age_s）。表還沒建時由呼叫端的 readRows 當成沒有。 */
export const accountView = (db: Db) =>
  db<{ body: string }[]>`
    SELECT (payload || jsonb_build_object('age_s', extract(epoch FROM now() - updated_at)::float8))::text AS body
    FROM web.autotrade_account ORDER BY updated_at DESC LIMIT 1`
