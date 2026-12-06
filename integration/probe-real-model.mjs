#!/usr/bin/env node
/**
 * 真实模型的最小连通测试。
 *
 * 分三步，每步单独开一个会话，避免互相污染：
 *   1. 纯文本对话     —— 验证 key / 模型名 / 流式是否正常
 *   2. 带图片的多模态 —— 验证模型是否支持 image_url（DeepSeek 官方接口不支持）
 *   3. 工具调用       —— 验证模型能否产出 tool_calls（kviz 工作流的前提）
 *
 * 用法：node integration/probe-real-model.mjs
 */
const FZ = (process.argv[2] ?? 'http://127.0.0.1:8300').replace(/\/+$/, '')
const TIMEOUT_MS = 120_000

/** 1x1 的红色 PNG，用作多模态探针。 */
const TINY_PNG =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='

async function createSession(title) {
  const res = await fetch(`${FZ}/api/sessions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  })
  if (!res.ok) throw new Error(`建会话失败 HTTP ${res.status}`)
  return (await res.json()).id
}

async function deleteSession(sid) {
  await fetch(`${FZ}/api/sessions/${sid}`, { method: 'DELETE' }).catch(() => {})
}

/** 订阅事件流直到 run.done / error，返回期间收到的全部事件。 */
async function runTurn(sid, content) {
  const controller = new AbortController()
  const events = []
  const streamDone = (async () => {
    const res = await fetch(`${FZ}/api/sessions/${sid}/events?after_id=0`, {
      headers: { Accept: 'text/event-stream' },
      signal: controller.signal,
    })
    if (!res.ok || !res.body) throw new Error(`SSE HTTP ${res.status}`)
    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let cut = buffer.indexOf('\n\n')
      while (cut >= 0) {
        const block = buffer.slice(0, cut)
        buffer = buffer.slice(cut + 2)
        const line = block.split('\n').find((l) => l.startsWith('data:'))
        if (line) {
          const event = JSON.parse(line.slice(5).trim())
          events.push(event)
          if (event.type === 'run.done' || event.type === 'error') {
            await reader.cancel()
            return
          }
        }
        cut = buffer.indexOf('\n\n')
      }
    }
  })().catch((error) => {
    if (!controller.signal.aborted) throw error
  })

  const post = await fetch(`${FZ}/api/sessions/${sid}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
  })
  if (!post.ok) {
    controller.abort()
    throw new Error(`发消息失败 HTTP ${post.status}：${await post.text()}`)
  }

  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS)
  try {
    await streamDone
  } finally {
    clearTimeout(timer)
    controller.abort()
  }
  return events
}

function summarize(events) {
  const types = [...new Set(events.map((e) => e.type))]
  const text = events
    .filter((e) => e.type === 'message.delta')
    .map((e) => e.data?.text ?? '')
    .join('')
  const toolCalls = events
    .filter((e) => e.type === 'tool.call')
    .map((e) => e.data?.name)
  const errors = events
    .filter((e) => e.type === 'error')
    .map((e) => e.data?.message ?? JSON.stringify(e.data))
  return { types, text, toolCalls, errors }
}

const results = []

// ---- 1. 纯文本 ----------------------------------------------------------
{
  console.log('\n[1] 纯文本对话')
  const sid = await createSession('probe-text')
  try {
    const events = await runTurn(sid, '只回复两个字：正常')
    const s = summarize(events)
    console.log('  事件类型:', s.types.join(', '))
    console.log('  模型输出:', JSON.stringify(s.text.slice(0, 200)))
    if (s.errors.length) console.log('  错误:', s.errors.join(' | ').slice(0, 400))
    const ok = s.text.trim().length > 0 && s.errors.length === 0
    console.log(ok ? '  ✓ 文本对话可用' : '  ✗ 文本对话失败')
    results.push({ step: 'text', ok, detail: s })
  } catch (error) {
    console.log('  ✗ 异常:', error.message)
    results.push({ step: 'text', ok: false, detail: error.message })
  } finally {
    await deleteSession(sid)
  }
}

// ---- 2. 多模态 ----------------------------------------------------------
{
  console.log('\n[2] 带图片的多模态（image_url）')
  const sid = await createSession('probe-vision')
  try {
    const events = await runTurn(sid, [
      { type: 'text', text: '这张图是什么颜色？只回复颜色名。' },
      { type: 'image_url', image_url: { url: TINY_PNG } },
    ])
    const s = summarize(events)
    console.log('  事件类型:', s.types.join(', '))
    console.log('  模型输出:', JSON.stringify(s.text.slice(0, 200)))
    if (s.errors.length) console.log('  错误:', s.errors.join(' | ').slice(0, 400))
    const ok = s.text.trim().length > 0 && s.errors.length === 0
    console.log(ok ? '  ✓ 支持多模态' : '  ✗ 不支持多模态')
    results.push({ step: 'vision', ok, detail: s })
  } catch (error) {
    console.log('  ✗ 异常:', error.message)
    results.push({ step: 'vision', ok: false, detail: error.message })
  } finally {
    await deleteSession(sid)
  }
}

// ---- 3. 工具调用 --------------------------------------------------------
{
  console.log('\n[3] 工具调用（kviz 工具是否会被模型选中）')
  const sid = await createSession('probe-tools')
  try {
    const events = await runTurn(
      sid,
      '请调用 kviz_capabilities 工具查看本机渲染能力，然后一句话总结。不要创建任何会话。',
    )
    const s = summarize(events)
    console.log('  事件类型:', s.types.join(', '))
    console.log('  工具调用:', s.toolCalls.join(', ') || '(无)')
    console.log('  模型输出:', JSON.stringify(s.text.slice(0, 300)))
    if (s.errors.length) console.log('  错误:', s.errors.join(' | ').slice(0, 400))
    const ok = s.toolCalls.length > 0 && s.errors.length === 0
    console.log(ok ? '  ✓ 工具调用可用' : '  ✗ 工具调用失败')
    results.push({ step: 'tools', ok, detail: s })
  } catch (error) {
    console.log('  ✗ 异常:', error.message)
    results.push({ step: 'tools', ok: false, detail: error.message })
  } finally {
    await deleteSession(sid)
  }
}

console.log('\n==== 汇总 ====')
for (const r of results) console.log(`  ${r.ok ? '✓' : '✗'} ${r.step}`)
process.exit(results.every((r) => r.ok) ? 0 : 1)
