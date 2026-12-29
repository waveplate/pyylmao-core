from pyylmao.config import enabled_in_conf
from pyylmao.utils import toggle_command

metadata = {
    "pattern": r"^!(enable|disable)\s+(.+)$",
    "description": "Enable/Disable a command status",
    "usage": "!(enable|disable) <trigger>"
}

async def handle(args, connection, channel, nickname, username, hostname):
    enable = True if args[0] == "enable" else False

    try:
        exists = toggle_command(args[1], enable, True)
        if exists:
            return f"Trigger {args[1]} {args[0]}d"
        return "Unknown error"
    except Exception as e:
        return str(e)
