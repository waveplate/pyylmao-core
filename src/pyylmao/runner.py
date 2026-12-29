import os
import sys
import time
import threading
import inspect
import traceback
import asyncio
import textwrap
import logging
import logging as _logging
from typing import Optional, Any, Dict, List, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyylmao.config import get_config, load_config
from pyylmao.loader import (
    handlers,
    load_handlers,
    commands,
    load_commands,
    commands_needing_reload,
    CommandContext,
    CommandModule,
    ModuleType,
    _get_dir_max_mtime,
)
from pyylmao.adapters.base import MessageEvent, Adapter
from pyylmao.routing import bind_output, send_message, _route_error, _drain_outbox, _get_rate_limiter, _send_line, _enqueue_outbound

logger = logging.getLogger(__name__)
_cmd_output_logger = _logging.getLogger('pyylmao.commands.output')

running_tasks = {}
_run_id_lock = threading.Lock()
_next_run_id = 1

_last_deny_times = {}
_last_deny_lock = threading.Lock()

def _should_send_deny(user_id: str) -> bool:
    now = time.time()
    with _last_deny_lock:
        last_time = _last_deny_times.get(user_id, 0.0)
        if now - last_time >= 60.0:
            _last_deny_times[user_id] = now
            return True
        return False

_DEFAULT_MAX_WORKERS = int(os.getenv('PYYLMAO_MAX_WORKERS', '4'))
try:
    _cfg = get_config()
except Exception:
    _cfg = {}

MAX_COMMAND_WORKERS = int(_cfg.get('max_command_workers', _DEFAULT_MAX_WORKERS))
_executor_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None

def _get_executor() -> ThreadPoolExecutor:
    with _executor_lock:
        global _executor
        if _executor is None or _executor._shutdown:
            _executor = ThreadPoolExecutor(max_workers=MAX_COMMAND_WORKERS, thread_name_prefix='cmd')
        return _executor

def _new_run_id() -> int:
    global _next_run_id
    with _run_id_lock:
        rid = _next_run_id
        _next_run_id += 1
        return rid

def _register_running(context: CommandContext) -> int:
    rid = _new_run_id()
    info = {
        'id': rid,
        'name': context.name,
        'args': context.args,
        'channel': context.channel,
        'nickname': context.nickname,
        'username': context.username,
        'hostname': context.hostname,
        'start': time.time(),
        'thread_id': threading.get_ident(),
        'thread_name': threading.current_thread().name
    }
    running_tasks[rid] = info
    return rid

def _unregister_running(rid: int):
    running_tasks.pop(rid, None)

def list_running_commands() -> list:
    return list(running_tasks.values())

def kill_running_command(run_id: int) -> bool:
    info = running_tasks.get(run_id)
    if not info:
        return False
    tid = info.get('thread_id')
    try:
        import ctypes
        res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_long(tid),
            ctypes.py_object(SystemExit)
        )
        if res == 0:
            return False
        elif res > 1:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_long(tid), None)
            return False
        return True
    except Exception:
        logger.error('kill_running_command failed', exc_info=True)
        return False

def _setup_command_logger(name: str) -> logging.Logger:
    cmd_logger = logging.getLogger(f"pyylmao.commands.{name}")
    if not cmd_logger.handlers:
        pyylmao_home = os.environ.get('PYYLMAO_HOME', '.')
        log_dir = os.path.join(pyylmao_home, 'logs', 'commands')
        try:
            os.makedirs(log_dir, exist_ok=True)
            log_file = os.path.join(log_dir, f"{name}.log")
            handler = logging.FileHandler(log_file, encoding='utf-8')
            formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
            handler.setFormatter(formatter)
            cmd_logger.addHandler(handler)
            cmd_logger.setLevel(logging.INFO)
        except Exception as e:
            logging.getLogger(__name__).error(f"Failed to setup command logger for {name}: {e}")
    return cmd_logger

def make_adapter_sender(
    context: CommandContext,
    info: dict,
    width: Optional[int] = None,
    silent: bool = False,
) -> Callable[[str, str], None]:
    from pyylmao.logger import pick_log_channel_for_level

    def _stderr_dest(chan: str) -> str:
        try:
            return pick_log_channel_for_level(_logging.ERROR) or chan
        except Exception:
            return chan

    def _stdout_dest(chan: str) -> str:
        try:
            return pick_log_channel_for_level(_logging.INFO) or chan
        except Exception:
            return chan

    def _send(line: str, stream: str):
        if line is None:
            return
        text = line.rstrip('\r')
        # The IRC connection accounts for UTF-8 and protocol overhead.
        parts = [text]
        if width is not None and text:
            parts = textwrap.wrap(
                text, width=width, replace_whitespace=False, drop_whitespace=False
            ) or ['']
        
        for part in parts:
            prefix = f"[{stream}][{context.name}][{context.channel or 'global'}] "
            msg = prefix + part
            if stream == 'stderr':
                _cmd_output_logger.warning(msg)
            else:
                _cmd_output_logger.info(msg)
                
            if silent:
                continue
                
            target_chans = []
            if info and info.get('obj'):
                obj = info['obj']
                send_to = getattr(obj, 'send_to', None)
                if send_to is not None:
                    if isinstance(send_to, str):
                        if send_to.lower() in ('all', '*'):
                            if context.event and getattr(context.event, 'adapter', None):
                                target_chans = context.event.adapter.get_channels()
                        else:
                            target_chans = [send_to]
                    elif isinstance(send_to, (list, tuple)):
                        target_chans = list(send_to)
                        
            if not target_chans:
                target_chan = context.channel
                if not target_chan:
                    if stream == 'stderr':
                        target_chan = _stderr_dest('')
                    else:
                        target_chan = _stdout_dest('')
                else:
                    if stream == 'stderr':
                        target_chan = _stderr_dest(target_chan)
                if target_chan:
                    target_chans = [target_chan]
                    
            for chan in target_chans:
                if not chan:
                    continue
                try:
                    _send_line(chan, part, bypass=False)
                except Exception:
                    _enqueue_outbound(chan, part, bypass=False)
                    
    return _send

def find_toolbox_class(ns: dict) -> Optional[type]:
    def _is_toolbox(cls) -> bool:
        import llm
        if hasattr(llm, 'Toolbox') and isinstance(cls, type) and issubclass(cls, llm.Toolbox):
            return True
        if not isinstance(cls, type):
            return False
        try:
            for b in getattr(cls, '__mro__', [])[1:]:
                mod = getattr(b, '__module__', '') or ''
                if getattr(b, '__name__', '') == 'Toolbox' and mod.startswith('llm'):
                    return True
        except Exception:
            pass
        return False

    c = ns.get('Command')
    if isinstance(c, type) and _is_toolbox(c):
        return c

    for name, obj in ns.items():
        if isinstance(obj, type) and not name.startswith('_'):
            if _is_toolbox(obj) and hasattr(obj, 'pattern'):
                return obj
    return None

class _ThreadPatch:
    def __init__(self, send):
        self._send = send
        self._orig_thread = None
        self._orig_exhook = None

    def __enter__(self):
        self._orig_thread = threading.Thread
        self._orig_exhook = getattr(threading, 'excepthook', None)

        class _InheritRouterThread(self._orig_thread):
            def run(self_inner):
                with bind_output(self._send):
                    try:
                        super().run()
                    except SystemExit:
                        raise
                    except Exception:
                        traceback.print_exc()

        threading.Thread = _InheritRouterThread

        def _thread_excepthook(args):
            try:
                with bind_output(self._send):
                    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
            except Exception:
                logger.error(
                    'Unhandled thread exception',
                    exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
                )

        try:
            threading.excepthook = _thread_excepthook
        except Exception:
            pass
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._orig_thread is not None:
            threading.Thread = self._orig_thread
        if self._orig_exhook is not None:
            try:
                threading.excepthook = self._orig_exhook
            except Exception:
                pass
        return None

def _run_code_string(code: str, context: CommandContext, silent: bool = False):
    info = {'obj': None}
    send_fn = make_adapter_sender(context=context, info=info, silent=silent)
    module_name = f"pyylmao.commands.{context.name}.ins_{int(time.time() * 1000)}_{threading.get_ident()}"
    filepath = context.filepath or '<string>'
    ns = {
        '__name__': module_name,
        '__file__': filepath,
        '__package__': '.'.join(['pyylmao', 'commands', context.name]),
        '__builtins__': __builtins__
    }

    with _ThreadPatch(send_fn):
        with bind_output(send_fn):
            compiled = compile(code, filepath, 'exec')
            exec(compiled, ns, ns)
            _execute_in_ns(ns, context, info, silent=silent)

def _execute_in_ns(ns: dict, context: CommandContext, info: dict, silent: bool = False):
    def _build_kwargs(sig):
        kwargs = {}
        if 'event' in sig.parameters:
            kwargs['event'] = context.event
        if 'args' in sig.parameters:
            kwargs['args'] = context.args
        if 'channel' in sig.parameters:
            kwargs['channel'] = context.channel
        if 'nickname' in sig.parameters:
            kwargs['nickname'] = context.nickname
        if 'username' in sig.parameters:
            kwargs['username'] = context.username
        if 'hostname' in sig.parameters:
            kwargs['hostname'] = context.hostname
        if 'connection' in sig.parameters:
            if context.event and getattr(context.event, 'adapter', None):
                kwargs['connection'] = context.event.adapter.get_connection()
        if 'logger' in sig.parameters:
            kwargs['logger'] = _setup_command_logger(context.name)
        if 'path' in sig.parameters:
            p = None
            if context.filepath and context.filepath != '<string>':
                p = Path(os.path.dirname(context.filepath))
            kwargs['path'] = p
        return kwargs

    TB = find_toolbox_class(ns)
    try:
        if TB:
            init_method = TB.__init__
            if hasattr(init_method, '__code__') and hasattr(init_method, '__closure__') and init_method.__closure__:
                freevars = init_method.__code__.co_freevars
                if 'original_init' in freevars:
                    idx = freevars.index('original_init')
                    cell = init_method.__closure__[idx]
                    if cell and hasattr(cell, 'cell_contents') and cell.cell_contents:
                        init_method = cell.cell_contents

            sig = inspect.signature(init_method)
            kwargs = _build_kwargs(sig)
            obj = TB(**kwargs)
            cmd_dir_path = Path(os.path.dirname(context.filepath)) if context.filepath and context.filepath != '<string>' else None
            obj.path = cmd_dir_path
            info['obj'] = obj

            hook = getattr(obj, '_onload', None)
            if callable(hook):
                res = hook()
                if inspect.iscoroutine(res):
                    asyncio.run(res)
        else:
            entry_fn = ns.get('entrypoint')
            if callable(entry_fn):
                sig = inspect.signature(entry_fn)
                kwargs = _build_kwargs(sig)
                res = entry_fn(**kwargs)
                if inspect.iscoroutine(res):
                    asyncio.run(res)
            else:
                run_fn = ns.get('run')
                if callable(run_fn):
                    res = run_fn()
                    if inspect.iscoroutine(res):
                        asyncio.run(res)
    except SystemExit:
        logger.info(f"Command {context.name} exited cleanly.")
    except Exception:
        traceback_str = traceback.format_exc()
        if silent:
            _cmd_output_logger.error(f"Eval exception: {traceback_str}")
        else:
            for line in traceback_str.split('\n'):
                for wrapline in textwrap.wrap(line, width=200):
                    print(f"\x0304{wrapline}")

def _run_module_file(context: CommandContext, silent: bool = False):
    try:
        with open(context.filepath, 'r', encoding='utf-8') as f:
            code = f.read()
    except Exception:
        logger.error(f"Failed to read command file: {context.filepath}", exc_info=True)
        return

    mod_dir = os.path.dirname(context.filepath)
    added_path = False
    if mod_dir and mod_dir not in sys.path:
        sys.path.insert(0, mod_dir)
        added_path = True
        
    try:
        _run_code_string(code, context, silent=silent)
    finally:
        if added_path:
            if mod_dir in sys.path:
                try:
                    sys.path.remove(mod_dir)
                except ValueError:
                    pass

def run_eval(code: str, event: MessageEvent, name: str, silent: bool = False):
    import tempfile
    try:
        with tempfile.NamedTemporaryFile('w', suffix='.py', prefix=f"pyylmao_eval_{name}_", delete=False) as tf:
            tf.write(code)
            temp_path = tf.name
            
        module_name = f"pyylmao.dynamic.{name}"
        spec = importlib.util.spec_from_file_location(module_name, temp_path)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            m = CommandModule(name=name, module=module, path=temp_path, mtime=time.time())
            ctx = CommandContext(event, m, args=[])
            
            def _target():
                run_id = _register_running(ctx)
                try:
                    _run_code_string(code, ctx, silent=silent)
                finally:
                    _unregister_running(run_id)
                    
            _get_executor().submit(_target)
    except Exception as e:
        logger.error(f"Failed to setup eval: {e}", exc_info=True)

async def execute_command(context: CommandContext):
    def _target():
        run_id = _register_running(context)
        try:
            current = commands.get(context.name)
            cmd_dir = context.filepath if os.path.isdir(context.filepath) else os.path.dirname(context.filepath)
            mtime = _get_dir_max_mtime(cmd_dir)
            if current is None or current.mtime != mtime:
                load_commands(command_names=[context.name])
            _run_module_file(context=context)
        except Exception as e:
            logger.error(f"execute_command failed: {e}", exc_info=True)
        finally:
            _unregister_running(run_id)

    _get_executor().submit(_target)

async def handle_custom_commands(event: MessageEvent):
    stale = commands_needing_reload()
    if stale:
        load_commands(command_names=stale)
        
    cfg = get_config()
    triggerable_modules = [
        (name, module)
        for name in dict.fromkeys(cfg.get('enabled', []))
        if (module := commands.get(name)) is not None
        and module.is_user_triggerable
    ]
    for name, module in triggerable_modules:
        if not module.triggered_by(event):
            continue
            
        if event.nickname and event.username and event.hostname:
            from pyylmao.acl import acl_manager
            user = acl_manager.authenticate_irc(event.nickname, event.username, event.hostname)
            if not acl_manager.is_allowed(user, name):
                if acl_manager.is_deny_message_enabled():
                    if _should_send_deny(user.unique_id):
                        deny_msg = 'Access is denied due to ACL policy'
                        try:
                            _send_line(event.channel, deny_msg, bypass=False)
                        except Exception:
                            _send_msg(event.channel, deny_msg)
                continue
                
        ctx = CommandContext(event, module, args=None)
        logger.info(f"Matched '{name}' with args {ctx.args}; executing @ {time.time()}")
        try:
            await execute_command(ctx)
        except Exception as e:
            logger.error(f"Failed to execute custom command {name}: {e}")

async def process_message(event: MessageEvent):
    try:
        from pyylmao.handlers.ignore import is_ignored

        if is_ignored(event.nickname, event.username, event.hostname):
            logger.debug(
                "Ignoring event from hostmask %s!%s@%s",
                event.nickname,
                event.username,
                event.hostname,
            )
            return
    except Exception:
        # Ignore failures must not take the entire command dispatcher offline.
        logger.error("Failed to check hostmask ignores", exc_info=True)

    _drain_outbox()

    global handlers
    if not handlers:
        handlers = load_handlers()

    if event.event_type not in ('pubmsg', 'privmsg'):
        # Protocol events can arrive in bursts (for example, NAMES replies).
        # Only charge the shared processing budget when a command wants them.
        stale = commands_needing_reload()
        if stale:
            load_commands(command_names=stale)
        cfg = get_config()
        modules = list(handlers.values()) + [
            commands[name] for name in dict.fromkeys(cfg.get('enabled', []))
            if name in commands
        ]
        if not any(module.triggered_by(event) for module in modules):
            return

    rl = _get_rate_limiter()
    if rl and not rl.try_consume():
        _route_error(event.channel, 'Rate limit exceeded; dropping message processing')
        return

    try:
        for name, module in handlers.items():
            if not module.triggered_by(event):
                continue
            
            if event.nickname and event.username and event.hostname:
                import re
                is_auth_cmd = (name == 'acl' and bool(re.match(r'^\s*[!?](register|login|passwd)\b', event.text or '')))
                if not is_auth_cmd:
                    from pyylmao.acl import acl_manager
                    user = acl_manager.authenticate_irc(event.nickname, event.username, event.hostname)
                    if not acl_manager.is_allowed(user, name):
                        if acl_manager.is_deny_message_enabled():
                            if _should_send_deny(user.unique_id):
                                deny_msg = 'Access is denied due to ACL policy'
                                try:
                                    _send_line(event.channel, deny_msg, bypass=False)
                                except Exception:
                                    _send_msg(event.channel, deny_msg)
                        return
                        
            ctx = CommandContext(event, module, args=None)
            logger.info(f"==================== Executing handler {name} ====================")
            args = ctx.args
            conn = event.adapter.get_connection() if event.adapter else None
            
            try:
                resp = await module.entry_fn(args, conn, event.channel, event.nickname, event.username, event.hostname)
                if resp:
                    for line in str(resp).split('\n'):
                        try:
                            _send_line(event.channel, line, bypass=False)
                        except Exception:
                            try:
                                _send_line(event.channel, line, bypass=False)
                            except Exception:
                                _send_msg(event.channel, line)
                return
            except Exception as e:
                _route_error(event.channel, f"Error in handler OEUOEUOEU {name}: {repr(e)}")
                return
    except Exception:
        _route_error(event.channel, 'Failed to load command handlers')
        return

    await handle_custom_commands(event=event)
