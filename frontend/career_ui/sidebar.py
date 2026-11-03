"""Conversation management reruns locally; selecting a conversation updates the main page."""
import streamlit as st

from career_ui.api import APIError
from career_ui.endpoints import delete_chat_conversation, get_conversations, update_chat_conversation
from career_ui.fragments import fragment_data, invalidate_fragment_data


@st.fragment
def render_chat_sidebar(*, on_new, on_open):
    st.markdown('<div class="sidebar-brand">对话</div>', unsafe_allow_html=True)
    if st.button("新对话", icon=":material/edit_square:", key="new_chat", use_container_width=True):
        st.session_state.pop('conversation_delete_target', None)
        on_new()
        st.rerun(scope="app")
    st.markdown('<div class="sidebar-label">最近对话</div>', unsafe_allow_html=True)
    list_area = st.empty()
    with list_area.container(key="conversation_list"):
        rows = fragment_data("chat_conversations", get_conversations)
        if st.session_state.get('conversation_delete_target') not in {str(row['id']) for row in rows}:
            st.session_state.pop('conversation_delete_target', None)
        if not rows:
            st.caption("你的对话会显示在这里")
        for conv in rows:
            identifier = str(conv["id"])
            title = conv.get("title") or "新对话"
            pinned = bool(conv.get("pinned"))
            active = st.session_state.get("conversation_id") == identifier
            with st.container():
                title_col, menu_col = st.columns([1, .18], gap="small", vertical_alignment="center")
                if title_col.button(title, key=f"conv_{identifier}", type="primary" if active else "tertiary",
                                    use_container_width=True):
                    try:
                        st.session_state.pop('conversation_delete_target', None)
                        on_open(identifier)
                    except APIError as exc:
                        st.error(str(exc))
                with menu_col.popover("", icon=":material/more_horiz:", key=f"conv_menu_{identifier}"):
                    if st.session_state.get('conversation_delete_target') == identifier:
                        st.write(f'删除「{title}」？')
                        st.caption('对话及历史消息将被永久删除，无法撤销。')
                        confirm, cancel = st.columns(2)
                        if confirm.button('确认删除', key=f'confirm_delete_{identifier}', type='primary', use_container_width=True):
                            try:
                                delete_chat_conversation(identifier)
                                invalidate_fragment_data('chat_conversations')
                                st.session_state.pop('conversation_delete_target', None)
                                if st.session_state.get('rename_target') == identifier:
                                    st.session_state.rename_target = None
                                list_area.empty()  # Drop the deleted row/popover before rebuilding this fragment.
                                st.toast('对话已删除')
                                if active:
                                    on_new()  # Cancels generation/retry and clears the open conversation.
                                    st.rerun(scope='app')
                                st.rerun(scope='fragment')
                            except APIError as exc:
                                st.error(str(exc))
                        if cancel.button('取消', key=f'cancel_delete_{identifier}', use_container_width=True):
                            st.session_state.pop('conversation_delete_target', None)
                            st.rerun(scope='fragment')
                        continue
                    if st.session_state.get("rename_target") == identifier:
                        value = st.text_input("新的标题", value=title, max_chars=100, key=f"rename_input_{identifier}")
                        save, cancel = st.columns(2)
                        if save.button("保存", key=f"rename_save_{identifier}", type="primary", use_container_width=True):
                            try:
                                update_chat_conversation(identifier, title=value.strip() or title)
                                st.session_state.rename_target = None
                                invalidate_fragment_data("chat_conversations")
                                st.toast("已重命名")
                                st.rerun(scope="fragment")
                            except APIError as exc:
                                st.error(str(exc))
                        if cancel.button("取消", key=f"rename_cancel_{identifier}", use_container_width=True):
                            st.session_state.rename_target = None
                            st.rerun(scope="fragment")
                    elif st.button("重命名", icon=":material/edit:", key=f"rename_open_{identifier}", use_container_width=True):
                        st.session_state.rename_target = identifier
                        st.rerun(scope="fragment")
                    if st.button("取消置顶" if pinned else "置顶", key=f"pin_{identifier}",
                                 icon=":material/keep_off:" if pinned else ":material/keep:", use_container_width=True):
                        try:
                            update_chat_conversation(identifier, pinned=not pinned)
                            invalidate_fragment_data("chat_conversations")
                            st.toast("已取消置顶" if pinned else "已置顶")
                            st.rerun(scope="fragment")
                        except APIError as exc:
                            st.error(f"操作失败：{exc}")
                    if st.button("删除", icon=":material/delete:", key=f"delete_{identifier}", use_container_width=True):
                        st.session_state.conversation_delete_target = identifier
                        st.rerun(scope='fragment')
