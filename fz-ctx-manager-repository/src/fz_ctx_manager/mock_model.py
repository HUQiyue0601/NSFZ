"""内置 mock 模型服务（OpenAI 兼容），供自动化测试与离线 demo。

行为可编程：按请求 messages 内容匹配规则脚本（关键词 → 回复/工具调用），
默认回显式讲解回复。支持流式与非流式、tool_calls。仅测试用途。
"""
from __future__ import annotations

import json
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, JSONResponse


def create_mock_app(script: list[dict] | None = None, *,
                    reasoning: bool = False, strict_reasoning: bool = False) -> FastAPI:
    """script: [{"match": "关键词", "content": "...", "tool_calls":[{name,arguments}]}]
    依序匹配最后一条 user 消息；无匹配则生成默认回复。

    reasoning=True：回复带 reasoning_content（流式走 delta.reasoning_content），模拟思考模型。
    strict_reasoning=True：模拟 DeepSeek 严格端点——请求带 tools 且历史中任一 assistant
    消息缺 reasoning_content 字段时返回 400（官方契约：必须全量回传）。
    """
    app = FastAPI(telemetry={"tracing": False, "metrics": False, "logs": False})
    app.state.script = script or []
    app.state.calls = []  # 记录收到的请求，供测试断言

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        app.state.calls.append(body)
        messages = body.get("messages", [])
        if strict_reasoning and body.get("tools"):
            for m in messages:
                if m.get("role") == "assistant" and "reasoning_content" not in m:
                    return JSONResponse(
                        {"error": {"message": "The reasoning_content in the thinking mode "
                                              "must be passed back to the API"}},
                        status_code=400)
        last_user = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                c = m.get("content")
                last_user = c if isinstance(c, str) else " ".join(
                    p.get("text", "") for p in c if isinstance(p, dict))
                break
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        reply: dict = {"role": "assistant", "content": ""}
        matched = False
        if not has_tool_result:
            for rule in app.state.script:
                if rule.get("match", "") in last_user:
                    reply["content"] = rule.get("content", "")
                    if rule.get("tool_calls"):
                        reply["tool_calls"] = [
                            {"id": f"call_{uuid.uuid4().hex[:10]}", "type": "function",
                             "function": {"name": tc["name"],
                                          "arguments": json.dumps(tc.get("arguments", {}), ensure_ascii=False)}}
                            for tc in rule["tool_calls"]
                        ]
                    matched = True
                    break
        if not matched:
            if has_tool_result:
                reply["content"] = f"[mock总结] 已收到工具结果并完成分析。要点：{last_user[:120]}"
            else:
                reply["content"] = f"[mock讲解] 关于「{last_user[:80]}」：这是 mock 模型的演示回复，用于验证 harness 链路。"
        if reasoning:
            reply["reasoning_content"] = f"[mock思考] 分析请求：{last_user[:60]}；决定输出策略。"
        model = body.get("model", "mock")
        usage = {"prompt_tokens": sum(len(str(m.get("content", ""))) for m in messages) // 4,
                 "completion_tokens": len(reply["content"]) // 4, "total_tokens": 0}
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        if body.get("stream"):
            async def gen():
                if reply.get("reasoning_content"):
                    rt = reply["reasoning_content"]
                    for i in range(0, len(rt), 8):
                        chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                 "model": model, "choices": [{"index": 0, "delta": {"reasoning_content": rt[i:i + 8]}, "finish_reason": None}]}
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                text = reply["content"]
                for i in range(0, len(text), 8):
                    chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                             "model": model, "choices": [{"index": 0, "delta": {"content": text[i:i + 8]}, "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                if reply.get("tool_calls"):
                    for idx, tc in enumerate(reply["tool_calls"]):
                        chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                 "model": model, "choices": [{"index": 0, "delta": {"tool_calls": [
                                     {"index": idx, "id": tc["id"], "type": "function",
                                      "function": {"name": tc["function"]["name"], "arguments": ""}}]}, "finish_reason": None}]}
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                        args = tc["function"]["arguments"]
                        for i in range(0, len(args), 16):
                            chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                                     "model": model, "choices": [{"index": 0, "delta": {"tool_calls": [
                                         {"index": idx, "function": {"arguments": args[i:i + 16]}}]}, "finish_reason": None}]}
                            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                final = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                         "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}],
                         "usage": usage}
                yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()),
                             "model": model, "choices": [{"index": 0, "message": reply, "finish_reason": "stop"}],
                             "usage": usage})

    return app