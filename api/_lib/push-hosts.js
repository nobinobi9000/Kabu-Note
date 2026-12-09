// Push の送信先として許可するホストの検査(send / test / subscribe で共通)。
// api/ 直下の「_」始まりのフォルダは Vercel の関数として公開されない(共有コード用)。
// 保存された endpoint を使った、任意ホストへのリクエスト(SSRF)を防ぐための許可リスト。
// 完全一致: 下の EXACT_HOSTS。末尾一致: ドット区切りで比較する(example-push.apple.com は不可)。
const EXACT_HOSTS = ['fcm.googleapis.com', 'updates.push.services.mozilla.com']
const SUFFIX_HOSTS = ['.push.apple.com', '.notify.windows.com', '.push.services.mozilla.com']

const IPV4_LIKE = /^\d+(\.\d+){0,3}$/

export function isAllowedPushEndpoint(value) {
  if (typeof value !== 'string') return false
  let url
  try {
    url = new URL(value)
  } catch {
    return false
  }
  if (url.protocol !== 'https:') return false
  // fcm.googleapis.com@evil.example のようなユーザー情報つき、ポート指定つきは拒否
  if (url.username || url.password || url.port) return false
  const host = url.hostname.toLowerCase()
  if (!host || host.includes(':') || host.startsWith('[') || IPV4_LIKE.test(host)) return false
  if (EXACT_HOSTS.includes(host)) return true
  return SUFFIX_HOSTS.some((suffix) => host.endsWith(suffix))
}
