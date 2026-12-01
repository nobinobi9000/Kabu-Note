// テスト通知API(Vercel serverless function)。ログイン中の本人が指定した端末(endpoint)
// 1件だけに、固定の文面を送る。CRON_SECRETもservice_roleも使わず、利用者本人の
// トークンで読むためRLSが適用される。リクエストの文面・user_idは受け取らない。
import { createClient } from '@supabase/supabase-js'
import webpush from 'web-push'

const TABLE = 'kabu_note_push_subscriptions'
const DELAY_MS = 15000
const SEND_TIMEOUT_MS = 10000

// delayed: true の待ち時間を含められるよう、実行時間の上限を指定する
export const config = { maxDuration: 30 }

function isHttpsEndpoint(value) {
  if (typeof value !== 'string' || !value.startsWith('https://')) return false
  try {
    return new URL(value).protocol === 'https:'
  } catch {
    return false
  }
}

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

function buildPayload() {
  const jst = new Date(Date.now() + 9 * 60 * 60 * 1000).toISOString().slice(11, 19)
  return JSON.stringify({
    title: 'Kabu Note テスト通知',
    body: `通知の受信確認です（送信 ${jst} JST）`,
    tag: 'kabu-note-test',
    url: '/watchlist',
    icon: '/icon-192.png',
  })
}

export default async function handler(req, res) {
  if (req.method !== 'POST') {
    res.status(405).json({ error: 'method not allowed' })
    return
  }

  const authHeader = req.headers.authorization || ''
  const token = authHeader.startsWith('Bearer ') ? authHeader.slice(7).trim() : ''
  if (!token) {
    res.status(401).json({ error: 'unauthorized' })
    return
  }

  const supabase = createClient(
    process.env.VITE_SUPABASE_URL,
    process.env.VITE_SUPABASE_ANON_KEY,
    {
      global: { headers: { Authorization: `Bearer ${token}` } },
      auth: { persistSession: false, autoRefreshToken: false },
    }
  )
  const { data: { user }, error: authError } = await supabase.auth.getUser(token)
  if (authError || !user) {
    res.status(401).json({ error: 'unauthorized' })
    return
  }

  const { endpoint, delayed } = req.body || {}
  if (!isHttpsEndpoint(endpoint)) {
    res.status(400).json({ error: 'invalid endpoint' })
    return
  }

  const { data: row, error } = await supabase
    .from(TABLE)
    .select('endpoint, subscription')
    .eq('user_id', user.id)
    .eq('endpoint', endpoint)
    .maybeSingle()
  if (error) {
    console.error('push test failed: select', error.code)
    res.status(500).json({ error: 'failed to fetch subscription' })
    return
  }
  // 保存内容の送り先が行のendpointと違うものは、本人の購読として扱わない
  if (!row || row.subscription?.endpoint !== endpoint) {
    res.status(404).json({ error: 'subscription not found' })
    return
  }

  if (!initVapid()) {
    console.error('push test failed: invalid VAPID configuration')
    res.status(500).json({ error: 'push configuration error' })
    return
  }

  // アプリを閉じる時間をとる
  if (delayed === true) {
    await new Promise((resolve) => setTimeout(resolve, DELAY_MS))
  }

  try {
    await webpush.sendNotification(row.subscription, buildPayload(), { timeout: SEND_TIMEOUT_MS })
  } catch (err) {
    // err には endpoint が含まれるため、ステータスコードだけを扱う
    const statusCode = err?.statusCode ?? null
    console.error('push test failed: send', statusCode)
    if (statusCode === 410 || statusCode === 404) {
      await supabase.from(TABLE).delete().eq('user_id', user.id).eq('endpoint', endpoint)
    }
    res.status(502).json({ ok: false, statusCode })
    return
  }

  res.status(200).json({ ok: true, sent: 1 })
}
