// The caller owns the request and error display. Stopping also cancels an in-flight fetch.
window.poll = (refresh, delay, immediate = true) => {
  const controller = new AbortController();
  let timer;
  async function tick() {
    await refresh(controller.signal);
    if (!controller.signal.aborted) timer = setTimeout(tick, delay);
  }
  if (immediate) tick();
  else timer = setTimeout(tick, delay);
  return () => {
    controller.abort();
    clearTimeout(timer);
  };
};
