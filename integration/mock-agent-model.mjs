#!/usr/bin/env node
/**
 * 脚本化的 OpenAI 兼容模型，用来在浏览器里做端到端实测。
 *
 * 它不"自主写 spec"，而是按固定状态机驱动**真实的** kviz MCP 工具：
 *   第 1 轮 → kviz_create_session
 *   第 2 轮 → kviz_add_clip（用内置的勾股定理示例 spec，真实走 manim 渲染）
 *   第 3 轮 → frontend_place_animation_clip_<sid>（把渲染结果交给白板）
 *   第 4 轮 → 收尾文本
 *
 * 除此之外它与真实模型完全等价：fz 的工具调度、MCP 子进程、WS 反向调用、
 * SSE 事件流全部走真实代码路径。
 *
 * 用法：
 *   node integration/mock-agent-model.mjs            # 监听 127.0.0.1:8399
 *   node integration/mock-agent-model.mjs --port 9000
 */
import { createServer } from 'node:http'

const argv = process.argv.slice(2)
const portIndex = argv.indexOf('--port')
const PORT = portIndex >= 0 && argv[portIndex + 1] ? Number(argv[portIndex + 1]) : 8399

/** kviz 会话名。overwrite=true，所以反复跑不会冲突。 */
const KVIZ_SESSION = 'board-e2e'

/** 示例 spec：勾股定理标题页。渲染出来是透明底 WebM。 */
const SPEC = {
  title: '标题与直角三角形',
  tail: 0.4,
  objects: [
    { id: 'title', type: 'text', text: '勾股定理', at: [540, 110], size: 'title' },
    {
      id: 'sub',
      type: 'text',
      text: '直角三角形三边的关系',
      at: [540, 188],
      size: 'small',
      color: 'muted',
    },
    {
      id: 'tri',
      type: 'polygon',
      points: [
        [300, 560],
        [760, 560],
        [300, 230],
      ],
      color: 'shape',
      stroke_px: 5,
      fill_color: 'accent',
      fill_opacity: 0.08,
    },
    { id: 'a', type: 'text', text: 'a', at: [530, 600], size: 'body', color: 'accent' },
    { id: 'b', type: 'text', text: 'b', at: [268, 395], size: 'body', color: 'accent2' },
    { id: 'c', type: 'text', text: 'c', at: [490, 430], size: 'body', color: 'math' },
  ],
  steps: [
    { op: 'write', target: 'title', run_time: 0.9 },
    { op: 'fade_in', target: 'sub', shift: [0, 14] },
    { op: 'create', target: 'tri', run_time: 1.1 },
    { op: 'fade_in', target: 'a' },
    { op: 'fade_in', target: 'b' },
    { op: 'fade_in', target: 'c' },
    { op: 'wait', seconds: 0.8 },
  ],
}

function log(...parts) {
  const stamp = new Date().toISOString().slice(11, 19)
  console.log(`[mock ${stamp}]`, ...parts)
}

/** 已调用过的工具名（按出现顺序）。 */
function calledTools(messages) {
  const names = []
  for (const message of messages) {
    if (message.role !== 'assistant') continue
    const calls = message.tool_calls ?? []
    for (const call of calls) names.push(String(call.function?.name ?? ''))
  }
  return names
}

function findTool(body, matcher) {
  return (body.tools ?? []).find((tool) => matcher(String(tool.function?.name ?? '')))
}

/** 从 add_clip 的工具输出里抠出会话名与片段号。 */
function readClipInfo(messages) {
  let session = null
  let clip = null
  let duration = null
  for (const message of messages) {
    if (message.role !== 'tool') continue
    const text = typeof message.content === 'string' ? message.content : JSON.stringify(message.content)
    const s = text.match(/"session"\s*:\s*"([^"]+)"/)
    const c = text.match(/"clip"\s*:\s*"?(\d{4})"?/)
    const d = text.match(/"duration"\s*:\s*([\d.]+)/)
    if (s) session = s[1]
    if (c) clip = c[1]
    if (d) duration = Number(d[1])
  }
  return { session: session ?? KVIZ_SESSION, clip: clip ?? '0001', duration: duration ?? 6.3 }
}

/**
 * 从 board 的工具描述里读出本连接要求填的 session_id。
 *
 * board 的 placeToolDescription 会显式写「调用时必须把 session_id 填成 `<id>`」，
 * 这正是真实模型获取该值的方式。描述缺失时返回 null，让调用被 board 拒绝并
 * 暴露问题，而不是悄悄用一个错的 id。
 */
function readSessionId(tool) {
  const desc = tool?.function?.description ?? ''
  const m = desc.match(/session_id 填成\s*`([^`]+)`/)
  return m ? m[1] : null
}

function decide(body) {
  const called = calledTools(body.messages)
  const createTool = findTool(body, (n) => n.endsWith('kviz_create_session'))
  const addTool = findTool(body, (n) => n.endsWith('kviz_add_clip'))
  const placeTool = findTool(body, (n) => n.startsWith('frontend_place_animation_clip_'))

  if (createTool && !called.some((n) => n.endsWith('kviz_create_session'))) {
    return {
      name: createTool.function.name,
      args: {
        name: KVIZ_SESSION,
        width: 1080,
        height: 720,
        fps: 30,
        theme: 'paper',
        overwrite: true,
      },
    }
  }

  if (addTool && !called.some((n) => n.endsWith('kviz_add_clip'))) {
    return {
      name: addTool.function.name,
      args: {
        session: KVIZ_SESSION,
        spec: SPEC,
        formats: ['webm'],
        quality: 'medium',
      },
    }
  }

  if (placeTool && !called.some((n) => n.startsWith('frontend_place_animation_clip_'))) {
    const info = readClipInfo(body.messages)
    return {
      name: placeTool.function.name,
      args: {
        // board 的 protocol.ts 把 session_id 列为 required，adapter.ts 的
        // validateChain 会严格比对（不等就抛错让模型自纠）。缺了它这段调用
        // 必被拒绝，而下面会直接返回收尾文本 —— 用户看到"已放到白板"却没有
        // 任何卡片。
        //
        // ⚠️ session_id 不是 kviz 会话名：clip_urls 里用的是 kviz 会话名，而
        // session_id 必须是 board 侧的书会话 id（fz 的 s-<hex>），两者无关。
        // 也不要靠解析工具名反推（tabId 后缀长度不固定，session id 里也可能有
        // 下划线）。board 的工具描述里显式写了该填什么，从那里读最可靠 ——
        // 真实模型也是这么做的。
        session_id: readSessionId(placeTool),
        clip_urls: [`/kviz/${info.session}/clips/${info.clip}/clip.webm`],
        explanation: '勾股定理：直角三角形两条直角边的平方和等于斜边的平方。',
        duration: info.duration,
        title: '勾股定理',
      },
    }
  }

  return null
}

const server = createServer((req, res) => {
  if (req.method === 'GET' && req.url === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify({ ok: true }))
    return
  }
  if (!req.url?.endsWith('/chat/completions')) {
    res.writeHead(404).end()
    return
  }

  const chunks = []
  req.on('data', (chunk) => chunks.push(chunk))
  req.on('end', () => {
    let body
    try {
      body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
    } catch {
      res.writeHead(400).end('bad json')
      return
    }

    const decision = decide(body)
    const toolCalls = decision
      ? [
          {
            id: `call_${Date.now()}`,
            type: 'function',
            function: { name: decision.name, arguments: JSON.stringify(decision.args) },
          },
        ]
      : null
    const content = toolCalls ? '' : '动画已生成并放到白板上。'

    log(toolCalls ? `→ 调用 ${decision.name}` : '→ 收尾文本')

    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      Connection: 'keep-alive',
    })
    const send = (payload) => res.write(`data: ${JSON.stringify(payload)}\n\n`)
    const id = `chatcmpl-${Date.now()}`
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
        for (let i = 0; i < argText.length; i += 24) {
          send({
            id,
            object: 'chat.completion.chunk',
            created,
            model: body.model,
            choices: [
              {
                index: 0,
                delta: { tool_calls: [{ index, function: { arguments: argText.slice(i, i + 24) } }] },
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

server.listen(PORT, '127.0.0.1', () => {
  log(`脚本化模型已启动：http://127.0.0.1:${PORT}/v1`)
  log(`kviz 会话名固定为 ${KVIZ_SESSION}（overwrite）`)
})
