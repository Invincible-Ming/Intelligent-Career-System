export default function(component) {
  const {data, parentElement, setTriggerValue} = component;
  const root = parentElement.querySelector('.citation-answer');
  // Python renders Markdown with raw HTML disabled and escapes source attributes.
  root.innerHTML = data.html;
  const tip = document.createElement('aside');
  tip.className = 'citation-tooltip';
  tip.id = 'citation-' + crypto.randomUUID();
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  document.body.appendChild(tip);
  let timer, active;
  const hide = () => { tip.hidden = true; active?.removeAttribute('aria-describedby'); active = null; };
  const deferHide = () => { clearTimeout(timer); timer = setTimeout(hide, 160); };
  const position = () => {
    if (!active || tip.hidden) return;
    const rect = active.getBoundingClientRect(), width = tip.offsetWidth, height = tip.offsetHeight;
    tip.style.left = Math.max(12, Math.min(rect.left - 16, window.innerWidth - width - 12)) + 'px';
    tip.style.top = Math.max(12, rect.top >= height + 22 ? rect.top - height - 10
      : Math.min(rect.bottom + 10, window.innerHeight - height - 12)) + 'px';
  };
  function show(button) {
    clearTimeout(timer);
    const source = data.sources[button.dataset.citation];
    if (!source) return;
    active?.removeAttribute('aria-describedby');
    active = button;
    button.setAttribute('aria-describedby', tip.id);
    tip.replaceChildren();
    for (const [tag, cls, text] of [
      ['strong', 'citation-tooltip-title', '[' + button.dataset.citation + '] ' + source.title],
      ['div', 'citation-tooltip-location', source.location],
      ['p', 'citation-tooltip-excerpt', source.excerpt || '暂无片段'],
      ['div', 'citation-tooltip-hint', (source.truncated ? '片段已截取 · ' : '') +
        (source.local ? '点击引用查看文件原文' : '点击引用查看资料片段')]
    ]) {
      const element = document.createElement(tag);
      element.className = cls;
      element.textContent = text;
      tip.appendChild(element);
    }
    tip.hidden = false;
    position();
  }
  root.querySelectorAll('button.inline-citation').forEach(button => {
    button.addEventListener('pointerenter', () => show(button));
    button.addEventListener('pointerleave', deferHide);
    button.addEventListener('focus', () => show(button));
    button.addEventListener('blur', deferHide);
    button.addEventListener('click', () => { hide(); setTriggerValue('open', button.dataset.citation); });
  });
  root.querySelectorAll('pre').forEach(pre => {
    const copy = document.createElement('button');
    copy.className = 'citation-code-copy'; copy.type = 'button'; copy.textContent = '复制';
    copy.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(pre.querySelector('code')?.textContent || ''); copy.textContent = '已复制'; }
      catch { copy.textContent = '请选中文本复制'; }
    });
    pre.appendChild(copy);
  });
  tip.addEventListener('pointerenter', () => clearTimeout(timer));
  tip.addEventListener('pointerleave', deferHide);
  const onKey = event => { if (event.key === 'Escape') hide(); };
  const onScroll = event => { if (!tip.contains(event.target)) hide(); };
  document.addEventListener('keydown', onKey);
  window.addEventListener('scroll', onScroll, true);
  window.addEventListener('resize', hide);
  return () => {
    clearTimeout(timer); hide(); tip.remove();
    document.removeEventListener('keydown', onKey);
    window.removeEventListener('scroll', onScroll, true);
    window.removeEventListener('resize', hide);
  };
}
