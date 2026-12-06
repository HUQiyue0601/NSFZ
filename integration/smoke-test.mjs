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
// board 实际注册名带每标签页随机后缀（place_animation_clip_<sid>_<tabId>）。
// 冒烟测试必须覆盖这条真实路径，否则 tabId 相关的路由完全没被验证。
const TAB_ID = 'smoketab'
const CLIP_URL = '/kviz/smoke/clips/0001/clip.webm'
const MOCK_MODEL_ID = 'smoke-model'

let failures = 0
function check(label, condition, detail = '') {
  if (condition) {
    console.log(`  ✓ ${label}`)
  } else {
    failures += 1
    console.error(`  ✗ ${label}${detail ? ` — ${detail}` : ''}`)
  }
}

/**
 * 带超时的 fetch。
 *
 * fz 是 demo，可能 accept 连接但不响应；没有超时的话 `waitForIdle` 的 deadline
 * 永远等不到检查机会，测试会无限挂死。
 */
const REST_TIMEOUT_MS = 120_000
function apiFetch(input, init = {}) {
  const signal = init.signal ?? AbortSignal.timeout(REST_TIMEOUT_MS)
  return fetch(input, { ...init, signal })
}

// ---------------------------------------------------------------------------
// 脚本化 mock 模型：第一轮直接调用白板放置工具，第二轮给一句总结
// ---------------------------------------------------------------------------
/**
 * 从提示词里取出本次请求所属的会话 id。
 *
 * fz 的工具注册表是全局单例，模型请求里会带上**所有**已注册的工具。
 * 若只按名字前缀挑第一个，前一个会话的工具会被误选，tool_call 就投给了
 * 已无监听的连接。所以发消息时把会话 id 写进内容里，由这里精确还原。
 */
function sessionIdFromPrompt(body) {
  const text = body.messages
    .filter((m) => m.role === 'user')
    .map((m) => (typeof m.content === 'string' ? m.content : JSON.stringify(m.content)))
    .join('\n')
  return text.match(/\[session:([^\]]+)\]/)?.[1] ?? ''
}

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
      // ⚠️ 必须按会话精确匹配，而不是 `startsWith` + `find`：
      // fz 的工具注册表是全局单例，前一个会话的工具可能还挂在上面，
      // 用前缀匹配会选中旧会话的工具名，tool_call 就被投给了已无监听的连接。
      const expectedName = `frontend_${PLACE_TOOL_BASE}_${sessionIdFromPrompt(body)}_${TAB_ID}`
      const placeTool = (body.tools ?? []).find((t) => t.function?.name === expectedName)
      const toolName = placeTool?.function?.name
      // 会话 id 直接取提示词里解析出的那个：工具名末尾还带 tabId 后缀，
      // 从名字反推会把后缀一起算进 session_id，导致 board 侧校验拒绝。
      const sessionIdFromTool = sessionIdFromPrompt(body)
      const callId = 'call_smoke_1'

      const toolCalls = !hasToolResult && toolName
        ? [
            {
              id: callId,
              type: 'function',
              function: {
                name: toolName,
                arguments: JSON.stringify({
                  // board 的工具契约要求带 session_id，多标签页时靠它确认调的是本页
                  session_id: sessionIdFromTool,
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
async function collectEvents(sessionId, onEvent, signal, afterId = 0) {
  const response = await apiFetch(`${FZ}/api/sessions/${sessionId}/events?after_id=${afterId}`, {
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
// 辅助：会话生命周期与事件读取
// ---------------------------------------------------------------------------

/** 建一个钉在 mock 模型上的会话。 */
async function createSession(title) {
  const response = await apiFetch(`${FZ}/api/sessions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title, model_id: MOCK_MODEL_ID }),
  })
  if (!response.ok) throw new Error(`建会话失败 HTTP ${response.status}`)
  return (await response.json()).id
}

/** 删会话；409（仍在对话中）不算致命，但要报出来。 */
async function deleteSession(sessionId) {
  const response = await apiFetch(`${FZ}/api/sessions/${sessionId}`, { method: 'DELETE' }).catch(
    () => null,
  )
  if (response && response.status === 409) {
    console.error(`⚠️ 会话 ${sessionId} 仍在后端对话中，未能删除`)
  }
}

/** 轮询到后端这个会话不再运行。 */
async function waitForIdle(sessionId, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs
  for (;;) {
    const detail = await (await apiFetch(`${FZ}/api/sessions/${sessionId}`)).json()
    if (detail.running !== true) return
    if (Date.now() >= deadline) throw new Error('等待后端空闲超时')
    await new Promise((resolve) => setTimeout(resolve, 300))
  }
}

/** 读一次事件流，返回收到的事件 id 列表（读到超时或流结束为止）。 */
async function collectEventIds(sessionId, afterId, idleMs = 400) {
  const controller = new AbortController()
  const ids = []
  let timer = setTimeout(() => controller.abort(), idleMs)
  const bump = () => {
    clearTimeout(timer)
    timer = setTimeout(() => controller.abort(), idleMs)
  }
  try {
    await collectEvents(
      sessionId,
      (event) => {
        ids.push(event.id)
        bump()
        return false
      },
      controller.signal,
      afterId,
    )
  } catch {
    /* 主动 abort 是正常收尾 */
  } finally {
    clearTimeout(timer)
  }
  return ids
}

/** 该会话当前的最大事件 id（从 0 回放一遍取最大）。 */
async function collectLastEventId(sessionId) {
  const ids = await collectEventIds(sessionId, 0)
  return ids.length > 0 ? Math.max(...ids) : 0
}

// ---------------------------------------------------------------------------
// 主流程
// ---------------------------------------------------------------------------
const mock = await startMockModel()
console.log(`mock 模型：${mock.baseUrl}`)

let socket
let sid = null
let errSid = null
let errSocket = null
let abort = null
let modelPreexisted = false
try {
  console.log('\n[1] 健康检查与模型配置')
  const health = await (await apiFetch(`${FZ}/api/health`)).json()
  check('fz 可达', health.ok === true)
  check('kviz MCP 工具已注册', health.tools.some((t) => t.startsWith('mcp_kviz_')), JSON.stringify(health.tools))

  // ⚠️ fz 的 POST /api/models 会静默覆盖同 id 的模型。先记下是否已存在，
  // 结束时只删自己建的那个 —— 否则会删掉用户先前配置好的同名模型。
  const existingModels = await (await apiFetch(`${FZ}/api/models`)).json()
  modelPreexisted = Array.isArray(existingModels) && existingModels.some((m) => m.id === MOCK_MODEL_ID)

  const modelRes = await apiFetch(`${FZ}/api/models`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: MOCK_MODEL_ID, name: 'smoke', base_url: mock.baseUrl }),
  })
  check('注册 mock 模型', modelRes.ok, await modelRes.text())

  console.log('\n[2] 会话与书籍')
  // 必须把会话与消息都钉在 mock 模型上：fz 在未指定 model_id 时会取模型表里的
  // 第一个（通常是 .env 播种的真实模型），那样本测试就变成了真实链路调用，
  // 既慢又不可控，还会在超时关闭 WS 后让 Agent 拿到"未知工具"。
  const session = await (
    await apiFetch(`${FZ}/api/sessions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: '冒烟测试会话', model_id: MOCK_MODEL_ID }),
    })
  ).json()
  sid = session.id
  check('会话已创建', typeof sid === 'string' && sid.startsWith('s-'), String(sid))

  const form = new FormData()
  form.append(
    'file',
    new Blob(['# 梯度下降\n\n学习率决定步长。\n\n## 动量\n\n动量抑制震荡。\n'], { type: 'text/markdown' }),
    'smoke.md',
  )
  const bookRes = await apiFetch(`${FZ}/api/sessions/${sid}/book`, { method: 'POST', body: form })
  const book = await bookRes.json()
  check('书籍已导入', bookRes.ok && book.chunks > 0, JSON.stringify(book).slice(0, 200))

  console.log('\n[3] 前端工具桥（WS）')
  const toolName = `${PLACE_TOOL_BASE}_${sid}_${TAB_ID}`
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
              session_id: { type: 'string', const: sid },
              clip_urls: { type: 'array', items: { type: 'string' } },
              explanation: { type: 'string' },
              duration: { type: 'number' },
            },
            required: ['session_id', 'clip_urls', 'explanation', 'duration'],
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
  abort = new AbortController()
  let toolCallTimer = null
  const toolCallPromise = new Promise((resolve, reject) => {
    socket.onmessage = (event) => {
      const message = JSON.parse(String(event.data))
      if (message.type === 'tool_call') resolve(message)
      else if (message.type === 'error') reject(new Error(message.message))
    }
    // 定时器必须清掉：否则它会在测试结束后触发 reject，落到无人处理的 promise 上
    toolCallTimer = setTimeout(() => reject(new Error('等待 tool_call 超时')), 30000)
  }).finally(() => {
    if (toolCallTimer !== null) clearTimeout(toolCallTimer)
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

  const postRes = await apiFetch(`${FZ}/api/sessions/${sid}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      content: `冒烟测试：请生成一段讲解动画 [session:${sid}]`,
      model_id: MOCK_MODEL_ID,
    }),
  })
  check('消息已受理', postRes.ok, await postRes.text())

  const call = await toolCallPromise
  check('收到 Agent 反向调用', call.name === `frontend_${toolName}`, call.name)
  check('参数含片段地址', call.arguments?.clip_urls?.[0] === CLIP_URL, JSON.stringify(call.arguments))
  check('参数含 session_id', call.arguments?.session_id === sid, JSON.stringify(call.arguments))

  socket.send(
    JSON.stringify({ type: 'tool_result', call_id: call.call_id, result: { ok: true, clips: 1 } }),
  )

  await ssePromise
  abort.abort()
  check('SSE 收到 run.started', seenTypes.includes('run.started'), seenTypes.join(','))
  check('SSE 收到 tool.call', seenTypes.includes('tool.call'), seenTypes.join(','))
  check('SSE 收到 tool.result', seenTypes.includes('tool.result'), seenTypes.join(','))
  check('SSE 收到 run.done', seenTypes.includes('run.done'), seenTypes.join(','))

  const messages = await (await apiFetch(`${FZ}/api/sessions/${sid}/messages`)).json()
  const toolMessage = messages.messages.find((m) => m.role === 'tool')
  check('工具结果已进入对话历史', Boolean(toolMessage) && toolMessage.content.includes('"ok"'), JSON.stringify(toolMessage)?.slice(0, 160))

  console.log('\n[5] 断点续传与错误语义')
  // board 靠 after_id 区分"历史回放"与"本轮事件"，这里直接验证回放窗口。
  const lastEventId = await collectLastEventId(sid)
  check('会话已有事件 id', lastEventId > 0, String(lastEventId))
  const replayed = await collectEventIds(sid, lastEventId - 1)
  check(
    'after_id 只回放更大的 id',
    replayed.length > 0 && replayed.every((id) => id > lastEventId - 1),
    JSON.stringify(replayed.slice(0, 8)),
  )

  // tool_result 带 error 时，后端应把它转成工具错误文本而不是抛异常
  errSid = await createSession('冒烟测试-错误语义')
  errSocket = new WebSocket(`ws://127.0.0.1:${new URL(FZ).port}/ws/frontend`)
  await new Promise((resolve, reject) => {
    errSocket.onopen = resolve
    errSocket.onerror = () => reject(new Error('WS 连接失败'))
  })
  // 用一个持续分发的处理器：registered 与 tool_call 都进队列，
  // 避免"先等 registered 再换处理器"之间丢掉已经到达的 tool_call。
  const errInbox = []
  const errWaiters = []
  const pushErr = (message) => {
    errInbox.push(message)
    for (let i = errWaiters.length - 1; i >= 0; i -= 1) {
      errWaiters[i](message)
      errWaiters.splice(i, 1)
    }
  }
  const nextErrMessage = (type, timeoutMs = 30000) =>
    new Promise((resolve, reject) => {
      const hit = errInbox.find((m) => m.type === type)
      if (hit) {
        errInbox.splice(errInbox.indexOf(hit), 1)
        resolve(hit)
        return
      }
      const timer = setTimeout(() => reject(new Error(`等待 ${type} 超时`)), timeoutMs)
      errWaiters.push((message) => {
        if (message.type !== type) return
        clearTimeout(timer)
        errInbox.splice(errInbox.indexOf(message), 1)
        resolve(message)
      })
    })

  errSocket.send(
    JSON.stringify({
      type: 'register_tools',
      tools: [
        {
          name: `${PLACE_TOOL_BASE}_${errSid}_${TAB_ID}`,
          description: '把渲染好的片段放到白板',
          parameters: {
            type: 'object',
            properties: {
              session_id: { type: 'string', const: errSid },
              clip_urls: { type: 'array', items: { type: 'string' } },
              explanation: { type: 'string' },
              duration: { type: 'number' },
            },
            required: ['session_id', 'clip_urls', 'explanation', 'duration'],
          },
        },
      ],
    }),
  )
  errSocket.onmessage = (event) => pushErr(JSON.parse(String(event.data)))
  const errRegistered = await nextErrMessage('registered')
  check(
    '错误语义会话工具已注册',
    errRegistered.names?.includes(`frontend_${PLACE_TOOL_BASE}_${errSid}_${TAB_ID}`),
    JSON.stringify(errRegistered),
  )
  const errCallPending = nextErrMessage('tool_call')
  await apiFetch(`${FZ}/api/sessions/${errSid}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      content: `冒烟测试：错误语义 [session:${errSid}]`,
      model_id: MOCK_MODEL_ID,
    }),
  })
  const call2 = await errCallPending
  errSocket.send(
    JSON.stringify({ type: 'tool_result', call_id: call2.call_id, error: '片段地址不在 /kviz/ 之下' }),
  )
  // 等本轮结束后读历史：工具消息里应带上后端包装的错误文本
  await waitForIdle(errSid)
  const errMessages = await (await apiFetch(`${FZ}/api/sessions/${errSid}/messages`)).json()
  const errToolMessage = errMessages.messages.find((m) => m.role === 'tool')
  check(
    'tool_result.error 转成工具错误文本（不抛异常）',
    Boolean(errToolMessage) && errToolMessage.content.includes('片段地址不在'),
    JSON.stringify(errToolMessage)?.slice(0, 200),
  )
  errSocket.close()
  await deleteSession(errSid)
  errSid = null

  console.log('\n[6] /api/models 形状')
  const models = await (await apiFetch(`${FZ}/api/models`)).json()
  const smokeModel = models.find((m) => m.id === MOCK_MODEL_ID)
  check(
    '模型含 thinking 与 max_output_tokens',
    smokeModel !== undefined &&
      'thinking' in smokeModel &&
      typeof smokeModel.max_output_tokens === 'number',
    JSON.stringify(smokeModel),
  )
  check('api_key 不外泄', smokeModel?.api_key === '' || smokeModel?.api_key === '***', String(smokeModel?.api_key))

  await deleteSession(sid)
  sid = null
} catch (error) {
  failures += 1
  console.error(`\n冒烟测试异常中止：${error.message}`)
} finally {
  socket?.close()
  // 失败路径也要关掉第二个 WS 与 SSE 订阅：否则它们会一直挂着，
  // 只靠末尾的 process.exit 兜底（进程退出前连接仍在占用）。
  errSocket?.close()
  abort?.abort()
  // 失败路径也要清理：残留的会话/模型会污染后续真实链路（fz 的模型表是持久的）。
  // 409 说明会话仍在对话中（后端 run 没结束），此时删不掉，必须显式提示。
  // ⚠️ errSid 同样要清：它在 tool_call 超时或 waitForIdle 抛错时会永久残留。
  for (const leftover of [sid, errSid]) {
    if (!leftover) continue
    const res = await apiFetch(`${FZ}/api/sessions/${leftover}`, { method: 'DELETE' }).catch(
      () => null,
    )
    if (res && res.status === 409) {
      console.error(
        `⚠️ 会话 ${leftover} 仍在后端对话中，未能删除。它会占用模型表里的 ${MOCK_MODEL_ID}，` +
          '请等后端 run 结束后手动 DELETE。',
      )
    }
  }
  // 只删自己建的模型：测试开始前就存在的同名模型不能动（POST /api/models 会静默覆盖它，
  // 但删除是用户的损失，且可能让正在使用它的会话失效）。
  if (modelPreexisted) {
    console.error(
      `⚠️ 模型 ${MOCK_MODEL_ID} 在测试前已存在，未删除。` +
        '本测试的 POST 已覆盖它的 base_url，请手动恢复。',
    )
  } else {
    const modelRes = await apiFetch(`${FZ}/api/models/${MOCK_MODEL_ID}`, {
      method: 'DELETE',
    }).catch(() => null)
    if (modelRes && !modelRes.ok && modelRes.status !== 404) {
      console.error(`⚠️ mock 模型 ${MOCK_MODEL_ID} 清理失败（HTTP ${modelRes.status}）`)
    }
  }
  mock.close()
}

console.log(failures === 0 ? '\n全部通过' : `\n${failures} 项失败`)
process.exit(failures === 0 ? 0 : 1)
