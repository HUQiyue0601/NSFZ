#!/usr/bin/env node
/**
 * board ↔ fz-ctx-manager 的契约冒烟测试。
 *
 * 用一个脚本化的 OpenAI 兼容 mock 模型替代真实 LLM，验证 board 依赖的
 * 全部协议面：建会话、传书、WS 注册放置工具、SSE 事件流、Agent 反向回调、
 * 工具结果回填。模型"自主写 kviz spec"这一环不在本测试范围内。
 *
 * 用法：
 *   node integration/smoke-test.mjs
 *   node integration/smoke-test.mjs --fz http://127.0.0.1:8300
 */
import { createServer } from 'node:http'
import { once } from 'node:events'

const args = process.argv.slice(2)
const fzIndex = args.indexOf('--fz')
const FZ = (fzIndex >= 0 && args[fzIndex + 1] ? args[fzIndex + 1] : 'http://127.0.0.1:8300').replace(
  /\/+$/,
  '',
)
const PLACE_TOOL_BASE = 'place_animation_clip'
const CLIP_URL = '/kviz/smoke/clips/0001/clip.webm'

let failures = 0
function check(label, condition, detail = '') {
  if (condition) {
    console.log(`  ✓ ${label}`)
  } else {
    failures += 1
    console.error(`  ✗ ${label}${detail ? ` — ${detail}` : ''}`)
  }
}

// ---------------------------------------------------------------------------
// 脚本化 mock 模型：第一轮直接调用白板放置工具，第二轮给一句总结
// ---------------------------------------------------------------------------
function startMockModel() {
  const server = createServer((req, res) => {
    if (!req.url?.endsWith('/chat/completions')) {
      res.writeHead(404).end()
      return
    }
    const chunks = []
    req.on('data', (chunk) => chunks.push(chunk))
    req.on('end', () => {
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
      const hasToolResult = body.messages.some((m) => m.role === 'tool')
      const placeTool = (body.tools ?? []).find((t) =>
        String(t.function?.name ?? '').startsWith(`frontend_${PLACE_TOOL_BASE}_`),
      )
      const toolName = placeTool?.function?.name
      const callId = 'call_smoke_1'

      const toolCalls = !hasToolResult && toolName
        ? [
            {
              id: callId,
              type: 'function',
              function: {
                name: toolName,
                arguments: JSON.stringify({
                  clip_urls: [CLIP_URL],
                  explanation: '冒烟测试：讲解文字',
                  duration: 7.2,
                }),
              },
            },
          ]
        : null

      const content = toolCalls ? '' : '已完成，片段已放到白板。'
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' })

      const send = (payload) => res.write(`data: ${JSON.stringify(payload)}\n\n`)
      const id = 'chatcmpl-smoke'
      const created = Math.floor(Date.now() / 1000)

      for (let i = 0; i < content.length; i += 8) {
        send({
          id,
          object: 'chat.completion.chunk',
          created,
          model: body.model,
          choices: [{ index: 0, delta: { content: content.slice(i, i + 8) }, finish_reason: null }],
        })
      }
      if (toolCalls) {
        toolCalls.forEach((tc, index) => {
          send({
            id,
            object: 'chat.completion.chunk',
            created,
            model: body.model,
            choices: [
              {
                index: 0,
                delta: {
                  tool_calls: [
                    { index, id: tc.id, type: 'function', function: { name: tc.function.name, arguments: '' } },
                  ],
                },
                finish_reason: null,
              },
            ],
          })
          const argText = tc.function.arguments
          for (let i = 0; i < argText.length; i += 16) {
            send({
              id,
              object: 'chat.completion.chunk',
              created,
              model: body.model,
              choices: [
                {
                  index: 0,
                  delta: { tool_calls: [{ index, function: { arguments: argText.slice(i, i + 16) } }] },
                  finish_reason: null,
                },
              ],
            })
          }
        })
      }
      send({
        id,
        object: 'chat.completion.chunk',
        created,
        model: body.model,
        choices: [{ index: 0, delta: {}, finish_reason: toolCalls ? 'tool_calls' : 'stop' }],
        usage: { prompt_tokens: 10, completion_tokens: 10, total_tokens: 20 },
      })
      res.write('data: [DONE]\n\n')
      res.end()
    })
  })
  server.listen(0, '127.0.0.1')
  return once(server, 'listening').then(() => ({
    baseUrl: `http://127.0.0.1:${server.address().port}/v1`,
    close: () => server.close(),
  }))
}

// ---------------------------------------------------------------------------
// SSE 订阅
// ---------------------------------------------------------------------------
async function collectEvents(sessionId, onEvent, signal) {
  const response = await fetch(`${FZ}/api/sessions/${sessionId}/events?after_id=0`, {
    headers: { Accept: 'text/event-stream' },
    signal,
  })
  if (!response.ok || !response.body) throw new Error(`SSE 订阅失败 HTTP ${response.status}`)
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let boundary = buffer.indexOf('\n\n')
    while (boundary >= 0) {
      const block = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      const dataLine = block.split('\n').find((line) => line.startsWith('data:'))
      if (dataLine) {
        const event = JSON.parse(dataLine.slice(5).trim())
        if (onEvent(event) === true) {
          await reader.cancel()
          return
        }
      }
      boundary = buffer.indexOf('\n\n')
    }
  }
}

// ---------------------------------------------------------------------------
// 主流程
// ---------------------------------------------------------------------------
const mock = await startMockModel()
console.log(`mock 模型：${mock.baseUrl}`)

let socket
try {
  console.log('\n[1] 健康检查与模型配置')
  const health = await (await fetch(`${FZ}/api/health`)).json()
  check('fz 可达', health.ok === true)
  check('kviz MCP 工具已注册', health.tools.some((t) => t.startsWith('mcp_kviz_')), JSON.stringify(health.tools))

  const modelRes = await fetch(`${FZ}/api/models`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: 'smoke-model', name: 'smoke', base_url: mock.baseUrl }),
  })
  check('注册 mock 模型', modelRes.ok, await modelRes.text())

  console.log('\n[2] 会话与书籍')
  const session = await (
    await fetch(`${FZ}/api/sessions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: '冒烟测试会话' }),
    })
  ).json()
  const sid = session.id
  check('会话已创建', typeof sid === 'string' && sid.startsWith('s-'), String(sid))

  const form = new FormData()
  form.append(
    'file',
    new Blob(['# 梯度下降\n\n学习率决定步长。\n\n## 动量\n\n动量抑制震荡。\n'], { type: 'text/markdown' }),
    'smoke.md',
  )
  const bookRes = await fetch(`${FZ}/api/sessions/${sid}/book`, { method: 'POST', body: form })
  const book = await bookRes.json()
  check('书籍已导入', bookRes.ok && book.chunks > 0, JSON.stringify(book).slice(0, 200))

  console.log('\n[3] 前端工具桥（WS）')
  const toolName = `${PLACE_TOOL_BASE}_${sid}`
  socket = new WebSocket(`ws://127.0.0.1:${new URL(FZ).port}/ws/frontend`)
  await new Promise((resolve, reject) => {
    socket.onopen = resolve
    socket.onerror = () => reject(new Error('WS 连接失败'))
  })
  socket.send(
    JSON.stringify({
      type: 'register_tools',
      tools: [
        {
          name: toolName,
          description: '把渲染好的片段放到白板',
          parameters: {
            type: 'object',
            properties: {
              clip_urls: { type: 'array', items: { type: 'string' } },
              explanation: { type: 'string' },
              duration: { type: 'number' },
            },
            required: ['clip_urls', 'explanation', 'duration'],
          },
        },
      ],
    }),
  )

  const registered = await new Promise((resolve) => {
    socket.onmessage = (event) => resolve(JSON.parse(String(event.data)))
  })
  check(
    '工具已注册且带 frontend_ 前缀',
    registered.type === 'registered' && registered.names?.includes(`frontend_${toolName}`),
    JSON.stringify(registered),
  )

  console.log('\n[4] 发消息 + SSE + 反向回调')
  const seenTypes = []
  const abort = new AbortController()
  const toolCallPromise = new Promise((resolve, reject) => {
    socket.onmessage = (event) => {
      const message = JSON.parse(String(event.data))
      if (message.type === 'tool_call') resolve(message)
      else if (message.type === 'error') reject(new Error(message.message))
    }
    setTimeout(() => reject(new Error('等待 tool_call 超时')), 30000)
  })

  const ssePromise = collectEvents(
    sid,
    (event) => {
      seenTypes.push(event.type)
      return event.type === 'run.done'
    },
    abort.signal,
  ).catch((error) => {
    if (!abort.signal.aborted) throw error
  })

  const postRes = await fetch(`${FZ}/api/sessions/${sid}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content: '冒烟测试：请生成一段讲解动画' }),
  })
  check('消息已受理', postRes.ok, await postRes.text())

  const call = await toolCallPromise
  check('收到 Agent 反向调用', call.name === `frontend_${toolName}`, call.name)
  check('参数含片段地址', call.arguments?.clip_urls?.[0] === CLIP_URL, JSON.stringify(call.arguments))

  socket.send(
    JSON.stringify({ type: 'tool_result', call_id: call.call_id, result: { ok: true, clips: 1 } }),
  )

  await ssePromise
  check('SSE 收到 run.started', seenTypes.includes('run.started'), seenTypes.join(','))
  check('SSE 收到 tool.call', seenTypes.includes('tool.call'), seenTypes.join(','))
  check('SSE 收到 tool.result', seenTypes.includes('tool.result'), seenTypes.join(','))
  check('SSE 收到 run.done', seenTypes.includes('run.done'), seenTypes.join(','))

  const messages = await (await fetch(`${FZ}/api/sessions/${sid}/messages`)).json()
  const toolMessage = messages.messages.find((m) => m.role === 'tool')
  check('工具结果已进入对话历史', Boolean(toolMessage) && toolMessage.content.includes('"ok"'), JSON.stringify(toolMessage)?.slice(0, 160))

  await fetch(`${FZ}/api/sessions/${sid}`, { method: 'DELETE' })
} catch (error) {
  failures += 1
  console.error(`\n冒烟测试异常中止：${error.message}`)
} finally {
  socket?.close()
  mock.close()
}

console.log(failures === 0 ? '\n全部通过' : `\n${failures} 项失败`)
process.exit(failures === 0 ? 0 : 1)
