import io
import sys
import time
import threading
import logging as _logging
from collections import deque
from typing import Optional, Callable, Any

from pyylmao.kv.backends.sqlite import KvContext
from pyylmao.config import load_config
from pyylmao.connector import connection, _get_connection
from pyylmao.logger import pick_log_channel_for_level

logger = _logging.getLogger(__name__)

def _is_connected() -> bool:
    try:
        conn = _get_connection()
        return conn is not None and conn.is_connected()
    except Exception:
        return False

_thread_local = threading.local()

def _get_sink() -> Optional[Callable[[str, str], Any]]:
    return getattr(_thread_local, 'sink', None)

def _set_sink(sink: Optional[Callable[[str, str], Any]]):
    if sink is None:
        if hasattr(_thread_local, 'sink'):
            delattr(_thread_local, 'sink')
    else:
        _thread_local.sink = sink

class _StreamRouter(io.TextIOBase):
    """
    A file-like that routes writes to a per-thread sink.

    If a sink is bound for the current thread, complete lines are sent to
    sink(line, stream). Otherwise, writes/flushes fall back to the original
    stream. We maintain a per-thread buffer to coalesce partial writes.
    """
    def __init__(self, original, stream_name: str):
        self._orig = original
        self._name = stream_name
        self._buffers = {}
        self._lock = threading.Lock()

    def writable(self) -> bool:
        return True

    def _get_buffer(self) -> str:
        tid = threading.get_ident()
        with self._lock:
            return self._buffers.setdefault(tid, '')

    def _set_buffer(self, value: str):
        tid = threading.get_ident()
        with self._lock:
            if value:
                self._buffers[tid] = value
            else:
                self._buffers.pop(tid, None)

    def write(self, s: str) -> int:
        if s is None:
            return 0
        if not isinstance(s, str):
            try:
                s = str(s)
            except Exception:
                s = repr(s)
        
        sink = _get_sink()
        if sink is None:
            return self._orig.write(s)
            
        buf = self._get_buffer() + s
        lines = buf.split('\n')
        tail = lines.pop()
        self._set_buffer(tail)
        
        for line in lines:
            try:
                sink(line, self._name)
            except Exception:
                try:
                    self._orig.write(line + '\n')
                except Exception:
                    pass
        return len(s)

    def flush(self):
        sink = _get_sink()
        if sink is None:
            try:
                self._orig.flush()
            except Exception:
                pass
            return
        
        buf = self._get_buffer()
        if buf:
            try:
                sink(buf, self._name)
            except Exception:
                try:
                    self._orig.write(buf)
                except Exception:
                    pass
            finally:
                self._set_buffer('')

    def isatty(self) -> bool:
        try:
            return self._orig.isatty()
        except Exception:
            return False

    @property
    def encoding(self) -> str:
        try:
            return getattr(self._orig, 'encoding', 'utf-8')
        except Exception:
            return 'utf-8'

    @property
    def errors(self) -> str:
        try:
            return getattr(self._orig, 'errors', 'replace')
        except Exception:
            return 'replace'

    def fileno(self) -> int:
        try:
            return self._orig.fileno()
        except Exception:
            raise io.UnsupportedOperation("fileno")

    def close(self):
        try:
            self.flush()
        except Exception:
            pass

def install_output_routing():
    if not isinstance(sys.stdout, _StreamRouter):
        sys.stdout = _StreamRouter(getattr(sys, '__stdout__', sys.stdout), 'stdout')
    if not isinstance(sys.stderr, _StreamRouter):
        sys.stderr = _StreamRouter(getattr(sys, '__stderr__', sys.stderr), 'stderr')

class _BindOutput:
    def __init__(self, send_fn):
        self._send = send_fn
        self._prev = None

    def __enter__(self):
        self._prev = _get_sink()
        _set_sink(self._send)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            sys.stderr.flush()
        except Exception:
            pass
        _set_sink(self._prev)
        return None

def bind_output(send_fn):
    return _BindOutput(send_fn)

def parse_duration(val: Any, default_seconds: float = 0.0) -> float:
    if val is None:
        return default_seconds
    if isinstance(val, (int, float)):
        return float(val)
    if not isinstance(val, str):
        return default_seconds
    val_str = val.strip()
    if not val_str:
        return default_seconds

    try:
        from durations import Duration
        norm = val_str.replace('milliseconds', 'ms').replace('millisecond', 'ms')
        return float(Duration(norm).to_seconds())
    except Exception:
        pass

    import re
    m = re.match(r'^([0-9]+(?:\.[0-9]+)?)\s*([a-z]*)$', val_str.lower())
    if m:
        num_str, unit = m.groups()
        try:
            num = float(num_str)
        except ValueError:
            return default_seconds
        
        if not unit:
            return num
        
        unit = unit.lower()
        if unit in ('ms', 'msec', 'msecs', 'millisecond', 'milliseconds'):
            return num / 1000.0
        elif unit in ('s', 'sec', 'secs', 'second', 'seconds'):
            return num
        elif unit in ('m', 'min', 'mins', 'minute', 'minutes'):
            return num * 60.0
        elif unit in ('h', 'hr', 'hrs', 'hour', 'hours'):
            return num * 3600.0
        elif unit in ('d', 'day', 'days'):
            return num * 86400.0
        elif unit in ('w', 'wk', 'wks', 'week', 'weeks'):
            return num * 604800.0

    return default_seconds

class _LineRateLimiter:
    """Thread-safe window counter limiter: max_lines per per_seconds."""
    def __init__(self):
        self._kv = KvContext('pyylmao.cfg')
        self._lock = threading.Lock()
        self._window_start = time.monotonic()
        self._used = 0
        self._omitted_reported = False
        self._omitted_total = 0
        self._limits = None

    def get_limits_kv(self) -> tuple[int, float, str]:
        res = self._kv.get(['limits', 'privmsg'])
        if res.success:
            data = res.expect()
            if isinstance(data, dict):
                p_str = str(data.get('period', '2 seconds'))
                m_val = data.get('max', 200)
                try:
                    max_lines = int(m_val)
                except (TypeError, ValueError):
                    max_lines = 200
                per_seconds = parse_duration(p_str, default_seconds=2.0)
                return max_lines, per_seconds, p_str
        raise ValueError("Limits not found in KV")

    def get_limits_cfg(self) -> tuple[int, float, str]:
        cfg = load_config() or {}
        rl_cfg = cfg.get('rate_limit') or {}
        lines = int(rl_cfg.get('lines', 200))
        p_str = str(rl_cfg.get('period', '2 seconds'))
        period = parse_duration(p_str, default_seconds=2.0)
        return lines, period, p_str

    def _get_limits(self) -> tuple[int, float, str]:
        if self._limits is not None:
            return self._limits
        try:
            self._limits = self.get_limits_kv()
        except Exception:
            try:
                self._limits = self.get_limits_cfg()
            except Exception:
                self._limits = (200, 2.0, "2 seconds")
        return self._limits

    def reset_limits(self):
        with self._lock:
            self._limits = None

    def _maybe_reset(self, now: float):
        _, per, _ = self._get_limits()
        if now - self._window_start >= per:
            self._window_start = now
            self._used = 0
            self._omitted_reported = False
            self._omitted_total = 0

    def try_consume(self, n: int = 1) -> bool:
        max_lines, per, _ = self._get_limits()
        if max_lines <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            self._maybe_reset(now)
            if self._used + n <= max_lines:
                self._used += n
                return True
            self._omitted_total += n
            return False

    def refund(self, n: int = 1):
        lines, per, _ = self._get_limits()
        if lines <= 0:
            return
        with self._lock:
            self._used = max(0, self._used - n)

    def should_report_drop(self) -> bool:
        lines, per, _ = self._get_limits()
        if lines <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            self._maybe_reset(now)
            if not self._omitted_reported:
                self._omitted_reported = True
                return True
            return False

    @property
    def period_seconds(self) -> float:
        _, per, _ = self._get_limits()
        return float(per)

_rate_limiter_lock = threading.Lock()
_rate_limiter: Optional[_LineRateLimiter] = None

def _get_rate_limiter() -> Optional[_LineRateLimiter]:
    with _rate_limiter_lock:
        global _rate_limiter
        if _rate_limiter is not None:
            return _rate_limiter
        _rate_limiter = _LineRateLimiter()
        return _rate_limiter

def _maybe_send_omitted_notice(channel: str):
    rl = _get_rate_limiter()
    if rl and rl.should_report_drop():
        lines, per, period_str = rl._get_limits()
        notice = f"\x0304[rate-limit] Output limit exceeded; omitting further messages for up to {period_str}."
        try:
            connection.privmsg(channel, notice)
        except Exception:
            try:
                _enqueue_outbound(channel, notice, bypass=True)
            except Exception:
                logger.warning(notice)

_outbox = deque()
_outbox_lock = threading.Lock()

def _enqueue_outbound(channel: str, text: str, bypass: bool = False):
    try:
        with _outbox_lock:
            _outbox.append((channel, text, bool(bypass)))
    except Exception:
        logger.error('Failed to enqueue outbound IRC message', exc_info=True)

def _drain_outbox():
    if not _is_connected():
        return
    while True:
        try:
            with _outbox_lock:
                if not _outbox:
                    return
                channel, text, bypass = _outbox.popleft()
                
            safe_text = _safe_irc_text(text)
            lines = safe_text.split('\n')
            
            if bypass:
                for line in lines:
                    try:
                        connection.privmsg(channel, line)
                    except Exception:
                        logger.error('Failed to send IRC message (bypass) from outbox', exc_info=True)
            else:
                rl = _get_rate_limiter()
                for line in lines:
                    if rl and not rl.try_consume():
                        _maybe_send_omitted_notice(channel)
                        break
                    try:
                        connection.privmsg(channel, line)
                    except Exception:
                        if rl:
                            rl.refund()
                        logger.error('Failed to send IRC message from outbox', exc_info=True)
        except Exception:
            logger.error('Outbox dequeue failed', exc_info=True)
            return

def _send_line(channel: str, text: str, bypass: bool = False):
    if '\n' in str(text):
        for line in str(text).split('\n'):
            _send_line(channel, line, bypass=bypass)
        return
        
    if not _is_connected():
        try:
            _enqueue_outbound(channel, text, bypass=bypass)
        except Exception:
            logger.error('Failed to enqueue outbound IRC message during disconnect', exc_info=True)
        return

    if bypass:
        try:
            connection.privmsg(channel, text)
        except Exception:
            try:
                _enqueue_outbound(channel, text)
            except Exception:
                logger.error('Bypass send failed', exc_info=True)
        return
        
    rl = _get_rate_limiter()
    if rl and not rl.try_consume():
        _maybe_send_omitted_notice(channel)
        return
        
    try:
        connection.privmsg(channel, text)
    except Exception:
        if rl:
            rl.refund()
        try:
            _enqueue_outbound(channel, text, bypass=False)
        except Exception:
            pass

def send_message(channel: str, msg: Any):
    logger.info(f"→ {msg}")
    for line in str(msg).split('\n'):
        if not _is_connected():
            try:
                _enqueue_outbound(channel, line, bypass=False)
            except Exception:
                logger.error('Failed to enqueue message during disconnect', exc_info=True)
            continue
        try:
            _send_line(channel, line, bypass=False)
        except Exception:
            _enqueue_outbound(channel, line, bypass=False)

def _route_error(trigger_channel: str, msg: str):
    try:
        dest = pick_log_channel_for_level(_logging.ERROR)
    except Exception:
        dest = None
    send_message(dest or trigger_channel, msg)

def _safe_irc_text(obj: Any) -> str:
    try:
        if isinstance(obj, bytes):
            return obj.decode('utf-8', errors='replace')
        return str(obj).encode('utf-8', errors='replace').decode('utf-8')
    except Exception:
        return '<invalid text>'
