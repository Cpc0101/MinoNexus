# -*-coding:utf-8 -*-
from __future__ import annotations

import json
import random
import re
import time
from typing import Any, Optional

from mino_nexus.core.log import SLog

TAG = "RegressionLLM"

_RETRY_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3
_PARSE_RETRIES = 1
_CONNECT_TIMEOUT_SEC = 10.0
_READ_TIMEOUT_MAX_SEC = 600.0
_STREAM_IDLE_TIMEOUT_SEC = 20.0
_MELT_MIN_CHARS = 200
_MELT_MAX_ALNUM = 12
_MELT_KEY_DEADLINE_SEC = 4.0
_JSON_OBJECT_KEY_RE = re.compile(r'"[A-Za-z_][A-Za-z0-9_]{1,64}"\s*:')


def _safe_record_llm(*, messages, parsed=None, raw_text: str = "", meta=None) -> None:
    row = None
    meta_dict = meta if isinstance(meta, dict) else {}
    try:
        from mino_nexus.platform.llm.dispatch_log import record_llm

        row = record_llm(messages=messages, parsed=parsed, raw_text=raw_text, meta=meta_dict)
    except Exception:
        pass
    if isinstance(row, dict):
        did = str(row.get("id") or "")
        if did and isinstance(meta, dict):
            meta["dispatch_id"] = did
        try:
            from mino_nexus.records.eventlog.writer import append_llm_response

            append_llm_response(row)
        except Exception:
            pass


from mino_nexus.contract.tool_calls import _extract_first_json_object  # noqa: F401,E402

def _salvage_truncated_json(text: str) -> Optional[dict[str, Any]]:
    s = str(text or "").strip()
    start = s.find("{")
    if start < 0:
        return None

    stack: list[str] = []
    in_str = False
    esc = False
    cut = -1
    cut_stack: Optional[list[str]] = None

    def mark(pos: int) -> tuple[int, list[str]]:
        return pos, list(stack)

    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch in "{[":
            stack.append(ch)
            continue
        if ch in "}]":
            if not stack:
                break
            stack.pop()
            if stack:
                cut, cut_stack = mark(i + 1)
            else:
                try:
                    return json.loads(s[start : i + 1])
                except Exception:
                    pass
            continue
        if ch == "," and stack:
            if stack[-1] == "[" or len(stack) == 1:
                cut, cut_stack = mark(i)

    if cut < 0 or not cut_stack:
        return None
    repaired = s[start:cut] + "".join("}" if c == "{" else "]" for c in reversed(cut_stack))
    try:
        return json.loads(repaired)
    except Exception:
        return None


def _first_root_array_span(text: str) -> Optional[tuple[int, int]]:
    s = str(text or "")
    brace = s.find("{")
    if brace < 0:
        return None
    in_str = False
    esc = False
    depth_obj = 0
    depth_arr = 0
    arr_start = -1
    for i in range(brace, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "{":
            depth_obj += 1
            continue
        if ch == "}":
            depth_obj = max(0, depth_obj - 1)
            continue
        if ch == "[":
            if depth_arr == 0 and depth_obj == 1 and arr_start < 0:
                arr_start = i
            depth_arr += 1
            continue
        if ch == "]":
            if depth_arr <= 0:
                continue
            depth_arr -= 1
            if depth_arr == 0 and arr_start >= 0:
                return arr_start, i + 1
    if arr_start >= 0:
        return arr_start, len(s)
    return None


def _guess_array_key(items: list) -> str:
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("case_id") or it.get("steps") is not None:
            return "cases"
        if it.get("text") is not None or it.get("kind") is not None:
            return "points"
    return "points"


def _salvage_mangled_root_array(text: str) -> Optional[dict[str, Any]]:
    span = _first_root_array_span(text)
    if not span:
        return None
    a, b = span
    chunk = str(text)[a:b]
    items: Optional[list] = None
    try:
        parsed = json.loads(chunk)
        if isinstance(parsed, list):
            items = parsed
    except Exception:
        wrapped = '{"points":' + chunk
        salvaged = _salvage_truncated_json(wrapped)
        if isinstance(salvaged, dict) and isinstance(salvaged.get("points"), list):
            items = salvaged["points"]
    if not isinstance(items, list) or not items:
        return None
    if not any(isinstance(x, dict) and (x.get("text") is not None or x.get("case_id") is not None) for x in items):
        return None
    key = _guess_array_key(items)
    return {key: items}


def extract_chat_content(resp_json: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(resp_json, dict):
        return "", {"reason": "non-dict response"}
    choices = resp_json.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return "", {"reason": "no choices", "raw_keys": list(resp_json.keys())[:8]}
    choice = choices[0]
    message = choice.get("message") or {}
    content = ""
    tool_calls = None
    if isinstance(message, dict):
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "\n".join(
                p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
            )
        raw_calls = message.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            tool_calls = raw_calls
        elif isinstance(message.get("function_call"), dict):
            tool_calls = [{"id": "", "type": "function", "function": message["function_call"]}]
    if not content:
        content = choice.get("text") or ""
    content = repair_utf8_mojibake(str(content or ""))
    meta = {
        "finish_reason": choice.get("finish_reason"),
        "content_len": len(content),
        "content_preview": content[:240],
        "usage": resp_json.get("usage"),
        **parse_token_usage(resp_json.get("usage")),
    }
    if tool_calls:
        meta["tool_calls"] = tool_calls
    return content, meta


def parse_token_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or 0) or (prompt + completion)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


def _parse_openai_chat_completion(resp_json: dict[str, Any]) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    content, meta = extract_chat_content(resp_json)
    if not content and meta.get("reason"):
        return None, meta
    parsed = _extract_first_json_object(content)
    return parsed, meta


def _is_volcengine_doubao(provider_id: str = "", model: str = "") -> bool:
    pid = (provider_id or "").strip().lower()
    mid = (model or "").strip().lower()
    if pid == "volcengine":
        return True
    return "doubao" in mid


def _volcengine_extras(provider_id: str = "", model: str = "") -> dict[str, Any]:
    if _is_volcengine_doubao(provider_id, model):
        return {"thinking": {"type": "disabled"}}
    return {}


def _response_format(json_mode: bool, response_schema: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if response_schema:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": str(response_schema.get("title") or "output"),
                "strict": False,
                "schema": response_schema,
            },
        }
    if json_mode:
        return {"type": "json_object"}
    return None


def _read_timeout(max_tokens: Optional[int], timeout_sec: float) -> float:
    del max_tokens
    return float(min(_READ_TIMEOUT_MAX_SEC, max(float(timeout_sec or 0), 30.0)))


def _stream_idle_timeout(timeout_sec: float) -> float:
    return float(min(_STREAM_IDLE_TIMEOUT_SEC, max(8.0, float(timeout_sec or 0))))


def _delta_text(delta: Any) -> str:
    if isinstance(delta, str):
        return delta
    if not isinstance(delta, dict):
        return ""
    content = delta.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(p.get("text") or "") for p in content if isinstance(p, dict)
        )
    return str(delta.get("text") or "")


def repair_utf8_mojibake(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return raw
    try:
        fixed = raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return raw
    return fixed


def _iter_sse_text_lines(resp: Any):
    try:
        enc = str(getattr(resp, "encoding", None) or "").lower().replace("_", "-")
        if enc in ("", "iso-8859-1", "latin-1", "iso8859-1"):
            resp.encoding = "utf-8"
    except Exception:
        pass
    try:
        stream = resp.iter_lines(decode_unicode=False)
    except TypeError:
        stream = resp.iter_lines()
    for raw in stream:
        if not raw:
            continue
        if isinstance(raw, bytes):
            yield raw.decode("utf-8", errors="replace")
        else:
            yield str(raw)


def has_json_object_key(text: str) -> bool:
    return bool(_JSON_OBJECT_KEY_RE.search(str(text or "")))


def looks_like_output_melt(text: str) -> bool:
    raw = str(text or "")
    if len(raw) < _MELT_MIN_CHARS:
        return False
    if has_json_object_key(raw):
        return False
    alnum = sum(1 for c in raw if c.isalnum())
    return alnum <= _MELT_MAX_ALNUM


def _consume_sse_chat(
    resp: Any,
    meta: dict[str, Any],
    *,
    started: float,
    timeout_sec: float,
    on_text=None,
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    text = ""
    finish_reason = ""
    usage: Any = None
    first_token_at: Optional[float] = None
    deadline = started + max(float(timeout_sec or 90), 1.0)
    aborted = ""
    tool_acc: list[dict[str, Any]] = []
    structure = {"chunks": 0, "tool_delta_chunks": 0, "legacy_delta_chunks": 0, "message_chunks": 0}
    try:
        for raw in _iter_sse_text_lines(resp):
            now = time.time()
            if now > deadline:
                aborted = "timeout"
                meta["error"] = "LLM 流式等待超时，已中止"
                break
            line = str(raw).strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("{") and not line.startswith("data:"):
                try:
                    obj = json.loads(line)
                except Exception:
                    obj = None
                if isinstance(obj, dict) and (obj.get("choices") or obj.get("error")):
                    meta["elapsed_ms"] = int((now - started) * 1000)
                    return obj, meta
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            if not isinstance(chunk, dict):
                continue
            structure["chunks"] += 1
            if chunk.get("usage"):
                usage = chunk.get("usage")
            choices = chunk.get("choices") or []
            choice = choices[0] if choices and isinstance(choices[0], dict) else {}
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if delta.get("tool_calls"):
                from mino_nexus.contract.tool_calls import merge_tool_call_deltas

                merge_tool_call_deltas(tool_acc, delta.get("tool_calls"))
                structure["tool_delta_chunks"] += 1
            elif isinstance(delta.get("function_call"), dict):
                from mino_nexus.contract.tool_calls import merge_tool_call_deltas

                merge_tool_call_deltas(tool_acc, [{"index": 0, "function": delta["function_call"]}])
                structure["legacy_delta_chunks"] += 1
            msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            if msg.get("tool_calls"):
                tool_acc = [dict(row) for row in msg["tool_calls"] if isinstance(row, dict)]
                structure["message_chunks"] += 1
            elif isinstance(msg.get("function_call"), dict):
                tool_acc = [{"id": "", "type": "function", "function": dict(msg["function_call"])}]
                structure["message_chunks"] += 1
            piece = _delta_text(delta)
            if not piece and msg:
                piece = _delta_text(msg)
            if not piece:
                piece = _delta_text(choice)
            has_tool = bool(tool_acc) and any(
                str((t.get("function") or {}).get("name") or "") for t in tool_acc
            )
            if piece:
                if first_token_at is None:
                    first_token_at = now
                text += piece
                if on_text is not None and not has_tool:
                    on_text(text)
                if meta.get("expect_json") and not has_tool and looks_like_output_melt(text):
                    aborted = "melt"
                    meta["error"] = "模型输出空白/无 JSON 键，已中止以免卡死"
                    break
                if (
                    meta.get("expect_json") and not has_tool
                    and first_token_at
                    and (now - first_token_at) >= _MELT_KEY_DEADLINE_SEC
                    and len(text) >= 40
                    and not has_json_object_key(text)
                ):
                    aborted = "melt"
                    meta["error"] = "模型输出空白/无 JSON 键，已中止以免卡死"
                    break
            fr = choice.get("finish_reason")
            if fr:
                finish_reason = str(fr)
    finally:
        try:
            resp.close()
        except Exception:
            pass

    text = repair_utf8_mojibake(text)
    meta["elapsed_ms"] = int((time.time() - started) * 1000)
    if aborted:
        meta["fail_kind"] = aborted
        meta["aborted"] = True
        finish_reason = finish_reason or "abort"
        SLog.w(
            TAG,
            f"chat stream aborted kind={aborted} provider={meta.get('provider_id')} "
            f"len={len(text)} preview={text[:120]!r}",
        )
    meta["usage_available"] = bool(usage)
    meta["stream_structure"] = {**structure, "finish_reason": finish_reason,
        "calls": [{"name_present": bool((row.get("function") or {}).get("name")),
                   "arguments_chars": len(str((row.get("function") or {}).get("arguments") or ""))}
                  for row in tool_acc[:16]]}
    message: dict[str, Any] = {"content": text}
    if tool_acc and any(str((t.get("function") or {}).get("name") or "") for t in tool_acc):
        message["tool_calls"] = tool_acc
        finish_reason = finish_reason or "tool_calls"
    return {
        "choices": [{
            "message": message,
            "finish_reason": finish_reason or "stop",
        }],
        "usage": usage or {},
    }, meta


def _post_chat_completions(
    *, provider: dict[str, Any], messages: list[dict[str, Any]],
    temperature: float = 0.1, max_tokens: Optional[int] = 4096, timeout_sec: int = 90,
    extra_payload: Optional[dict[str, Any]] = None, json_mode: bool = False,
    response_schema: Optional[dict[str, Any]] = None, allow_tools_downgrade: bool = True,
    max_attempts: int = _MAX_ATTEMPTS, stream: bool = True, on_text=None,
    deadline_monotonic: Optional[float] = None,
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    from mino_nexus.platform.model_sdk import sdk, connection, model_info, error_meta, ChatStream, ChatResponseTrace
    from mino_nexus.platform.llm.usage import begin_attempt, record_attempt
    from mino_nexus.platform.settings import validate_provider_owner
    validate_provider_owner(provider)
    model = str(provider.get("model") or "")
    meta = {"provider_id": provider.get("id"), "model": model, "http_status": None,
            "elapsed_ms": 0, "error": "", "attempts": 0, "retry_reasons": [],
            "json_mode_downgraded": False, "tools_downgraded": False,
            "stream": bool(stream), "expect_json": bool(json_mode or response_schema)}
    try:
        config = connection(provider)
        native = config["custom_llm_provider"]
        meta["sdk_provider"] = native
        info = model_info(native, model)
        extra = dict(extra_payload or {})
        reserved = {"api_key", "api_base", "base_url", "model", "custom_llm_provider", "num_retries", "max_retries", "fallbacks", "metadata", "logger_fn", "success_callback", "failure_callback"}
        if reserved.intersection(extra):
            raise ValueError("调用参数不能覆盖账号连接或 SDK 日志策略")
        has_image = any(isinstance(m.get("content"), list) and any(isinstance(x, dict) and x.get("type") in ("image_url", "image") for x in m["content"]) for m in messages)
        if info.get("supports_vision") is False and has_image:
            raise ValueError("SDK 注册模型不支持图片输入，请选择视觉模型")
        if info.get("supports_function_calling") is False and extra.get("tools"):
            raise ValueError("SDK 注册模型不支持工具调用，请选择支持 tools 的模型")
        if info.get("mode") == "embedding":
            raise ValueError("向量模型不能用于对话或 UI 执行")
        supported = sdk().get_supported_openai_params(model=model, custom_llm_provider=native) or []
        from mino_nexus.core.secret_redaction import sanitize
        params = {"messages": sanitize(messages), "stream": bool(extra.pop("stream", stream))}
        if "temperature" in supported:
            params["temperature"] = temperature
        if max_tokens is not None and int(max_tokens) > 0:
            params["max_tokens"] = int(max_tokens)
        if extra.get("tools"):
            json_mode, response_schema = False, None
        fmt = _response_format(json_mode, response_schema)
        if fmt and "response_format" in supported:
            params["response_format"] = fmt
        elif fmt:
            meta["json_mode_downgraded"] = True
        if native == "volcengine":
            params.update(_volcengine_extras(str(provider.get("id") or ""), model))
        params.update(provider.get("model_parameters") or {})
        params.update(extra)
        omitted_parameters = []
        if params.get("parallel_tool_calls") is False and "parallel_tool_calls" not in supported:
            params.pop("parallel_tool_calls")
            omitted_parameters.append("parallel_tool_calls")
        if params["stream"] and "stream_options" in supported:
            params["stream_options"] = {"include_usage": True}
        meta["stream"] = params["stream"]
        meta["call_parameters"] = {k: params[k] for k in ("temperature", "max_tokens", "top_p", "thinking", "stream", "stream_options", "parallel_tool_calls", "tool_choice") if k in params}
        if params.get("tools"):
            meta["call_parameters"]["tool_count"] = len(params["tools"])
        if params.get("response_format"):
            meta["call_parameters"]["response_format"] = params["response_format"].get("type")
        if omitted_parameters:
            meta["call_parameters"]["omitted_parameters"] = omitted_parameters
    except Exception as exc:
        meta.update(error_meta(exc, provider))
        return None, meta
    started = time.time()
    call_deadline = min(deadline_monotonic or float("inf"), time.monotonic() + max(.001, float(timeout_sec)))
    if on_text is not None:
        max_attempts = 1
    for attempt in range(1, max(1, max_attempts) + 1):
        remaining = call_deadline - time.monotonic()
        if remaining <= 0:
            meta.update(error="模型调用已达墙钟预算，停止重试", fail_kind="wall_timeout", retryable=False,
                        elapsed_ms=int((time.time() - started) * 1000))
            return None, meta
        meta["attempts"] = attempt
        response = None
        meta["error"] = ""
        meta["retryable"] = False
        for key in ("provider_error_code", "provider_error_param", "provider_request_id"):
            meta.pop(key, None)
        meta.pop("fail_kind", None)
        meta.pop("usage", None)
        attempt_start = time.time()
        try:
            call_id = begin_attempt(provider=provider, meta=meta, attempt=attempt)
        except Exception as exc:
            meta.update(error="模型用量账本暂不可写，已阻塞调用", fail_kind="usage_storage", cost_tracking_error=type(exc).__name__)
            return None, meta
        trace = ChatResponseTrace(params.get("tools"))
        try:
            import httpx
            result = sdk().completion(**config, **params,
                logger_fn=trace.logger,
                timeout=httpx.Timeout(remaining, connect=min(_CONNECT_TIMEOUT_SEC, remaining),
                                      read=min(_STREAM_IDLE_TIMEOUT_SEC, remaining) if params["stream"] else remaining))
            meta["http_status"] = 200
            if params["stream"]:
                response, meta = _consume_sse_chat(ChatStream(result, trace), meta, started=attempt_start, timeout_sec=remaining, on_text=on_text)
            else:
                response = result.model_dump(exclude_none=True)
        except Exception as exc:
            meta.update(error_meta(exc, provider))
        trace.finish(response, meta, stream=params["stream"])
        meta["elapsed_ms"] = int((time.time() - attempt_start) * 1000)
        meta["usage_available"] = bool((response or {}).get("usage"))
        try:
            record_attempt(provider=provider, meta=meta, response=response, attempt=attempt, call_id=call_id)
        except Exception as exc:
            meta["cost_tracking_error"] = type(exc).__name__
            SLog.w(TAG, f"模型调用账本写入失败 provider={provider.get('id')} kind={type(exc).__name__}")
        if response is not None or not meta.get("retryable") or attempt >= max_attempts:
            meta["elapsed_ms"] = int((time.time() - started) * 1000)
            return response, meta
        meta["retry_reasons"].append(str(meta.get("http_status") or meta.get("fail_kind")))
        delay = _backoff_delay(attempt)
        if call_deadline - time.monotonic() <= delay:
            meta.update(error="模型重试预算不足，停止重试", fail_kind="wall_timeout", retryable=False)
            return None, meta
        time.sleep(delay)
    return None, meta

def _backoff_delay(attempt: int) -> float:
    return 1.0 * (3 ** (attempt - 1)) + random.uniform(0.0, 0.5)


def call_chat_plain(
    *,
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    temperature: float = 0.3,
    max_tokens: Optional[int] = 2048,
    timeout_sec: int = 90,
    extra_payload: Optional[dict[str, Any]] = None,
    on_text=None,
    max_attempts: int = _MAX_ATTEMPTS,
) -> tuple[str, dict[str, Any]]:
    resp_json, meta = _post_chat_completions(
        provider=provider,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_sec=timeout_sec,
        extra_payload=extra_payload,
        on_text=on_text,
        max_attempts=max_attempts,
    )
    if resp_json is None:
        _safe_record_llm(messages=messages, meta=meta)
        return "", meta
    content, parse_meta = extract_chat_content(resp_json)
    from mino_nexus.core.secret_redaction import sanitize
    content = sanitize(content)
    meta.update(parse_meta)
    from mino_nexus.platform.model_sdk import record_decoded_response_trace
    record_decoded_response_trace(meta, parse_meta)
    if not content and not meta.get("tool_calls"):
        meta["error"] = meta.get("error") or meta.get("reason") or "empty assistant content"
    _safe_record_llm(messages=messages, raw_text=content, meta=meta)
    return content, meta


def _parse_chat_json(
    resp_json: dict[str, Any],
    meta: dict[str, Any],
    *,
    require_tool_calls: bool = False,
    allow_partial_json: bool = True,
) -> tuple[Optional[dict[str, Any]], str]:
    aborted_kind = str(meta.get("fail_kind") or "")
    aborted_err = str(meta.get("error") or "")
    content, parse_meta = extract_chat_content(resp_json)
    meta.update(parse_meta)
    from mino_nexus.platform.model_sdk import record_decoded_response_trace
    record_decoded_response_trace(meta, parse_meta)
    meta["truncated"] = str(meta.get("finish_reason") or "") == "length"
    meta["salvaged"] = False
    meta["used_tool_calls"] = False
    meta["tool_name"] = ""
    meta["fail_kind"] = aborted_kind
    meta["error"] = aborted_err or meta.get("error") or ""

    tool_calls = meta.get("tool_calls")
    if tool_calls:
        from mino_nexus.contract.tool_calls import decision_from_tool_calls

        from mino_nexus.contract.tool_calls import merge_decision_visual_fields

        parsed_tools = decision_from_tool_calls(tool_calls, content=content)
        if parsed_tools:
            merge_decision_visual_fields(parsed_tools, content=content)
            meta["used_tool_calls"] = True
            meta["tool_name"] = str(parsed_tools.get("_tool_name") or "")
            return parsed_tools, content

    if require_tool_calls:
        if aborted_kind in {"melt", "timeout"}:
            meta["fail_kind"] = aborted_kind
            meta["error"] = aborted_err or (
                "模型输出空白/无 tool_calls，已中止以免卡死"
                if aborted_kind == "melt"
                else "LLM 流式等待超时，已中止"
            )
        else:
            meta["fail_kind"] = "no_tool_calls"
            preview = str(content or "").lstrip()
            if meta["truncated"]:
                meta["error"] = "输出被 max_tokens 截断且没有 tool_calls"
            elif preview.startswith("{"):
                meta["error"] = "模型写了 JSON 正文，没有 function call"
            elif meta.get("finish_reason") in ("tool_calls", "function_call"):
                meta["error"] = "模型响应标记了工具调用，但没有可执行的操作内容；本轮未下发设备操作"
            else:
                meta["error"] = "模型没有返回 tool_calls"
        SLog.w(
            TAG,
            f"chat missing tool_calls provider={meta.get('provider_id')} model={meta.get('model')} "
            f"kind={meta.get('fail_kind')} finish={meta.get('finish_reason')!r} "
            f"preview={meta.get('content_preview')!r}",
        )
        return None, content

    parsed = _extract_first_json_object(content)
    if parsed is None and content and allow_partial_json:
        parsed = _salvage_truncated_json(content)
        if parsed is None:
            parsed = _salvage_mangled_root_array(content)
        if parsed is not None:
            meta["salvaged"] = True
            SLog.w(
                TAG,
                f"chat JSON 已抢救 provider={meta.get('provider_id')} model={meta.get('model')} "
                f"finish={meta.get('finish_reason')!r} len={meta.get('content_len')} "
                f"keys={list(parsed)[:6]}",
            )

    if parsed is None:
        if aborted_kind in {"melt", "timeout"}:
            meta["fail_kind"] = aborted_kind
            meta["error"] = aborted_err or (
                "模型输出空白/无 JSON 键，已中止以免卡死"
                if aborted_kind == "melt"
                else "LLM 流式等待超时，已中止"
            )
        else:
            meta["fail_kind"] = "truncated" if meta["truncated"] else "parse"
            meta["error"] = meta.get("error") or (
                "输出被 max_tokens 截断且无法抢救" if meta["truncated"] else "模型没有返回可解析的 JSON"
            )
        SLog.w(
            TAG,
            f"chat JSON parse failed provider={meta.get('provider_id')} model={meta.get('model')} "
            f"kind={meta.get('fail_kind')} finish={meta.get('finish_reason')!r} "
            f"preview={meta.get('content_preview')!r}",
        )
    return parsed, content


def _merge_round_meta(acc: dict[str, Any], round_meta: dict[str, Any]) -> dict[str, Any]:
    if not acc:
        out = dict(round_meta)
        out["retry_reasons"] = list(round_meta.get("retry_reasons") or [])
        return out
    out = dict(round_meta)
    out["attempts"] = int(acc.get("attempts") or 0) + int(round_meta.get("attempts") or 0)
    out["elapsed_ms"] = int(acc.get("elapsed_ms") or 0) + int(round_meta.get("elapsed_ms") or 0)
    out["retry_reasons"] = list(acc.get("retry_reasons") or []) + list(round_meta.get("retry_reasons") or [])
    out["json_mode_downgraded"] = bool(acc.get("json_mode_downgraded")) or bool(
        round_meta.get("json_mode_downgraded")
    )
    out["tools_downgraded"] = bool(acc.get("tools_downgraded")) or bool(
        round_meta.get("tools_downgraded")
    )
    out["used_tool_calls"] = bool(acc.get("used_tool_calls")) or bool(
        round_meta.get("used_tool_calls")
    )
    out["tool_name"] = str(round_meta.get("tool_name") or acc.get("tool_name") or "")
    out["aborted"] = bool(round_meta.get("aborted"))
    if round_meta.get("fail_kind"):
        out["fail_kind"] = round_meta["fail_kind"]
    return out


def call_chat_text(
    *,
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    temperature: float = 0.1,
    max_tokens: Optional[int] = 4096,
    timeout_sec: int = 90,
    extra_payload: Optional[dict[str, Any]] = None,
    json_mode: bool = True,
    response_schema: Optional[dict[str, Any]] = None,
    max_attempts: int = _MAX_ATTEMPTS,
    parse_retries: int = _PARSE_RETRIES,
    allow_tools_downgrade: bool = True,
    require_tool_calls: bool = False,
    deadline_monotonic: Optional[float] = None,
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    meta: dict[str, Any] = {}
    parsed: Optional[dict[str, Any]] = None
    rounds = 1 + max(0, int(parse_retries))
    wasted_ms = 0
    last_round_ms = 0
    call_deadline = min(deadline_monotonic or float("inf"), time.monotonic() + max(.001, float(timeout_sec)))

    for round_i in range(rounds):
        remaining = call_deadline - time.monotonic()
        if remaining <= 0:
            meta.update(error="模型解析重试已达墙钟预算", fail_kind="wall_timeout", retryable=False)
            _safe_record_llm(messages=messages, meta=meta)
            return None, meta
        retry_nonstream = round_i > 0 and require_tool_calls and str(meta.get("fail_kind") or "") == "no_tool_calls"
        round_payload = dict(extra_payload or {})
        if retry_nonstream:
            round_payload["stream"] = False
            if str(meta.get("finish_reason") or "") in ("tool_calls", "function_call"):
                if round_payload.get("tool_choice") == "required":
                    round_payload["tool_choice"] = "auto"
                temperature = max(float(temperature), 0.4)
                if max_tokens is not None:
                    max_tokens = max(int(max_tokens), 1536)
                wasted_ms += last_round_ms
        resp_json, round_meta = _post_chat_completions(
            provider=provider,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_sec=remaining,
            extra_payload=round_payload,
            json_mode=json_mode,
            response_schema=response_schema,
            max_attempts=max_attempts,
            allow_tools_downgrade=allow_tools_downgrade,
            deadline_monotonic=call_deadline,
        )
        last_round_ms = int(round_meta.get("elapsed_ms") or 0)
        meta = _merge_round_meta(meta, round_meta)
        if wasted_ms:
            meta["empty_tool_calls_retry"] = True
            meta["wasted_ms"] = wasted_ms
        if resp_json is None:
            meta["fail_kind"] = str(round_meta.get("fail_kind") or "http")
            _safe_record_llm(messages=messages, meta=meta)
            return None, meta

        req_tools = require_tool_calls
        if round_i > 0 and allow_tools_downgrade and str(meta.get("fail_kind") or "") == "no_tool_calls":
            req_tools = False
            meta["tools_downgraded"] = True
        parsed, content = _parse_chat_json(
            resp_json, meta, require_tool_calls=req_tools,
            allow_partial_json=response_schema is None,
        )
        from mino_nexus.core.secret_redaction import sanitize
        parsed, content = sanitize(parsed), sanitize(content)
        if parsed is not None:
            _safe_record_llm(messages=messages, parsed=parsed, raw_text=content, meta=meta)
            return parsed, meta

        kind = str(meta.get("fail_kind") or "")
        if meta.get("truncated") or kind == "timeout" or round_i + 1 >= rounds:
            break

        meta["retry_reasons"] = list(meta.get("retry_reasons") or []) + [
            "no_tool_calls_nonstream" if kind == "no_tool_calls" and require_tool_calls else "parse"
        ]
        SLog.w(
            TAG,
            f"chat JSON parse retry provider={meta.get('provider_id')} model={meta.get('model')} "
            f"round={round_i + 1}/{rounds} preview={meta.get('content_preview')!r}",
        )
        _safe_record_llm(messages=messages, raw_text=content, meta={**meta, "status_hint": "parse_retry"})
        if response_schema is not None and kind == "parse":
            messages = [
                *messages,
                {"role": "assistant", "content": str(content or "")[:4000]},
                {"role": "user", "content": (
                    "上一响应不是完整合法的 JSON。请依据同一截图、预期和原 point_id 重新核验，"
                    "返回符合前述 JSON Schema 的完整对象。所有键名用双引号包裹，冒号在键名闭合引号之后；"
                    "不要返回仅含 passed/confidence 的前缀。保留具体 evidence 与全部 checkpoint_results，"
                    "不得因为修正格式而推测隐藏信息或把未满足的预期判为通过。"
                )},
            ]
        time.sleep(_backoff_delay(round_i + 1))

    _safe_record_llm(messages=messages, parsed=parsed, raw_text=content, meta=meta)
    return parsed, meta


def resolve_regression_provider(provider_id: Optional[str] = None) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    try:
        from mino_nexus.platform import settings as ss
    except Exception as e:
        return None, {"enabled": False, "reason": f"system_settings import failed: {e}"}

    pid = str(provider_id or "").strip()
    if pid:
        provider = ss.get_ai_provider_credentials(pid)
        if not provider.get("configured") or not provider.get("api_key"):
            return None, {"enabled": False, "reason": "provider missing api_key", "provider_id": pid}
        if provider.get("enabled") is False:
            return None, {"enabled": False, "reason": f"AI provider disabled: {pid}", "provider_id": pid}
        return provider, {
            "enabled": True,
            "provider_id": provider.get("id") or pid,
            "model": provider.get("model"),
            "provider_name": provider.get("name"),
        }

    gate = ss.should_use_ai_planning("case_execution", provider_id=None)
    if not gate.get("enabled"):
        return None, {"enabled": False, "reason": gate.get("reason") or "ai planning gate disabled", **(gate or {})}
    selected = (gate.get("provider") or {}).get("id") or ss.find_case_execution_provider_id() or ""
    provider = ss.get_ai_provider_credentials(selected)
    if not provider.get("configured") or not provider.get("api_key"):
        return None, {"enabled": False, "reason": "provider missing api_key", "provider_id": selected}
    if not provider.get("enabled"):
        return None, {"enabled": False, "reason": f"AI provider disabled: {selected}", "provider_id": selected}
    if not provider.get("case_execution_use"):
        return None, {
            "enabled": False,
            "reason": "未找到「可用 + 用例」的大模型（请到密钥配置 → 大模型 Key 设置）",
            "provider_id": selected,
        }
    return provider, {
        "enabled": True,
        "provider_id": provider.get("id"),
        "model": provider.get("model"),
        "provider_name": provider.get("name"),
    }
