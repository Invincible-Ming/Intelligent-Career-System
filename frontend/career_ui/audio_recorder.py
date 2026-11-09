"""Native PCM recorder, independent of Streamlit's MediaRecorder/transcoding widget."""
import base64
import binascii
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

_recorder = components.declare_component("career_pcm_recorder", path=str(Path(__file__).with_name("audio_recorder")))


def audio_answer(*, key, max_seconds, max_upload_mb, voice_mode=False, turn=0,
                 speech_text="", speech_url="", speech_timeout=315, question_text="", speech_kind="", stage="",
                 busy=False, terminal=False, notice=""):
    # speech_url is a short-lived, HMAC-bound capability URL. The component's
    # iframe never receives the user's access token; if the URL is empty or the
    # fetch fails, voice.mjs falls back to the browser's local Chinese voice.
    value = _recorder(max_seconds=max_seconds, voice_mode=voice_mode, turn=turn, speech_text=speech_text,
                      speech_url=speech_url, speech_timeout=speech_timeout,
                      question_text=question_text, speech_kind=speech_kind,
                      stage=stage, busy=busy, terminal=terminal, notice=notice,
                      key=key, default=None)
    data = None
    metadata = value if isinstance(value, dict) else {}
    if metadata.get("status") == "ready" and (not voice_mode or metadata.get("turn") == turn):
        encoded = value.get("audio")
        if isinstance(encoded, str) and len(encoded) <= (max_upload_mb * 1024**2 + 2) // 3 * 4:
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                st.warning("录音数据不完整，请重新录制。")
        else:
            st.warning("录音超过大小限制，请缩短后重试。")
    if voice_mode:
        return data, metadata
    with st.expander("录音不可用？上传 WAV 录音"):
        st.caption("也可以用系统录音工具录制并导出 WAV 文件，然后在这里上传。")
        uploaded = st.file_uploader("选择 WAV 录音", type=["wav"], key=key + "_upload")
        if uploaded is not None:
            if uploaded.size > max_upload_mb * 1024**2:
                st.warning(f"录音不得超过 {max_upload_mb} MB。")
                data = None
            else:
                data = uploaded.getvalue()
                st.caption("将转写这里上传的录音。")
    return data, metadata
