"""URL-driven switch that looks like the top navigation.

Streamlit's segmented_control marks its selection with generated emotion classes
that cannot be targeted from CSS, so its selected chip can neither be recoloured
nor animated. These are plain anchors carrying a query parameter instead: the
selection becomes addressable, and a sliding pill can be drawn behind it.
"""
from __future__ import annotations

from html import escape
from urllib.parse import quote

import streamlit as st


def current(param: str, options: list[str], default: str) -> str:
    """Read the switch value from the URL, falling back to the default."""
    value = st.query_params.get(param, default)
    return value if value in options else default


def switch_links(options: dict[str, str], active: str, *, param: str, aria: str) -> str:
    page = st.query_params.get("page", "")
    items = "".join(
        f'<a class="nav-link{" is-active" if key == active else ""}" '
        f'href="?page={quote(page)}&{param}={quote(key)}"'
        + (' aria-current="page"' if key == active else "")
        + f">{escape(label)}</a>"
        for key, label in options.items())
    return (f'<nav class="view-switch" aria-label="{escape(aria)}">'
            f'<span class="nav-glide" aria-hidden="true"></span>{items}</nav>')


GLIDE_TEMPLATE = """<script>
(() => {
  const group = document.querySelector('__SELECTOR__');
  if (!group) return;
  const pill = group.querySelector('.nav-glide');
  const links = Array.from(group.querySelectorAll('.nav-link'));
  if (!pill || !links.length) return;
  const place = (el) => {
    pill.style.width = el.offsetWidth + 'px';
    pill.style.transform = 'translateX(' + el.offsetLeft + 'px)';
    pill.style.opacity = '1';
  };
  const current = group.querySelector('.nav-link.is-active');
  if (current) requestAnimationFrame(() => place(current));
  links.forEach((link) => {
    link.addEventListener('click', (event) => {
      if (link === current) return;
      event.preventDefault();
      place(link);
      setTimeout(() => { window.location.href = link.getAttribute('href'); }, 160);
    });
  });
})();
</script>"""


def glide_script(selector: str) -> str:
    """Slide script for any nav using the .nav-glide pill."""
    return GLIDE_TEMPLATE.replace("__SELECTOR__", selector)


def render_switch(options: dict[str, str], *, param: str, aria: str, default: str) -> str:
    """Render the switch and return the active key."""
    active = current(param, list(options), default)
    st.html(switch_links(options, active, param=param, aria=aria))
    st.html(glide_script(".view-switch"), unsafe_allow_javascript=True)
    return active
