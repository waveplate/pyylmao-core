import os
import logging
import pschedule
import json
import traceback
import pytz
from datetime import datetime
from typing import List, Optional

from pyylmao.config import BASE_DIR
from pyylmao.kv.backends.sqlite import KvContext

logger = logging.getLogger(__name__)

# KV context for schedule task definitions
tasks_kv = KvContext("pyylmao.scheduler")

_scheduler = None

def get_scheduler() -> pschedule.Scheduler:
    global _scheduler
    if _scheduler is None:
        store_path = os.path.join(BASE_DIR, ".jobs")
        # Initialize pschedule.Scheduler with fs-backed store
        _scheduler = pschedule.Scheduler(store=store_path)
        _scheduler.register_func(run_task)
    return _scheduler

def start_scheduler():
    """Starts the scheduler thread."""
    try:
        s = get_scheduler()
        if not s.is_running():
            s.start()
            logger.info("[Scheduler] Persistence-backed scheduler started.")
        else:
            logger.info("[Scheduler] Scheduler is already running.")
    except Exception as e:
        logger.error(f"[Scheduler] Failed to start scheduler: {e}", exc_info=True)

def stop_scheduler():
    """Stops the scheduler thread."""
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown()
            logger.info("[Scheduler] Scheduler stopped.")
        except Exception as e:
            logger.error(f"[Scheduler] Failed to stop scheduler: {e}", exc_info=True)

def run_command_locally(command_name: str, args: List[str], event) -> str:
    """
    Executes a bot command in-process, capturing its printed output.
    Uses bind_output to redirect stdout/stderr to a local buffer.
    """
    from pyylmao.loader import commands
    from pyylmao.routing import bind_output
    import inspect
    import asyncio

    module_obj = commands.get(command_name)
    if not module_obj:
        raise ValueError(f"Command '{command_name}' is not loaded or enabled.")

    output_lines = []
    def sink(line: str, stream: str):
        output_lines.append(line)

    # Bind stdout/stderr for this thread
    with bind_output(sink):
        ns = module_obj.module.__dict__

        def get_kwargs(sig):
            kwargs = {}
            if "event" in sig.parameters:
                kwargs["event"] = event
            if "args" in sig.parameters:
                kwargs["args"] = args
            if "channel" in sig.parameters:
                kwargs["channel"] = event.channel
            if "nickname" in sig.parameters:
                kwargs["nickname"] = event.nickname
            if "username" in sig.parameters:
                kwargs["username"] = event.username
            if "hostname" in sig.parameters:
                kwargs["hostname"] = event.hostname
            if "connection" in sig.parameters and event.adapter:
                kwargs["connection"] = event.adapter.get_connection()
            return kwargs

        try:
            from pyylmao.runner import find_toolbox_class
            TB = find_toolbox_class(ns)
            if TB:
                # Handle Toolbox wrapped __init__ matching runner.py
                init_method = TB.__init__
                if hasattr(init_method, "__code__") and hasattr(init_method, "__closure__") and init_method.__closure__:
                    freevars = init_method.__code__.co_freevars
                    if "original_init" in freevars:
                        idx = freevars.index("original_init")
                        cell = init_method.__closure__[idx]
                        if cell and hasattr(cell, "cell_contents") and cell.cell_contents:
                            init_method = cell.cell_contents

                sig = inspect.signature(init_method)
                kwargs = get_kwargs(sig)
                obj = TB(**kwargs)
                hook = getattr(obj, "_onload", None)
                if callable(hook):
                    res = hook()
                    if inspect.iscoroutine(res):
                        asyncio.run(res)
            else:
                entry_fn = ns.get("entrypoint")
                if callable(entry_fn):
                    sig = inspect.signature(entry_fn)
                    kwargs = get_kwargs(sig)
                    res = entry_fn(**kwargs)
                    if inspect.iscoroutine(res):
                        asyncio.run(res)
                else:
                    run_fn = ns.get("run")
                    if callable(run_fn):
                        res = run_fn()
                        if inspect.iscoroutine(res):
                            asyncio.run(res)
        except SystemExit:
            # SystemExit is expected from sys.exit() in commands
            pass

    return "\n".join(output_lines)

def run_task(task_id: str):
    """
    Callback function executed by pschedule.
    Resolves the task_id from KV database, runs command, and runs the evaluation script.
    """
    logger.info(f"[Scheduler] Running task: {task_id}")
    task_res = tasks_kv.get(f"tasks.{task_id}")
    if not task_res.success:
        logger.warning(f"[Scheduler] Task {task_id} not found in database.")
        return

    task = task_res.expect(dict)
    if not task:
        logger.warning(f"[Scheduler] Task {task_id} data is empty.")
        return

    # Check if task is enabled
    if not task.get("enabled", True):
        logger.info(f"[Scheduler] Task '{task_id}' is disabled. Skipping execution.")
        return

    # Check active time window in requested timezone
    active_window = task.get("active_window")
    if active_window:
        tz_name = task.get("timezone", "America/Los_Angeles")
        try:
            tz = pytz.timezone(tz_name)
            now_tz = datetime.now(tz)
            start_h = active_window.get("start_hour", 0)
            end_h = active_window.get("end_hour", 23)
            # Checks if current hour is within range
            if not (start_h <= now_tz.hour <= end_h):
                logger.info(f"[Scheduler] Outside active window ({start_h:02d}:00 to {end_h:02d}:00 {tz_name}). Skipping execution.")
                return
        except Exception as e:
            logger.error(f"[Scheduler] Error checking timezone/active window: {e}")

    # Build mock MessageEvent and run command
    from pyylmao.adapters.irc import bot as irc_bot
    if irc_bot is None or irc_bot.connection is None:
        logger.warning("[Scheduler] No active IRC bot/connection found. Skipping execution.")
        return

    from pyylmao.adapters.base import MessageEvent
    mock_event = MessageEvent(
        event_type="pubmsg",
        text="",
        channel="",
        nickname="scheduler",
        username="scheduler",
        hostname="localhost",
        adapter=irc_bot.adapter
    )

    command_name = task.get("command_name")
    args = task.get("args", [])
    eval_script = task.get("eval_script")

    try:
        if command_name:
            output = run_command_locally(command_name, args, mock_event)
            logger.info(f"[Scheduler] Completed running command '{command_name}'. Output length: {len(output)}")
        else:
            output = ""
            logger.info(f"[Scheduler] No command_name specified for task '{task_id}', skipping command run.")

        # Define evaluation variables/callbacks
        channels = irc_bot.adapter.get_channels()
        target_channel = task.get("target_channel")

        def send_message(channel: str, message: str):
            irc_bot.adapter.send_message(channel, message)

        def send_reply(message: str):
            if target_channel:
                irc_bot.adapter.send_message(target_channel, message)
            else:
                logger.warning(f"[Scheduler] No target_channel configured for task {task_id}.")

        def send_to_all_channels(message: str):
            for chan in channels:
                irc_bot.adapter.send_message(chan, message)

        def delete_self():
            try:
                s = get_scheduler()
                job = s._get_job_by_id(task_id)
                if job:
                    job.delete()
                tasks_kv.delete(f"tasks.{task_id}")
                logger.info(f"[Scheduler] Task '{task_id}' successfully deleted itself.")
            except Exception as e:
                logger.error(f"[Scheduler] Error deleting self for task '{task_id}': {e}")

        def disable_self():
            try:
                task_res_inner = tasks_kv.get(f"tasks.{task_id}")
                if task_res_inner.success:
                    payload = task_res_inner.expect(dict)
                    payload["enabled"] = False
                    tasks_kv.set(f"tasks.{task_id}", payload)
                    logger.info(f"[Scheduler] Task '{task_id}' successfully disabled itself.")
            except Exception as e:
                logger.error(f"[Scheduler] Error disabling self for task '{task_id}': {e}")

        def schedule_next(interval: int, unit: Optional[str] = None):
            if not isinstance(interval, int) or interval <= 0:
                raise ValueError("Interval must be a positive integer.")
            if unit is not None:
                valid_units = {"seconds", "minutes", "hours", "days", "weeks"}
                if unit not in valid_units:
                    raise ValueError(f"Invalid unit. Must be one of {valid_units}")
            try:
                s = get_scheduler()
                job = s._get_job_by_id(task_id)
                if job:
                    job.interval = interval
                    if unit:
                        job.unit = unit
                    s._register_persistent_job(job)
                    logger.info(f"[Scheduler] Dynamically rescheduled task '{task_id}' to run every {interval} {unit or job.unit}")
                
                task_res_inner = tasks_kv.get(f"tasks.{task_id}")
                if task_res_inner.success:
                    payload = task_res_inner.expect(dict)
                    payload["interval"] = interval
                    if unit:
                        payload["unit"] = unit
                    tasks_kv.set(f"tasks.{task_id}", payload)
            except Exception as e:
                logger.error(f"[Scheduler] Error rescheduling task '{task_id}': {e}")

        eval_globals = {
            "output": output,
            "channels": channels,
            "target_channel": target_channel,
            "send_message": send_message,
            "send_reply": send_reply,
            "send_to_all_channels": send_to_all_channels,
            "delete_self": delete_self,
            "disable_self": disable_self,
            "schedule_next": schedule_next,
            "logger": logger,
            "__builtins__": __builtins__
        }

        # Execute the python evaluation script
        exec(eval_script, eval_globals, eval_globals)

    except Exception as e:
        logger.error(f"[Scheduler] Error executing task {task_id}: {e}", exc_info=True)

def trigger_task_sync(task_id: str, dry_run: bool = False) -> dict:
    """
    Executes a task synchronously for debugging purposes.
    Captures output, execution status, and simulated or real actions.
    """
    logger.info(f"[Scheduler] Triggering task '{task_id}' (dry_run={dry_run})")
    task_res = tasks_kv.get(f"tasks.{task_id}")
    if not task_res.success:
        return {"success": False, "error": f"Task '{task_id}' not found in database."}

    task = task_res.expect(dict)
    if not task:
        return {"success": False, "error": f"Task '{task_id}' data is empty."}

    from pyylmao.adapters.irc import bot as irc_bot
    from pyylmao.adapters.base import MessageEvent

    mock_event = MessageEvent(
        event_type="pubmsg",
        text="",
        channel=task.get("target_channel") or "",
        nickname="scheduler_debug",
        username="scheduler_debug",
        hostname="localhost",
        adapter=irc_bot.adapter if irc_bot else None
    )

    command_name = task.get("command_name")
    args = task.get("args", [])
    eval_script = task.get("eval_script")

    output = ""
    actions = []

    try:
        if command_name:
            output = run_command_locally(command_name, args, mock_event)
            logger.info(f"[Scheduler] Trigger task command '{command_name}' output length: {len(output)}")
        else:
            output = ""

        channels = irc_bot.adapter.get_channels() if irc_bot else ["#debug"]
        target_channel = task.get("target_channel")

        def send_message(channel: str, message: str):
            actions.append({"action": "send_message", "channel": channel, "message": message})
            if not dry_run and irc_bot:
                irc_bot.adapter.send_message(channel, message)

        def send_reply(message: str):
            actions.append({"action": "send_reply", "channel": target_channel or "#debug", "message": message})
            if not dry_run and irc_bot:
                if target_channel:
                    irc_bot.adapter.send_message(target_channel, message)

        def send_to_all_channels(message: str):
            actions.append({"action": "send_to_all_channels", "message": message})
            if not dry_run and irc_bot:
                for chan in channels:
                    irc_bot.adapter.send_message(chan, message)

        def delete_self():
            actions.append({"action": "delete_self"})
            if not dry_run:
                try:
                    s = get_scheduler()
                    job = s._get_job_by_id(task_id)
                    if job:
                        job.delete()
                    tasks_kv.delete(f"tasks.{task_id}")
                except Exception as e:
                    logger.error(f"[Scheduler] Error delete_self in trigger: {e}")

        def disable_self():
            actions.append({"action": "disable_self"})
            if not dry_run:
                try:
                    task_res_inner = tasks_kv.get(f"tasks.{task_id}")
                    if task_res_inner.success:
                        payload = task_res_inner.expect(dict)
                        payload["enabled"] = False
                        tasks_kv.set(f"tasks.{task_id}", payload)
                except Exception as e:
                    logger.error(f"[Scheduler] Error disable_self in trigger: {e}")

        def schedule_next(interval: int, unit: Optional[str] = None):
            if not isinstance(interval, int) or interval <= 0:
                raise ValueError("Interval must be a positive integer.")
            if unit is not None:
                valid_units = {"seconds", "minutes", "hours", "days", "weeks"}
                if unit not in valid_units:
                    raise ValueError(f"Invalid unit. Must be one of {valid_units}")
            actions.append({"action": "schedule_next", "interval": interval, "unit": unit})
            if not dry_run:
                try:
                    s = get_scheduler()
                    job = s._get_job_by_id(task_id)
                    if job:
                        job.interval = interval
                        if unit:
                            job.unit = unit
                        s._register_persistent_job(job)
                    
                    task_res_inner = tasks_kv.get(f"tasks.{task_id}")
                    if task_res_inner.success:
                        payload = task_res_inner.expect(dict)
                        payload["interval"] = interval
                        if unit:
                            payload["unit"] = unit
                        tasks_kv.set(f"tasks.{task_id}", payload)
                except Exception as e:
                    logger.error(f"[Scheduler] Error schedule_next in trigger: {e}")

        eval_globals = {
            "output": output,
            "channels": channels,
            "target_channel": target_channel,
            "send_message": send_message,
            "send_reply": send_reply,
            "send_to_all_channels": send_to_all_channels,
            "delete_self": delete_self,
            "disable_self": disable_self,
            "schedule_next": schedule_next,
            "logger": logger,
            "__builtins__": __builtins__
        }

        exec(eval_script, eval_globals, eval_globals)
        return {
            "success": True,
            "error": None,
            "command_output": output,
            "actions": actions
        }

    except Exception as e:
        import traceback
        return {
            "success": False,
            "error": f"Error executing debug trigger: {e}\n{traceback.format_exc()}",
            "command_output": output,
            "actions": actions
        }
