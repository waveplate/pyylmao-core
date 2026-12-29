import os
from pyylmao.utils import git_get_command_revisions, git_rollback_command
from pyylmao.config import BASE_DIR

metadata = {
    "pattern": r"^([!?])revisions?(?:\s+(\S+))?(?:\s+(rollback|switch)\s+(\S+))?$",
    "description": "View revisions of a command or switch to a previous revision.",
    "usage": "!revision <command> OR !revision <command> rollback <commit_hash>"
}

async def handle(args, connection, channel, nickname, username, hostname):
    prefix = args[0]
    command_name = args[1]
    action = args[2]
    commit_hash = args[3]

    # tasteful IRC formatting helpers
    BOLD = "\x02"
    UNDERLINE = "\x1f"
    ITALIC = "\x1d"
    RESET = "\x0f"
    COLOR_BLUE = "\x0312"
    COLOR_GREEN = "\x0303"
    COLOR_RED = "\x0304"
    COLOR_GREY = "\x0314"

    usage_info = (
        f"{BOLD}{UNDERLINE}{COLOR_BLUE}Revision Control Usage{RESET}\n"
        f"  {BOLD}!revision <command>{RESET} - {ITALIC}List revisions of a command{RESET}\n"
        f"  {BOLD}!revision <command> rollback <commit_hash>{RESET} - {ITALIC}Switch to a previous revision{RESET}"
    )

    # 1. Handle usage requested (?revision or missing command name)
    if prefix == "?" or not command_name:
        return usage_info

    # 2. Verify command exists in our commands directory
    commands_dir = os.path.join(BASE_DIR, 'src', 'commands')
    command_file = os.path.join(commands_dir, command_name, '__init__.py')
    
    if not os.path.exists(command_file):
        return f"{BOLD}{COLOR_RED}Error:{RESET} Command '{BOLD}{command_name}{RESET}' does not exist."

    if not action:
        # User wants to list revisions
        revisions = git_get_command_revisions(command_name)
        if not revisions:
            return f"{BOLD}{COLOR_RED}Error:{RESET} No revisions found for command '{BOLD}{command_name}{RESET}'."
        
        reply = f"{BOLD}{COLOR_BLUE}Revisions for '{command_name}':{RESET}\n"
        # Return at most 10 revisions to avoid spamming
        for rev in revisions[:10]:
            short_hash = rev['commit'][:8]
            reply += f"  [{BOLD}{COLOR_GREEN}{short_hash}{RESET}] {COLOR_GREY}{rev['date']}{RESET} by {BOLD}{rev['author']}{RESET}: {ITALIC}{rev['message']}{RESET}\n"
        
        if len(revisions) > 10:
            reply += f"... and {BOLD}{len(revisions) - 10}{RESET} more revisions."
        return reply

    elif action in ("rollback", "switch"):
        if not commit_hash:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Please specify a commit hash. Usage: {ITALIC}!revision <command> rollback <commit_hash>{RESET}"
        
        # Verify if the commit hash exists in command's history
        revisions = git_get_command_revisions(command_name)
        valid_commit = False
        full_commit_hash = None
        for rev in revisions:
            if rev['commit'].startswith(commit_hash.lower()):
                valid_commit = True
                full_commit_hash = rev['commit']
                break
                
        if not valid_commit:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Commit hash '{BOLD}{commit_hash}{RESET}' is not a valid revision for command '{BOLD}{command_name}{RESET}'."

        # Perform rollback
        success = git_rollback_command(command_name, full_commit_hash)
        if success:
            return f"{BOLD}{COLOR_GREEN}Success:{RESET} Rolled back '{BOLD}{command_name}{RESET}' to revision [{BOLD}{COLOR_BLUE}{full_commit_hash[:8]}{RESET}]."
        else:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Failed to roll back '{BOLD}{command_name}{RESET}' to revision [{BOLD}{COLOR_BLUE}{full_commit_hash[:8]}{RESET}]."
    else:
        return usage_info
