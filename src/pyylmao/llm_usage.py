"""Shared LLM accounting and invocation context, independent of command modules."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import RLock
import math
import time
import uuid

from pyylmao.kv.backends.sqlite import KvContext


@dataclass
class UsageScope:
    kind: str
    invocation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    parent: object = None
    budget: object = None
    user: object = None
    owner_id: str = ''
    event: object = None
    model: object = None
    entries: list = field(default_factory=list)
    logged_ids: set = field(default_factory=set)
    lock: object = field(default_factory=RLock)

    @property
    def root(self):
        return self.parent.root if self.parent else self


_scope = ContextVar('llm_usage_scope', default=None)


def current_scope():
    return _scope.get()


def begin_scope(kind, *, budget=None, invocation_id=None, user=None, owner_id='', event=None):
    parent = current_scope()
    scope = UsageScope(
        kind=kind, invocation_id=invocation_id or str(uuid.uuid4()), parent=parent, budget=budget,
        user=user if user is not None else getattr(parent, 'user', None),
        owner_id=owner_id or getattr(parent, 'owner_id', ''),
        event=event if event is not None else getattr(parent, 'event', None),
    )
    return _scope.set(scope)


def end_scope(token):
    _scope.reset(token)


def log_billing_entry(data):
    """Append a provider request once within an invocation; preserve the existing ledger."""
    scope = current_scope()
    root = scope.root if scope else None
    with (root.lock if root else RLock()):
        request_id = data.get('response_id')
        identity = (data.get('model_id'), request_id) if request_id else None
        if identity and root and identity in root.logged_ids:
            return None
        fields = (
            'total_input_tokens', 'total_output_tokens', 'cache_hit_input_tokens',
            'cache_miss_input_tokens', 'total_input_cost', 'total_output_cost',
            'cache_hit_input_cost', 'cache_miss_input_cost', 'calculated_token_cost',
            'calculated_total_cost', 'service_tier', 'served_model',
        )
        entry = {key: data.get(key) for key in fields}
        entry.update(id=request_id, model=data.get('model_id'), created=int(time.time()),
                     type=data.get('type', 'inference_api'),
                     usage_kind=data.get('usage_kind', getattr(scope, 'kind', 'gpt')),
                     billing_status=data.get('billing_status', 'complete'))
        if scope:
            entry.update(invocation_id=scope.invocation_id, root_invocation_id=root.invocation_id,
                         parent_invocation_id=getattr(scope.parent, 'invocation_id', None),
                         owner_id=scope.owner_id)
        result = KvContext('logs.gpt').append('_billing', entry)
        if not result:
            raise RuntimeError('Failed to save LLM usage to the billing ledger')
        if identity and root:
            root.logged_ids.add(identity)
        return entry


def record_auxiliary_usage(data):
    """Log a decision/subagent request and charge every enclosing invocation budget."""
    entry = log_billing_entry(data)
    if entry is None:
        return
    scope = current_scope()
    while scope:
        with scope.root.lock:
            scope.entries.append(entry)
            if scope.budget is not None:
                scope.budget.record_external(entry)
        scope = scope.parent


def ensure_budget_available():
    scope = current_scope()
    while scope:
        if scope.budget is not None:
            reason = scope.budget.limit_reason()
            if reason:
                raise ValueError(reason)
        scope = scope.parent
    if calc_remaining_quota() <= 0:
        raise ValueError('API spending limit exceeded')


def parse_duration(value, default_seconds=0.0):
    if value is None or isinstance(value, bool):
        return default_seconds
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return default_seconds
    try:
        from durations import Duration
        normalized = value.replace('milliseconds', 'ms').replace('millisecond', 'ms')
        return float(Duration(normalized).to_seconds())
    except Exception:
        import re
        match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)\s*([a-z]*)', value.strip().lower())
        if match:
            amount, unit = match.groups()
            units = {'': 1, 's': 1, 'sec': 1, 'secs': 1, 'second': 1, 'seconds': 1,
                     'ms': .001, 'msec': .001, 'msecs': .001,
                     'm': 60, 'min': 60, 'mins': 60, 'minute': 60, 'minutes': 60,
                     'h': 3600, 'hr': 3600, 'hrs': 3600, 'hour': 3600, 'hours': 3600,
                     'd': 86400, 'day': 86400, 'days': 86400,
                     'w': 604800, 'wk': 604800, 'wks': 604800, 'week': 604800, 'weeks': 604800}
            if unit in units:
                return float(amount) * units[unit]
    return default_seconds


def get_spend_limits():
    config = KvContext('commands.gpt').get('limits.spend', default={}).expect(dict)
    period = str(config.get('period', '24 hours'))
    maximum = config.get('max', 1.0)
    if isinstance(maximum, bool):
        raise ValueError('limits.spend.max must be a number')
    maximum = float(maximum)
    if not math.isfinite(maximum):
        raise ValueError('limits.spend.max must be finite')
    seconds = parse_duration(period, 86400.0)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('limits.spend.period must be positive')
    return maximum, seconds, period


def calc_remaining_quota(hours=None):
    maximum, seconds, _ = get_spend_limits()
    if maximum <= 0:
        return float('inf')
    cutoff = time.time() - (float(hours) * 3600 if hours is not None else seconds)
    spent = 0.0
    for entry in KvContext('logs.gpt').get('_billing', default=[]).expect(list):
        if entry.get('billing_status') == 'usage_unavailable' or entry.get('created', 0) < cutoff:
            continue
        cost = entry.get('calculated_total_cost')
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost):
            spent += cost
    return max(maximum - spent, 0.0)
