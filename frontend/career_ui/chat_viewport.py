"""Keep the clicked chat detail anchored while Streamlit changes its height."""
from pathlib import Path

import streamlit.components.v2 as components

_SCRIPT = Path(__file__).with_suffix('.js').read_text(encoding='utf-8')


def preserve_chat_viewport():
    renderer = components.component('chat_viewport', html='<span hidden></span>', js=_SCRIPT, isolate_styles=False)
    renderer(key='chat_viewport_guard', height=0)
