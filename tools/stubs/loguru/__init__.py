"""Minimal loguru stand-in (stdlib logging; str.format-style messages like the real one)."""
import functools
import logging
import sys

_log = logging.getLogger("velkryn")
if not _log.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    _log.addHandler(_h)
    _log.setLevel(logging.WARNING)


class _Logger:
    def _emit(self, lvl, msg, /, *a, **kw):
        if not _log.isEnabledFor(lvl):
            return
        kw.pop("exception", None)
        try:
            msg = str(msg).format(*a, **kw) if (a or kw) else str(msg)
        except Exception:
            msg = str(msg)
        _log.log(lvl, msg)

    def debug(self, m, /, *a, **k): self._emit(10, m, *a, **k)
    def info(self, m, /, *a, **k): self._emit(20, m, *a, **k)
    def success(self, m, /, *a, **k): self._emit(20, m, *a, **k)
    def warning(self, m, /, *a, **k): self._emit(30, m, *a, **k)
    def error(self, m, /, *a, **k): self._emit(40, m, *a, **k)
    def critical(self, m, /, *a, **k): self._emit(50, m, *a, **k)
    def trace(self, m, /, *a, **k): self._emit(5, m, *a, **k)
    def exception(self, m="", /, *a, **k): self._emit(40, m, *a, **k)
    def log(self, lvl, m, /, *a, **k): self._emit(20, m, *a, **k)
    def add(self, *a, **k): return 0
    def remove(self, *a, **k): return None
    def configure(self, *a, **k): return []
    def level(self, *a, **k): return None
    def bind(self, **k): return self
    def opt(self, *a, **k): return self
    def contextualize(self, **k):
        import contextlib
        return contextlib.nullcontext()

    def catch(self, *dargs, **dkw):
        def deco(fn):
            @functools.wraps(fn)
            def w(*a, **k):
                try:
                    return fn(*a, **k)
                except Exception:
                    self.exception("error")
            return w
        if len(dargs) == 1 and callable(dargs[0]) and not dkw:
            return deco(dargs[0])
        return deco


logger = _Logger()
