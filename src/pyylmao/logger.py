import os
import logging
import re
from typing import Optional, Dict, Any, Callable, List, Tuple, Union
from pyylmao.config import BASE_DIR, load_config, get_config


_LEVELS = {
    'NOTSET': logging.NOTSET,
    'TRACE': logging.NOTSET,
    'DEBUG': logging.DEBUG,
    'INFO': logging.INFO,
    'WARN': logging.WARNING,
    'WARNING': logging.WARNING,
    'ERROR': logging.ERROR,
    'CRITICAL': logging.CRITICAL,
}

LOG_DIR = BASE_DIR

def _resolve_default() -> Tuple[int, str]:
    """Return (level, log_file) using legacy keys or safe fallbacks."""
    level_name: Optional[str] = None
    log_file: Optional[str] = None
    try:
        cfg = get_config() or load_config()
        if isinstance(cfg, dict):
            level_name = str(cfg.get('log_level', 'WARN'))
            log_file = cfg.get('log_file')
    except Exception:
        pass
    level = _LEVELS.get((level_name or 'WARN').upper(), logging.WARNING)
    if not log_file:
        base_dir = LOG_DIR if os.path.isdir(LOG_DIR) else os.getcwd()
        log_file = os.path.join(base_dir, 'pyylmao.log')
    else:
        try:
            os.makedirs(os.path.dirname(log_file) or '.', exist_ok=True)
        except Exception:
            pass
    return level, log_file


def _level_from_name(name: Optional[str]) -> int:
    return _LEVELS.get(str(name or 'WARN').upper(), logging.WARNING)

def _level_from_any(level: Union[int, str]) -> int:
    return _level_from_name(level) if isinstance(level, str) else level

class _PatternFilter(logging.Filter):
    def __init__(self, pattern: re.Pattern[str]):
        super().__init__()
        self.pattern = pattern

    def filter(self, record: logging.LogRecord) -> bool:
        return bool(self.pattern.search(record.name))


_irc_send: Optional[Callable[[str, str], None]] = None
# IRC log channels mapping: channel -> set(levelno)
_log_chan_map: Dict[str, set] = {}


class ErrorChannelHandler(logging.Handler):
    """Handler that relays logs to configured IRC channels by level."""
    def emit(self, record: logging.LogRecord) -> None:
        try:
            if _irc_send is None or not _log_chan_map:
                return
            msg = self.format(record)
            for chan, levels in _log_chan_map.items():
                # If no levels specified for channel, default to ERROR+
                if not levels:
                    if record.levelno >= logging.ERROR:
                        _irc_send(chan, msg)
                    continue
                if record.levelno in levels:
                    _irc_send(chan, msg)
        except Exception:
            pass


def set_irc_sender(send_fn: Optional[Callable[[str, str], None]]):
    global _irc_send
    _irc_send = send_fn


def get_log_channels() -> List[str]:
    """Return IRC channels configured for logging (union across patterns)."""
    return sorted(_log_chan_map.keys())


def pick_log_channel_for_level(levelno: int) -> Optional[str]:
    """Pick a suitable IRC channel for a given log level.

    Returns the first configured channel whose level set includes the level.
    If no channels have specific levels configured, returns None.
    """
    try:
        for chan, levels in _log_chan_map.items():
            if not levels:
                continue
            if levelno in levels:
                return chan
    except Exception:
        pass
    return None


class _FirstMatchFilter(logging.Filter):
    """Ensure the first matching pattern handles a record exclusively.

    Handlers using this filter must be attached in precedence order.
    """
    MARK_ATTR = '_pyylmao_first_match'

    def __init__(self, pattern: re.Pattern[str]):
        super().__init__()
        self.pattern = pattern

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, self.MARK_ATTR, False):
            return False
        if self.pattern.search(record.name):
            setattr(record, self.MARK_ATTR, True)
            return True
        return False

def _configure_logging():
    # Load config and detect schema
    try:
        cfg = get_config() or load_config()
    except Exception:
        cfg = {}

    # Support logging as a list of pattern entries only (predictable order).
    # Each entry: { pattern, log_file, log_level, log_chan? }
    logging_cfg: List[Dict[str, Any]] = []
    raw_logging = cfg.get('logging') if isinstance(cfg, dict) else None
    if isinstance(raw_logging, list):
        logging_cfg = [x for x in raw_logging if isinstance(x, dict)]
    elif isinstance(raw_logging, dict):
        # Back-compat: transform ordered dict into list of entries
        for key, val in raw_logging.items():
            if key in ('console', 'file', 'level'):
                continue
            if isinstance(val, dict):
                e = dict(val)
                e.setdefault('pattern', key)
                logging_cfg.append(e)

    # Fallback to legacy if new schema absent
    handlers_specs: List[Tuple[re.Pattern[str], logging.Handler, int]] = []
    # Define ANSI escape codes for better readability
    RESET = '\x1b[0m'
    BOLD = '\x1b[1m'
    ITALIC = '\x1b[3m'
    CYAN = '\x1b[36m'
    YELLOW = '\x1b[33m'
    BCOL = '\x1b[11m'
    OPEN = f'{BOLD}{BCOL}[{RESET}'
    CLOSE = f'{RESET}{BOLD}{BCOL}]{RESET}'
    # Build formatter string in sections for readability
    level_section = f'{OPEN}{CYAN}%(levelname)s{CLOSE}'
    location_section = f'{OPEN}{CYAN}%(name)s:%(filename)s:{BOLD}%(lineno)4s{RESET} '
    function_section = f'{YELLOW}{ITALIC}%(funcName)s(){RESET}{CLOSE}'
    message_section = f'\x1b[%(levelname_color)s%(levelname)s{RESET} - %(message)s'
    
    # format_string = f'{level_section} {location_section} - {function_section}{RESET} - {message_section}'
    format_string = f'{location_section}{function_section} {message_section}'
    
    formatter = logging.Formatter(format_string)
    
    # Add a custom filter to add color codes based on log level
    class ColoredLogRecord(logging.LogRecord):
        def __init__(self, name, level, pathname, lineno, msg, args, exc_info, func=None, sinfo=None, **kwargs):
            super().__init__(name, level, pathname, lineno, msg, args, exc_info, func, sinfo)
            # Map level to SGR code with trailing 'm' so format string can prepend ESC[
            code_map = {
                logging.DEBUG: '36;1m',      # bright cyan
                logging.INFO: '32;1m',       # bright green
                logging.WARNING: '33;1m',    # bright yellow
                logging.ERROR: '31;1m',      # bright red
                logging.CRITICAL: '41;37;1m' # white on red background
            }
            self.levelname_color = code_map.get(level, '0m')

    # Install record factory that injects levelname_color while preserving any existing factory
    old_factory = logging.getLogRecordFactory()
    def _factory(name, level, fn, lno, msg, args, exc_info, func=None, sinfo=None, **kwargs):
        rec = old_factory(name, level, fn, lno, msg, args, exc_info, func, sinfo, **kwargs)
        # If the old factory doesn't add color, ensure we do
        if not hasattr(rec, 'levelname_color'):
            code_map = {
                logging.DEBUG: '36;1m',
                logging.INFO: '32;1m',
                logging.WARNING: '33;1m',
                logging.ERROR: '31;1m',
                logging.CRITICAL: '41;37;1m'
            }
            setattr(rec, 'levelname_color', code_map.get(rec.levelno, '0m'))
        return rec
    try:
        logging.setLogRecordFactory(_factory)
    except Exception:
        # Fallback to using the ColoredLogRecord class directly
        try:
            logging.setLogRecordFactory(ColoredLogRecord)
        except Exception:
            pass

    # Determine defaults
    default_level, default_logfile = _resolve_default()

    # Pull overrides from logging cfg if present
    root_level = _level_from_any(logging_cfg.get('level', default_level)) if isinstance(logging_cfg, dict) else default_level

    # Build handlers
    try:
        import logging.handlers as _handlers_mod
    except Exception:
        _handlers_mod = None

    def _compile(pat: Optional[str]) -> re.Pattern[str]:
        try:
            return re.compile(pat or '.*')
        except Exception:
            return re.compile('.*')

    # Console handler (enabled unless explicitly disabled)
    console_enabled = True
    console_level = root_level
    # Console special-case remains available via global cfg
    if isinstance(raw_logging, dict):
        c = raw_logging.get('console')
        if c is False:
            console_enabled = False
        elif isinstance(c, dict):
            console_enabled = c.get('enabled', True)
            console_level = _level_from_any(c.get('level', console_level))
    if console_enabled:
        ch = logging.StreamHandler()
        ch.setFormatter(formatter)
        ch.setLevel(console_level)
        ch.addFilter(_PatternFilter(_compile('.*')))
        handlers_specs.append((_compile('.*'), ch, console_level))

    # Pattern-mapped file handlers. Accept list (preferred for order) or dict (insertion-ordered).
    pattern_entries: List[Tuple[re.Pattern[str], Dict[str, Any]]] = []
    for item in logging_cfg:
        pat_s = item.get('pattern') or item.get('match')
        if not pat_s:
            continue
        pattern_entries.append((_compile(pat_s), item))

    # If no pattern entries provided, fall back to a single default file handler
    if not pattern_entries:
        file_enabled = True
        logfile_path = default_logfile
        file_level = root_level
        max_bytes = 5 * 1024 * 1024
        backup_count = 3
        if isinstance(logging_cfg, dict):
            f = logging_cfg.get('file')
            if f is False:
                file_enabled = False
            elif isinstance(f, str):
                logfile_path = f
            elif isinstance(f, dict):
                file_enabled = f.get('enabled', True)
                logfile_path = f.get('path') or f.get('filename') or logfile_path
                file_level = _level_from_any(f.get('level', file_level))
                max_bytes = int(f.get('max_bytes', max_bytes))
                backup_count = int(f.get('backup_count', backup_count))
        if file_enabled and logfile_path:
            try:
                os.makedirs(os.path.dirname(logfile_path) or '.', exist_ok=True)
            except Exception:
                pass
            fh: Optional[logging.Handler] = None
            if _handlers_mod is not None:
                try:
                    fh = _handlers_mod.RotatingFileHandler(logfile_path, maxBytes=max_bytes, backupCount=backup_count, encoding='utf-8')
                except Exception:
                    fh = None
            if fh is None:
                try:
                    fh = logging.FileHandler(logfile_path, encoding='utf-8')
                except Exception:
                    fh = None
            if fh is not None:
                file_fmt = logging.Formatter(
                    '%(asctime)s %(levelname)s %(name)s:%(filename)s:%(lineno)d %(funcName)s() - %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S'
                )
                fh.setFormatter(file_fmt)
                fh.setLevel(file_level)
                fh.addFilter(_PatternFilter(_compile('.*')))
                handlers_specs.append((_compile('.*'), fh, file_level))
    else:
        # Build pattern-specific file handlers with first-match exclusivity and log_chan aggregation
        def _levels_from_names(names: List[str]) -> set:
            res = set()
            for n in names:
                lvl = _LEVELS.get(str(n or '').upper())
                if lvl is not None:
                    res.add(lvl)
            return res
        global _log_chan_map
        _log_chan_map = {}
        for pat, val in pattern_entries:
            log_path = val.get('log_file') or val.get('path') or None
            if not log_path:
                continue
            level = _level_from_any(val.get('log_level', val.get('level', root_level)))
            try:
                os.makedirs(os.path.dirname(log_path) or '.', exist_ok=True)
            except Exception:
                pass
            fh_pat: Optional[logging.Handler] = None
            if _handlers_mod is not None:
                try:
                    fh_pat = _handlers_mod.RotatingFileHandler(log_path, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
                except Exception:
                    fh_pat = None
            if fh_pat is None:
                try:
                    fh_pat = logging.FileHandler(log_path, encoding='utf-8')
                except Exception:
                    fh_pat = None
            if fh_pat is not None:
                file_fmt = logging.Formatter(
                    '%(asctime)s %(levelname)s %(name)s:%(filename)s:%(lineno)d %(funcName)s() - %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S'
                )
                fh_pat.setFormatter(file_fmt)
                fh_pat.setLevel(level)
                fm_filter = _FirstMatchFilter(pat)
                fh_pat.addFilter(fm_filter)
                handlers_specs.append((pat, fh_pat, level))

            # Aggregate IRC log channels from this entry, if any
            log_chan = val.get('log_chan')
            if isinstance(log_chan, dict):
                for chan, lvlnames in log_chan.items():
                    if not chan:
                        continue
                    lvls = _levels_from_names(lvlnames if isinstance(lvlnames, list) else [lvlnames])
                    if chan not in _log_chan_map:
                        _log_chan_map[chan] = set()
                    _log_chan_map[chan].update(lvls)

    # Dedicated commands-output logger handler (optional, defaults to gpt.log)
    cmd_out_cfg = {}
    if isinstance(logging_cfg, dict):
        cmd_out_cfg = logging_cfg.get('commands_output') or {}
    cmd_out_path = None
    if isinstance(cmd_out_cfg, str):
        cmd_out_path = cmd_out_cfg
    elif isinstance(cmd_out_cfg, dict):
        cmd_out_path = cmd_out_cfg.get('log_file') or cmd_out_cfg.get('path')
    if not cmd_out_path:
        # Default to repo-local gpt.log for compatibility
        cmd_out_path = os.path.join(LOG_DIR if os.path.isdir(LOG_DIR) else os.getcwd(), 'gpt.log')
    try:
        os.makedirs(os.path.dirname(cmd_out_path) or '.', exist_ok=True)
    except Exception:
        pass
    try:
        ch_out = _handlers_mod.RotatingFileHandler(cmd_out_path, maxBytes=10*1024*1024, backupCount=2, encoding='utf-8') if _handlers_mod else logging.FileHandler(cmd_out_path, encoding='utf-8')
        ch_out.setLevel(logging.DEBUG)
        ch_out.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
        # Only attach to the commands-output logger, not the root
        cmd_logger = logging.getLogger('pyylmao.commands.output')
        cmd_logger.setLevel(logging.DEBUG)
        # Avoid duplicate handlers if reconfigured
        for h in list(cmd_logger.handlers):
            try:
                cmd_logger.removeHandler(h)
                h.close()
            except Exception:
                pass
        cmd_logger.addHandler(ch_out)
        cmd_logger.propagate = False
    except Exception:
        pass

    # ErrorChannel handler
    errh = ErrorChannelHandler()
    err_fmt = logging.Formatter('%(levelname)s %(name)s:%(filename)s:%(lineno)d - %(message)s')
    errh.setFormatter(err_fmt)
    errh.setLevel(logging.ERROR)
    errh.addFilter(_PatternFilter(_compile('.*')))
    handlers_specs.append((_compile('.*'), errh, logging.ERROR))

    # Apply handlers to root
    root = logging.getLogger()
    # Clear existing configured handlers to avoid duplication
    for h in list(root.handlers):
        try:
            root.removeHandler(h)
            h.close()
        except Exception:
            pass

    # Set root to most permissive; let handlers filter
    root.setLevel(logging.DEBUG)

    for pattern, handler, hlevel in handlers_specs:
        # Pattern filter already attached; ensure handler level
        handler.setLevel(hlevel)
        root.addHandler(handler)

    # Capture warnings via logging
    try:
        logging.captureWarnings(True)
    except Exception:
        pass
    return None
