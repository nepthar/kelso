from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx


def load_context() -> KelsoCtx:
  config = load_config()
  if config is None:
    raise RuntimeError("Kelso is not initialized; run `kelso system init` first")
  return KelsoCtx(config)
