import re
import shlex
import logging
from pyylmao.acl import (
    Role,
    acl_manager,
    add_ignored_hostmask,
    list_ignored_hostmasks,
    remove_ignored_hostmask,
)

logger = logging.getLogger(__name__)

metadata = {
    "pattern": r"^([!?])(register|login|passwd|acl|ignore|unignore|ignores)(?:\s+(.+))?$",
    "trigger_on": ["pubmsg", "privmsg"],
    "description": "Access Control List management, user registration, hostmask ignores, and login authentication",
    "usage": "!register <user> <pw> | !login <user> <pw> | !passwd <pw> | !ignore <regex> | !unignore <regex> | !ignores | !acl <get|set|del|list|users|role|user|messages|whoami|ignore|unignore|ignores> [args...]"
}

async def handle(args, connection, channel, nickname, username, hostname):
    prefix = args[0]
    cmd = args[1].lower()
    rest = args[2] if len(args) > 2 else ""

    # Tasteful IRC formatting helpers
    BOLD = "\x02"
    UNDERLINE = "\x1f"
    ITALIC = "\x1d"
    RESET = "\x0f"
    COLOR_BLUE = "\x0312"
    COLOR_GREEN = "\x0303"
    COLOR_RED = "\x0304"
    COLOR_GREY = "\x0314"

    help_message = (
        f"{BOLD}{UNDERLINE}{COLOR_BLUE}Access Control (ACL) Help:{RESET}\n"
        f"  {BOLD}!register <username> <password>{RESET} - {ITALIC}Register a new user account{RESET}\n"
        f"  {BOLD}!login <username> <password>{RESET} - {ITALIC}Authenticate and bind to current hostmask{RESET}\n"
        f"  {BOLD}!passwd <new-password>{RESET} - {ITALIC}Change your own password while logged in{RESET}\n"
        f"  {BOLD}!acl register <username> <password> [ident@host]{RESET} - {ITALIC}Register an account for someone else (OWNER only){RESET}\n"
        f"  {BOLD}!acl whoami{RESET} - {ITALIC}Check your current authentication status and role{RESET}\n"
        f"  {BOLD}!acl list{RESET} - {ITALIC}List all configured ACL rules for commands and handlers{RESET}\n"
        f"  {BOLD}!acl get <target>{RESET} - {ITALIC}Get ACL rules for a specific command or handler{RESET}\n"
        f"  {BOLD}!acl set <target> <expr...>{RESET} - {ITALIC}Configure access rules for a command or handler (e.g. OWNER, REGISTERED, guest){RESET}\n"
        f"  {BOLD}!acl del <target>{RESET} - {ITALIC}Remove all access rules for a command or handler{RESET}\n"
        f"  {BOLD}!acl users{RESET} - {ITALIC}List all registered user accounts and roles{RESET}\n"
        f"  {BOLD}!acl role <username> <role>{RESET} - {ITALIC}Update a user's role (OWNER, ADMIN, REGISTERED, etc.){RESET}\n"
        f"  {BOLD}!acl user <username> <hostmask> <role>{RESET} - {ITALIC}Directly create a user with a role and hostmask mapping{RESET}\n"
        f"  {BOLD}!acl messages [on|off]{RESET} - {ITALIC}Turn on/off showing access denied messages in general{RESET}\n"
        f"  {BOLD}!ignore <regexp>{RESET} / {BOLD}!unignore <regexp>{RESET} / {BOLD}!ignores{RESET} - {ITALIC}Manage hostmask ignore regexps (OWNER only){RESET}"
    )

    def _handle_ignore(ignore_cmd: str, pattern: str | None) -> str:
        if user.role != Role.OWNER:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Only {BOLD}acl.OWNER{RESET} may manage hostmask ignores."
        if ignore_cmd == "ignores" or (ignore_cmd == "ignore" and not pattern):
            patterns = list_ignored_hostmasks()
            if not patterns:
                return "No hostmask ignore regexps configured."
            return "Hostmask ignore regexps:\n" + "\n".join(
                f"  {idx}. {val}" for idx, val in enumerate(patterns, start=1)
            )
        if not pattern:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!{ignore_cmd} <regexp>{RESET}"
        if ignore_cmd == "ignore":
            try:
                added = add_ignored_hostmask(pattern)
            except re.error as exc:
                return f"Invalid hostmask regexp: {exc}"
            except Exception:
                logger.error("Failed to add hostmask ignore", exc_info=True)
                return "Failed to save hostmask ignore regexp."
            if not added:
                return f"Hostmask ignore regexp already exists: {pattern}"
            return f"Ignoring hostmasks matching: {pattern}"
        try:
            removed = remove_ignored_hostmask(pattern)
        except Exception:
            logger.error("Failed to remove hostmask ignore", exc_info=True)
            return "Failed to remove hostmask ignore regexp."
        if not removed:
            return f"Hostmask ignore regexp not found: {pattern}"
        return f"Removed hostmask ignore regexp: {pattern}"

    # 1. Handle usage requested (?acl, ?register, ?login, ?passwd, ?ignore)
    if prefix == "?":
        return help_message

    # 2. Authenticate current sender using hostmask
    user = acl_manager.authenticate_irc(nickname, username, hostname)

    if cmd in ("ignore", "unignore", "ignores"):
        return _handle_ignore(cmd, rest or None)
    
    # Parse rest string safely
    sub_args = []
    if rest:
        try:
            sub_args = shlex.split(rest)
        except Exception:
            sub_args = rest.split()
            
    if cmd == "register":
        if len(sub_args) < 2:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!register <username> <password>{RESET}"
        u_name = sub_args[0]
        u_pass = sub_args[1]
        
        try:
            # role=None triggers auto-assignment (Role.OWNER if no owner exists, Role.REGISTERED otherwise)
            success = acl_manager.register_user(
                username=u_name,
                password=u_pass,
                role=None,
                nick=nickname,
                ident=username,
                host=hostname
            )
            if success:
                new_user = acl_manager.get_user(u_name)
                role_name = new_user.role.name if new_user else "REGISTERED"
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Registered user '{BOLD}{u_name}{RESET}' with role '{BOLD}{role_name}{RESET}' and bound to current hostmask!"
            return f"{BOLD}{COLOR_RED}Error:{RESET} Registration failed."
        except ValueError as e:
            return f"{BOLD}{COLOR_RED}Error:{RESET} {str(e)}"
            
    elif cmd == "login":
        if len(sub_args) < 2:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!login <username> <password>{RESET}"
        u_name = sub_args[0]
        u_pass = sub_args[1]
        
        # Verify credentials and update user_host mapping to current hostmask
        logged_in = acl_manager.login(u_name, u_pass, nickname, username, hostname)
        if logged_in:
            return f"{BOLD}{COLOR_GREEN}Success:{RESET} Logged in as '{BOLD}{u_name}{RESET}'! Your hostmask has been updated."
        return f"{BOLD}{COLOR_RED}Error:{RESET} Authentication failed: Invalid username or password."
        
    elif cmd == "passwd":
        if user.role < Role.REGISTERED:
            return f"{BOLD}{COLOR_RED}Error:{RESET} You must be logged in to change your password."
        if len(sub_args) != 1 or not sub_args[0]:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!passwd <new-password>{RESET}"
        if acl_manager.update_user_password(user.unique_id, sub_args[0]):
            return f"{BOLD}{COLOR_GREEN}Success:{RESET} Your password has been changed."
        return f"{BOLD}{COLOR_RED}Error:{RESET} Failed to change your password."

    elif cmd == "acl":
        if not sub_args:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Missing action. Use {BOLD}?acl{RESET} for help, or: {BOLD}!acl <register|get|set|del|list|users|role|whoami> [args...]{RESET}"
            
        action = sub_args[0].lower()
        
        if action == "whoami":
            status = f"{BOLD}Username:{RESET} {user.unique_id} | {BOLD}Role:{RESET} {BOLD}{COLOR_BLUE}{user.role.name}{RESET}"
            if user.role > Role.UNREGISTERED:
                status += f" ({COLOR_GREEN}Registered User{RESET} | host: {COLOR_GREY}{user.ident}@{user.host}{RESET})"
            else:
                status += f" ({COLOR_GREY}Guest User{RESET})"
            return status
            
        elif action == "register":
            if user.role != Role.OWNER:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Only OWNER may register accounts for other people."
            if len(sub_args) not in (3, 4) or not sub_args[2]:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!acl register <username> <password> [ident@host]{RESET}"
            u_name, u_pass = sub_args[1:3]
            ident = host = ""
            if len(sub_args) == 4:
                ident, separator, host = sub_args[3].partition("@")
                if not separator or not ident.lstrip("~") or not host or any(
                    char.isspace() or char in "!@" for char in ident + host
                ):
                    return f"{BOLD}{COLOR_RED}Error:{RESET} Host binding must be in ident@host format."
            try:
                success = acl_manager.register_user(
                    username=u_name,
                    password=u_pass,
                    role=Role.REGISTERED,
                    ident=ident,
                    host=host,
                )
            except ValueError as e:
                return f"{BOLD}{COLOR_RED}Error:{RESET} {str(e)}"
            if success:
                binding = "Bound to the supplied host." if host else "They can bind their host with !login."
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Registered user '{BOLD}{u_name}{RESET}' with role '{BOLD}REGISTERED{RESET}'. {binding}"
            return f"{BOLD}{COLOR_RED}Error:{RESET} Registration failed."

        elif action == "list":
            rules = acl_manager.list_rules()
            if not rules:
                return f"{BOLD}{COLOR_RED}Error:{RESET} No ACL rules configured."
            lines = [f"{BOLD}{COLOR_BLUE}Configured ACL Rules:{RESET}"]
            for target, exprs in rules.items():
                lines.append(f"  - {BOLD}{target}{RESET}: {COLOR_GREY}{', '.join(exprs)}{RESET}")
            return "\n".join(lines)
            
        elif action == "get":
            if len(sub_args) < 2:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!acl get <target>{RESET}"
            target = sub_args[1]
            rules = acl_manager.get_rules(target)
            if not rules:
                return f"{BOLD}{COLOR_RED}Error:{RESET} No ACL rules configured for '{BOLD}{target}{RESET}'."
            return f"Rules for '{BOLD}{target}{RESET}': {COLOR_GREY}{', '.join(rules)}{RESET}"
            
        elif action == "set":
            if len(sub_args) < 3:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!acl set <target> <expression> [expression2...]{RESET}"
            target = sub_args[1]
            expressions = sub_args[2:]
            success = acl_manager.set_rules(target, expressions)
            if success:
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Set {BOLD}{len(expressions)}{RESET} ACL rule(s) for '{BOLD}{target}{RESET}'."
            return f"{BOLD}{COLOR_RED}Error:{RESET} Failed to set ACL rules."
            
        elif action == "del":
            if len(sub_args) < 2:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!acl del <target>{RESET}"
            target = sub_args[1]
            success = acl_manager.clear_rules(target)
            if success:
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Deleted all ACL rules for '{BOLD}{target}{RESET}'."
            return f"{BOLD}{COLOR_RED}Error:{RESET} Failed to delete ACL rules."
            
        elif action == "users":
            users_dict = acl_manager.list_users()
            if not users_dict:
                return f"{BOLD}{COLOR_RED}Error:{RESET} No registered users."
            lines = [f"{BOLD}{COLOR_BLUE}Registered Users:{RESET}"]
            for name, u_data in users_dict.items():
                lines.append(f"  - {BOLD}{name}{RESET} [Role: {BOLD}{COLOR_BLUE}{Role(u_data['role']).name}{RESET}] Hostmask: {COLOR_GREY}{u_data['user_host'] or 'None'}{RESET}")
            return "\n".join(lines)
            
        elif action == "role":
            if len(sub_args) < 3:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!acl role <username> <role>{RESET}"
            u_name = sub_args[1]
            role_str = sub_args[2]
            
            try:
                target_role = Role.from_string(role_str)
            except ValueError as e:
                return f"{BOLD}{COLOR_RED}Error:{RESET} {str(e)}"
                
            target_user = acl_manager.get_user(u_name)
            if not target_user:
                return f"{BOLD}{COLOR_RED}Error:{RESET} User '{BOLD}{u_name}{RESET}' not found."
                
            success = acl_manager.update_user_role(u_name, target_role)
            if success:
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Updated user '{BOLD}{u_name}{RESET}' to role '{BOLD}{target_role.name}{RESET}'."
            return f"{BOLD}{COLOR_RED}Error:{RESET} Failed to update user role."
            
        elif action == "user":
            if len(sub_args) < 4:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Usage: {BOLD}!acl user <username> <hostmask> <role>{RESET}"
            u_name = sub_args[1]
            u_host = sub_args[2]
            role_str = sub_args[3]
            
            # Support stripping "acl." or "Role." prefixes
            role_str_clean = role_str.replace("acl.", "").replace("Role.", "")
            try:
                target_role = Role.from_string(role_str_clean)
            except ValueError as e:
                return f"{BOLD}{COLOR_RED}Error:{RESET} {str(e)}"
                
            success = acl_manager.create_user_admin(u_name, u_host, target_role)
            if success:
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Created user account '{BOLD}{u_name}{RESET}' with hostmask '{BOLD}{u_host}{RESET}' and role '{BOLD}{target_role.name}{RESET}'."
            return f"{BOLD}{COLOR_RED}Error:{RESET} Failed to create user account."
            
        elif action in ("messages", "deny-msg", "deny-msgs", "show-deny"):
            if len(sub_args) < 2:
                enabled_status = "ON" if acl_manager.is_deny_message_enabled() else "OFF"
                return f"Access denied messages are currently {BOLD}{enabled_status}{RESET}."
            
            value = sub_args[1].lower()
            if value in ("on", "true", "1", "yes"):
                acl_manager.set_deny_message_enabled(True)
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Access denied messages are now {BOLD}ON{RESET}."
            elif value in ("off", "false", "0", "no"):
                acl_manager.set_deny_message_enabled(False)
                return f"{BOLD}{COLOR_GREEN}Success:{RESET} Access denied messages are now {BOLD}OFF{RESET}."
            else:
                return f"{BOLD}{COLOR_RED}Error:{RESET} Invalid value '{BOLD}{value}{RESET}'. Use: on, off"
            
        elif action in ("ignore", "unignore", "ignores"):
            pattern_arg = rest.split(None, 1)[1].strip() if len(rest.split(None, 1)) > 1 else None
            return _handle_ignore(action, pattern_arg)

        else:
            return f"{BOLD}{COLOR_RED}Error:{RESET} Unknown ACL action: '{BOLD}{action}{RESET}'. Supported: register, get, set, del, list, users, role, user, messages, whoami, ignore, unignore, ignores"
