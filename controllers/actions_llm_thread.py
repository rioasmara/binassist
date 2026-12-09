#!/usr/bin/env python3

import asyncio
import json
import re
import time
import uuid
from typing import List, Dict, Any
import httpx
from PySide6.QtCore import QThread, Signal
from ..services.models.llm_models import ToolCall, ChatRequest, ChatMessage, MessageRole

try:
    import binaryninja as bn
    log = bn.log.Logger(0, "BinAssist")
except ImportError:
    class MockLog:
        @staticmethod
        def log_info(msg): print(f"[BinAssist] INFO: {msg}")
        @staticmethod
        def log_error(msg): print(f"[BinAssist] ERROR: {msg}")
        @staticmethod
        def log_warn(msg): print(f"[BinAssist] WARN: {msg}")
        @staticmethod
        def log_debug(msg): print(f"[BinAssist] DEBUG: {msg}")
    log = MockLog()


class ActionsLLMThread(QThread):
    response_chunk = Signal(str)
    response_complete = Signal()
    response_error = Signal(str)
    tool_calls_detected = Signal(list)
    stop_reason_received = Signal(str)

    def __init__(self, messages: List[Dict[str, Any]], provider_config: dict, llm_factory, action_tools: List[Dict[str, Any]] = None):
        super().__init__()
        self.messages = messages
        self.provider_config = provider_config
        self.llm_factory = llm_factory
        self.action_tools = action_tools or []
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def run(self):
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._async_query())
            finally:
                loop.close()
        except Exception as e:
            if not self.cancelled:
                log.log_error(f"ActionsLLMThread error: {e}")
                self.response_error.emit(str(e))

    def _get_valid_tool_names(self) -> set:
        valid = set()
        for t in self.action_tools:
            if isinstance(t, dict):
                fn = t.get("function", t)
                if isinstance(fn, dict) and "name" in fn:
                    valid.add(fn["name"])
            elif hasattr(t, "name"):
                valid.add(t.name)
        return valid

    def _build_prompt(self, base_messages: List[ChatMessage]) -> List[ChatMessage]:
        raw = "\n".join(m.content for m in base_messages if m.role == MessageRole.USER)
        blocks = re.findall(r"```[a-zA-Z0-9_]*\n(.*?)```", raw, re.DOTALL)
        code = "\n\n".join(b.strip() for b in blocks if b.strip()) if blocks else raw
        if len(code) > 2500:
            code = code[:2500] + "\n// ...\n"

        instr = (
            "\n\nAnalyze the C code above and suggest meaningful renames for the function, local variables, and variable types.\n"
            "Output ONLY a valid JSON array of tuples with no markdown formatting and no extra commentary.\n"
            "Example output format:\n"
            '[["fn","sub_401000","parse_config_header",0.92,"Reads magic bytes and version from buffer"],'
            '["var","var_18","bytes_read",0.88,"Stores return count from fread"],'
            '["type","arg1","int64_t","uint8_t *",0.90,"Dereferenced as byte array"]]\n\n'
            "JSON output:"
        )
        prompt = f"/no_think\nCode:\n```c\n{code}\n```{instr}"
        log.log_info(f"Prepared prompt: {len(prompt)} chars")
        return [ChatMessage(role=MessageRole.USER, content=prompt)]

    def _sanitize_args(self, tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        c = dict(args)
        try:
            val = float(c.get("confidence", 0.85))
            if val > 1.0:
                val /= 100.0
            elif val <= 0.0:
                val = 0.85
            c["confidence"] = max(0.05, min(1.0, round(val, 2)))
        except Exception:
            c["confidence"] = 0.85

        rat = c.get("rationale") or c.get("reasoning") or "AI analysis"
        c["rationale"] = rat
        c["reasoning"] = rat

        if tool_name in ("rename_function", "rename_variable"):
            c.setdefault("suggested_name", c.get("new_name", ""))
            c.setdefault("new_name", c.get("suggested_name", ""))
        elif tool_name == "retype_variable":
            c.setdefault("suggested_type", c.get("new_type", ""))
            c.setdefault("new_type", c.get("suggested_type", ""))
        return c

    def _make_tc(self, name: str, args: Dict[str, Any]) -> ToolCall:
        return ToolCall(id=f"call_{uuid.uuid4().hex[:8]}", name=name, arguments=self._sanitize_args(name, args))

    def _parse_response(self, text: str) -> List[ToolCall]:
        # Strip complete <think>...</think> blocks first
        cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        # If <think> was opened but never closed (truncated by max_tokens), strip everything after <think>
        if "<think>" in cleaned:
            cleaned = cleaned.split("<think>", 1)[0].strip()
        if not cleaned:
            cleaned = text

        valid = self._get_valid_tool_names()
        calls = []
        seen = set()

        def _add(tc: ToolCall):
            if valid and tc.name not in valid:
                return
            key_target = tc.arguments.get("current_name") or tc.arguments.get("variable_name") or str(tc.arguments)
            sig = f"{tc.name}:{key_target}"
            if sig not in seen:
                seen.add(sig)
                calls.append(tc)

        # 1. Parse tuple arrays: ["fn", "old", "new", 0.9, "reason"]
        for m in re.finditer(r'\[\s*"(fn|func|var|type|retype|rename_function|rename_variable|retype_variable)"\s*,[^\]]+\]', cleaned):
            try:
                arr = json.loads(m.group(0))
                k = arr[0].lower()
                if k in ("fn", "func", "rename_function") and len(arr) >= 3:
                    _add(self._make_tc("rename_function", {"current_name": str(arr[1]), "suggested_name": str(arr[2]), "confidence": arr[3] if len(arr) > 3 else 0.9, "rationale": str(arr[4]) if len(arr) > 4 else "Function purpose"}))
                elif k in ("var", "rename_variable") and len(arr) >= 3:
                    _add(self._make_tc("rename_variable", {"current_name": str(arr[1]), "suggested_name": str(arr[2]), "confidence": arr[3] if len(arr) > 3 else 0.85, "rationale": str(arr[4]) if len(arr) > 4 else "Variable role"}))
                elif k in ("type", "retype", "retype_variable") and len(arr) >= 4:
                    _add(self._make_tc("retype_variable", {"variable_name": str(arr[1]), "current_type": str(arr[2]), "suggested_type": str(arr[3]), "confidence": arr[4] if len(arr) > 4 else 0.9, "rationale": str(arr[5]) if len(arr) > 5 else "Type inferred"}))
            except Exception:
                pass

        # 2. Parse standard JSON objects (even if truncated at the end)
        for m in re.finditer(r'"name"\s*:\s*"([^"]+)"(.*?)(?=\{"name"|$)', cleaned, re.DOTALL):
            tname = m.group(1)
            frag = m.group(2)
            adict = {}
            for kv in re.finditer(r'"(current_name|suggested_name|new_name|current_type|suggested_type|new_type|variable_name|function_name|rationale|reasoning)"\s*:\s*"([^"]*)"', frag):
                adict[kv.group(1)] = kv.group(2)
            cm = re.search(r'"confidence"\s*:\s*([0-9.]+)', frag)
            if cm:
                try:
                    adict["confidence"] = float(cm.group(1))
                except Exception:
                    pass
            if adict:
                _add(self._make_tc(tname, adict))

        return calls

    async def _async_query(self):
        try:
            if self.cancelled:
                return

            if isinstance(self.provider_config, dict):
                self.provider_config["timeout"] = 600.0

            try:
                import openai
                for cname in ("OpenAI", "AsyncOpenAI"):
                    cls_obj = getattr(openai, cname, None)
                    if cls_obj and not getattr(cls_obj, "_ba_patched", False):
                        orig = cls_obj.__init__
                        def _wrap(o):
                            def _init(s, *a, **kw):
                                kw["timeout"] = httpx.Timeout(600.0, connect=30.0, read=600.0, write=60.0, pool=60.0)
                                return o(s, *a, **kw)
                            return _init
                        cls_obj.__init__ = _wrap(orig)
                        cls_obj._ba_patched = True
            except Exception:
                pass

            provider = self.llm_factory.create_provider(self.provider_config)
            model_name = self.provider_config.get("model", "")
            role_map = {"system": MessageRole.SYSTEM, "user": MessageRole.USER, "assistant": MessageRole.ASSISTANT}
            base_msgs = [ChatMessage(role=role_map[m["role"]], content=m["content"]) for m in self.messages if m.get("role") in role_map]

            req = ChatRequest(
                messages=self._build_prompt(base_msgs),
                model=model_name,
                tools=None,
                stream=True,
                temperature=0.2,
                max_tokens=4096
            )

            full_response = ""
            t0 = time.time()
            stream = provider.chat_completion_stream(req)
            try:
                async for chunk in stream:
                    if self.cancelled:
                        return
                    if hasattr(chunk, "content") and chunk.content:
                        if not full_response:
                            log.log_info(f"First chunk after {time.time() - t0:.2f}s")
                        full_response += chunk.content
            except Exception as se:
                log.log_warn(f"Stream ended after {len(full_response)} chars ({se})")
                if not full_response.strip():
                    raise se
            finally:
                try:
                    if hasattr(stream, "aclose"):
                        await stream.aclose()
                except Exception:
                    pass

            if full_response.strip():
                log.log_info(f"Raw LLM response ({len(full_response)} chars): {full_response!r}")
                calls = self._parse_response(full_response)
                if calls:
                    log.log_info(f"Recovered {len(calls)} tool calls!")
                    for tc in calls:
                        log.log_info(f"  -> {tc.name}: {tc.arguments}")
                    self.tool_calls_detected.emit(calls)
                    return

            if not self.cancelled:
                self.response_complete.emit()

        except Exception as e:
            if not self.cancelled:
                log.log_error(f"ActionsLLMThread error: {e}")
                self.response_error.emit(f"LLM query failed: {str(e)}")


class ActionsToolExecutorThread(QThread):
    tool_execution_complete = Signal(list, list)
    tool_execution_error = Signal(str)

    def __init__(self, tool_registry, tool_calls: List[ToolCall], parent=None):
        super().__init__(parent)
        self.tool_registry = tool_registry
        self.tool_calls = tool_calls
        self.tool_results = []

    def run(self):
        try:
            for tc in self.tool_calls:
                res = self.tool_registry.execute_tool(tc)
                self.tool_results.append(res)
                if res.success:
                    log.log_info(f"Tool {tc.name} succeeded")
                else:
                    log.log_warn(f"Tool {tc.name} failed: {res.error}")
            self.tool_execution_complete.emit(self.tool_calls, self.tool_results)
        except Exception as e:
            log.log_error(f"Executor error: {e}")
            self.tool_execution_error.emit(str(e))