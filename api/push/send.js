// Push通知送信API(Vercel serverless function)。GitHub Actionsのバッチから
// CRON_SECRETのBearerトークンで呼ばれる。kabu-signalの/api/push/sendと同じ設計
// (2026-09-19、通知ロジック移行の一環)。
// 宛先は Kabu Note 専用テーブルのみ。全員宛て(user_id なし)は、要素ごとに
// broadcast: true を明示したときだけ送る(2026-12-01)。
// 2026-12 強化: 送信先ホストの許可リスト・1件8秒のタイムアウト・TTL12時間・同時5件・
// 全体50秒の締切。404/410 のときだけ購読行を削除する(段階4a)。
import { createClient } from '@supabase/supabase-js'
import webpush from 'web-push'

import { isAllowedPushEndpoint } from '../_lib/push-hosts.js'

const TABLE = 'kabu_note_push_subscriptions'
const SEND_TIMEOUT_MS = 8000 // 1件の無応答が他を止めないための上限
const TTL_SECONDS = 43200 // 12時間。圏外だった端末に翌日以降の古い通知を出さない
const CONCURRENCY = 5
const DEADLINE_MS = 50000 // これを過ぎたら残りは送らず skipped として数える
const FETCH_CHUNK = 50 // user_id の in() を分割する件数(URL長対策)

// 8秒の個別タイムアウト + 50秒の締切が、関数の実行時間上限に収まるようにする
export const config = { maxDuration: 60 }

function initVapid() {
  const subject = process.env.VAPID_SUBJECT
  const pubKey = process.env.VITE_VAPID_PUBLIC_KEY
  const privKey = process.env.VAPID_PRIVATE_KEY
  if (!subject || !pubKey || !privKey) return false
  try {
    webpush.setVapidDetails(subject, pubKey, privKey)
    return true
  } catch {
    // 例外の文言には設定値が含まれ得るため、ログにも応答にも出さない
    return false
  }
}

function checkAuth(req) {
  const secret = process.env.CRON_SECRET
  // 未設定・空のときは常に拒否する
  if (!secret || !secret.trim()) return false
  return (req.headers.authorization || '') === `Bearer ${secret}`
}

// 入力に問題があれば理由を返す。1件でも不正なら1件も送らない。
function validateSignals(signals) {
  if (!Array.isArray(signals)) return 'signals must be an array'
  for (const s of signals) {
    if (!s || typeof s !== 'object' || Array.isArray(s)) return 'invalid signal'
    if (s.user_id) {
      if (typeof s.user_id !== 'string') return 'invalid user_id'
    } else if (s.broadcast !== true) {
      return 'user_id or broadcast: true required'
    }
  }
  return null
}

export default async function handler(req, res) {
  if (req.method !== 'POST') {
    res.status(405).json({ error: 'method not allowed' })
    return
  }

  if (!checkAuth(req)) {
    res.status(401).json({ error: 'Unauthorized' })
    return
  }

  const { signals } = req.body || {}
  const invalid = validateSignals(signals)
  if (invalid) {
    res.status(400).json({ error: invalid })
    return
  }
  if (signals.length === 0) {
    res.status(200).json({ ok: true, sent: 0, message: 'no signals' })
    return
  }

  if (!initVapid()) {
    console.error('push send failed: invalid VAPID configuration')
    res.status(500).json({ error: 'push configuration error' })
    return
  }

  const startedAt = Date.now()
  const supabase = createClient(
    process.env.VITE_SUPABASE_URL,
    process.env.SUPABASE_SERVICE_ROLE_KEY,
    { auth: { persistSession: false } }
  )

  const targetUserIds = [...new Set(signals.filter((s) => s.user_id).map((s) => s.user_id))]
  const needsBroadcast = signals.some((s) => !s.user_id)

  const subsByUser = new Map()
  for (let i = 0; i < targetUserIds.length; i += FETCH_CHUNK) {
    const { data, error } = await supabase
      .from(TABLE)
      .select('endpoint, subscription, user_id')
      .in('user_id', targetUserIds.slice(i, i + FETCH_CHUNK))
    if (error) {
      res.status(500).json({ error: 'failed to fetch subscriptions' })
      return
    }
    for (const row of data ?? []) {
      if (!row.user_id) continue
      const list = subsByUser.get(row.user_id) ?? []
      list.push(row)
      subsByUser.set(row.user_id, list)
    }
  }

  let broadcastSubs = []
  if (needsBroadcast) {
    const { data, error } = await supabase
      .from(TABLE)
      .select('endpoint, subscription')
    if (error) {
      res.status(500).json({ error: 'failed to fetch subscriptions' })
      return
    }
    broadcastSubs = data ?? []
  }

  // 送信の単位(通知 × 端末)を並べ、同時 CONCURRENCY 件で処理する
  const tasks = []
  for (const notif of signals) {
    const payload = JSON.stringify({
      title: notif.title,
      body: notif.body,
      tag: notif.tag,
      url: notif.url,
      data: notif.data,
      icon: '/icon-192.png',
    })
    const targets = notif.user_id ? (subsByUser.get(notif.user_id) ?? []) : broadcastSubs
    for (const sub of targets) tasks.push({ payload, sub })
  }

  // sent: 送れた件数 / failed: 送れなかった件数(期限切れを除く) / blocked: 許可外ホストで送らなかった件数
  // expired: 404/410 で行を削除した件数 / skipped: 締切に間に合わず送らなかった件数
  const results = { sent: 0, failed: 0, blocked: 0, expired: 0, skipped: 0 }
  let next = 0

  async function worker() {
    while (next < tasks.length) {
      const { payload, sub } = tasks[next++]
      // 実際の送信先は subscription.endpoint。行の endpoint 列だけでなく、こちらも検査する
      if (!isAllowedPushEndpoint(sub.subscription?.endpoint) || !isAllowedPushEndpoint(sub.endpoint)) {
        results.blocked++
        continue
      }
      if (Date.now() - startedAt >= DEADLINE_MS) {
        results.skipped++
        continue
      }
      try {
        await webpush.sendNotification(sub.subscription, payload, { timeout: SEND_TIMEOUT_MS, TTL: TTL_SECONDS })
        results.sent++
      } catch (err) {
        // 404/410 のときだけ購読を削除する。401/403(自分の VAPID 設定の誤りなど)・
        // タイムアウト・5xx では削除しない
        if (err?.statusCode === 410 || err?.statusCode === 404) {
          results.expired++
          try {
            await supabase.from(TABLE).delete().eq('endpoint', sub.endpoint)
          } catch {
            // 削除の失敗は次回の送信で再度 404/410 になるため、ここでは握りつぶさず件数だけ残す
            console.error('push send: failed to delete expired subscription')
          }
        } else {
          results.failed++
        }
      }
    }
  }
  await Promise.all(Array.from({ length: CONCURRENCY }, worker))

  res.status(200).json({ ok: results.failed === 0 && results.skipped === 0, ...results })
}
