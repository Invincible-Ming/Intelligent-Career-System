"""A one-question-at-a-time practice surface with editable local speech transcripts."""
import html
import time
from base64 import b64encode
from datetime import datetime
from uuid import uuid4

import streamlit as st
from streamlit.errors import StreamlitAPIException

from career_ui.api import LONG_TIMEOUT, APIError, request_api
from career_ui.audio_recorder import audio_answer
from career_ui.endpoints import get_runs
from career_ui.fragments import fragment_data, invalidate_fragment_data
from career_ui.links import public_backend_base
from career_ui.pager import dots_html

BASE = "/api/interview-sessions"
MODES = {"文字回答": "文字面试", "语音对话": "语音面试"}


def _rerun():
    # A restored widget event can also arrive during a full-page render.
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def _refresh():
    for key in ("mock_history", "mock_plans", "mock_current", "mock_options"):
        invalidate_fragment_data(key)


def _save_state(response):
    st.session_state.mock_interview_id = response["id"]
    _refresh()


def _progress_html(done: int, total: int) -> str:
    """Custom bar: grows on mount, thickens and enlarges its head on hover."""
    total = max(1, total)
    pct = max(0.0, min(100.0, done / total * 100))
    return (
        f'<div class="mock-progress" role="progressbar" aria-valuenow="{done}" '
        f'aria-valuemin="0" aria-valuemax="{total}" '
        f'aria-label="第 {done} 题，共 {total} 题" title="第 {done} / {total} 题">'
        '<div class="mock-progress-track">'
        f'<span class="mock-progress-fill" style="--mock-progress:{pct:.1f}%"></span>'
        '</div></div>'
    )


def _score_block(turn):
    """Total score plus three thin bars. Reads existing fields; no grade labels."""
    result = turn["feedback"]
    dims = (("内容准确性", result["accuracy"]), ("表达清晰度", result["clarity"]), ("逻辑结构", result["structure"]))
    bars = "".join(
        f'<div class="mock-dim"><span class="mock-dim-name">{html.escape(name)}</span>'
        f'<span class="mock-dim-track"><i style="width:{max(0.0, min(100.0, float(value))):.1f}%"></i></span>'
        f'<span class="mock-dim-value">{value:g}</span></div>'
        for name, value in dims)
    focus = (result.get("improvements") or [result.get("comment", "")])[0]
    st.html(
        '<div class="mock-score">'
        f'<div class="mock-score-total"><strong>{result["score"]:g}</strong><span>/100</span><em>本题评分</em></div>'
        f'<p class="mock-score-focus">{html.escape(focus)}</p>'
        f'<div class="mock-dims">{bars}</div>'
        "</div>")


def _feedback_details(turn, *, inline_answer=False):
    """Strengths, improvements and the example — never the score a second time.

    ``inline_answer`` keeps the original question and answer in the page flow
    (practising) instead of behind a disclosure (the full review after finishing,
    where several turns would otherwise make one very long page).
    """
    result = turn["feedback"]
    st.markdown("**做得好的地方**")
    for point in result["strengths"]:
        st.write("· " + point)
    st.markdown("**下次可以这样改进**")
    for point in result["improvements"]:
        st.write("· " + point)
    st.markdown("**参考表达**")
    st.write(result["example_answer"])
    st.caption("参考表达需要结合你的真实经历调整。")
    if inline_answer:
        st.markdown(f"**原题**\n\n{turn['question']}")
        st.markdown(f"**你当时的回答**\n\n{turn['answer']}")
    else:
        with st.expander("查看本题原题与你当时的回答"):
            st.markdown(f"**题目**\n\n{turn['question']}")
            st.markdown(f"**你的回答**\n\n{turn['answer']}")


def _feedback_body(turn):
    """One complete turn: heading, the score block, then the detail text."""
    st.markdown(f'<div class="mock-feedback-q">第 {turn["number"]} 题</div>', unsafe_allow_html=True)
    _score_block(turn)
    _feedback_details(turn)


def _feedback_panel(identifier, turn):
    """The only feedback surface while practising: a title row plus inline detail.

    Not an st.expander on purpose — the toggle is a tertiary text button whose
    label states what the next click does, and the body expands in the flow so
    the score is not framed like a second dropdown next to the answers one.
    """
    open_key = "mock_feedback_open_" + identifier
    opened = bool(st.session_state.get(open_key))
    with st.container(key="mock_feedback_head"):
        title, action = st.columns([5, 1.1], gap="small", vertical_alignment="center")
        title.html(f'<div class="mock-feedback-title">本题反馈<span>第 {turn["number"]} 题</span></div>')
        if action.button("收起反馈" if opened else "查看反馈", key="mock_feedback_toggle_" + identifier,
                         type="tertiary", use_container_width=True):
            st.session_state[open_key] = not opened
            _rerun()
    _score_block(turn)
    if opened:
        _feedback_details(turn, inline_answer=True)


def _go_home():
    for key in ("mock_interview_id", "mock_setup_mode", "mock_resume_target"):
        st.session_state.pop(key, None)
    invalidate_fragment_data("mock_current")
    _rerun()


def _open_practice(identifier, mode):
    st.session_state.setdefault("mock_practice_modes", {})[identifier] = mode
    st.session_state.mock_interview_id = identifier
    st.session_state.pop("mock_resume_target", None)
    st.session_state.pop("mock_setup_mode", None)
    invalidate_fragment_data("mock_current")
    _rerun()


def _mode_picker(options, *, resume=None):
    st.html('<div class="mock-entry-heading"><h2>'
            + ("选择这次的练习方式" if resume else "开始一场模拟面试")
            + '</h2><p>用文字梳理思路，或像真实面试一样开口回答。</p></div>')
    for column, (mode, label), icon, description in zip(
            st.columns(2, gap="medium"), MODES.items(), ("edit_note", "mic"),
            ("逐题作答，提交后查看评分与改进建议。", "面试官读题，你来回答，自动转写并点评。"), strict=True):
        with column, st.container(key="mock_entry_" + ("text" if mode == "文字回答" else "voice"), border=True):
            shape = ('<path d="m14 4 6 6M4 20l4-1 12-12a2 2 0 0 0-4-4L4 15v5Z"/>'
                     if mode == "文字回答" else '<rect x="9" y="3" width="6" height="11" rx="3"/>'
                     '<path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-4 0h8"/>')
            images = "".join(
                f'<img class="mock-mode-{scheme}" alt="" src="data:image/svg+xml;base64,'
                + b64encode((f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
                             f'stroke="{color}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
                             + shape + '</svg>').encode()).decode() + '">'
                for scheme, color in (("light", "#31594c"), ("dark", "#a3c8b3")))
            st.html(f'<div class="mock-mode-icon" aria-hidden="true">{images}</div>'
                    f'<h3 class="mock-mode-title">{label}</h3><p class="mock-mode-description">{description}</p>')
            unavailable = mode == "语音对话" and not options["asr"]["available"]
            # Both modes are equal choices: same neutral button, emphasis on hover.
            if st.button("进入" + label, key="mock_choose_" + icon, icon=f":material/{icon}:",
                         disabled=unavailable, use_container_width=True, type="secondary"):
                if resume:
                    _open_practice(resume, mode)
                st.session_state.mock_setup_mode = mode
                _rerun()
            if unavailable:
                st.caption("本地语音识别尚未就绪")


def _setup(mode):
    if st.button("返回模拟面试", key="mock_setup_back", icon=":material/arrow_back:", type="tertiary"):
        _go_home()
    st.subheader(MODES[mode])
    plans = fragment_data("mock_plans", lambda: get_runs(task_type="interview", status="completed", limit=20))
    plans = [row for row in plans if (row.get("result") or {}).get("questions")]
    if not plans:
        st.info("先在「面试题库」中选择岗位匹配报告并生成题目，再回来开始模拟面试。")
        return
    by_id = {row["run_id"]: row for row in plans}
    with st.container(key="mock_setup"):
        chosen = st.selectbox("选择面试题库", list(by_id), key="mock_source_plan",
            format_func=lambda value: ((by_id[value].get("result") or {}).get("job_title", "目标岗位")
                                      + " · " + by_id[value]["created_at"][:10]))
        available = len(by_id[chosen]["result"]["questions"])
        count = st.select_slider("本次练习题数", options=list(range(1, available + 1)),
                                 value=min(5, available), key=f"mock_count_{chosen}")
        st.caption("语音转写在本机完成；每题点评使用当前对话模型，按现有 Token 规则扣积分。")
        if st.button("开始" + MODES[mode], type="primary", icon=":material/play_arrow:", key="mock_start"):
            signature = (chosen, count)
            pending = st.session_state.get("mock_start_request")
            if not pending or pending["signature"] != signature:
                pending = {"signature": signature, "request_id": str(uuid4())}
                st.session_state.mock_start_request = pending
            with st.spinner("正在准备本次练习…"):
                response = request_api("POST", BASE, json={"request_id": pending["request_id"],
                                        "plan_run_id": chosen, "question_count": count})
            _refresh()
            st.session_state.pop("mock_start_request", None)
            _open_practice(response["id"], mode)


def _submit_answer(practice, answer, *, request_id=None):
    identifier, version = practice["id"], practice["version"]
    signature = (identifier, version, answer)
    pending = st.session_state.get("mock_answer_request")
    if not pending or pending["signature"] != signature:
        pending = {"signature": signature, "request_id": request_id or str(uuid4())}
        st.session_state.mock_answer_request = pending
    with st.spinner("我在阅读你的回答，整理反馈…"):
        response = request_api("POST", BASE + f"/{identifier}/answers", timeout=LONG_TIMEOUT,
            json={"request_id": pending["request_id"], "version": version, "answer": answer})
    _save_state(response)
    st.session_state.pop("mock_answer_request", None)


def _spoken_prompt(practice):
    parts = []
    if practice["turns"]:
        last = practice["turns"][-1]["feedback"]
        parts.append(last["comment"])
        parts.append("可以改进的地方是：" + "；".join(last["improvements"][:2]))
    if practice["question"]:
        question = practice["question"]
        parts.append(f"第{question['number']}题：{question['text']}")
    else:
        report = practice["report"]
        parts.append(f"本次面试练习结束，你完成了{practice['answered_count']}道题。")
        if report and report.get("score") is not None:
            parts.append(f"练习均分为{report['score']}分。你可以在页面查看每道题的详细反馈。")
    # Newlines mark topic boundaries for the TTS model's own prosody; no
    # client-side segment assembly or timer-driven pauses are applied.
    return "\n".join(parts)


VOICE_PARAM = "tts_voice"
VOICE_PREVIEW_TEXT = "你好，我是你的模拟面试官。我们先从一道题开始，请介绍一下你自己。"


def _voice_choices(options):
    return options.get("tts", {}).get("voices") or []


def _current_voice(options):
    choices = _voice_choices(options)
    if not choices:
        return ""
    ids = [item["id"] for item in choices]
    default = options.get("tts", {}).get("default_voice") or ids[0]
    # The query parameter survives a browser refresh, so the chosen voice does
    # not silently fall back to the provider default on every reload.
    saved = st.query_params.get(VOICE_PARAM) or st.session_state.get("mock_tts_voice")
    return saved if saved in ids else default


def _voice_picker(options, identifier):
    """One quiet row above the recorder: choose a provider voice and preview it."""
    choices = _voice_choices(options)
    if not choices:
        return ""
    ids = [item["id"] for item in choices]
    # Local Qwen3-TTS speakers carry a Chinese display name; MiMo presets use
    # their own Chinese id. Both come from /options, never from hardcoded lists.
    labels = {item["id"]: item.get("name") or f"{item['id']} · {item['label'].split(' · ')[-1]}"
              for item in choices}
    current = _current_voice(options)
    just_previewed = False
    with st.container(key="mock_voice_settings"):
        st.caption("面试官音色")
        control, preview = st.columns([5.2, 1], gap="small", vertical_alignment="center")
        selected = control.segmented_control("面试官音色", options=ids, default=current,
                                             format_func=labels.get,
                                             key=f"mock_tts_voice_{identifier}",
                                             label_visibility="collapsed")
        if preview.button("试听", key=f"mock_tts_preview_{identifier}", type="tertiary",
                          use_container_width=True):
            voice = selected or current
            with st.spinner("正在合成试听音频…"):
                try:
                    ticket = request_api("POST", BASE + f"/{identifier}/speech-ticket",
                                         json={"text": VOICE_PREVIEW_TEXT, "voice": voice})
                    wav = request_api("POST", ticket["path"], json={"text": VOICE_PREVIEW_TEXT},
                                      raw=True, timeout=LONG_TIMEOUT)
                except (APIError, KeyError, TypeError) as exc:
                    st.warning(f"试听合成失败：{exc}")
                    wav = None
            if wav:
                st.session_state.mock_tts_preview = wav
                just_previewed = True
        clip = st.session_state.get("mock_tts_preview")
        if clip:
            st.audio(clip, format="audio/wav", autoplay=just_previewed)
    voice = selected or current
    if voice != current:
        st.session_state.mock_tts_voice = voice
        st.query_params[VOICE_PARAM] = voice
        st.session_state.pop("mock_tts_preview", None)
    return voice


def _speech_url(practice, text, options, voice):
    """One capability URL per (prompt, voice); re-renders must not re-mint it.

    The ticket carries no access token and costs no synthesis call. Cached in
    the Streamlit session so a rerun (or a second 重听题目) reuses the same URL,
    which the backend serves from its in-process audio cache. Works for both
    the local Qwen3-TTS and the cloud MiMo provider.
    """
    tts_options = options.get("tts", {})
    if (tts_options.get("provider") == "local" or not tts_options.get("voices")
            or not voice):
        return ""
    identifier = practice["id"]
    cache_key = "mock_speech_ticket_" + identifier
    cached = st.session_state.get(cache_key)
    base = public_backend_base()
    if (isinstance(cached, dict) and cached.get("text") == text and cached.get("voice") == voice
            and cached.get("provider") == tts_options.get("provider") and cached.get("base") == base
            and cached.get("expires_at", 0) > time.time() + 30):
        return cached["url"]
    try:
        result = request_api("POST", BASE + f"/{identifier}/speech-ticket",
                             json={"text": text, "voice": voice})
        url = base + result["path"]
        st.session_state[cache_key] = {"text": text, "voice": voice, "url": url, "base": base,
                                       "provider": result["provider"], "expires_at": result["expires_at"]}
    except (APIError, KeyError, TypeError):
        return ""  # local browser TTS remains the fallback
    return url


def _voice_turn(practice, options, draft_key, voice):
    identifier, version = practice["id"], practice["version"]
    event_key = "mock_voice_event_" + identifier
    event = st.session_state.get(event_key) or {}
    current = event.get("version") == version
    if current and event.get("status") == "processing":
        event.update(status="failed", error="上次处理被中断，请刷新进度后重试。")
    speech_text = _spoken_prompt(practice)
    audio, metadata = audio_answer(key="mock_voice_pcm_" + identifier,
        max_seconds=options["asr"]["max_seconds"], max_upload_mb=options["asr"]["max_upload_mb"],
        voice_mode=True, turn=version, speech_text=speech_text,
        speech_url=_speech_url(practice, speech_text, options, voice),
        speech_timeout=options.get("tts", {}).get("timeout_seconds", 315),
        question_text=practice["question"]["text"] if practice["question"] else "本次练习已完成",
        speech_kind="feedback" if practice["turns"] else "question",
        # ASR and review run in one synchronous Streamlit script run, so the
        # avatar gets a single honest "processing" phase instead of claiming
        # "reviewing" while transcription is still happening.
        stage="processing" if current and event.get("status") == "queued" else "",
        busy=current and event.get("status") == "queued", terminal=practice["status"] != "active",
        notice=event.get("error", "") if current and event.get("status") == "failed" else "")
    if metadata.get("status") == "speech_refresh" and metadata.get("turn") == version:
        refresh_key = "mock_speech_refresh_" + identifier
        refresh_id = metadata.get("refresh_id")
        if refresh_id and st.session_state.get(refresh_key) != refresh_id:
            st.session_state[refresh_key] = refresh_id
            st.session_state.pop("mock_speech_ticket_" + identifier, None)
            _rerun()
    if practice["status"] != "active":
        return
    recording_id = metadata.get("recording_id")
    if audio is not None and metadata.get("turn") == version and recording_id and event.get("recording_id") != recording_id:
        event = {"version": version, "recording_id": recording_id, "request_id": str(uuid4()),
                 "status": "queued", "audio": audio}
        st.session_state[event_key] = event
        _rerun()
    if current and event.get("status") == "failed":
        st.warning(event.get("error") or "这次语音回答未处理完成。")
        if st.button("重试这次回答", key=f"mock_voice_retry_{identifier}_{version}"):
            event.update(status="queued", error="")
            _rerun()
    if event.get("version") != version or event.get("status") != "queued":
        return
    event["status"] = "processing"
    try:
        if "answer" not in event:
            with st.spinner("正在本机把你的回答转成文字…"):
                result = request_api("POST", BASE + f"/{identifier}/transcribe", timeout=LONG_TIMEOUT,
                    files={"file": ("answer.wav", event["audio"], "audio/wav")})
            event["answer"] = result["text"].strip()
            event.pop("audio", None)
        st.session_state[draft_key] = event["answer"]
        if not event["answer"] or len(event["answer"]) > options["max_answer_chars"]:
            event.update(status="failed", error="这段回答为空或超过 4000 字，请切换文字回答修改后提交。")
            _rerun()
        _submit_answer(practice, event["answer"], request_id=event["request_id"])
        event.update(status="completed", error="")
        event.pop("audio", None)
        _rerun()
    except APIError as exc:
        event.update(status="failed", error=str(exc))
        _rerun()


def _answer(practice, options, mode):
    """Only the answering area. Question text lives above, in one column."""
    identifier, version = practice["id"], practice["version"]
    draft_key = f"mock_answer_{identifier}_{version}"
    terminal = practice["status"] != "active"
    if mode == "语音对话":
        if options["asr"]["available"]:
            voice = _voice_picker(options, identifier)
            _voice_turn(practice, options, draft_key, voice)
        else:
            if practice["question"]:
                st.html(f'<div class="mock-question">{html.escape(practice["question"]["text"])}</div>')
            st.info("本地语音识别尚未就绪，可以先用文字回答。")
        if terminal:
            return
        transcript = st.session_state.get(draft_key, "")
        if transcript:
            with st.expander("查看本题转写"):
                st.write(transcript)
                st.caption("如需编辑，可返回入口，选择文字面试继续本次练习。")
        return
    if terminal:
        return
    with st.form(f"mock_answer_form_{identifier}_{version}", border=False):
        answer = st.text_area("你的回答", key=draft_key, height=180, max_chars=options["max_answer_chars"],
                              placeholder="结合真实经历，讲清背景、你的做法和结果…")
        left, right = st.columns([4, 1.2], vertical_alignment="center")
        left.caption(f"最多 {options['max_answer_chars']} 字")
        submit = right.form_submit_button("提交回答", type="primary", use_container_width=True)
    if submit:
        answer = answer.strip()
        if not answer or len(answer) > options["max_answer_chars"]:
            st.warning("请填写回答，且控制在 4000 字以内。")
            return
        _submit_answer(practice, answer)
        _rerun()


def _history_list(history):
    title, refresh = st.columns([5, 1], vertical_alignment="center")
    title.subheader("我的练习")
    if refresh.button("刷新", key="mock_history_refresh", icon=":material/refresh:", type="tertiary"):
        _refresh()
        _rerun()
    if not history:
        st.caption("还没有练习记录，选择上面的方式开始。")
        return
    page = min(st.session_state.get("mock_history_page", 0), (len(history) - 1) // 5)
    for row in history[page * 5:(page + 1) * 5]:
        active = row["status"] == "active"
        date = datetime.fromisoformat(row["created_at"]).astimezone().strftime("%m/%d %H:%M")
        with st.container(key="mock_record_" + row["id"]):
            detail, action = st.columns([5, 1], vertical_alignment="center")
            detail.html('<div class="mock-record-title">' + html.escape(row["title"]) + '</div>'
                        f'<div class="mock-record-meta"><span class="mock-record-status {"active" if active else "ended"}">'
                        + ("进行中" if active else "已结束")
                        + f'</span><span>{row["answered_count"]} / {row["question_count"]} 题</span><span>{date}</span></div>')
            if action.button("继续练习" if active else "查看报告", key="mock_open_" + row["id"], use_container_width=True):
                mode = st.session_state.get("mock_practice_modes", {}).get(row["id"])
                if not active:
                    _open_practice(row["id"], mode if mode in MODES else "文字回答")
                st.session_state.mock_resume_target = row["id"]
                _rerun()
    if len(history) > 5:
        previous, position, following = st.columns([1, 3, 1], vertical_alignment="center")
        if previous.button("上一页", key="mock_history_previous", disabled=page == 0):
            st.session_state.mock_history_page = page - 1
            _rerun()
        position.caption(f"第 {page + 1} / {(len(history) + 4) // 5} 页 · 最近 {len(history)} 次练习")
        if following.button("下一页", key="mock_history_next", disabled=(page + 1) * 5 >= len(history)):
            st.session_state.mock_history_page = page + 1
            _rerun()


def _dots_html(total: int, current: int) -> str:
    # Same control as the weekly plan; see career_ui/pager.py.
    return dots_html(total, current, noun="题")


@st.fragment
def _review_pager(identifier: str, turns: list) -> None:
    """Show one answer at a time: arrows step, dots show position.

    A fragment of its own so paging repaints only this block and leaves the
    voice iframe (朗读总结) untouched.
    """
    key = f"mock_review_page_{identifier}"
    total = len(turns)
    current = min(max(int(st.session_state.get(key, 0)), 0), total - 1)
    st.session_state[key] = current
    _feedback_body(turns[current])
    # Controls sit under the answer, not above it.
    with st.container(key="mock_pager"):
        left, dots, right = st.columns([2, 3, 2], vertical_alignment="center")
        if left.button("上一题", icon=":material/chevron_left:", type="secondary",
                       key=f"mock_review_prev_{identifier}", disabled=current == 0,
                       use_container_width=True):
            st.session_state[key] = current - 1
            _rerun()
        dots.html(_dots_html(total, current))
        if right.button("下一题", icon=":material/chevron_right:", type="secondary",
                        key=f"mock_review_next_{identifier}", disabled=current >= total - 1,
                        use_container_width=True):
            st.session_state[key] = current + 1
            _rerun()


def _after_answer(practice, terminal):
    """One brief feedback entry while practising; full review only after finishing."""
    turns = practice["turns"]
    if terminal:
        report = practice["report"]
        with st.container(key="mock_report_summary"):
            a, b, c = st.columns(3)
            a.metric("本次练习均分", f"{report['score']:g} / 100" if report["score"] is not None else "尚未作答")
            b.metric("完成题目", f"{report['answered']} / {report['total']}")
            minutes, seconds = divmod(report["duration_seconds"], 60)
            c.metric("练习用时", f"{minutes} 分 {seconds} 秒" if minutes else f"{seconds} 秒")
        if report["improvements"]:
            with st.container(key="mock_report_improve"):
                st.markdown("**下次练习，优先改进这些地方**")
                for point in report["improvements"]:
                    st.write("· " + point)
        if turns:
            with st.container(key="mock_report_answers"):
                st.markdown(f"**本次回答 · {len(turns)} 题**")
                _review_pager(practice["id"], turns)
        return
    if not turns:
        return
    # Practising: earlier answers stay in the report above, so this region holds
    # exactly one panel — one title row, one score, one optional expansion.
    with st.container(key="mock_feedback_region"):
        st.divider()
        _feedback_panel(practice["id"], turns[-1])


@st.fragment
def render_mock_interview_panel():
    try:
        options = fragment_data("mock_options", lambda: request_api("GET", BASE + "/options"))
        history = fragment_data("mock_history", lambda: request_api("GET", BASE))
        identifier = st.session_state.get("mock_interview_id")
        # One scoped container: all custom styling hangs off .st-key-mock_stage.
        with st.container(key="mock_stage"):
            if not identifier:
                resume = st.session_state.get("mock_resume_target")
                setup_mode = st.session_state.get("mock_setup_mode")
                if resume:
                    if st.button("返回模拟面试", key="mock_resume_back", icon=":material/arrow_back:", type="tertiary"):
                        _go_home()
                    row = next((row for row in history if row["id"] == resume), None)
                    if row:
                        st.caption(row["title"])
                    _mode_picker(options, resume=resume)
                elif setup_mode in MODES:
                    _setup(setup_mode)
                else:
                    _mode_picker(options)
                    st.divider()
                    _history_list(history)
                return
            practice = fragment_data("mock_current", lambda: request_api("GET", BASE + f"/{identifier}"),
                                     revision=identifier)
            question = practice["question"]
            terminal = practice["status"] != "active"
            # The chosen mode belongs to the practice view, not a switching widget.
            modes = st.session_state.setdefault("mock_practice_modes", {})
            mode = modes.get(identifier) or st.session_state.get(f"mock_mode_{identifier}")
            if mode == "语音回答":
                mode = "文字回答"
            if mode not in MODES:
                if terminal:
                    mode = "文字回答"
                else:
                    st.session_state.mock_resume_target = identifier
                    st.session_state.pop("mock_interview_id", None)
                    _rerun()
            modes[identifier] = mode
            with st.container(key="mock_toolbar"):
                back, title, refresh, finish = st.columns([.85, 4, .7, 1], gap="small", vertical_alignment="center")
                if back.button("返回", key="mock_back", icon=":material/arrow_back:", type="tertiary"):
                    _go_home()
                title.html(f'<div class="mock-practice-title">{html.escape(practice["title"])}</div>'
                           f'<div class="mock-view-label">{MODES[mode]}</div>')
                if refresh.button("刷新", key="mock_refresh", help="刷新进度", type="tertiary"):
                    _refresh()
                    _rerun()
                if finish.button("结束练习", key="mock_finish_top", type="tertiary", disabled=terminal,
                                 help="保留已完成的回答和反馈"):
                    _save_state(request_api("POST", BASE + f"/{identifier}/finish"))
                    _rerun()
            st.html('<div class="mock-question-meta">' + (
                f'第 {question["number"]} / {practice["question_count"]} 题'
                f'<span>{html.escape(question["type"])}</span>' if question else "练习报告") + '</div>')
            # Same source as the "第 N / M 题" label, so a lagging answered_count
            # can no longer make the bar look like a missed question.
            st.html(_progress_html(question["number"], practice["question_count"])
                    if question else _progress_html(practice["question_count"], practice["question_count"]))
            if mode == "文字回答":
                text = html.escape(question["text"]) if question else "本次练习已完成"
                st.html(f'<div class="mock-question">{text}</div>')
            _answer(practice, options, mode)
            _after_answer(practice, terminal)
    except APIError as exc:
        st.error(str(exc))
        st.caption("可点击刷新核对进度后继续；已保存的点评会在重复提交同一编号时复用。")
