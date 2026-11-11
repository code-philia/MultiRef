"""Serialized campaign reservations for the generation run; no network I/O.

Reserve a whole model context for each input and the allowed output maximum.
This deliberately stops short of a token cap when the remaining allowance
cannot cover one worst-case request. It is not an exact tokenizer estimate.
"""
from decimal import Decimal, InvalidOperation
import math
import threading
import time
from pathlib import Path

from .artifacts import save

# Published context is 1M. The binary-megabyte upper bound is conservative.
INPUT_RESERVATION = 1_048_576
OUTPUT_RESERVATION = 16_384
# Fixed peak tariff in nanodollars per token: cache miss .30/M, output1.20/M.
INPUT_NANODOLLARS = 300
OUTPUT_NANODOLLARS = 1200


def valid_usage(usage):
    if not isinstance(usage, dict):
        return False
    if any(type(usage.get(k)) is not int or usage[k] < 0
           for k in ('prompt_tokens', 'completion_tokens')):
        return False
    if 'total_tokens' in usage and (type(usage['total_tokens']) is not int or
            usage['total_tokens'] != usage['prompt_tokens'] + usage['completion_tokens']):
        return False
    cached = usage.get('prompt_cache_hit_tokens', 0)
    if type(cached) is not int or not 0 <= cached <= usage['prompt_tokens']:
        return False
    if ('prompt_cache_miss_tokens' in usage and
            (type(usage['prompt_cache_miss_tokens']) is not int or
             usage['prompt_cache_miss_tokens'] != usage['prompt_tokens'] - cached)):
        return False
    return True


class Campaign:
    def __init__(self, path, requests=2880, input_tokens=10_000_000,
                 output_tokens=1_000_000, usd=10):
        for value, maximum in [(requests, 2880), (input_tokens, 20_000_000), (output_tokens, 2_000_000)]:
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError('Campaign cap exceeds frozen limit or is invalid')
        try:
            amount = Decimal(str(usd))
        except InvalidOperation as exc:
            raise ValueError('Invalid fee cap') from exc
        if not amount.is_finite() or not 0 <= amount <= 10:
            raise ValueError('Invalid fee cap')
        self.path = Path(path)
        if self.path.exists():
            raise RuntimeError('Fresh campaign required; no automatic resume')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.limits = {'requests': requests, 'input_tokens': input_tokens,
                       'output_tokens': output_tokens, 'cost_nanodollars': int(amount * 1_000_000_000)}
        self.actual = dict.fromkeys(self.limits, 0)
        self.pending = None
        self.fault = None
        self.events = []
        # Atomic claim prevents two independently constructed campaigns sharing a path.
        try:
            with self.path.open('x') as stream:
                stream.write('{"state":"initializing_no_dispatch"}')
        except FileExistsError as exc:
            raise RuntimeError('Fresh campaign required; no automatic resume') from exc
        self.persist()

    def persist(self):
        upper_totals = dict(self.actual)
        if self.pending:
            for key in ('input_tokens', 'output_tokens', 'cost_nanodollars'):
                upper_totals[key] += self.pending['upper'][key]
        save(self.path, {'limits': self.limits, 'actual': self.actual,
                        'committed_plus_reserved_upper_bound': upper_totals,
                        'pending_reservation': self.pending, 'fault': self.fault,
                        'events': self.events,
                        'cost_scope': 'Conservative fixed-peak, all-input-cache-miss budget charge. Actual cache-aware estimates reported separately.'})

    def reserve(self, attempt, phase):
        with self.lock:
            if self.fault:
                return None, 'campaign_fault'
            if self.pending:
                return None, 'campaign_request_in_flight'
            upper = {'requests': 1, 'input_tokens': INPUT_RESERVATION,
                     'output_tokens': OUTPUT_RESERVATION,
                     'cost_nanodollars': INPUT_RESERVATION * INPUT_NANODOLLARS
                                           + OUTPUT_RESERVATION * OUTPUT_NANODOLLARS}
            for key in self.limits:
                if self.actual[key] + upper[key] > self.limits[key]:
                    return None, 'campaign_' + key + '_reservation_cap'
            number = self.actual['requests'] + 1
            self.actual['requests'] = number
            self.pending = {'request': number, 'attempt': attempt, 'phase': phase,
                            'upper': upper, 'reserved_at_unix': time.time()}
            try:
                self.persist()
            except OSError:
                self.fault = {'type': 'BudgetPersistenceError'}
                raise
            return number, None

    def finish(self, number, fault=None, usage=None):
        with self.lock:
            if not self.pending or self.pending['request'] != number or self.pending.get('settled'):
                raise RuntimeError('Unbalanced campaign request completion')
            event = {**self.pending, 'completed_at_unix': time.time()}
            known = valid_usage(usage)
            if not known:
                fault = fault or {'type': 'MissingUsage'}
                event['billing'] = 'unknown; reservation retained as liability, dispatch stops'
                event['usage'] = None
                event['reported_usage_type'] = type(usage).__name__
                self.pending['settled'] = True
            else:
                inputs, outputs = usage['prompt_tokens'], usage['completion_tokens']
                self.actual['input_tokens'] += inputs
                self.actual['output_tokens'] += outputs
                self.actual['cost_nanodollars'] += inputs * INPUT_NANODOLLARS + outputs * OUTPUT_NANODOLLARS
                event['usage'] = usage
                if inputs > INPUT_RESERVATION or outputs > OUTPUT_RESERVATION:
                    fault = {'type': 'ProviderUsageExceedsDocumentedReservation'}
            event['fault'] = fault
            self.events.append(event)
            if fault:
                self.fault = fault
                # Keep unknown liability visible. It is never imputed as zero.
                if known:
                    self.pending = None
            else:
                self.pending = None
            try:
                self.persist()
            except OSError:
                self.fault = {'type': 'BudgetPersistenceError'}
                raise
            return self.fault


class PhaseBudget:
    def __init__(self, campaign, attempt, total=60, seconds=900, clock=time.monotonic):
        if type(total) is not int or not 1 <= total <= 120:
            raise ValueError('Per-attempt request cap must be at most 120')
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or not 0 < seconds <= 1800:
            raise ValueError('Invalid attempt deadline')
        self.campaign, self.attempt = campaign, attempt
        self.clock, self.started = clock, clock()
        self.total, self.seconds = total, seconds
        self.count = self.inflight = self.waiting = self.tokens = 0
        self.limit, self.deadline = 0, self.started
        self.phase = self.fault = self.blocked = self.campaign_request = None
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)

    def open(self, phase, cumulative_requests, elapsed_deadline):
        with self.lock:
            if self.fault or self.campaign.fault or self.inflight or self.waiting:
                raise RuntimeError('Cannot advance a faulted or active phase')
            if type(cumulative_requests) is not int or not self.count < cumulative_requests <= self.total or cumulative_requests < self.limit:
                raise ValueError('Invalid cumulative request cap')
            if isinstance(elapsed_deadline, bool) or not isinstance(elapsed_deadline, (int, float)) or not math.isfinite(elapsed_deadline) or not 0 < elapsed_deadline <= self.seconds or self.clock() >= self.started + elapsed_deadline:
                raise ValueError('Invalid phase deadline')
            self.phase, self.limit = phase, cumulative_requests
            self.deadline = self.started + elapsed_deadline
            self.blocked = None

    def admit(self):
        with self.condition:
            self.waiting += 1
            try:
                while self.inflight:
                    self.condition.wait(timeout=.1)
            finally:
                self.waiting -= 1
            reason = ('provider_fault' if self.fault or self.campaign.fault else
                      'request_cap' if self.count >= self.limit else
                      'phase_deadline' if self.clock() >= self.deadline else None)
            if reason:
                self.blocked = reason
                return None
            number, reason = self.campaign.reserve(self.attempt, self.phase)
            if reason:
                self.blocked = reason
                return None
            self.campaign_request = number
            self.count += 1
            self.inflight += 1
            return self.count, self.phase

    def finish(self, fault=None, usage=None):
        with self.condition:
            if self.inflight != 1:
                raise RuntimeError('Unbalanced phase completion')
            try:
                self.fault = self.campaign.finish(self.campaign_request, fault, usage)
                if valid_usage(usage):
                    self.tokens += usage['prompt_tokens'] + usage['completion_tokens']
            except Exception:
                self.fault = self.campaign.fault or {'type': 'BudgetCompletionError'}
                self.campaign.fault = self.fault
                raise
            finally:
                self.inflight -= 1
                self.condition.notify_all()
