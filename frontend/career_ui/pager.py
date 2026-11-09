"""Shared pager: dots + arrows, used by the interview review and the weekly plan.

Keeping one implementation means both pages show the same control instead of two
lookalikes drifting apart.
"""
from __future__ import annotations

import streamlit as st


def dots_html(total: int, current: int, *, noun: str = "题") -> str:
    """Dots for the position plus a "第 N / M 题" line underneath."""
    dots = "".join(
        f'<span class="mock-dot{" is-active" if index == current else ""}"></span>'
        for index in range(max(0, total)))
    return (f'<div class="mock-dots" aria-hidden="true">{dots}</div>'
            f'<p class="mock-pager-count">第 {current + 1} / {total} {noun}</p>')


def pager_body(index: int, total: int, *, noun: str = "题") -> str:
    return dots_html(total, index, noun=noun)


def clamp_page(key: str, total: int) -> int:
    current = min(max(int(st.session_state.get(key, 0)), 0), max(0, total - 1))
    st.session_state[key] = current
    return current
