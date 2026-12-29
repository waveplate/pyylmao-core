metadata = {
    "pattern": r"!die",
    "description": "Force an immediate shutdown",
    "usage": "!die"
}

import os

async def handle(args, connection, channel, nickname, username, hostname):
    os._exit(0)
    return "if you see this it probabbly didn't work"
