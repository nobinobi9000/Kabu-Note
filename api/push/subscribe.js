// Push購読をSupabaseに保存するAPI(Vercel serverless function)。
// Kabu-NoteはVite製のSPAでサーバーセッションを持たないため、クライアントが
// 自身のSupabaseアクセストークンをAuthorizationヘッダーで渡し、ここで検証する
// (kabu-signalのNext.js版はCookieベースのセッションを使うが、ここでは使えないため
// この方式にした。2026-09-19、kabu-signalからの通知ロジック移行の一環)。
// 保存先は Kabu Note 専用テーブル。利用者本人のトークンで書き込むためRLSが適用され、
// 他人の行は書き換えられない(2026-12-01)。
import { createClient } from '@supabase/supabase-js'

const TABLE = 'kabu_note_push_subscriptions'

function isHttpsEndpoint(value) {
  if (typeof value !== 'string' || !value.startsWith('https://')) return false
  try {
    return new URL(value).protocol === 'https:'
  } catch {
    return false
  }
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

  const { subscription } = req.body || {}
  if (!subscription?.endpoint) {
    res.status(400).json({ error: 'subscription required' })
    return
  }
  if (!isHttpsEndpoint(subscription.endpoint)) {
    res.status(400).json({ error: 'invalid endpoint' })
    return
  }

  const { error } = await supabase.from(TABLE).upsert(
    {
      user_id: user.id,
      endpoint: subscription.endpoint,
      subscription,
    },
    { onConflict: 'endpoint' }
  )

  if (error) {
    // DBのエラー文言は返さない。ログにはエラーコードだけを残す(endpoint・user_idは出さない)。
    console.error('push subscribe failed:', error.code)
    res.status(500).json({ error: 'failed to save subscription' })
    return
  }

  res.status(200).json({ ok: true })
}
