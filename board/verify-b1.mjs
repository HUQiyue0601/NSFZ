/**
 * B1 回归验证：直接驱动 board 的 FzAgentAdapter 真实代码（经 Vite SSR 加载）。
 *
 * 触发条件：每轮 generate 都在 tool_call 到达时结算。修复前，第 2 轮起上一轮
 * 遗留的 run.done 会被当成本轮事件，本轮被立即判为"未交付"。
 */
import { createServer } from 'node:http'
import { createServer as createVite } from 'vite'

const FZ = 'http://127.0.0.1:8300'
const BASE = 'place_animation_clip'
let roundNo = 0

const server = createServer((req, res) => {
  const chunks = []
  req.on('data', (c) => chunks.push(c))
  req.on('end', () => {
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
    const text = body.messages.filter((m) => m.role === 'user')
      .map((m) => (typeof m.content === 'string' ? m.content : JSON.stringify(m.content))).join('')
    if (process.env.DBG) console.log('      [mock] user text =', text.slice(0, 200))
    const sid = text.match(/\[session:([^\]]+)\]/)?.[1] ?? ''
    const expected = `frontend_${BASE}_${sid}`
    // 适配层注册的名字带每标签页随机后缀（place_animation_clip_<sid>_<tabId>）
    const placeTool = (body.tools ?? []).find((t) =>
      String(t.function?.name ?? '').startsWith(expected))
    res.writeHead(200, { 'Content-Type': 'text/event-stream' })
    const send = (p) => res.write(`data: ${JSON.stringify(p)}\n\n`)
    // ⚠️ 每轮都调工具，不看历史里有没有 tool 消息：真实模型每轮都会重新交付，
    // 只有这样才能测到"上一轮尾事件污染本轮基线"（B1）的场景。
    if (placeTool) {
      roundNo += 1
      const args = JSON.stringify({
        session_id: sid, // 提示词里解析出的真实 sid（工具名带 tabId 后缀，不能从名字反推）
        clip_urls: ['/kviz/x/clips/0001/clip.webm'],
        explanation: `第${roundNo}轮`,
        duration: 1,
      })
      send({ id: 'x', object: 'chat.completion.chunk', created: 1, model: 'm', choices: [{ index: 0, delta: { tool_calls: [{ index: 0, id: `c${roundNo}`, type: 'function', function: { name: placeTool.function.name, arguments: '' } }] }, finish_reason: null }] })
      send({ id: 'x', object: 'chat.completion.chunk', created: 1, model: 'm', choices: [{ index: 0, delta: { tool_calls: [{ index: 0, function: { arguments: args } }] }, finish_reason: null }] })
      send({ id: 'x', object: 'chat.completion.chunk', created: 1, model: 'm', choices: [{ index: 0, delta: {}, finish_reason: 'tool_calls' }] })
    } else {
      send({ id: 'x', object: 'chat.completion.chunk', created: 1, model: 'm', choices: [{ index: 0, delta: { content: 'done' }, finish_reason: null }] })
      send({ id: 'x', object: 'chat.completion.chunk', created: 1, model: 'm', choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] })
    }
    res.write('data: [DONE]\n\n'); res.end()
  })
})
await new Promise((r) => server.listen(0, '127.0.0.1', r))
const baseUrl = `http://127.0.0.1:${server.address().port}/v1`

await fetch(`${FZ}/api/models`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: 'b1a-model', name: 'smoke', base_url: baseUrl }) })
const sid = (await (await fetch(`${FZ}/api/sessions`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title: 'b1a', model_id: 'b1a-model' }) })).json()).id

const vite = await createVite({ root: process.cwd(), server: { middlewareMode: true }, appType: 'custom', logLevel: 'error' })
let exitCode = 1
try {
  const { FzAgentAdapter } = await vite.ssrLoadModule('/src/agent/fz/adapter.ts')
  // board 适配层依赖 window.location，Node 里补最小垫片
  globalThis.window = {
    location: { origin: 'http://127.0.0.1:8300', protocol: 'http:', host: '127.0.0.1:8300' },
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (id) => clearTimeout(id),
  }
  // 适配层用相对路径（浏览器里由 Vite proxy 转发），Node 的 fetch 需要绝对 URL
  const realFetch = globalThis.fetch
  globalThis.fetch = (input, init) =>
    typeof input === 'string' && input.startsWith('/')
      ? realFetch(`${FZ}${input}`, init)
      : realFetch(input, init)
  // 适配层对 bookKey=null 会走 __scratch__ 临时会话并记在 localStorage 里，
  // 这里把映射预置成测试会话，让它复用同一个会话（否则每轮都会新建会话）
  globalThis.window.localStorage = {
    getItem: (k) => (k === 'board.fz.bookSessions.v1' ? JSON.stringify({ __scratch__: { sessionId: sid, title: 'b1a', createdAt: Date.now() } }) : null),
    setItem: () => {},
    removeItem: () => {},
  }
  const adapter = new FzAgentAdapter()
  adapter.__dbg = true
  let pass = 0, fail = 0
  for (let round = 1; round <= 4; round++) {
    const t0 = Date.now()
    try {
      const chain = await adapter.generate(
        {
          bookKey: null,
          selectedRect: { x: 0, y: 0, w: 100, h: 100 },
          userRequirement: `第${round}轮 [session:${sid}]`,
          images: [],
        },
        (e) => {
          if (e.kind === 'assistant' || e.kind === 'reasoning') return
          const text = e.text ?? e.name ?? e.message ?? e.hint ?? ''
          console.log(`      [${e.kind}] ${String(text).slice(0, 120)}`)
        },
      )
      pass++
      console.log(`  ✓ 第 ${round} 轮交付成功：${chain.explanation}（${chain.clipUrls.length} 段），耗时 ${Date.now()-t0}ms`)
    } catch (error) {
      fail++
      console.log(`  ✗ 第 ${round} 轮失败：${error.message}`)
    }
    await new Promise((x) => setTimeout(x, 1200))
  }
  console.log(`\n${fail === 0 ? '✓ B1 回归通过' : '✗ B1 仍存在'}：${pass} 通过 / ${fail} 失败`)
  adapter.dispose()
  exitCode = fail === 0 ? 0 : 1
} catch (error) {
  console.error('验证脚本异常：', error)
} finally {
  await vite.close()
  server.close()
  await fetch(`${FZ}/api/sessions/${sid}`, { method: 'DELETE' }).catch(() => {})
  await fetch(`${FZ}/api/models/b1a-model`, { method: 'DELETE' }).catch(() => {})
}
process.exit(exitCode)
