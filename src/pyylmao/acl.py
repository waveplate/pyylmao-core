from __future__ import annotations
import os
import re
import ast
import json
import sqlite3
import hashlib
import secrets
import operator
import logging
import threading
from enum import IntEnum
from contextlib import contextmanager
from typing import Optional, Any, Callable, Dict, List, Pattern, Union, Literal

logger = logging.getLogger(__name__)

class Role(IntEnum):
    """Access Control List Roles.
    
    A higher integer value represents a higher level of privilege.
    """
    BANNED = 0
    UNREGISTERED = 1
    REGISTERED = 2
    ADMIN = 3
    OWNER = 4

    @classmethod
    def from_string(cls, role_str: str) -> Role:
        """Parse role from a string (case-insensitive)."""
        try:
            return cls[role_str.upper()]
        except KeyError:
            # Support integer string parse fallback
            try:
                return cls(int(role_str))
            except ValueError:
                raise ValueError(f"Invalid role name or value: {role_str}")


class User:
    """Represents a bot user with identity information and roles.
    
    The username is the unique identifier for registered users.
    """
    def __init__(
        self,
        unique_id: str,
        role: Role = Role.UNREGISTERED,
        nick: str = "",
        ident: str = "",
        host: str = "",
        hostmask: str = "",
        **kwargs
    ):
        self.unique_id = unique_id  # This will be the registered username
        self.role = role
        self.nick = nick
        self.ident = ident
        self.host = host
        self.hostmask = hostmask
        self.properties = kwargs
        
        # Make additional properties directly accessible as attributes
        for k, v in kwargs.items():
            setattr(self, k, v)

    @classmethod
    def from_irc(
        cls,
        nick: str,
        ident: str,
        host: str,
        role: Role = Role.UNREGISTERED,
        **kwargs
    ) -> User:
        """Create a transient guest User instance representing an IRC user."""
        ident = ident.lstrip("~")
        unique_id = f"{ident}@{host}"
        hostmask = f"{nick}!{ident}@{host}"
        return cls(
            unique_id=unique_id,
            role=role,
            nick=nick,
            ident=ident,
            host=host,
            hostmask=hostmask,
            **kwargs
        )

    # Cross-platform / style property aliases
    @property
    def nickname(self) -> str:
        return self.nick

    @nickname.setter
    def nickname(self, value: str):
        self.nick = value

    @property
    def username(self) -> str:
        return self.ident

    @username.setter
    def username(self, value: str):
        self.ident = value

    @property
    def hostname(self) -> str:
        return self.host

    @hostname.setter
    def hostname(self, value: str):
        self.host = value

    def __repr__(self) -> str:
        return (
            f"User(unique_id={self.unique_id!r}, role={self.role.name}, "
            f"nick={self.nick!r}, ident={self.ident!r}, host={self.host!r})"
        )


def hash_password(password: str) -> str:
    """Hash a password securely using PBKDF2-HMAC with SHA-256 and a random salt."""
    salt = secrets.token_hex(16)
    pwd_bytes = password.encode("utf-8")
    salt_bytes = salt.encode("utf-8")
    h = hashlib.pbkdf2_hmac("sha256", pwd_bytes, salt_bytes, 100000)
    return f"pbkdf2_sha256$100000${salt}${h.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    """Verify a password against its PBKDF2 hash safely."""
    try:
        parts = hashed.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = parts[2]
        stored_hash = parts[3]
        
        pwd_bytes = password.encode("utf-8")
        salt_bytes = salt.encode("utf-8")
        h = hashlib.pbkdf2_hmac("sha256", pwd_bytes, salt_bytes, iterations)
        return secrets.compare_digest(h.hex(), stored_hash)
    except Exception:
        return False


def get_db_path() -> str:
    """Return the persistent ACL database path.

    Relative paths are resolved from ``PYYLMAO_HOME`` so the result does not
    depend on the process working directory. ``ACL_FILE`` can place the ACL
    database independently; otherwise it shares an explicitly configured KV
    store's directory, then ``PYYLMAO_DATA_DIR``. The final fallback is
    ``PYYLMAO_HOME/acl.db``.
    """
    home = os.path.abspath(
        os.path.expanduser(os.environ.get("PYYLMAO_HOME", os.getcwd()))
    )

    def resolve(path: str) -> str:
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.join(home, path)
        return os.path.abspath(path)

    acl_file = os.environ.get("ACL_FILE")
    if acl_file:
        return resolve(acl_file)

    kv_file = os.environ.get("KVSTORE_FILE")
    if kv_file:
        return os.path.join(os.path.dirname(resolve(kv_file)), "acl.db")

    data_dir = os.environ.get("PYYLMAO_DATA_DIR")
    if data_dir:
        return os.path.join(resolve(data_dir), "acl.db")

    return os.path.join(home, "acl.db")


class SafeASTEvaluator:
    """Safely evaluates standard Python comparison and logical expressions without eval()."""
    
    OPERATORS = {
        ast.Eq: operator.eq,
        ast.NotEq: operator.ne,
        ast.Lt: operator.lt,
        ast.LtE: operator.le,
        ast.Gt: operator.gt,
        ast.GtE: operator.ge,
        ast.And: lambda x, y: x and y,
        ast.Or: lambda x, y: x or y,
        ast.Not: operator.not_,
        ast.In: lambda x, y: x in y,
        ast.NotIn: lambda x, y: x not in y,
    }

    def __init__(self, context: dict):
        self.context = context

    def evaluate(self, expression_str: str) -> bool:
        """Parse and evaluate the expression string under the configured context."""
        try:
            tree = ast.parse(expression_str, mode='eval')
            return bool(self._eval_node(tree.body))
        except Exception as e:
            raise ValueError(f"Failed to evaluate expression '{expression_str}': {e}")

    def _eval_node(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        elif isinstance(node, ast.Name):
            if node.id in self.context:
                return self.context[node.id]
            raise NameError(f"Name '{node.id}' is not defined in evaluation context")
        elif isinstance(node, ast.Attribute):
            value = self._eval_node(node.value)
            if hasattr(value, node.attr):
                return getattr(value, node.attr)
            elif isinstance(value, dict) and node.attr in value:
                return value[node.attr]
            raise AttributeError(f"Attribute '{node.attr}' not found on {type(value).__name__}")
        elif isinstance(node, ast.Compare):
            left = self._eval_node(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = self._eval_node(comparator)
                op_class = type(op)
                if op_class not in self.OPERATORS:
                    raise TypeError(f"Unsupported comparison operator: {op_class.__name__}")
                if not self.OPERATORS[op_class](left, right):
                    return False
                left = right
            return True
        elif isinstance(node, ast.BoolOp):
            op_class = type(node.op)
            if op_class not in self.OPERATORS:
                raise TypeError(f"Unsupported boolean operator: {op_class.__name__}")
            
            if op_class == ast.And:
                for val_node in node.values:
                    if not self._eval_node(val_node):
                        return False
                return True
            elif op_class == ast.Or:
                for val_node in node.values:
                    if self._eval_node(val_node):
                        return True
                return False
        elif isinstance(node, ast.UnaryOp):
            op_class = type(node.op)
            if op_class not in self.OPERATORS:
                raise TypeError(f"Unsupported unary operator: {op_class.__name__}")
            operand = self._eval_node(node.operand)
            return self.OPERATORS[op_class](operand)
        elif isinstance(node, ast.List):
            return [self._eval_node(elt) for elt in node.elts]
        elif isinstance(node, ast.Tuple):
            return tuple(self._eval_node(elt) for elt in node.elts)
        elif isinstance(node, ast.Set):
            return {self._eval_node(elt) for elt in node.elts}
        elif isinstance(node, ast.Dict):
            return {self._eval_node(k): self._eval_node(v) for k, v in zip(node.keys, node.values)}
        
        raise TypeError(f"Unsupported AST node type: {type(node).__name__}")


class ACLManager:
    """Manages User roles, Target expressions, and Passwords in a dedicated SQLite database."""
    
    def __init__(self, db_path: Optional[str] = None):
        """Initializes the ACLManager with a dynamic or configured db path."""
        self._db_path = db_path
        self._memory_rules: Dict[str, List[str]] = {}
        self._memory_users: Dict[str, User] = {}
        self._memory_host_mapping: Dict[str, str] = {}  # user_host -> username
        self._init_db()

    def get_db_path(self) -> str:
        """Get the SQLite database path."""
        if self._db_path:
            return self._db_path
        return get_db_path()

    @contextmanager
    def _get_db(self):
        """Context manager for SQLite connections with transaction control."""
        db_path = self.get_db_path()
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self):
        """Initialize SQLite database tables if they do not exist."""
        with self._get_db() as conn:
            # Users table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    role INTEGER NOT NULL,
                    user_host TEXT UNIQUE,
                    nick TEXT,
                    ident TEXT,
                    host TEXT,
                    hostmask TEXT,
                    properties_json TEXT
                )
                """
            )
            # Rules table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rules (
                    target TEXT PRIMARY KEY,
                    expressions_json TEXT NOT NULL
                )
                """
            )
            # Index for fast host-based logins
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_host ON users(user_host)"
            )
            # Settings table
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def get_setting(self, key: str, default: Any = None) -> str:
        """Retrieve a persistent setting value from the database."""
        try:
            with self._get_db() as conn:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    (key,)
                ).fetchone()
            if row:
                return row["value"]
            return str(default)
        except Exception as e:
            logger.error(f"Failed to fetch setting '{key}': {e}")
            return str(default)

    def set_setting(self, key: str, value: str) -> bool:
        """Store a persistent setting value in the database."""
        try:
            with self._get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    (key, str(value))
                )
            return True
        except Exception as e:
            logger.error(f"Failed to set setting '{key}': {e}")
            return False

    def is_deny_message_enabled(self) -> bool:
        """Check if showing access denied messages is enabled in general."""
        val = self.get_setting("show_deny_messages", "true")
        return val.lower() == "true"

    def set_deny_message_enabled(self, enabled: bool) -> bool:
        """Set whether showing access denied messages is enabled."""
        val = "true" if enabled else "false"
        return self.set_setting("show_deny_messages", val)

    def get_user(self, username: str) -> Optional[User]:
        """Retrieve a registered user by their username (unique_id)."""
        if username in self._memory_users:
            return self._memory_users[username]

        try:
            with self._get_db() as conn:
                row = conn.execute(
                    "SELECT * FROM users WHERE username = ?",
                    (username,)
                ).fetchone()
                
            if row:
                role = Role(row["role"])
                properties = json.loads(row["properties_json"] or "{}")
                user = User(
                    unique_id=username,
                    role=role,
                    nick=row["nick"] or "",
                    ident=row["ident"] or "",
                    host=row["host"] or "",
                    hostmask=row["hostmask"] or "",
                    **properties
                )
                self._memory_users[username] = user
                user_host = row["user_host"]
                if user_host:
                    self._memory_host_mapping[user_host] = username
                return user
        except Exception as e:
            logger.error(f"Error fetching user '{username}': {e}")
            
        return None

    def has_owner(self) -> bool:
        """Check if at least one OWNER exists in the database."""
        try:
            with self._get_db() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = ?",
                    (int(Role.OWNER),)
                ).fetchone()
            return row and row[0] > 0
        except Exception:
            return False

    def register_user(
        self,
        username: str,
        password: str,
        role: Optional[Role] = None,
        nick: str = "",
        ident: str = "",
        host: str = "",
        hostmask: str = "",
        **kwargs
    ) -> bool:
        """Register a new user with a username and password, binding their user_host.
        
        If no OWNER exists in the database, the first user to register gets Role.OWNER.
        Otherwise, defaults to Role.REGISTERED if role is not specified.
        """
        username = username.strip()
        if not username:
            raise ValueError("Username cannot be empty")
            
        is_first_owner = False
        if role is None:
            if not self.has_owner():
                role = Role.OWNER
                is_first_owner = True
            else:
                role = Role.REGISTERED
        elif role == Role.OWNER:
            if not self.has_owner():
                is_first_owner = True
                
        password_hash = hash_password(password)
        ident = ident.lstrip("~")
        user_host = f"{ident}@{host}" if (ident and host) else None
        
        user_obj = User(
            unique_id=username,
            role=role,
            nick=nick,
            ident=ident,
            host=host,
            hostmask=hostmask,
            **kwargs
        )
        
        try:
            with self._get_db() as conn:
                properties_json = json.dumps(kwargs)
                conn.execute(
                    """
                    INSERT INTO users 
                    (username, password_hash, role, user_host, nick, ident, host, hostmask, properties_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        username,
                        password_hash,
                        int(role),
                        user_host,
                        nick,
                        ident,
                        host,
                        hostmask,
                        properties_json
                    )
                )
            
            # Cache mapping and user
            self._memory_users[username] = user_obj
            if user_host:
                self._memory_host_mapping[user_host] = username
                
            # Automatically restrict the acl handler to owners only on first owner registration
            if is_first_owner:
                self.set_rules("acl", ["user.role == acl.OWNER"])
                
            return True
        except sqlite3.IntegrityError as e:
            logger.error(f"Integrity error registering user '{username}': {e}")
            raise ValueError(f"Registration failed: Username or host binding already exists.")
        except Exception as e:
            logger.error(f"Failed to register user '{username}': {e}")
            return False

    def update_user_password(self, username: str, password: str) -> bool:
        """Replace an existing user's password without changing their identity or role."""
        if not password:
            raise ValueError("Password cannot be empty")

        password_hash = hash_password(password)
        try:
            with self._get_db() as conn:
                cursor = conn.execute(
                    "UPDATE users SET password_hash = ? WHERE username = ?",
                    (password_hash, username),
                )
                return cursor.rowcount == 1
        except Exception as e:
            logger.error(f"Failed to update password for user '{username}': {e}")
            return False

    def create_user_admin(self, username: str, hostmask: str, role: Role) -> bool:
        """Create a user account directly with a specified role and hostmask (user_host)."""
        username = username.strip()
        if not username:
            raise ValueError("Username cannot be empty")
        
        # Parse hostmask (ident@host)
        ident = ""
        host = ""
        if "@" in hostmask:
            ident, host = hostmask.split("@", 1)
        else:
            ident = username
            host = hostmask
            
        user_host = f"{ident}@{host}"
        password = secrets.token_urlsafe(32) # Generate a secure random password
        password_hash = hash_password(password)
        
        user_obj = User(
            unique_id=username,
            role=role,
            nick=username,
            ident=ident,
            host=host,
            hostmask=f"{username}!{ident}@{host}"
        )
        
        try:
            with self._get_db() as conn:
                # 1. Break any existing user using this host to prevent UNIQUE integrity errors
                conn.execute(
                    "UPDATE users SET user_host = NULL WHERE user_host = ?",
                    (user_host,)
                )
                # 2. Insert/replace the user
                conn.execute(
                    """
                    INSERT OR REPLACE INTO users 
                    (username, password_hash, role, user_host, nick, ident, host, hostmask, properties_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        username,
                        password_hash,
                        int(role),
                        user_host,
                        username,
                        ident,
                        host,
                        f"{username}!{ident}@{host}",
                        "{}"
                    )
                )
            
            self._memory_users[username] = user_obj
            self._memory_host_mapping[user_host] = username
            return True
        except Exception as e:
            logger.error(f"Failed to create user admin '{username}': {e}")
            return False

    def update_user_role(self, username: str, role: Role) -> bool:
        """Update a registered user's role in the database."""
        try:
            with self._get_db() as conn:
                conn.execute(
                    "UPDATE users SET role = ? WHERE username = ?",
                    (int(role), username)
                )
            # Update cache if present
            if username in self._memory_users:
                self._memory_users[username].role = role
            return True
        except Exception as e:
            logger.error(f"Failed to update role for user '{username}': {e}")
            return False

    def unregister_user(self, username: str) -> bool:
        """Remove a user registration persistently."""
        self._memory_users.pop(username, None)
        stale_hosts = [h for h, u in self._memory_host_mapping.items() if u == username]
        for h in stale_hosts:
            self._memory_host_mapping.pop(h, None)

        try:
            with self._get_db() as conn:
                conn.execute("DELETE FROM users WHERE username = ?", (username,))
            return True
        except Exception as e:
            logger.error(f"Failed to delete user '{username}': {e}")
            return False

    def list_users(self) -> Dict[str, Dict[str, Any]]:
        """List all registered users from the database."""
        try:
            with self._get_db() as conn:
                rows = conn.execute("SELECT * FROM users").fetchall()
            users = {}
            for row in rows:
                users[row["username"]] = {
                    "username": row["username"],
                    "role": row["role"],
                    "user_host": row["user_host"],
                    "nick": row["nick"],
                    "ident": row["ident"],
                    "host": row["host"],
                    "hostmask": row["hostmask"],
                    "properties": json.loads(row["properties_json"] or "{}")
                }
            return users
        except Exception as e:
            logger.error(f"Failed to list users: {e}")
            return {}

    def authenticate_irc(self, nick: str, ident: str, host: str) -> User:
        """Authenticate an IRC user using their user@host (ident@host) as the primary check.
        
        If their host matches a registered user, returns that User object (unique_id = username).
        Otherwise, returns a guest User with UNREGISTERED role.
        """
        ident = ident.lstrip("~")
        user_host = f"{ident}@{host}"
        
        # 1. Check in memory
        if user_host in self._memory_host_mapping:
            username = self._memory_host_mapping[user_host]
            if not username:
                return User.from_irc(nick=nick, ident=ident, host=host, role=Role.UNREGISTERED)
            user = self.get_user(username)
            if user:
                # Update transient dynamic attributes
                user.nick = nick
                user.hostmask = f"{nick}!{ident}@{host}"
                return user
                
        # 2. Check Database
        try:
            with self._get_db() as conn:
                row = conn.execute(
                    "SELECT * FROM users WHERE user_host = ?",
                    (user_host,)
                ).fetchone()
                
            if row:
                username = row["username"]
                role = Role(row["role"])
                properties = json.loads(row["properties_json"] or "{}")
                
                user = User(
                    unique_id=username,
                    role=role,
                    nick=nick,
                    ident=ident,
                    host=host,
                    hostmask=f"{nick}!{ident}@{host}",
                    **properties
                )
                self._memory_host_mapping[user_host] = username
                self._memory_users[username] = user
                return user
            else:
                self._memory_host_mapping[user_host] = ""
        except Exception as e:
            logger.error(f"Error authenticating user by host '{user_host}': {e}")

        # 3. Default guest
        return User.from_irc(nick=nick, ident=ident, host=host, role=Role.UNREGISTERED)

    def login(self, username: str, password: str, nick: str, ident: str, host: str) -> Union[User, Literal[False]]:
        """Verify username & password, and update their user_host mapping to the current host.
        
        Acts as a backup authentication system when the host mask changes.
        """
        username = username.strip()
        try:
            with self._get_db() as conn:
                row = conn.execute(
                    "SELECT password_hash, role, properties_json FROM users WHERE username = ?",
                    (username,)
                ).fetchone()
                
            if not row:
                return False
                
            password_hash = row["password_hash"]
            if not verify_password(password, password_hash):
                return False
                
            # Password verified! Update user_host binding
            ident = ident.lstrip("~")
            new_user_host = f"{ident}@{host}"
            new_hostmask = f"{nick}!{ident}@{host}"
            role = Role(row["role"])
            properties = json.loads(row["properties_json"] or "{}")
            
            with self._get_db() as conn:
                # 1. Break any existing user using this host to prevent UNIQUE integrity errors
                conn.execute(
                    "UPDATE users SET user_host = NULL WHERE user_host = ?",
                    (new_user_host,)
                )
                # 2. Bind host to this username
                conn.execute(
                    """
                    UPDATE users 
                    SET user_host = ?, nick = ?, ident = ?, host = ?, hostmask = ?
                    WHERE username = ?
                    """,
                    (new_user_host, nick, ident, host, new_hostmask, username)
                )
                
            # Clear stale caches
            stale_hosts = [h for h, u in self._memory_host_mapping.items() if u == username]
            for h in stale_hosts:
                self._memory_host_mapping.pop(h, None)
            self._memory_host_mapping.pop(new_user_host, None)
            
            # Cache new credentials
            self._memory_host_mapping[new_user_host] = username
            
            user = User(
                unique_id=username,
                role=role,
                nick=nick,
                ident=ident,
                host=host,
                hostmask=new_hostmask,
                **properties
            )
            self._memory_users[username] = user
            return user
        except Exception as e:
            logger.error(f"Error performing backup login for user '{username}': {e}")
            return False

    def authenticate_generic(self, unique_id: str, nick: str = "", **kwargs) -> User:
        """Authenticate a generic user (e.g. Telegram or Discord ID).
        
        Looks up by unique ID (username) in the db, returning guest if unregistered.
        """
        user = self.get_user(unique_id)
        if user:
            for k, v in kwargs.items():
                setattr(user, k, v)
                user.properties[k] = v
            if nick:
                user.nick = nick
            return user
            
        return User(unique_id=unique_id, role=Role.UNREGISTERED, nick=nick, **kwargs)

    def get_rules(self, target: str) -> List[str]:
        """Retrieve the configured ACL expressions list for a target."""
        if target in self._memory_rules:
            return self._memory_rules[target]

        try:
            with self._get_db() as conn:
                row = conn.execute(
                    "SELECT expressions_json FROM rules WHERE target = ?",
                    (target,)
                ).fetchone()
            if row:
                rules = json.loads(row["expressions_json"])
                self._memory_rules[target] = rules
                return rules
            self._memory_rules[target] = []
            return []
        except Exception as e:
            logger.error(f"Failed to fetch rules for target '{target}': {e}")
            return []

    def set_rules(self, target: str, expressions: List[str]) -> bool:
        """Configure and persist the ACL expressions list for a target."""
        cleaned_rules = [str(e).strip() for e in expressions if str(e).strip()]
        self._memory_rules[target] = cleaned_rules

        try:
            with self._get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO rules (target, expressions_json) VALUES (?, ?)",
                    (target, json.dumps(cleaned_rules))
                )
            return True
        except Exception as e:
            logger.error(f"Failed to persist rules for target '{target}': {e}")
            return False

    def clear_rules(self, target: str) -> bool:
        """Clear all configured rules for a target."""
        self._memory_rules.pop(target, None)

        try:
            with self._get_db() as conn:
                conn.execute("DELETE FROM rules WHERE target = ?", (target,))
            return True
        except Exception as e:
            logger.error(f"Failed to clear rules for target '{target}': {e}")
            return False

    def list_rules(self) -> Dict[str, List[str]]:
        """List all configured target rules from the database."""
        try:
            with self._get_db() as conn:
                rows = conn.execute("SELECT * FROM rules").fetchall()
            rules = {}
            for row in rows:
                rules[row["target"]] = json.loads(row["expressions_json"])
            return rules
        except Exception as e:
            logger.error(f"Failed to list rules: {e}")
            return {}

    def _scan_tools(self):
        """Scan all loaded commands and handlers to build a mapping from tool names to target names."""
        try:
            from pyylmao.loader import commands, handlers
            import inspect
        except ImportError:
            return

        try:
            import llm
        except ImportError:
            llm = None

        def instantiate_toolbox(tb_cls):
            sig = inspect.signature(tb_cls.__init__)
            kwargs = {}
            if 'logger' in sig.parameters:
                import logging
                kwargs['logger'] = logging.getLogger(tb_cls.__name__)
            try:
                return tb_cls(**kwargs)
            except Exception:
                try:
                    return tb_cls()
                except Exception:
                    try:
                        pos_args = []
                        for p in list(sig.parameters.values())[1:]: # skip self
                            if p.default == inspect.Parameter.empty and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
                                pos_args.append(None)
                        return tb_cls(*pos_args)
                    except Exception:
                        return None

        def make_register(cmd_name):
            def register(tool_or_function, name=None):
                t_names = []
                if llm is not None and hasattr(llm, 'Toolbox') and inspect.isclass(tool_or_function) and issubclass(tool_or_function, llm.Toolbox):
                    if name:
                        t_names.append(name)
                    tb_inst = None
                    try:
                        tb_inst = instantiate_toolbox(tool_or_function)
                    except Exception:
                        pass
                    if tb_inst:
                        for t in tb_inst.tools():
                            t_name = getattr(t, 'name', None) or t.__class__.__name__
                            t_names.append(t_name)
                elif llm is not None and hasattr(llm, 'models') and hasattr(llm.models, 'Tool') and isinstance(tool_or_function, llm.models.Tool):
                    t_name = name or tool_or_function.name
                    t_names.append(t_name)
                elif callable(tool_or_function):
                    t_name = name or getattr(tool_or_function, '__name__', None) or str(tool_or_function)
                    t_names.append(t_name)
                    
                for t_name in t_names:
                    self._tool_to_cmd_cache[t_name] = cmd_name
            return register

        all_modules = {}
        all_modules.update(commands)
        all_modules.update(handlers)

        for target_name, target_mod in list(all_modules.items()):
            mod = target_mod.module
            register_fn = getattr(mod, 'register_tools', None)
            if register_fn and callable(register_fn):
                try:
                    register_fn(make_register(target_name))
                except Exception:
                    pass

    def get_command_for_tool(self, tool_name: str) -> Optional[str]:
        """Find which command name registered a given tool name."""
        import time
        if not hasattr(self, '_tool_to_cmd_cache') or self._tool_to_cmd_cache is None:
            self._tool_to_cmd_cache = {}
        if not hasattr(self, '_last_tool_scan') or self._last_tool_scan is None:
            self._last_tool_scan = 0.0

        if tool_name in self._tool_to_cmd_cache:
            return self._tool_to_cmd_cache[tool_name]

        now = time.time()
        if now - self._last_tool_scan > 60.0:
            self._scan_tools()
            self._last_tool_scan = now

        res = self._tool_to_cmd_cache.get(tool_name)
        self._tool_to_cmd_cache[tool_name] = res
        return res

    def is_allowed(self, user: User, target: str, default_allow: bool = True) -> bool:
        """Check if a User is allowed to use/access a target.
        
        If no rules exist, falls back to `default_allow`.
        At least one rule expression must evaluate to True for the user to be allowed.
        """
        # Banned users are strictly blocked from all targets
        if user.role == Role.BANNED:
            return False

        rules = self.get_rules(target)
        if not rules:
            cmd_name = self.get_command_for_tool(target)
            if cmd_name and cmd_name != target:
                rules = self.get_rules(cmd_name)

        if not rules:
            return default_allow

        return self.check_expressions(user, rules)

    def check_expressions(self, user: User, expressions: List[str]) -> bool:
        """Evaluate a list of expressions directly against a User.
        
        Returns True if any expression matches, False otherwise.
        """
        if user.role == Role.BANNED:
            return False

        if not expressions:
            return True

        context = {
            "user": user,
            "acl": Role,
        }
        evaluator = SafeASTEvaluator(context)

        for expr in expressions:
            try:
                if evaluator.evaluate(expr):
                    return True
            except Exception as e:
                logger.error(f"ACL evaluation error on expression {expr!r}: {e}")
                continue

        return False


# Global standard manager instance for easy import and reuse
acl_manager = ACLManager()


# ---------------------------------------------------------------------------
# Persistent regex hostmask ignores (merged into ACL)
# ---------------------------------------------------------------------------

_ignore_patterns_lock = threading.RLock()
_ignore_pattern_strings: tuple[str, ...] | None = None
_ignore_compiled_patterns: tuple[Pattern[str], ...] = ()


def _ignore_store():
    from pyylmao.kv.backends.sqlite import KvContext
    return KvContext("pyylmao.ignore")


def _compile_ignore_patterns(patterns: list[str]) -> tuple[Pattern[str], ...]:
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            logger.warning("Skipping invalid stored hostmask ignore %r: %s", pattern, exc)
    return tuple(compiled)


def _load_ignore_patterns() -> tuple[str, ...]:
    global _ignore_pattern_strings, _ignore_compiled_patterns

    with _ignore_patterns_lock:
        if _ignore_pattern_strings is not None:
            return _ignore_pattern_strings

        try:
            stored = _ignore_store().get("hostmasks", default=[]).expect(list)
            patterns = [value for value in stored if isinstance(value, str)]
        except Exception:
            logger.error("Failed to load hostmask ignores", exc_info=True)
            patterns = []

        _ignore_pattern_strings = tuple(patterns)
        _ignore_compiled_patterns = _compile_ignore_patterns(patterns)
        return _ignore_pattern_strings


def reset_ignore_cache() -> None:
    """Clear the in-memory hostmask ignore cache."""
    global _ignore_pattern_strings, _ignore_compiled_patterns
    with _ignore_patterns_lock:
        _ignore_pattern_strings = None
        _ignore_compiled_patterns = ()


def list_ignored_hostmasks() -> tuple[str, ...]:
    """Return configured hostmask ignore regular expressions."""
    return _load_ignore_patterns()


def add_ignored_hostmask(pattern: str) -> bool:
    """Persist a validated hostmask ignore regexp; return False if already present."""
    global _ignore_pattern_strings, _ignore_compiled_patterns

    re.compile(pattern)
    with _ignore_patterns_lock:
        patterns = list(_load_ignore_patterns())
        if pattern in patterns:
            return False
        patterns.append(pattern)
        _ignore_store().set("hostmasks", patterns).expect()
        _ignore_pattern_strings = tuple(patterns)
        _ignore_compiled_patterns = _compile_ignore_patterns(patterns)
        return True


def remove_ignored_hostmask(pattern: str) -> bool:
    """Remove an exact hostmask ignore regexp; return False if not configured."""
    global _ignore_pattern_strings, _ignore_compiled_patterns

    with _ignore_patterns_lock:
        patterns = list(_load_ignore_patterns())
        if pattern not in patterns:
            return False
        patterns.remove(pattern)
        _ignore_store().set("hostmasks", patterns).expect()
        _ignore_pattern_strings = tuple(patterns)
        _ignore_compiled_patterns = _compile_ignore_patterns(patterns)
        return True


def build_hostmask(nickname: str, username: str, hostname: str) -> str:
    """Build the complete IRC hostmask as observed on an event."""
    return f"{nickname}!{username}@{hostname}"


def is_ignored(nickname: str, username: str, hostname: str) -> bool:
    """Return whether an IRC identity matches a hostmask ignore, except ACL owners."""
    if not (nickname and username and hostname):
        return False

    user = acl_manager.authenticate_irc(nickname, username, hostname)
    if user.role == Role.OWNER:
        return False

    hostmask = build_hostmask(nickname, username, hostname)
    _load_ignore_patterns()
    with _ignore_patterns_lock:
        return any(pattern.search(hostmask) for pattern in _ignore_compiled_patterns)


if __name__ == "__main__":
    import sys
    print("==================================================")
    print("RUNNING SQLite ACL SYSTEM UNIT TESTS")
    print("==================================================")

    test_db = "test_acl.db"
    
    # Clean any stale test db
    if os.path.exists(test_db):
        try:
            os.remove(test_db)
        except Exception:
            pass

    try:
        # 1. Initialize manager using test database
        manager = ACLManager(db_path=test_db)
        
        # 2. Test Registration with Username, Password and User Host binding
        print("\n[1/4] Testing User Registration & Password Hashing...")
        assert manager.register_user(
            username="alice",
            password="securePassword123",
            role=Role.OWNER,
            nick="alice",
            ident="alice",
            host="admin.host",
            vip=True
        ) is True
        
        # Verify user is fetched from database
        user = manager.get_user("alice")
        assert user is not None
        assert user.unique_id == "alice"
        assert user.role == Role.OWNER
        assert user.vip is True
        
        # Verify that the owners-only rule for the 'acl' handler was auto-created
        acl_rules = manager.get_rules("acl")
        assert acl_rules == ["user.role == acl.OWNER"]
        
        # Verify duplicate checks or invalid register throws correct error
        try:
            # Registering another user with the same host binding
            manager.register_user("copycat", "pass", Role.REGISTERED, nick="fake", ident="alice", host="admin.host")
            raise AssertionError("Duplicate host constraint did not trigger IntegrityError!")
        except ValueError:
            print("✓ Correctly blocked duplicate host binding!")

        # 3. Test Host-based automatic authentication
        print("\n[2/4] Testing Host-based automatic authentication...")
        
        # Matching host
        auth_owner = manager.authenticate_irc(nick="alice_new_nick", ident="alice", host="admin.host")
        assert auth_owner.unique_id == "alice"
        assert auth_owner.role == Role.OWNER
        assert auth_owner.nick == "alice_new_nick"  # Nick updated transiently
        
        # Unmatching host
        auth_stranger = manager.authenticate_irc(nick="alice", ident="alice", host="new.host")
        assert auth_stranger.role == Role.UNREGISTERED
        assert auth_stranger.unique_id == "alice@new.host"  # Default transient guest ID

        # 4. Test Backup Password Authentication & Host updates
        print("\n[3/4] Testing Backup Password Login & Host Updating...")
        
        # Bad login credentials
        bad_login = manager.login("alice", "wrongPassword", "alice", "alice", "new.host")
        assert bad_login is False
        
        # Correct login credentials
        good_login = manager.login("alice", "securePassword123", "alice", "alice", "new.host")
        assert isinstance(good_login, User)
        assert good_login.unique_id == "alice"
        assert good_login.role == Role.OWNER
        assert good_login.host == "new.host"
        
        # Re-verify automatic host authentication with the updated host
        auth_rebound = manager.authenticate_irc(nick="alice", ident="alice", host="new.host")
        assert auth_rebound.unique_id == "alice"
        assert auth_rebound.role == Role.OWNER
        
        # Verify the old host is no longer associated with the user
        auth_old = manager.authenticate_irc(nick="alice", ident="alice", host="admin.host")
        assert auth_old.role == Role.UNREGISTERED

        # 5. Test Rule Engine Enforcement
        print("\n[4/4] Testing Rule Engine & Comparisons...")
        
        # Set rule for command "gpt"
        assert manager.set_rules("gpt", ["user.role >= acl.REGISTERED"]) is True
        
        guest_user = User.from_irc(nick="guest", ident="stranger", host="some.host", role=Role.UNREGISTERED)
        banned_user = User.from_irc(nick="troll", ident="bad", host="evil.net", role=Role.BANNED)
        
        assert manager.is_allowed(auth_rebound, "gpt") is True  # Owner
        assert manager.is_allowed(guest_user, "gpt") is False   # Unregistered guest denied
        assert manager.is_allowed(banned_user, "gpt") is False  # Banned strictly denied

        # Test tool-to-command fallback and override logic
        manager._tool_to_cmd_cache = {"search_places": "search"}
        assert manager.set_rules("search", ["user.role >= acl.ADMIN"]) is True
        
        admin_user = User.from_irc(nick="admin", ident="adm", host="admin.host", role=Role.ADMIN)
        assert manager.is_allowed(admin_user, "search_places") is True
        assert manager.is_allowed(guest_user, "search_places") is False
        
        # Test override: if search_places has its own rules, they override command rules
        assert manager.set_rules("search_places", ["user.role == acl.OWNER"]) is True
        assert manager.is_allowed(admin_user, "search_places") is False
        assert manager.is_allowed(auth_rebound, "search_places") is True
        
        print("✓ Rule engine & tool fallback tests passed successfully!")

        print("\n==================================================")
        print("ALL SQLITE-BACKED ACL TESTS PASSED SUCCESSFULLY!")
        print("==================================================")

    finally:
        # Cleanup test db
        if os.path.exists(test_db):
            try:
                os.remove(test_db)
            except Exception:
                pass
