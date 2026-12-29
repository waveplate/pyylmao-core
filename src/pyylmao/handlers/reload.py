import re
import logging
from pyylmao.loader import reload_modules, reload_handlers

logger = logging.getLogger(__name__)

metadata = {
    "pattern": r"(!|\?)reload\s?([\w\.]+)?$",
    "description": "Reload pyylmao submodules",
    "usage": "todo"
}

async def handle(args, connection, channel, nickname, username, hostname):
    try:
        # No args: reload all handlers
        if not args[1]:
            results = reload_handlers(None)
            out = []
            if results:
                success = [r for r in results if not r['exception']]
                failed = [r for r in results if r['exception']]
                if success:
                    out.append("\x02\x1freloaded:\x1f\x02")
                    for r in success:
                        out.append(f"- {r['name']}")
                if failed:
                    out.append("\x02\x1ffailed:\x1f\x02")
                    for r in failed:
                        out.append(f"- {r['name']}: \x1d{r['exception']}\x1d")
            else:
                out.append("\x02no handler modules found\x02")
            return "\n".join(out)

        names = args[1].split(" ")

        results = reload_handlers(names=names)

        logger.info(f"results {results}")

        out = []

        if results:
            success = []
            failed = []
            for result in results:
                if result['exception']:
                    failed.append(result)
                else:
                    success.append(result)

            if success:
                out.append("\x02\x1freloaded:\x1f\x02")
                for result in success:
                    out.append(f"- {result['name']}")
            
            if failed:
                out.append("\x02\x1ffailed:\x1f\x02")
                for result in failed:
                    out.append(f"- {result['name']}: \x1d{result['exception']}\x1d")
        else:
            out.append("\x02no modules found matching query\x02")
        return "\n".join(out)
    except Exception as e:
        return f'Error: {repr(e)}'
