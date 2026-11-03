"""Session-owned chat streaming. Cancelling closes the real upstream HTTP stream."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from urllib.parse import urlsplit

import httpx
import streamlit as st

from career_ui.api import operation_read_timeout
from career_ui.chat_details import render_chat_details, render_knowledge_notice
from career_ui.citations import render_answer, render_pending_source
from career_ui.config import API_BASE_URL
from career_ui.presentation import duration_label, reply_stats_label


class ChatTask:
    """A bounded worker with no Streamlit calls or shared user credentials."""

    def __init__(self, *, prompt, conversation_id, owner, token, read_timeout, retry=False, client_factory=None,
                 web_search=False):
        self.prompt, self.owner = prompt, owner
        self._token = token
        self._read_timeout = read_timeout
        self._client_factory = client_factory or httpx.AsyncClient
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._loop = self._task = None
        self._recovered = False
        self._state = {"conversation_id": conversation_id, "content": "", "status": "running",
                       "error": "", "error_type": None, "unauthorized": False, "user_message_id": None, "message_id": None,
                       "finish_reason": None, "sources": [], "tool_calls": [], 'research_plan': None, 'tool_execution': [],
                       'progress': {'stage': 'preparing', 'label': '我在准备回复…'}, 'processing_steps': [], 'reply_stats': None,
                       'knowledge_search': None}
        self.retry = retry
        self.web_search = bool(web_search)
        self.started = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True, name="career-chat-stream")

    def start(self):
        self.thread.start()
        return self

    def snapshot(self):
        with self._lock:
            return dict(self._state)

    def _update(self, **values):
        with self._lock:
            self._state.update(values)

    def cancel(self):
        self._cancelled.set()
        with self._lock:
            loop, task = self._loop, self._task
        if loop and task and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # The worker has already shut down.

    def _run(self):
        loop = asyncio.new_event_loop()
        task = loop.create_task(self._consume())
        with self._lock:
            self._loop, self._task = loop, task
        if self._cancelled.is_set():
            task.cancel()
        try:
            loop.run_until_complete(task)
            self._update(status="complete")
        except asyncio.CancelledError:
            self._update(status="stopped")
        except Exception as exc:
            if self._cancelled.is_set():
                self._update(status="stopped")
            elif isinstance(exc, httpx.TimeoutException):
                self._update(status="failed", error="等待回复超时，请查看聊天记录后重试。", error_type="read_timeout")
            else:
                message = str(exc) if isinstance(exc, ChatFailure) else "网络连接已中断，请查看聊天记录后重试。"
                self._update(status="failed", error=message,
                             error_type=exc.code if isinstance(exc, ChatFailure) else "connection_closed")
        finally:
            if self.snapshot().get('reply_stats') is None and not self._recovered:
                self._update(reply_stats={'duration_ms': round((time.monotonic() - self.started) * 1000),
                                          'credits_used': None, 'billing_status': 'unavailable'})
            with self._lock:
                self._loop = self._task = None
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    async def _check(self, response):
        if response.status_code == 401:
            self._update(unauthorized=True)
        if response.is_error:
            await response.aread()
            try:
                detail = response.json().get("detail", "请求暂时无法完成，请重试。")
            except ValueError:
                detail = "请求暂时无法完成，请重试。"
            raise ChatFailure(detail if isinstance(detail, str) else "请求暂时无法完成，请重试。")

    async def _consume(self):
        local = urlsplit(API_BASE_URL).hostname in ("localhost", "127.0.0.1", "::1")
        async with self._client_factory(headers={"Authorization": f"Bearer {self._token}"},
                                        timeout=httpx.Timeout(self._read_timeout, connect=5), trust_env=not local) as client:
            identifier = self.snapshot()["conversation_id"]
            if not identifier:
                created = await client.post(API_BASE_URL + "/api/chat/conversations", json={"title": self.prompt[:30]})
                await self._check(created)
                identifier = created.json()["id"]
                self._update(conversation_id=identifier)
            payload = {"conversation_id": identifier, "message": self.prompt, "stream": True,
                       'web_search': self.web_search}
            if self.retry:
                history = await client.get(API_BASE_URL + f"/api/chat/conversations/{identifier}/messages")
                await self._check(history)
                rows = history.json()
                user_index = next((i for i in range(len(rows) - 1, -1, -1) if rows[i]["role"] == "user"), None)
                if user_index is not None:
                    previous = rows[user_index]
                    if previous["content"] != self.prompt:
                        raise ChatFailure("对话已有新消息，请重新载入记录后再试。")
                    self._update(user_message_id=previous["id"])
                    complete = next((row for row in reversed(rows[user_index + 1:])
                                     if row["role"] == "assistant" and not row.get("incomplete")), None)
                    if complete:
                        self._recovered = True
                        self._update(content=complete["content"], message_id=complete["id"],
                                     finish_reason=complete.get('finish_reason'), sources=complete.get('sources', []),
                                     tool_calls=complete.get('tool_calls', []), research_plan=complete.get('research_plan'),
                                     tool_execution=complete.get('tool_execution', []), processing_steps=complete.get('processing_steps', []),
                                     reply_stats=complete.get('reply_stats'), knowledge_search=complete.get('knowledge_search'))
                        return  # Recover a persisted answer instead of paying to generate it again.
                    payload["retry_message_id"] = previous["id"]
            async with client.stream("POST", API_BASE_URL + "/api/chat/completions", json=payload) as response:
                await self._check(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    value = line[6:]
                    if value == "[DONE]":
                        return
                    try:
                        event = json.loads(value)
                    except ValueError:
                        continue
                    if isinstance(event.get('reply_stats'), dict):
                        self._update(reply_stats=event['reply_stats'])
                    if isinstance(event.get('knowledge_search'), dict):
                        self._update(knowledge_search=event['knowledge_search'])
                    if "error" in event:
                        raise ChatFailure(event["error"].get("message", "回复暂时中断，请重试。"),
                                          code=event["error"].get("type") or "reply_interrupted")
                    for key in ("conversation_id", "user_message_id", "message_id"):
                        if event.get(key):
                            self._update(**{key: event[key]})
                    for key in ('sources', 'tool_calls', 'tool_execution'):
                        if isinstance(event.get(key), list):
                            self._update(**{key: event[key]})
                    if isinstance(event.get('research_plan'), dict):
                        self._update(research_plan=event['research_plan'])
                    if isinstance(event.get('progress'), dict):
                        self._update(progress=event['progress'])
                    if isinstance(event.get('processing_steps'), list):
                        self._update(processing_steps=event['processing_steps'])
                    if event.get('event') == 'answer_replace' and isinstance(event.get('content'), str):
                        self._update(content=event['content'])
                        continue
                    choices = event.get("choices") or []
                    if choices and choices[0].get("finish_reason"):
                        self._update(finish_reason=choices[0]["finish_reason"])
                    delta = choices[0].get("delta", {}).get("content", "") if choices else event.get("content", "")
                    if isinstance(delta, str) and delta:
                        with self._lock:
                            self._state["content"] += delta
                raise ChatFailure("连接在回复完成前中断，可以原地重试。", code="connection_closed")


class ChatFailure(Exception):
    def __init__(self, message, *, code="reply_interrupted"):
        super().__init__(message)
        self.code = code


def cancel_active_chat():
    task = st.session_state.pop("chat_task", None)
    if task:
        task.cancel()
    st.session_state.pop("chat_retry", None)


def begin_chat(prompt, *, retry=False):
    prompt = prompt.strip()
    if not prompt:
        return False
    old = st.session_state.get("chat_task")
    if old:
        return False
    user = st.session_state.auth_user
    task = ChatTask(prompt=prompt, conversation_id=st.session_state.conversation_id,
                    owner=str(user.get("id") or user["username"]), token=st.session_state.access_token,
                    read_timeout=operation_read_timeout("/api/chat/completions"), retry=retry,
                    web_search=bool(st.session_state.get('chat_web_search', False)))
    if not retry:
        st.session_state.chat_messages.append({"role": "user", "content": prompt})
    st.session_state.pop("chat_retry", None)
    st.session_state.chat_task = task.start()
    return True


def stop_chat_generation():
    task = st.session_state.get("chat_task")
    if task:
        task.cancel()


def toggle_chat_web_search():
    if not st.session_state.get('chat_task'):
        st.session_state['chat_web_search'] = not st.session_state.get('chat_web_search', False)


@st.fragment
def render_chat_search_controls():
    # Only the switch reruns; the native input keeps its unsent draft and focus.
    running = bool(st.session_state.get('chat_task'))
    enabled = bool(st.session_state.get('chat_web_search', False))
    with st.container(key='chat_search_controls', horizontal=True, vertical_alignment='center', gap='small'):
        st.button('联网搜索', key='chat_web_search_switch',
                  icon=':material/public:', type='primary' if enabled else 'tertiary', disabled=running,
                  on_click=toggle_chat_web_search)


def render_chat_composer(*, max_chars):
    # Keep both controls in the native pinned area so sidebar resizing and
    # mobile safe-area padding apply equally to submission and cancellation.
    running = bool(st.session_state.get("chat_task"))
    with st.bottom.container(key="chat_composer"):
        if running:
            text, action = st.columns([1, .06], gap=None, vertical_alignment="center")
            with text:
                prompt = st.chat_input("正在生成回复…", key="chat_prompt", max_chars=max_chars, disabled=True)
            with action:
                st.button("停止生成", key="stop_chat_generation", icon=":material/stop:", width=34,
                          type="tertiary", on_click=stop_chat_generation)
        else:
            prompt = st.chat_input("和简面职说聊聊…", key="chat_prompt", max_chars=max_chars)
        render_chat_search_controls()
    return prompt


@st.fragment(run_every=.25)
def render_live_chat():
    task = st.session_state.get("chat_task")
    if not task:
        return
    user = st.session_state.auth_user
    if task.owner != str(user.get("id") or user["username"]):
        cancel_active_chat()
        return
    state = task.snapshot()
    if state["conversation_id"]:
        st.session_state.conversation_id = state["conversation_id"]
    if state["status"] != "running":
        if state["unauthorized"]:
            from career_ui.session import reset_login_state
            reset_login_state()
        if state["user_message_id"]:
            for message in reversed(st.session_state.chat_messages):
                if message["role"] == "user":
                    message["id"] = state["user_message_id"]
                    break
        if state["content"] or state.get('tool_calls') or state.get('research_plan') or state.get('tool_execution'):
            st.session_state.chat_messages.append({"role": "assistant", "content": state["content"],
                                                   "id": state["message_id"], "incomplete": state["status"] != "complete",
                                                   "finish_reason": state.get("finish_reason"),
                                                   'interruption_reason': state.get('error_type'),
                                                   "sources": state.get('sources', []), 'tool_calls': state.get('tool_calls', []),
                                                   'research_plan': state.get('research_plan'), 'tool_execution': state.get('tool_execution', []),
                                                   'processing_steps': state.get('processing_steps', []),
                                                   'reply_stats': state.get('reply_stats'),
                                                   'knowledge_search': state.get('knowledge_search')})
        if state["status"] in ("failed", "stopped"):
            st.session_state.chat_retry = {"prompt": task.prompt, "error": state["error"], "stopped": state["status"] == "stopped"}
        st.session_state.pop("chat_task", None)
        st.rerun(scope="app")
    with st.chat_message("assistant"):
        render_chat_progress(state, elapsed=time.monotonic() - task.started)
        render_chat_details(state, key='live', section='tools')
        render_knowledge_notice(state)
        if state["content"]:
            render_answer(state, key='live')
        render_chat_details(state, key='live', section='sources')


def render_chat_progress(state, *, elapsed):
    from html import escape
    label = str((state.get('progress') or {}).get('label') or '我在准备回复…')
    st.html(f'<div class="chat-progress" role="status"><span class="chat-progress-dot"></span>'
            f'<span>{escape(label)}</span><small>{duration_label(elapsed)}</small></div>')


def render_chat_history():
    from career_ui.chat_viewport import preserve_chat_viewport
    with st.container(key='chat_history'):
        preserve_chat_viewport()
        _render_chat_history()


def _render_chat_history():
    for index, message in enumerate(st.session_state.chat_messages):
        with st.chat_message(message["role"]):
            if message['role'] == 'assistant':
                render_chat_details(message, key=message.get('id') or f'history_{index}', section='tools')
                render_knowledge_notice(message)
            if message.get("incomplete"):
                if message.get('content', '').strip():
                    with st.expander("上次中断的回复"):
                        render_answer(message, key=message.get('id') or f'history_{index}')
            else:
                if message['role'] == 'assistant':
                    render_answer(message, key=message.get('id') or f'history_{index}')
                else:
                    st.markdown(message["content"])
            if message.get("finish_reason") == "length":
                st.caption("回复已达到单次输出上限，内容可能未完。可以发送“继续”接着回答。")
            if message['role'] == 'assistant':
                stats = reply_stats_label(message.get('reply_stats'))
                if stats:
                    st.caption(stats)
                elif message.get('content'):
                    st.caption('耗时未记录 · 积分未记录')
                render_chat_details(message, key=message.get('id') or f'history_{index}', section='sources')
    if st.session_state.get("chat_task"):
        render_live_chat()
    retry = st.session_state.get("chat_retry")
    if retry and not st.session_state.get("chat_task"):
        with st.container(key="chat_retry_notice"):
            description, action = st.columns([5, 1.5], vertical_alignment="center")
            description.caption("已停止生成，已产生的用量仍会结算。" if retry["stopped"] else retry["error"])
            if action.button("重新生成" if retry["stopped"] else "重试", key="retry_chat_generation", type="tertiary"):
                begin_chat(retry["prompt"], retry=True)
                st.rerun()
    render_pending_source()
