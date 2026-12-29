import re
from pyylmao.runner import kill_running_command, list_running_commands

metadata = {
    "pattern": r"!kill\s+(\d+|all)",
    "description": "Kill a running command by run id.",
    "usage": "!kill <run_id>"
}

async def handle(args, connection, channel, nickname, username, hostname):
    try:
        if args[0] == "all":
            killed = []
            for info in list_running_commands():
                kill_running_command(info['id'])
                killed.append(str(info['id']))
            return "Killed all running commands: " + ", ".join(killed)  
    except Exception as e:
        return f"Error: {e}"

    try:
        run_id = int(args[0])
        success = kill_running_command(run_id)
        if success:
            return f"Killed run #{run_id}"
        else:
            return f"Run #{run_id} not found or could not be killed"
    except ValueError:
        return "Usage: !kill (<id>|all)"


