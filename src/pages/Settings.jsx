import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../hooks/useAuth'
import { usePushNotifications, logoutWithPushRemoval } from '../hooks/usePushNotifications'
import { useBrokers } from '../hooks/useBrokers'
import { supabase } from '../lib/supabase'

function Section({ title, children }) {
  return (
    <div className="bg-white dark:bg-dark-card border border-slate-200 dark:border-dark-border rounded-xl p-6">
      <h3 className="text-sm font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wide mb-4">
        {title}
      </h3>
      {children}
    </div>
  )
}

function Alert({ type, message }) {
  if (!message) return null
  const styles = type === 'success'
    ? 'bg-emerald-50 dark:bg-emerald-950 text-emerald-600 dark:text-emerald-400'
    : 'bg-red-50 dark:bg-red-950 text-red-500'
  return (
    <p className={`text-sm rounded-lg px-3 py-2 ${styles}`}>{message}</p>
  )
}

const INPUT = 'w-full px-3 py-2 rounded-lg border border-slate-200 dark:border-dark-border bg-white dark:bg-dark-bg text-sm focus:outline-none focus:ring-2 focus:ring-accent disabled:opacity-50 disabled:cursor-not-allowed'
const BTN   = 'px-4 py-2 bg-accent text-dark-bg text-sm font-semibold rounded-lg hover:opacity-90 disabled:opacity-50 transition'

// ── メールアドレス変更 ────────────────────────────
function EmailSection({ currentEmail }) {
  const [newEmail, setNewEmail]   = useState('')
  const [loading, setLoading]     = useState(false)
  const [success, setSuccess]     = useState('')
  const [error, setError]         = useState('')

  async function handleSubmit(e) {
    e.preventDefault()
    setSuccess(''); setError('')
    if (newEmail === currentEmail) {
      setError('現在と同じメールアドレスです')
      return
    }
    setLoading(true)
    const { error } = await supabase.auth.updateUser({ email: newEmail })
    if (error) {
      setError(error.message)
    } else {
      setSuccess(`${newEmail} に確認メールを送信しました。メール内のリンクをクリックして変更を完了してください。`)
      setNewEmail('')
    }
    setLoading(false)
  }

  return (
    <Section title="メールアドレス">
      <form onSubmit={handleSubmit} className="space-y-3">
        <div>
          <label className="block text-xs text-slate-400 mb-1">現在のメールアドレス</label>
          <input type="email" value={currentEmail} disabled className={INPUT} />
        </div>
        <div>
          <label className="block text-xs font-medium mb-1">新しいメールアドレス</label>
          <input
            type="email" required
            placeholder="新しいメールアドレスを入力"
            value={newEmail} onChange={e => setNewEmail(e.target.value)}
            className={INPUT}
          />
        </div>
        <Alert type="success" message={success} />
        <Alert type="error"   message={error} />
        <div className="flex justify-end pt-1">
          <button type="submit" disabled={loading || !newEmail} className={BTN}>
            {loading ? '送信中...' : '確認メールを送信'}
          </button>
        </div>
      </form>
    </Section>
  )
}

// ── パスワード変更 ────────────────────────────────
function PasswordSection() {
  const [newPassword,     setNewPassword]     = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [loading, setLoading]                 = useState(false)
  const [success, setSuccess]                 = useState('')
  const [error, setError]                     = useState('')

  async function handleSubmit(e) {
    e.preventDefault()
    setSuccess(''); setError('')
    if (newPassword.length < 6) {
      setError('パスワードは6文字以上で入力してください')
      return
    }
    if (newPassword !== confirmPassword) {
      setError('パスワードが一致しません')
      return
    }
    setLoading(true)
    const { error } = await supabase.auth.updateUser({ password: newPassword })
    if (error) {
      setError(error.message)
    } else {
      setSuccess('パスワードを変更しました')
      setNewPassword('')
      setConfirmPassword('')
    }
    setLoading(false)
  }

  return (
    <Section title="パスワード">
      <form onSubmit={handleSubmit} className="space-y-3">
        <div>
          <label className="block text-xs font-medium mb-1">新しいパスワード（6文字以上）</label>
          <input
            type="password" required minLength={6}
            placeholder="新しいパスワード"
            value={newPassword} onChange={e => setNewPassword(e.target.value)}
            className={INPUT}
          />
        </div>
        <div>
          <label className="block text-xs font-medium mb-1">新しいパスワード（確認）</label>
          <input
            type="password" required minLength={6}
            placeholder="もう一度入力"
            value={confirmPassword} onChange={e => setConfirmPassword(e.target.value)}
            className={INPUT}
          />
        </div>
        <Alert type="success" message={success} />
        <Alert type="error"   message={error} />
        <div className="flex justify-end pt-1">
          <button type="submit" disabled={loading || !newPassword || !confirmPassword} className={BTN}>
            {loading ? '変更中...' : 'パスワードを変更'}
          </button>
        </div>
      </form>
    </Section>
  )
}

// ── アプリ更新 ───────────────────────────────────
function AppUpdateSection() {
  const [state, setState] = useState('idle') // idle | updating | done

  async function handleUpdate() {
    setState('updating')
    try {
      if ('caches' in window) {
        const keys = await caches.keys()
        await Promise.all(keys.map(k => caches.delete(k)))
      }
      if ('serviceWorker' in navigator) {
        const regs = await navigator.serviceWorker.getRegistrations()
        await Promise.all(regs.map(r => r.update()))
      }
    } catch {}
    setState('done')
    setTimeout(() => window.location.reload(), 600)
  }

  return (
    <Section title="アプリ">
      <div className="flex items-center justify-between">
        <div>
          <p className="text-sm font-medium">最新版に更新</p>
          <p className="text-xs text-slate-400 mt-0.5">
            キャッシュをクリアして最新のバージョンを読み込みます
          </p>
        </div>
        <button
          onClick={handleUpdate}
          disabled={state !== 'idle'}
          className="px-4 py-2 border border-accent text-accent text-sm rounded-lg hover:bg-accent/10 transition disabled:opacity-50"
        >
          {state === 'idle'     && 'アプリを更新'}
          {state === 'updating' && '更新中...'}
          {state === 'done'     && '再起動中...'}
        </button>
      </div>
    </Section>
  )
}

// ── Push通知（kabu-signalから移行、2026-09-19） ────────
function NotificationSection() {
  const { pushEnabled, checking, needsInstall, enablePush, disablePush, sendTest } = usePushNotifications()
  const [busy, setBusy]     = useState('') // '' | enable | disable | test | testDelayed
  const [result, setResult] = useState(null) // テスト送信の結果 { ok, message }

  async function run(name, action) {
    setBusy(name)
    setResult(null)
    try {
      await action()
    } finally {
      setBusy('')
    }
  }

  const handleTest = (delayed) => run(delayed ? 'testDelayed' : 'test', async () => {
    setResult(await sendTest(delayed))
  })

  const SUB_BTN = 'px-4 py-2 border border-slate-200 dark:border-dark-border text-sm rounded-lg hover:bg-slate-50 dark:hover:bg-dark-bg transition disabled:opacity-50'

  return (
    <Section title="通知">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium">Push通知</p>
          <p className="text-xs text-slate-400 mt-0.5">
            この端末への通知を設定します。保有銘柄の通知は、Kabu Note からはまだ配信していません。
          </p>
        </div>
        <button
          onClick={() => run('enable', enablePush)}
          disabled={checking || needsInstall || busy !== ''}
          className={`flex-shrink-0 ${
            pushEnabled
              ? 'px-4 py-2 border border-emerald-500 text-emerald-500 text-sm rounded-lg disabled:opacity-50 transition'
              : `${BTN}`
          }`}
        >
          {checking ? '確認中...' : pushEnabled ? '🔔 通知中' : '🔔 通知ON'}
        </button>
      </div>
      {needsInstall && (
        <p className="text-xs text-slate-500 dark:text-slate-400 mt-3">
          iPhone・iPadでは、Safariの共有ボタン →「ホーム画面に追加」で追加したアイコンから開くと、通知を設定できます。
        </p>
      )}
      {pushEnabled && (
        <div className="flex flex-wrap justify-end gap-2 mt-4">
          <button onClick={() => handleTest(false)} disabled={busy !== ''} className={SUB_BTN}>
            {busy === 'test' ? '送信中...' : 'テスト通知を送る'}
          </button>
          <button onClick={() => handleTest(true)} disabled={busy !== ''} className={SUB_BTN}>
            {busy === 'testDelayed' ? '15秒後に送信します...' : 'テスト通知（15秒後）'}
          </button>
          <button onClick={() => run('disable', disablePush)} disabled={busy !== ''} className={SUB_BTN}>
            {busy === 'disable' ? '解除中...' : '通知をOFF'}
          </button>
        </div>
      )}
      {result && (
        <div className="mt-3">
          <Alert type={result.ok ? 'success' : 'error'} message={result.message} />
        </div>
      )}
    </Section>
  )
}

// ── 証券会社の並び順・非表示（自分のアカウントのみに反映、2026-09-23） ──
function BrokerOrderSection() {
  const { allBrokers, hiddenIds, loading, saveOrder, toggleHidden } = useBrokers()

  function move(index, dir) {
    const target = index + dir
    if (target < 0 || target >= allBrokers.length) return
    const next = [...allBrokers]
    ;[next[index], next[target]] = [next[target], next[index]]
    saveOrder(next.map(b => b.id))
  }

  return (
    <Section title="証券会社の表示設定">
      <p className="text-xs text-slate-400 mb-3">
        銘柄追加・証券会社での絞り込みに出てくる一覧の順番と、口座を持っていない証券会社の非表示を設定できます（自分のアカウントのみに反映されます）
      </p>
      {loading ? (
        <p className="text-xs text-slate-400">読み込み中...</p>
      ) : (
        <div className="space-y-1 max-h-80 overflow-y-auto pr-1">
          {allBrokers.map((b, i) => {
            const isHidden = hiddenIds.has(b.id)
            return (
              <div
                key={b.id}
                className={`flex items-center justify-between gap-2 px-3 py-2 rounded-lg text-sm ${
                  isHidden ? 'bg-slate-50/50 dark:bg-dark-bg/50 text-slate-400' : 'bg-slate-50 dark:bg-dark-bg'
                }`}
              >
                <span className={isHidden ? 'line-through' : ''}>{b.name}</span>
                <div className="flex gap-1 flex-shrink-0">
                  <button
                    onClick={() => toggleHidden(b.id)}
                    title={isHidden ? '表示する' : '非表示にする（口座を持っていない証券会社など）'}
                    className={`w-7 h-7 flex items-center justify-center rounded border text-xs transition ${
                      isHidden
                        ? 'border-slate-200 dark:border-dark-border text-slate-400 hover:bg-slate-100 dark:hover:bg-dark-border'
                        : 'border-slate-200 dark:border-dark-border text-slate-500 hover:bg-slate-100 dark:hover:bg-dark-border'
                    }`}
                  >
                    {isHidden ? '🙈' : '👁️'}
                  </button>
                  <button
                    onClick={() => move(i, -1)}
                    disabled={i === 0}
                    className="w-7 h-7 flex items-center justify-center rounded border border-slate-200 dark:border-dark-border text-slate-500 disabled:opacity-30 hover:bg-slate-100 dark:hover:bg-dark-border transition"
                  >
                    ↑
                  </button>
                  <button
                    onClick={() => move(i, 1)}
                    disabled={i === allBrokers.length - 1}
                    className="w-7 h-7 flex items-center justify-center rounded border border-slate-200 dark:border-dark-border text-slate-500 disabled:opacity-30 hover:bg-slate-100 dark:hover:bg-dark-border transition"
                  >
                    ↓
                  </button>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </Section>
  )
}

// ── ログアウト ───────────────────────────────────
// サイドバー(Layout.jsx)のログアウトは、スマホ幅では非表示になり、横向きの低い画面では
// 下端が隠れる。そのため「md以上かつ高さ600px以上」のときだけ、この欄を隠す。
function LogoutSection() {
  const navigate              = useNavigate()
  const [loading, setLoading] = useState(false)

  async function handleLogout() {
    setLoading(true)
    await logoutWithPushRemoval()
    navigate('/')
  }

  return (
    <div className="md:[@media(min-height:600px)]:hidden">
      <Section title="ログアウト">
        <div className="flex items-center justify-between gap-3">
          <p className="text-xs text-slate-400">この端末の通知設定を解除してログアウトします</p>
          <button
            onClick={handleLogout}
            disabled={loading}
            className="flex-shrink-0 px-4 py-2 border border-slate-200 dark:border-dark-border text-sm rounded-lg hover:bg-slate-50 dark:hover:bg-dark-bg transition disabled:opacity-50"
          >
            {loading ? 'ログアウト中...' : '🚪 ログアウト'}
          </button>
        </div>
      </Section>
    </div>
  )
}

// ── アカウント削除 ────────────────────────────────
function DangerSection() {
  const navigate                  = useNavigate()
  const [confirm, setConfirm]     = useState(false)
  const [loading, setLoading]     = useState(false)
  const [error, setError]         = useState('')

  async function handleDelete() {
    setLoading(true)
    setError('')
    try {
      const { data: { session } } = await supabase.auth.getSession()
      const res = await fetch(
        `${import.meta.env.VITE_SUPABASE_URL}/functions/v1/delete-account`,
        {
          method: 'POST',
          headers: {
            'Authorization': `Bearer ${session.access_token}`,
            'Content-Type': 'application/json',
          },
        }
      )
      const json = await res.json()
      if (!res.ok) {
        setError(json.error ?? '削除に失敗しました')
        setLoading(false)
        return
      }
      await supabase.auth.signOut()
      navigate('/')
    } catch (e) {
      setError('通信エラーが発生しました')
      setLoading(false)
    }
  }

  return (
    <Section title="危険な操作">
      {!confirm ? (
        <div className="flex items-center justify-between">
          <div>
            <p className="text-sm font-medium">アカウントを削除</p>
            <p className="text-xs text-slate-400 mt-0.5">すべての保有銘柄・履歴データが削除されます</p>
          </div>
          <button
            onClick={() => setConfirm(true)}
            className="px-4 py-2 border border-red-300 dark:border-red-800 text-red-500 text-sm rounded-lg hover:bg-red-50 dark:hover:bg-red-950 transition"
          >
            アカウントを削除
          </button>
        </div>
      ) : (
        <div className="space-y-3">
          <p className="text-sm text-red-500 font-medium">本当に削除しますか？この操作は取り消せません。</p>
          <Alert type="error" message={error} />
          <div className="flex gap-2 justify-end">
            <button
              onClick={() => { setConfirm(false); setError('') }}
              disabled={loading}
              className="px-4 py-2 border border-slate-200 dark:border-dark-border text-sm rounded-lg hover:bg-slate-50 dark:hover:bg-dark-bg transition disabled:opacity-50"
            >
              キャンセル
            </button>
            <button
              onClick={handleDelete}
              disabled={loading}
              className="px-4 py-2 bg-red-500 text-white text-sm font-semibold rounded-lg hover:bg-red-600 transition disabled:opacity-50"
            >
              {loading ? '削除中...' : '削除する'}
            </button>
          </div>
        </div>
      )}
    </Section>
  )
}

// ── メインコンポーネント ───────────────────────────
export default function Settings() {
  const { user } = useAuth()

  return (
    <div className="p-6 max-w-xl space-y-5">
      <div className="mb-2">
        <h2 className="text-lg font-bold">個人設定</h2>
        <p className="text-xs text-slate-400 mt-0.5">アカウント情報の確認・変更ができます</p>
      </div>

      <EmailSection currentEmail={user?.email ?? ''} />
      <PasswordSection />
      <NotificationSection />
      <BrokerOrderSection />
      <AppUpdateSection />
      <LogoutSection />
      <DangerSection />
    </div>
  )
}
