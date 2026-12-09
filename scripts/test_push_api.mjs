// api/push/ とログアウト時の購読解除の自動テスト（標準 node:test。外部通信・実DB・実送信は一切しない）。
//
// 実行:
//   cd stocks/Kabu-Note
//   node --experimental-test-module-mocks scripts/test_push_api.mjs
//
// 方針:
//   - @supabase/supabase-js と web-push はモジュールごと偽物に差し替える。
//   - 偽の Supabase は「anon キー＋利用者トークン」のときは本人の行しか操作できない
//     （RLS の代わり）。service_role キーのときは全行を操作できる。
//   - fetch は呼ばれたら失敗させる。
//   - 環境変数とデータはすべて架空（このリポジトリは PUBLIC。.env は読まない）。

import { test, mock, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { registerHooks } from 'node:module'

const ENV = {
  VITE_SUPABASE_URL: 'https://example.invalid',
  VITE_SUPABASE_ANON_KEY: 'fake-anon-key',
  SUPABASE_SERVICE_ROLE_KEY: 'fake-service-role-key',
  VITE_VAPID_PUBLIC_KEY: 'fake-public-key',
  VAPID_PRIVATE_KEY: 'fake-private-key',
  VAPID_SUBJECT: 'mailto:test@example.invalid',
  CRON_SECRET: 'fake-cron-secret',
}
const USERS = { 'token-a': { id: 'user-a' }, 'token-b': { id: 'user-b' } }
const TABLE = 'kabu_note_push_subscriptions'
const EP_A = 'https://fcm.googleapis.com/fcm/send/a'
const EP_A2 = 'https://fcm.googleapis.com/fcm/send/a2'
const EP_B = 'https://fcm.googleapis.com/fcm/send/b'

let db
let clients
let sends
let sendError
let sendHook
let vapidError
let dbError
let logs
let externalCalls

function row(endpoint, userId) {
  return { endpoint, user_id: userId, subscription: { endpoint, keys: { p256dh: 'p', auth: 'a' } } }
}

class Query {
  constructor(client, table) {
    this.client = client
    this.table = table
    this.filters = []
    this.op = 'select'
    this.single = false
  }
  select() { return this }
  delete() { this.op = 'delete'; return this }
  upsert(value, options) { this.op = 'upsert'; this.value = value; this.options = options; return this }
  eq(col, v) { this.filters.push((r) => r[col] === v); return this }
  in(col, list) { this.filters.push((r) => list.includes(r[col])); return this }
  maybeSingle() { this.single = true; return this }
  then(resolve, reject) { return Promise.resolve().then(() => this.run()).then(resolve, reject) }
  run() {
    this.client.calls.push({ table: this.table, op: this.op })
    if (dbError) return { data: null, error: dbError }
    assert.equal(this.table, TABLE, '専用テーブル以外を参照している')
    const isAdmin = this.client.key === ENV.SUPABASE_SERVICE_ROLE_KEY
    const uid = USERS[this.client.token]?.id
    const visible = db.filter((r) => isAdmin || r.user_id === uid)
    const matched = visible.filter((r) => this.filters.every((f) => f(r)))
    if (this.op === 'upsert') {
      const existing = db.find((r) => r.endpoint === this.value.endpoint)
      if (!isAdmin && (this.value.user_id !== uid || (existing && existing.user_id !== uid))) {
        return { data: null, error: { code: '42501', message: 'secret db detail' } }
      }
      if (existing) Object.assign(existing, this.value)
      else db.push({ ...this.value })
      return { data: null, error: null }
    }
    if (this.op === 'delete') {
      db = db.filter((r) => !matched.includes(r))
      return { data: null, error: null }
    }
    return { data: this.single ? (matched[0] ?? null) : matched, error: null }
  }
}

function fakeCreateClient(url, key, options) {
  const client = {
    key,
    options,
    token: options?.global?.headers?.Authorization?.replace('Bearer ', ''),
    calls: [],
    auth: {
      getUser: async (token) => USERS[token]
        ? { data: { user: USERS[token] }, error: null }
        : { data: { user: null }, error: { message: 'invalid token' } },
    },
    from(table) { return new Query(client, table) },
  }
  clients.push(client)
  return client
}

mock.module('@supabase/supabase-js', { namedExports: { createClient: fakeCreateClient } })
mock.module('web-push', {
  defaultExport: {
    setVapidDetails() {
      if (vapidError) throw new Error(`bad key ${ENV.VAPID_PRIVATE_KEY}`)
    },
    async sendNotification(subscription, payload, options) {
      sends.push({ subscription, payload: JSON.parse(payload), options })
      if (sendHook) await sendHook(subscription)
      if (sendError) throw sendError
    },
  },
})
globalThis.fetch = async () => {
  externalCalls++
  throw new Error('external communication is not allowed in tests')
}
console.error = (...args) => logs.push(args.map(String).join(' '))

const { default: subscribe } = await import('../api/push/subscribe.js')
const { default: send } = await import('../api/push/send.js')
const { default: testPush, config: testConfig } = await import('../api/push/test.js')
const { config: sendConfig } = await import('../api/push/send.js')
const { isAllowedPushEndpoint } = await import('../api/_lib/push-hosts.js')

beforeEach(() => {
  Object.assign(process.env, ENV)
  db = [row(EP_A, 'user-a'), row(EP_A2, 'user-a'), row(EP_B, 'user-b')]
  clients = []
  sends = []
  sendError = null
  sendHook = null
  vapidError = false
  dbError = null
  logs = []
  externalCalls = 0
})

async function call(handler, { method = 'POST', token, authorization, body } = {}) {
  const headers = {}
  if (token) headers.authorization = `Bearer ${token}`
  if (authorization !== undefined) headers.authorization = authorization
  const res = {
    statusCode: null,
    body: null,
    status(code) { this.statusCode = code; return this },
    json(value) { this.body = value; return this },
  }
  await handler({ method, headers, body }, res)
  assert.equal(externalCalls, 0)
  return res
}

const usedServiceRole = () => clients.some((c) => c.key === ENV.SUPABASE_SERVICE_ROLE_KEY)

// ── test ─────────────────────────────────────────
test('test: トークン無し・形式違い・無効トークンは401で送信0回', async () => {
  for (const authorization of [undefined, '', 'Bearer ', 'token-a', 'Bearer wrong', `Bearer ${ENV.CRON_SECRET}`]) {
    const res = await call(testPush, { authorization, body: { endpoint: EP_A } })
    assert.equal(res.statusCode, 401, String(authorization))
  }
  assert.equal((await call(testPush, { body: {} })).statusCode, 401)
  assert.equal(sends.length, 0)
})

test('test: POST以外は405', async () => {
  assert.equal((await call(testPush, { method: 'GET' })).statusCode, 405)
})

test('test: 他人の endpoint は404で送信0回(user_idを指定しても同じ)', async () => {
  for (const body of [{ endpoint: EP_B }, { endpoint: EP_B, user_id: 'user-b' }]) {
    const res = await call(testPush, { token: 'token-a', body })
    assert.equal(res.statusCode, 404)
  }
  assert.equal(sends.length, 0)
  assert.equal(db.length, 3)
})

test('test: user_id の絞り込みは認証トークンから決まる(RLSに頼らない)', async () => {
  const res = await call(testPush, { token: 'token-b', body: { endpoint: EP_A } })
  assert.equal(res.statusCode, 404)
  assert.equal(sends.length, 0)
})

test('test: endpoint が https でない・無いときは400で送信0回', async () => {
  for (const endpoint of [undefined, '', 'http://push.example.invalid/a', 'https://', 123, [EP_A]]) {
    const res = await call(testPush, { token: 'token-a', body: { endpoint } })
    assert.equal(res.statusCode, 400, String(endpoint))
  }
  assert.equal(sends.length, 0)
})

test('test: 本人の endpoint は送信1回・固定文面・url /watchlist(title等の入力は無視)', async () => {
  mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-31T15:00:05Z') })
  try {
    const res = await call(testPush, {
      token: 'token-a',
      body: { endpoint: EP_A, title: 'x', body: 'y', url: '/z', user_id: 'user-b', subscription: { endpoint: EP_B } },
    })
    assert.equal(res.statusCode, 200)
    assert.deepEqual(res.body, { ok: true, sent: 1 })
  } finally {
    mock.timers.reset()
  }
  assert.equal(sends.length, 1)
  assert.equal(sends[0].subscription.endpoint, EP_A)
  assert.deepEqual(sends[0].payload, {
    title: 'Kabu Note テスト通知',
    body: '通知の受信確認です（送信 00:00:05 JST）',
    tag: 'kabu-note-test',
    url: '/watchlist',
    icon: '/icon-192.png',
  })
  assert.equal(usedServiceRole(), false)
  assert.equal(clients[0].token, 'token-a')
})

test('test: delayed は15秒待ってから送り、送信時刻を本文にする', async () => {
  assert.ok(testConfig.maxDuration > 25)
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: Date.parse('2026-12-01T00:00:00Z') })
  try {
    const pending = call(testPush, { token: 'token-a', body: { endpoint: EP_A, delayed: true } })
    const flush = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)) }
    await flush()
    mock.timers.tick(14999)
    await flush()
    assert.equal(sends.length, 0)
    mock.timers.tick(1)
    assert.equal((await pending).statusCode, 200)
  } finally {
    mock.timers.reset()
  }
  assert.equal(sends.length, 1)
  assert.equal(sends[0].payload.body, '通知の受信確認です（送信 09:00:15 JST）')
})

test('test: 保存内容の送り先が行と違うものには送らない', async () => {
  db[0].subscription = { endpoint: 'https://other.example.invalid/x' }
  const res = await call(testPush, { token: 'token-a', body: { endpoint: EP_A } })
  assert.equal(res.statusCode, 404)
  assert.equal(sends.length, 0)
})

test('test: 404/410 は本人の該当行だけ削除し、endpoint を返さずログにも出さない', async () => {
  for (const statusCode of [404, 410]) {
    db = [row(EP_A, 'user-a'), row(EP_A2, 'user-a'), row(EP_B, 'user-b')]
    sendError = Object.assign(new Error(`gone ${EP_A}`), { statusCode, endpoint: EP_A })
    const res = await call(testPush, { token: 'token-a', body: { endpoint: EP_A } })
    assert.deepEqual(res.body, { ok: false, statusCode })
    assert.deepEqual(db.map((r) => r.endpoint), [EP_A2, EP_B])
  }
  assert.equal(logs.join('\n').includes('https://'), false)
})

test('test: 403 などは行を残して失敗を返す', async () => {
  sendError = Object.assign(new Error('forbidden'), { statusCode: 403 })
  const res = await call(testPush, { token: 'token-a', body: { endpoint: EP_A } })
  assert.equal(res.statusCode, 502)
  assert.deepEqual(res.body, { ok: false, statusCode: 403 })
  assert.equal(db.length, 3)
})

test('test: DBエラーは500で文言を返さない', async () => {
  dbError = { code: '42P01', message: 'secret db detail' }
  const res = await call(testPush, { token: 'token-a', body: { endpoint: EP_A } })
  assert.equal(res.statusCode, 500)
  assert.equal(JSON.stringify(res.body).includes('secret'), false)
  assert.equal(sends.length, 0)
})

test('test: VAPID の未設定・例外は500で値を出さない', async () => {
  vapidError = true
  let res = await call(testPush, { token: 'token-a', body: { endpoint: EP_A } })
  assert.equal(res.statusCode, 500)
  assert.equal((JSON.stringify(res.body) + logs.join()).includes(ENV.VAPID_PRIVATE_KEY), false)
  vapidError = false
  delete process.env.VAPID_PRIVATE_KEY
  res = await call(testPush, { token: 'token-a', body: { endpoint: EP_A } })
  assert.equal(res.statusCode, 500)
  assert.equal(sends.length, 0)
})

// ── send ─────────────────────────────────────────
const AUTH = `Bearer ${ENV.CRON_SECRET}`
const ONE = { signals: [{ user_id: 'user-a', title: 't', body: 'b' }] }

test('send: CRON_SECRET が未設定・空文字・空白のみなら、どのヘッダーでも401', async () => {
  for (const secret of [undefined, '', '   ']) {
    if (secret === undefined) delete process.env.CRON_SECRET
    else process.env.CRON_SECRET = secret
    for (const authorization of [undefined, '', 'Bearer ', `Bearer ${secret}`, 'Bearer undefined', AUTH]) {
      const res = await call(send, { authorization, body: ONE })
      assert.equal(res.statusCode, 401, `${secret} / ${authorization}`)
    }
  }
  assert.equal(sends.length, 0)
  assert.equal(clients.length, 0)
})

test('send: 不一致・Bearer無し・利用者トークンは401', async () => {
  for (const authorization of [undefined, '', 'Bearer wrong', ENV.CRON_SECRET, 'Bearer token-a']) {
    const res = await call(send, { authorization, body: ONE })
    assert.equal(res.statusCode, 401, String(authorization))
  }
  assert.equal(sends.length, 0)
  assert.equal(clients.length, 0)
})

test('send: signals が非配列・要素が不正なら400で送信0回', async () => {
  const bodies = [undefined, {}, { signals: null }, { signals: 'x' }, { signals: { length: 1 } },
    { signals: [null] }, { signals: ['x'] }, { signals: [{ user_id: 1 }] }]
  for (const body of bodies) {
    const res = await call(send, { authorization: AUTH, body })
    assert.equal(res.statusCode, 400, JSON.stringify(body))
  }
  assert.equal(sends.length, 0)
})

test('send: user_id 無しで broadcast: true が無ければ400・送信0回(混在でも1件も送らない)', async () => {
  const bad = [{ title: 't' }, { title: 't', user_id: '' }, { title: 't', broadcast: 'true' }, { title: 't', user_id: null, broadcast: false }]
  for (const signal of bad) {
    const res = await call(send, { authorization: AUTH, body: { signals: [ONE.signals[0], signal] } })
    assert.equal(res.statusCode, 400, JSON.stringify(signal))
  }
  assert.equal(sends.length, 0)
})

test('send: 空配列は200・送信0回', async () => {
  const res = await call(send, { authorization: AUTH, body: { signals: [] } })
  assert.equal(res.statusCode, 200)
  assert.equal(res.body.sent, 0)
  assert.equal(sends.length, 0)
})

test('send: user_id 指定は本人の購読だけに送る', async () => {
  const res = await call(send, { authorization: AUTH, body: ONE })
  assert.deepEqual(res.body, { ok: true, sent: 2, failed: 0, blocked: 0, expired: 0, skipped: 0 })
  assert.deepEqual(sends.map((s) => s.subscription.endpoint), [EP_A, EP_A2])
})

test('send: broadcast: true を明示したときだけ全購読に送る', async () => {
  const res = await call(send, { authorization: AUTH, body: { signals: [{ title: 't', broadcast: true }] } })
  assert.equal(res.body.sent, 3)
})

test('send: 410 は専用テーブルの該当行を削除する', async () => {
  sendError = Object.assign(new Error('gone'), { statusCode: 410 })
  const res = await call(send, { authorization: AUTH, body: { signals: [{ user_id: 'user-b' }] } })
  assert.equal(res.body.expired, 1)
  assert.equal(res.body.failed, 0)
  assert.deepEqual(db.map((r) => r.endpoint), [EP_A, EP_A2])
})

// ── send: 段階4a の強化分 ──────────────────────────
const ALLOWED = [
  'https://fcm.googleapis.com/fcm/send/abc',
  'https://FCM.GOOGLEAPIS.COM/fcm/send/abc',
  'https://updates.push.services.mozilla.com/wpush/v2/abc',
  'https://web.push.apple.com/QAbc',
  'https://db5p.notify.windows.com/w/?token=x',
  'https://xx.push.services.mozilla.com/x',
]
const DENIED = [
  'https://fcm.googleapis.com@evil.example/x',
  'https://fcm.googleapis.com.evil.example/x',
  'https://user:pw@fcm.googleapis.com/x',
  'https://fcm.googleapis.com:8443/x',
  'http://fcm.googleapis.com/x',
  'https://evil.example/fcm.googleapis.com/x',
  'https://evil.example\\@fcm.googleapis.com/x',
  'https://notfcm.googleapis.com/x',
  'https://evilpush.apple.com/x',
  'https://push.apple.com.evil.example/x',
  'https://127.0.0.1/x',
  'https://169.254.169.254/x',
  'https://2130706433/x',
  'https://[::1]/x',
  'ftp://fcm.googleapis.com/x',
  'fcm.googleapis.com/x',
  '', 'https://', null, undefined, 5, [ALLOWED[0]],
]
const DENIED_HTTP = DENIED.filter((u) => typeof u === 'string' && u.startsWith('http'))

test('hosts: 実在の形の endpoint は許可し、偽装・IP・http・ポート・ユーザー情報は拒否する', () => {
  for (const url of ALLOWED) assert.equal(isAllowedPushEndpoint(url), true, url)
  assert.ok(DENIED.length >= 7)
  for (const url of DENIED) assert.equal(isAllowedPushEndpoint(url), false, String(url))
})

test('send: 許可外ホストは送信0回・行は削除せず、blocked を件数で返し endpoint を含めない', async () => {
  db = DENIED_HTTP.map((u) => ({ endpoint: u, user_id: 'user-a', subscription: { endpoint: u, keys: {} } }))
  const before = db.length
  const res = await call(send, { authorization: AUTH, body: ONE })
  assert.equal(sends.length, 0)
  assert.equal(res.body.blocked, before)
  assert.equal(res.body.sent, 0)
  assert.equal(db.length, before)
  assert.equal(JSON.stringify(res.body).includes('evil'), false)
})

test('send: 行の endpoint が許可でも、実際の送信先 subscription.endpoint が許可外なら送らない', async () => {
  db = [{ endpoint: EP_A, user_id: 'user-a', subscription: { endpoint: 'https://evil.example/x', keys: {} } }, row(EP_A2, 'user-a')]
  const res = await call(send, { authorization: AUTH, body: ONE })
  assert.equal(res.body.blocked, 1)
  assert.equal(res.body.sent, 1)
  assert.deepEqual(sends.map((s) => s.subscription.endpoint), [EP_A2])
})

test('send: 許可外ホストの broadcast も送らない', async () => {
  db = [row('https://127.0.0.1/x', 'user-a'), row(EP_B, 'user-b')]
  const res = await call(send, { authorization: AUTH, body: { signals: [{ title: 't', broadcast: true }] } })
  assert.equal(res.body.blocked, 1)
  assert.equal(res.body.sent, 1)
})

test('send: 1件ごとに timeout 8秒・TTL 12時間を渡し、maxDuration は60秒', async () => {
  await call(send, { authorization: AUTH, body: ONE })
  assert.equal(sends.length, 2)
  for (const s of sends) assert.deepEqual(s.options, { timeout: 8000, TTL: 43200 })
  assert.equal(sendConfig.maxDuration, 60)
})

test('send: 並列は同時5件まで(件数が多くても超えない)で、全件を送る', async () => {
  db = Array.from({ length: 23 }, (_, i) => row(`https://fcm.googleapis.com/fcm/send/m${i}`, 'user-a'))
  let active = 0
  let maxActive = 0
  sendHook = async () => {
    active++
    maxActive = Math.max(maxActive, active)
    await new Promise((r) => setImmediate(r))
    active--
  }
  const res = await call(send, { authorization: AUTH, body: ONE })
  assert.equal(res.body.sent, 23)
  assert.equal(maxActive, 5)
})

test('send: 全体の締切(50秒)を過ぎたら残りは送らず skipped とし、ok:false を返す', async () => {
  db = Array.from({ length: 10 }, (_, i) => row(`https://fcm.googleapis.com/fcm/send/d${i}`, 'user-a'))
  mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-01T00:00:00Z') })
  try {
    let n = 0
    sendHook = async () => { if (++n === 1) mock.timers.tick(50000) }
    const res = await call(send, { authorization: AUTH, body: ONE })
    assert.equal(res.statusCode, 200)
    assert.equal(res.body.ok, false)
    assert.equal(res.body.sent, 1)
    assert.equal(res.body.skipped, 9)
  } finally {
    mock.timers.reset()
  }
  assert.equal(sends.length, 1)
  assert.equal(db.length, 10)
})

test('send: 49.999秒時点では送り切り、ok:true', async () => {
  db = Array.from({ length: 10 }, (_, i) => row(`https://fcm.googleapis.com/fcm/send/e${i}`, 'user-a'))
  mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-01T00:00:00Z') })
  try {
    let n = 0
    sendHook = async () => { if (++n === 1) mock.timers.tick(49999) }
    const res = await call(send, { authorization: AUTH, body: ONE })
    assert.equal(res.body.skipped, 0)
    assert.equal(res.body.sent, 10)
    assert.equal(res.body.ok, true)
  } finally {
    mock.timers.reset()
  }
})

test('send: 401/403/429/5xx/タイムアウト(ステータス無し)では購読行を削除しない', async () => {
  for (const statusCode of [401, 403, 429, 500, 503, undefined]) {
    db = [row(EP_A, 'user-a'), row(EP_A2, 'user-a'), row(EP_B, 'user-b')]
    sendError = Object.assign(new Error('x'), { statusCode })
    const res = await call(send, { authorization: AUTH, body: ONE })
    assert.equal(db.length, 3, String(statusCode))
    assert.equal(res.body.failed, 2, String(statusCode))
    assert.equal(res.body.expired, 0)
    assert.equal(res.body.ok, false)
  }
})

test('send: 404/410 の端末だけ該当行を削除し、他の行と他の端末への送信は続ける', async () => {
  for (const statusCode of [404, 410]) {
    db = [row(EP_A, 'user-a'), row(EP_A2, 'user-a'), row(EP_B, 'user-b')]
    sendHook = async (subscription) => {
      if (subscription.endpoint === EP_A) throw Object.assign(new Error('gone'), { statusCode })
    }
    const res = await call(send, { authorization: AUTH, body: ONE })
    assert.deepEqual(db.map((r) => r.endpoint), [EP_A2, EP_B])
    assert.deepEqual({ sent: res.body.sent, expired: res.body.expired, failed: res.body.failed }, { sent: 1, expired: 1, failed: 0 })
    assert.equal(res.body.ok, true)
    assert.equal(JSON.stringify(res.body).includes('https://'), false)
  }
})

test('send: user_id が50件を超えても50件ずつに分けて取得する', async () => {
  db = Array.from({ length: 120 }, (_, i) => row(`https://fcm.googleapis.com/fcm/send/u${i}`, `user-${i}`))
  const signals = db.map((r) => ({ user_id: r.user_id, title: 't' }))
  const res = await call(send, { authorization: AUTH, body: { signals } })
  assert.equal(res.body.sent, 120)
  assert.equal(clients[0].calls.length, 3)
})

test('send: 購読の取得エラーは500で、DBの文言を返さず送信0回', async () => {
  dbError = { code: '42P01', message: 'secret db detail' }
  const res = await call(send, { authorization: AUTH, body: ONE })
  assert.equal(res.statusCode, 500)
  assert.equal(JSON.stringify(res.body).includes('secret'), false)
  assert.equal(sends.length, 0)
})

test('test/subscribe: 許可外ホストの endpoint は400で、送信も保存もしない', async () => {
  const before = db.length
  for (const endpoint of DENIED_HTTP) {
    assert.equal((await call(testPush, { token: 'token-a', body: { endpoint } })).statusCode, 400, endpoint)
    assert.equal((await call(subscribe, { token: 'token-a', body: { subscription: { endpoint } } })).statusCode, 400, endpoint)
  }
  assert.equal(sends.length, 0)
  assert.equal(db.length, before)
})

test('test/subscribe: 許可ホストの形は受け付ける', async () => {
  for (const endpoint of ALLOWED) {
    assert.equal((await call(subscribe, { token: 'token-a', body: { subscription: { endpoint } } })).statusCode, 200, endpoint)
  }
})

test('認証: send/test/subscribe とも、認証なし・誤認証は401で何も起きない', async () => {
  for (const handler of [send, testPush, subscribe]) {
    for (const authorization of [undefined, 'Bearer wrong']) {
      assert.equal((await call(handler, { authorization, body: ONE })).statusCode, 401)
    }
  }
  assert.equal(sends.length, 0)
})

test('send: VAPID の例外は500で値を出さない', async () => {
  vapidError = true
  const res = await call(send, { authorization: AUTH, body: ONE })
  assert.equal(res.statusCode, 500)
  assert.equal((JSON.stringify(res.body) + logs.join()).includes(ENV.VAPID_PRIVATE_KEY), false)
  assert.equal(sends.length, 0)
})

// ── subscribe ────────────────────────────────────
test('subscribe: トークン無し・無効トークンは401で書込みなし', async () => {
  const body = { subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/new' } }
  for (const authorization of [undefined, '', 'Bearer ', 'token-a', 'Bearer wrong']) {
    const res = await call(subscribe, { authorization, body })
    assert.equal(res.statusCode, 401, String(authorization))
  }
  assert.equal((await call(subscribe, { body: {} })).statusCode, 401)
  assert.equal(db.length, 3)
})

test('subscribe: endpoint が無い・https でないものは400', async () => {
  for (const endpoint of [undefined, '', 'http://push.example.invalid/x', 'ftp://x', 'https://', 'x', 5]) {
    const res = await call(subscribe, { token: 'token-a', body: { subscription: { endpoint } } })
    assert.equal(res.statusCode, 400, String(endpoint))
  }
  assert.equal(db.length, 3)
})

test('subscribe: 利用者トークンで保存し、service_role を使わず、user_id は本文を信用しない', async () => {
  const endpoint = 'https://fcm.googleapis.com/fcm/send/new'
  const body = { user_id: 'user-b', subscription: { endpoint, user_id: 'user-b' } }
  const res = await call(subscribe, { token: 'token-a', body })
  assert.equal(res.statusCode, 200)
  assert.equal(db.find((r) => r.endpoint === endpoint).user_id, 'user-a')
  assert.equal(usedServiceRole(), false)
  assert.equal(clients.length, 1)
  assert.equal(clients[0].key, ENV.VITE_SUPABASE_ANON_KEY)
  assert.equal(clients[0].token, 'token-a')
})

test('subscribe: 同じ endpoint の再登録で行は増えない', async () => {
  for (let i = 0; i < 2; i++) {
    await call(subscribe, { token: 'token-a', body: { subscription: { endpoint: EP_A } } })
  }
  assert.equal(db.length, 3)
})

test('subscribe: 他人の行は書き換えられず、DBの文言を返さない', async () => {
  const res = await call(subscribe, { token: 'token-a', body: { subscription: { endpoint: EP_B } } })
  assert.equal(res.statusCode, 500)
  assert.deepEqual(res.body, { error: 'failed to save subscription' })
  assert.equal(db.find((r) => r.endpoint === EP_B).user_id, 'user-b')
  assert.equal(logs.join().includes('https://'), false)
})

// ── ログアウト(画面のボタン共通の処理) ─────────────
// フックが読み込む '../lib/supabase' だけを偽物に差し替えて、実物の関数を呼ぶ
const FAKE_SUPABASE = 'data:text/javascript,export const supabase = globalThis.__fakeBrowserSupabase'
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === '../lib/supabase' && context.parentURL?.endsWith('/usePushNotifications.js')) {
      return { url: FAKE_SUPABASE, shortCircuit: true }
    }
    return nextResolve(specifier, context)
  },
})
let steps
let deleteRow
globalThis.__fakeBrowserSupabase = {
  from(table) {
    assert.equal(table, TABLE)
    return { delete: () => ({ eq: (col, value) => deleteRow(col, value) }) }
  },
  auth: { signOut: async () => { steps.push('signOut'); return { error: null } } },
}
const { logoutWithPushRemoval } = await import('../src/hooks/usePushNotifications.js')

// navigator を差し替えて logoutWithPushRemoval を実行し、呼ばれた順を返す
async function runLogout({ supported = true, hasSub = true, getRegistration, unsubscribe } = {}) {
  steps = []
  const sub = {
    endpoint: EP_A,
    unsubscribe: unsubscribe ?? (async () => { steps.push('unsubscribe'); return true }),
  }
  const serviceWorker = {
    getRegistration: getRegistration
      ?? (async () => ({ pushManager: { getSubscription: async () => (hasSub ? sub : null) } })),
  }
  const original = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  Object.defineProperty(globalThis, 'navigator', {
    value: supported ? { serviceWorker } : {},
    configurable: true,
  })
  try {
    await logoutWithPushRemoval()
  } finally {
    Object.defineProperty(globalThis, 'navigator', original)
  }
  return steps
}

const deleteOk = async (col, value) => {
  steps.push(`delete ${col}=${value}`)
  return { error: null }
}

test('logout: この端末の行の削除と購読解除の後にログアウトする', async () => {
  deleteRow = deleteOk
  assert.deepEqual(await runLogout(), [`delete endpoint=${EP_A}`, 'unsubscribe', 'signOut'])
})

test('logout: 行の削除・購読解除・SW の取得が失敗してもログアウトする', async () => {
  const fail = async () => { throw new Error('failed') }
  deleteRow = async () => ({ error: { code: 'x' } })
  assert.equal((await runLogout()).at(-1), 'signOut')
  deleteRow = fail
  assert.equal((await runLogout()).at(-1), 'signOut')
  deleteRow = deleteOk
  assert.equal((await runLogout({ unsubscribe: fail })).at(-1), 'signOut')
  assert.deepEqual(await runLogout({ getRegistration: fail }), ['signOut'])
})

test('logout: 購読が無い・通知に非対応の端末はログアウトだけ行う', async () => {
  deleteRow = deleteOk
  assert.deepEqual(await runLogout({ hasSub: false }), ['signOut'])
  assert.deepEqual(await runLogout({ supported: false }), ['signOut'])
})

test('logout: 行の削除が応答しなくても約5秒で打ち切ってログアウトする', async () => {
  deleteRow = () => new Promise(() => {})
  mock.timers.enable({ apis: ['setTimeout'] })
  try {
    const done = runLogout()
    await new Promise((resolve) => setImmediate(resolve))
    mock.timers.tick(4999)
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(steps.includes('signOut'), false)
    mock.timers.tick(1)
    assert.equal((await done).at(-1), 'signOut')
  } finally {
    mock.timers.reset()
  }
})

test('logout: サイドバーと個人設定のログアウトボタンは同じ処理を呼ぶ', () => {
  const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8')
  for (const path of ['../src/components/Layout.jsx', '../src/pages/Settings.jsx']) {
    assert.match(
      read(path),
      /async function handleLogout\(\) \{[^}]*await logoutWithPushRemoval\(\)\s+navigate\('\/'\)/,
      path,
    )
  }
  assert.match(read('../src/pages/Settings.jsx'), /<LogoutSection \/>/)
})
