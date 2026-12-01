// Push通知送信API(Vercel serverless function)。GitHub Actionsのバッチから
// CRON_SECRETのBearerトークンで呼ばれる。kabu-signalの/api/push/sendと同じ設計
// (2026-09-19、通知ロジック移行の一環)。
// 宛先は Kabu Note 専用テーブルのみ。全員宛て(user_id なし)は、要素ごとに
// broadcast: true を明示したときだけ送る(2026-12-01)。
import { createClient } from '@supabase/supabase-js'
import webpush from 'web-push'

const TABLE = 'kabu_note_push_subscriptions'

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

  const supabase = createClient(
    process.env.VITE_SUPABASE_URL,
    process.env.SUPABASE_SERVICE_ROLE_KEY,
    { auth: { persistSession: false } }
  )

  const targetUserIds = [...new Set(signals.filter((s) => s.user_id).map((s) => s.user_id))]
  const needsBroadcast = signals.some((s) => !s.user_id)

  const subsByUser = new Map()
  if (targetUserIds.length > 0) {
    const { data, error } = await supabase
      .from(TABLE)
      .select('endpoint, subscription, user_id')
      .in('user_id', targetUserIds)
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

  const results = { sent: 0, failed: 0 }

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

    for (const sub of targets) {
      try {
        await webpush.sendNotification(sub.subscription, payload)
        results.sent++
      } catch (err) {
        if (err?.statusCode === 410 || err?.statusCode === 404) {
          await supabase.from(TABLE).delete().eq('endpoint', sub.endpoint)
        }
        results.failed++
      }
    }
  }

  res.status(200).json({ ok: true, ...results })
}
