#!/usr/bin/env node
/**
 * 解码 tldraw license key：打印绑定的 hosts、授权类型与有效期，并可检查某个域名是否被允许。
 *
 *   node ops/tools/license-info.mjs '<key>'                  # 只看内容
 *   node ops/tools/license-info.mjs '<key>' frp-six.com     # 顺便判断这个 host 能不能用
 *
 * 说明：
 * - key 是**客户端校验**的公开字符串（tldraw 文档明确说可以放进前端产物），
 *   但它仍是你的授权凭证，不要贴到公开渠道。
 * - 这里按 tldraw 自己的算法解码并做 ECDSA P-256 验签，与浏览器里跑的完全一致。
 * - 判定逻辑照抄 @tldraw/editor 的 LicenseManager：精确匹配 / www 变体 / `*` / 通配。
 */
import { webcrypto } from 'node:crypto'

const PUBLIC_KEY_SPKI =
  'MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEHJh0uUfxHtCGyerXmmatE368Hd9rI6LH9oPDQihnaCryRFWEVeOvf9U/SPbyxX74LFyJs5tYeAHq5Nc0Ax25LQ'

const FLAGS = {
  ANNUAL_LICENSE: 1,
  PERPETUAL_LICENSE: 1 << 1,
  INTERNAL_LICENSE: 1 << 2,
  WITH_WATERMARK: 1 << 3,
  EVALUATION_LICENSE: 1 << 4,
  NATIVE_LICENSE: 1 << 5,
  FEAT_COLLABORATION: 1 << 6,
  FEAT_COMMENTING: 1 << 7,
  TRACKED: 1 << 8,
  FEAT_LIBRARIES: 1 << 9,
}

const args = process.argv.slice(2)
const rawKey = args[0]
const probeHost = (args[1] ?? '').trim().toLowerCase()

if (!rawKey) {
  console.error('用法: node ops/tools/license-info.mjs <licenseKey> [hostname]')
  process.exit(2)
}

// 与 tldraw 一致：去掉零宽字符与换行
const key = rawKey.replace(/[\u200B-\u200D\uFEFF]/g, '').replace(/\r?\n|\r/g, '')

function b64ToBytes(b64) {
  return Uint8Array.from(Buffer.from(b64, 'base64'))
}

function flagNames(bits) {
  const names = []
  for (const [name, value] of Object.entries(FLAGS)) {
    if ((bits & value) === value) names.push(name)
  }
  return names
}

/** 与 LicenseManager.isDomainValid 同规则。 */
function isHostAllowed(hosts, hostname) {
  if (!hostname) return null
  return hosts.some((host) => {
    const normalized = String(host).toLowerCase().trim()
    if (normalized === hostname || `www.${normalized}` === hostname || normalized === `www.${hostname}`) {
      return true
    }
    if (host === '*') return true
    if (String(host).includes('*')) {
      const pattern = new RegExp(`${normalized.replace(/\./g, '\\.').replace(/\*/g, '.*?')}$`)
      return pattern.test(hostname) || pattern.test(`www.${hostname}`)
    }
    return false
  })
}

async function main() {
  const dot = key.lastIndexOf('.')
  if (dot <= 0) {
    console.error('key 格式不对：缺少签名段（应为 <prefix>/<base64>.<base64>）')
    process.exit(1)
  }
  const data = key.slice(0, dot)
  const signature = key.slice(dot + 1)
  const slash = data.indexOf('/')
  if (slash <= 0) {
    console.error('key 格式不对：缺少 "<prefix>/" 前缀')
    process.exit(1)
  }
  const prefix = data.slice(0, slash)
  const encoded = data.slice(slash + 1)

  if (!prefix.startsWith('tldraw-')) {
    console.error(`前缀不是 tldraw-（实际是 "${prefix}"），这不像 tldraw 的 key`)
    process.exit(1)
  }

  let decoded
  try {
    decoded = JSON.parse(Buffer.from(encoded, 'base64').toString('utf8'))
  } catch (error) {
    console.error(`无法解析 key 内容：${error.message}`)
    process.exit(1)
  }

  const [id, hosts, flags, expiryDate] = decoded
  const flagBits = Number(flags) || 0

  // ── 验签 ──────────────────────────────────────────────────────────────
  let signatureOk = false
  try {
    const cryptoKey = await webcrypto.subtle.importKey(
      'spki',
      b64ToBytes(PUBLIC_KEY_SPKI),
      { name: 'ECDSA', namedCurve: 'P-256' },
      false,
      ['verify'],
    )
    signatureOk = await webcrypto.subtle.verify(
      { name: 'ECDSA', hash: { name: 'SHA-256' } },
      cryptoKey,
      b64ToBytes(signature),
      b64ToBytes(encoded),
    )
  } catch (error) {
    signatureOk = false
    console.error(`验签过程出错：${error.message}`)
  }

  // ── 输出 ──────────────────────────────────────────────────────────────
  console.log('license id :', id)
  console.log('前缀       :', prefix)
  console.log('hosts      :', JSON.stringify(hosts))
  console.log('flags      :', flagBits, `(${flagNames(flagBits).join(', ') || 'none'})`)
  const expiry = new Date(expiryDate)
  const days = Math.ceil((expiry.getTime() - Date.now()) / 86400000)
  console.log(
    '有效期     :',
    Number.isNaN(expiry.getTime()) ? expiryDate : `${expiry.toISOString()}（剩余 ${days} 天）`,
  )
  console.log('签名       :', signatureOk ? '有效 ✅' : '无效 ❌（key 可能被改动/复制不完整）')

  const isEvaluation = (flagBits & FLAGS.EVALUATION_LICENSE) === FLAGS.EVALUATION_LICENSE
  const isAnnual = (flagBits & FLAGS.ANNUAL_LICENSE) === FLAGS.ANNUAL_LICENSE
  const isPerpetual = (flagBits & FLAGS.PERPETUAL_LICENSE) === FLAGS.PERPETUAL_LICENSE
  const withWatermark = (flagBits & FLAGS.WITH_WATERMARK) === FLAGS.WITH_WATERMARK
  console.log('类型       :', isEvaluation ? 'trial / evaluation' : isPerpetual ? 'perpetual' : isAnnual ? 'annual' : 'unknown')
  console.log('水印       :', withWatermark ? '需要（licensed-with-watermark）' : '不需要')

  if (probeHost) {
    const allowed = isHostAllowed(hosts, probeHost)
    console.log(`host 检查  : ${probeHost} → ${allowed ? '允许 ✅' : '不允许 ❌'}`)
    if (!allowed) {
      console.log('             该 key 的 hosts 里没有这个域名；需要换域名，或请 tldraw 把该 host 写进 key。')
    }
  } else {
    console.log('提示       : 传第二个参数可检查域名，例如  ... license-info.mjs "<key>" frp-six.com')
  }

  if (!signatureOk) process.exit(1)
}

void main()
