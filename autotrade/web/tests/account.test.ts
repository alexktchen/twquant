// autotrade A-026：元大帳戶的餘額——伺服器把最新一份帳戶檔接在回應裡，頁面依新舊與成敗亮燈。
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { envelope } from '../functions/_lib/autotrade.ts'
import { ACCOUNT_DDL } from '../functions/_lib/autotrade_account.ts'
import { ACCOUNT_STALE_S, accountLamp, type AccountSnap } from '../src/autotrade.ts'
import { amount } from '../src/helpers.ts'

const snap: AccountSnap = {
  schema: 1,
  account: '****611',
  branch: 'P06',
  updated_at: '2026-12-03T22:29:04+08:00',
  ok: true,
  error: null,
  checked_at: '2026-12-03T22:29:04+08:00',
  numbers: {
    equity: 123456, available: 88456, withdrawable: 88000, initial_margin: 35050, maintenance_margin: 26900, risk_rate: 352.8,
    open_pnl: 456, closed_pnl: -120, commission: 30, tax: 17, balance: 123000, margin_call: 0, order_margin: 0,
  },
  open_lots: 0,
  age_s: 30,
}

test('AC6 回應：有查才多一欄 account，沒有資料是 null', () => {
  const plain = JSON.parse(envelope([], null))
  assert.equal('account' in plain, false)
  assert.equal(JSON.parse(envelope([], null, null, null, null)).account, null)
  assert.deepEqual(JSON.parse(envelope([], null, null, null, JSON.stringify(snap))).account, snap)
})

test('AC6 燈：沒資料＝灰、太舊或沒查到＝黃、其他＝綠', () => {
  assert.equal(accountLamp(null, 0).tone, 'off')
  assert.equal(accountLamp(snap, 0).tone, 'ok')
  assert.equal(accountLamp({ ...snap, ok: false, error: '登入失敗：5 密碼錯誤' }, 0).detail, '登入失敗：5 密碼錯誤')
  assert.equal(accountLamp(snap, ACCOUNT_STALE_S).tone, 'warn') // 30 秒＋拿到之後又過的時間
})

test('AC6 表的定義跟交易系統那邊一字不差', () => {
  const py = readFileSync(new URL('../../src/autotrade/account.py', import.meta.url), 'utf8').replace(/"\s*\n\s*"/g, '')
  for (const statement of ACCOUNT_DDL) assert.ok(py.includes(`"${statement}"`), statement)
})

test('AC6 餘額不帶正號（不是損益）', () => {
  assert.equal(amount(40000), '40,000 元')
  assert.equal(amount(0), '0 元')
  assert.equal(amount(-1234.4), '-1,234 元')
})

test('AC8 交易設定：回應多一欄 settings，表的定義跟交易系統一字不差', async () => {
  const { SETTINGS_DDL } = await import('../functions/_lib/autotrade_settings.ts')
  const body = '{"sim":{"schema":1,"mode":"sim","ok":true,"daily_loss_limit_twd":5001}}'
  assert.equal(JSON.parse(envelope([], null, null, null, null, body)).settings.sim.daily_loss_limit_twd, 5001)
  assert.deepEqual(JSON.parse(envelope([], null, null, null, null, null)).settings, {})
  assert.equal('settings' in JSON.parse(envelope([], null, null, null, null)), false)
  const py = readFileSync(new URL('../../src/autotrade/settings_sync.py', import.meta.url), 'utf8').replace(/"\s*\n\s*"/g, '')
  for (const statement of SETTINGS_DDL) assert.ok(py.includes(`"${statement}"`), statement)
})
