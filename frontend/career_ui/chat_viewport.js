export default function() {
  // Streamlit follows the bottom when an expander increases chat height. Keep
  // the control the reader clicked at its current viewport position instead.
  // This guard is active only briefly after a chat-detail interaction. Wheel,
  // touch scrolling, navigation keys, and a new click always return control.
  const key = Symbol.for('career.chat.viewport');
  if (!window[key]) {
    let active, frame, mounts = 0, cleanupTimer;
    const root = () => document.querySelector('.st-key-chat_history');
    const clear = () => {
      cancelAnimationFrame(frame);
      if (active?.scroller?.isConnected) {
        active.scroller.style.scrollBehavior = active.behavior;
        active.scroller.style.overflowAnchor = active.anchoring;
      }
      active = null;
    };
    const control = target => {
      const container = root();
      if (!(target instanceof Element) || !container?.contains(target)) return null;
      const node = target.closest('summary, button.inline-citation, [data-testid="stButton"] button');
      if (!node || node.closest('[role="dialog"]')) return null;
      if (node.tagName === 'BUTTON' && !node.matches('.inline-citation') && node.textContent.trim() !== '查看文件原文') return null;
      return node;
    };
    const restore = () => {
      if (!active || performance.now() > active.until || !root()) { clear(); return; }
      let node = active.node;
      if (!node.isConnected) node = root().querySelectorAll(active.selector)[active.index];
      const scroller = node?.closest('[data-testid="stAppScrollToBottomContainer"], [data-testid="stMain"]') || active.scroller;
      if (!scroller?.isConnected) { clear(); return; }
      if (node && scroller.scrollHeight !== active.height) {
        active.height = scroller.scrollHeight;
        // Tell the native scroll tracker this is a focused reader interaction,
        // then let its normal scroll handler observe that we are away from the
        // new bottom. The layout change must not be treated as streamed text.
        node.dispatchEvent(new FocusEvent('focus', {bubbles:true}));
        scroller.dispatchEvent(new Event('scroll'));
      }
      // Full reruns for citation dialogs can briefly replace the anchor node.
      const delta = node ? node.getBoundingClientRect().top - active.y : active.scrollTop - scroller.scrollTop;
      if (Math.abs(delta) > .5) {
        // Cancel the framework's current follow-to-bottom animation using its
        // normal pointer-interruption path. Restoring scrollTop alone would
        // fight that animation on every frame until it starts following again.
        if (performance.now() > active.nextInterrupt) {
          scroller.dispatchEvent(new PointerEvent('pointerdown'));
          active.nextInterrupt = performance.now() + 180;
        }
        scroller.scrollTop += delta;
        scroller.dispatchEvent(new Event('scroll'));
      }
      frame = requestAnimationFrame(restore);
    };
    const arm = target => {
      const node = control(target);
      if (!node) { clear(); return; }
      if (active?.node === node) return; // pointerdown already captured pre-focus position.
      clear();
      const scroller = node.closest('[data-testid="stAppScrollToBottomContainer"], [data-testid="stMain"]');
      if (!scroller) return;
      const selector = node.matches('summary') ? '[data-testid="stExpander"] summary' : node.matches('.inline-citation')
        ? 'button.inline-citation' : '[data-testid="stButton"] button';
      active = {node, scroller, selector, index: Array.from(root().querySelectorAll(selector)).indexOf(node),
        y: node.getBoundingClientRect().top, scrollTop: scroller.scrollTop, until: performance.now() + 1400,
        behavior: scroller.style.scrollBehavior, anchoring: scroller.style.overflowAnchor, nextInterrupt: 0,
        height: scroller.scrollHeight};
      scroller.style.scrollBehavior = 'auto';
      scroller.style.overflowAnchor = 'none';
      frame = requestAnimationFrame(restore);
    };
    const onPointer = event => { if (event.isTrusted) arm(event.target); };
    const onClick = event => { if (control(event.target)) arm(event.target); };
    const onKey = event => {
      if (['ArrowUp','ArrowDown','PageUp','PageDown','Home','End','Escape','Tab'].includes(event.key)) clear();
      else if (event.key === 'Enter' || event.key === ' ') arm(event.target);
    };
    const onTouchMove = () => clear();
    document.addEventListener('pointerdown', onPointer, true);
    document.addEventListener('click', onClick, true);
    document.addEventListener('keydown', onKey, true);
    document.addEventListener('wheel', clear, {capture:true, passive:true});
    document.addEventListener('touchmove', onTouchMove, {capture:true, passive:true});
    window[key] = {mount() {
      clearTimeout(cleanupTimer); mounts++;
      return () => {
        mounts--;
        // Retain a pending anchor across the full rerun that opens a citation dialog.
        if (!mounts) cleanupTimer = setTimeout(() => {
          if (mounts) return;
          clear();
          document.removeEventListener('pointerdown', onPointer, true);
          document.removeEventListener('click', onClick, true);
          document.removeEventListener('keydown', onKey, true);
          document.removeEventListener('wheel', clear, true);
          document.removeEventListener('touchmove', onTouchMove, true);
          delete window[key];
        }, 1500);
      };
    }};
  }
  return window[key].mount();
}
