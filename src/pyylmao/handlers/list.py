import time
from pyylmao.runner import list_running_commands

metadata = {
    "pattern": r"!list",
    "description": "List currently running commands (threads).",
    "usage": "!list"
}

async def handle(args, connection, channel, nickname, username, hostname):
    runs = list_running_commands()

    if not runs:
        return "No commands running."
    
    lines = ["Running commands:"]
    now = time.time()
    
    for info in sorted(runs, key=lambda x: x['start']):
        dur = int(now - info['start'])
        lines.append(f"#{info['id']} {info['name']} args={info['args']} on {info['channel']} t={dur}s")
    return "\n".join(lines)
