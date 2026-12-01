import { useState, useEffect, useCallback } from 'react'
import { supabase } from '../lib/supabase'

const TABLE = 'kabu_note_push_subscriptions'
const READY_TIMEOUT_MS = 10000
const REMOVE_TIMEOUT_MS = 5000

// Push API の applicationServerKey は仕様上 BufferSource(Uint8Array)を要求する。
// 文字列のままだとSafari/WebKit(iOSのPWA含む)でsubscribe()がエラーも出さずに
// 失敗することがある(kabu-signalで2026-09-10に判明した不具合と同じ対策)。
function urlBase64ToUint8Array(base64String) {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4)
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/')
  const rawData = atob(base64)
  const outputArray = new Uint8Array(new ArrayBuffer(rawData.length))
  for (let i = 0; i < rawData.length; i++) {
    outputArray[i] = rawData.charCodeAt(i)
  }
  return outputArray
}

// Service Worker の登録に失敗すると serviceWorker.ready は解決しないため、時間で打ち切る
function withTimeout(promise, ms) {
  let timer
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('timeout')), ms)
  })
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer))
}

// iOSはホーム画面に追加したアプリからしかPush通知を使えない(iPadOSはMacとして名乗る)
function isIosNotInstalled() {
  const isIos = /iPhone|iPad|iPod/.test(navigator.userAgent)
    || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
  if (!isIos) return false
  const standalone = navigator.standalone === true
    || window.matchMedia('(display-mode: standalone)').matches
  return !standalone
}

// このブラウザの購読がサーバーに本人の行として保存されているか。
// RLSにより本人の行だけが見える。確認できないときは null。
async function hasServerRow(sub) {
  const { data, error } = await supabase
    .from(TABLE)
    .select('endpoint')
    .eq('endpoint', sub.endpoint)
    .maybeSingle()
  if (error) return null
  return !!data
}

async function getAccessToken() {
  const { data: { session } } = await supabase.auth.getSession()
  return session?.access_token
}

async function postWithAuth(path, body) {
  return fetch(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${await getAccessToken()}`,
    },
    body: JSON.stringify(body),
  })
}

async function getCurrentSubscription() {
  if (!('serviceWorker' in navigator)) return null
  const reg = await navigator.serviceWorker.getRegistration()
  return (await reg?.pushManager?.getSubscription()) ?? null
}

// この端末の購読を解除する(ブラウザ側とサーバーの行の両方)。ログアウト時にも使う。
// 例外は投げず、すべて解除できたら true。時間内に終わらなければ false。
export async function removePushSubscription() {
  try {
    return await withTimeout((async () => {
      const sub = await getCurrentSubscription()
      if (!sub) return true
      // 片方が失敗しても、もう片方は実行する
      const [removed, unsubscribed] = await Promise.allSettled([
        supabase.from(TABLE).delete().eq('endpoint', sub.endpoint),
        sub.unsubscribe(),
      ])
      return removed.status === 'fulfilled' && !removed.value.error
        && unsubscribed.status === 'fulfilled' && unsubscribed.value !== false
    })(), REMOVE_TIMEOUT_MS)
  } catch (e) {
    console.error('removePushSubscription failed:', e?.message)
    return false
  }
}

// 画面のログアウトボタン共通の処理。この端末に前の利用者の通知が届き続けないよう、
// ログアウト前に購読を解除する(失敗・時間切れでもログアウトは続ける)。
export async function logoutWithPushRemoval() {
  await removePushSubscription()
  await supabase.auth.signOut()
}

export function usePushNotifications() {
  const [pushEnabled, setPushEnabled] = useState(false)
  const [checking, setChecking] = useState(true)
  const [needsInstall] = useState(isIosNotInstalled)

  useEffect(() => {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(console.error)
    }
    if ('serviceWorker' in navigator && 'PushManager' in window) {
      // ブラウザの購読とサーバーの行の両方がそろっているときだけ「通知中」
      withTimeout(navigator.serviceWorker.ready, READY_TIMEOUT_MS)
        .then(reg => reg.pushManager.getSubscription())
        .then(async sub => setPushEnabled(!!sub && (await hasServerRow(sub)) === true))
        .catch(() => setPushEnabled(false))
        .finally(() => setChecking(false))
    } else {
      setChecking(false)
    }
  }, [])

  const enablePush = useCallback(async () => {
    if (!('Notification' in window) || !('serviceWorker' in navigator) || !('PushManager' in window)) {
      alert('このブラウザは通知に対応していません')
      return
    }
    try {
      const perm = await Notification.requestPermission()
      if (perm !== 'granted') {
        alert('通知が許可されませんでした。iOSの場合は設定アプリ→Kabu Note→通知から許可してください。')
        return
      }

      const reg = await withTimeout(navigator.serviceWorker.ready, READY_TIMEOUT_MS)
      const vapidKey = import.meta.env.VITE_VAPID_PUBLIC_KEY
      const subscribe = () => reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidKey),
      })

      let sub = await reg.pushManager.getSubscription()
      const reused = !!sub
      if (!sub) sub = await subscribe()

      let res = await postWithAuth('/api/push/subscribe', { subscription: sub })
      // 前の利用者の購読がこの端末に残っていると、RLSにより上書きできず保存に失敗する。
      // 本人の行が無いと確認できた場合に限り、購読を作り直して1回だけ再試行する。
      if (res.status === 500 && reused && (await hasServerRow(sub)) === false) {
        await sub.unsubscribe()
        sub = await subscribe()
        res = await postWithAuth('/api/push/subscribe', { subscription: sub })
      }
      if (!res.ok) {
        throw new Error(`購読の保存に失敗しました(status ${res.status})`)
      }

      setPushEnabled(true)
    } catch (e) {
      console.error('enablePush failed:', e)
      alert('通知の有効化に失敗しました。時間をおいて再度お試しください。')
      setPushEnabled(false)
    }
  }, [])

  const disablePush = useCallback(async () => {
    const removed = await removePushSubscription()
    if (!removed) {
      alert('通知の解除を完了できませんでした。時間をおいて再度お試しください。')
    }
    try {
      const sub = await getCurrentSubscription()
      setPushEnabled(!!sub && (await hasServerRow(sub)) === true)
    } catch {
      setPushEnabled(false)
    }
  }, [])

  // この端末あてのテスト通知を依頼する。戻り値は画面に出す結果 { ok, message }
  const sendTest = useCallback(async (delayed) => {
    try {
      const sub = await getCurrentSubscription()
      const res = sub
        ? await postWithAuth('/api/push/test', { endpoint: sub.endpoint, delayed })
        : null
      if (!res || res.status === 404) {
        setPushEnabled(false)
        return { ok: false, message: 'この端末の通知設定が見つかりません。「通知ON」をもう一度押してください。' }
      }
      const json = await res.json().catch(() => ({}))
      if (res.ok && json.ok) {
        return { ok: true, message: 'テスト通知を送信しました。' }
      }
      return { ok: false, message: `テスト通知の送信に失敗しました(status ${json.statusCode ?? res.status})` }
    } catch (e) {
      console.error('sendTest failed:', e?.message)
      return { ok: false, message: '送信結果を確認できませんでした。通知が届くか確認してください。' }
    }
  }, [])

  return { pushEnabled, checking, needsInstall, enablePush, disablePush, sendTest }
}
