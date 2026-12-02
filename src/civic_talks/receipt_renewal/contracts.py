"""回执续签（receipt renewal）的请求约定与判定词汇。

续签把排班员手上的一张旧首屏回执，按当前目录版本逐场次对账：
旧单仍然有效的场次继续沿用旧指引，截止时间被改写的场次只换发那一条新指引，
已经失效的场次逐条掩码并写明原因。续签请求本身按 ``renewal_id`` 幂等落账，
目录换版后重试也只生效一次。
"""

from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from ..contracts import Rejected, encode, identifier, integer, object_value

#: 续签新回执的状态：仍有可办场次（旧单沿用或新指引换发）。
RENEWED = 'renewed'
#: 旧单全部场次都不可办，转排班主管人工交接。
RENEWAL_REVIEW = 'review-renewal'

#: 旧单该场次的旧指引在当前目录与时刻下仍然有效，旧单继续覆盖。
CARRY_FORWARD = 'carry-forward'
#: 截止时间（或行版本）已漂移但场次仍可报名，仅该条换发新指引。
REISSUED = 'reissued'
#: 截止时间已过或报名窗口关闭，旧条目失效且不再换发。
EXPIRED = 'expired'
#: 记录已从目录撤回或永久撤销。
WITHDRAWN = 'withdrawn'
#: 其余无法确认可办的情形（容量、规则时限、脏数据等），逐条给出原因。
UNAVAILABLE = 'unavailable'

DISPOSITIONS = (CARRY_FORWARD, REISSUED, EXPIRED, WITHDRAWN, UNAVAILABLE)

#: 时间类阻断原因：出现这些原因时，漂移过截止时间的条目按失效处理。
TIME_REASONS = frozenset({
    'outside-effective-window',
    'registration-not-open',
    'registration-closed',
    'session-started',
    'session-too-soon',
})

#: 续签的 HTTP 入口（含检索入口别名），全部按读者身份可用。
RENEWAL_ROUTE = '/api/receipts/renew'
RENEWAL_ROUTE_ALIASES = (
    '/api/receipts/renewal',
    '/api/talks/renew',
    '/api/talks/renewal',
    '/api/renewals',
)
RENEWAL_ROUTES = (RENEWAL_ROUTE,) + RENEWAL_ROUTE_ALIASES


@dataclass(frozen=True)
class RenewalRequest:
    renewal_id: str
    old_request_id: str | None
    old_receipt: str | None
    old_reference: str
    at: int | None
    payload: str


def _first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _nested_object(body, *keys):
    for key in keys:
        nested = body.get(key)
        if isinstance(nested, dict):
            return nested
    return {}


def parse_renewal_body(talk_request_body):
    """解析续签请求。

    字段宽松读取：续签入参可以是专用文档，也可以直接是一张旧回执 JSON
    （旧回执自带 ``request_id`` 与 ``receipt``），还可以是检索入口带
    ``renew``/``renewal`` 标记的请求。幂等键兼容 ``renewal_id``、
    ``renew_request_id`` 与 ``operation_id``；旧回执引用兼容
    ``old_request_id``、``old_receipt_id``、``source_request_id``、
    ``previous`` 以及旧回执自身的 ``request_id``。
    """
    body = object_value(talk_request_body, 'renewal request')
    nested = _nested_object(body, 'renewal', 'renew')
    options = body.get('options') if isinstance(body.get('options'), dict) else {}

    own_request = body.get('request_id')
    own_request = own_request.strip() if isinstance(own_request, str) and own_request.strip() else None

    explicit_renewal_id = _first_text(
        body.get('renewal_id'), body.get('renew_request_id'), body.get('renewal_request_id'),
        body.get('operation_id'),
        nested.get('renewal_id'), nested.get('renew_request_id'), nested.get('operation_id'),
        options.get('renewal_id'), options.get('operation_id'),
    )
    renewal_id = explicit_renewal_id or own_request or uuid4().hex
    renewal_id = identifier(renewal_id, 'renewal_id')

    old_request_id = _first_text(
        body.get('old_request_id'), body.get('old_receipt_id'), body.get('old_request'),
        body.get('source_request_id'), body.get('receipt_request_id'), body.get('previous'),
        nested.get('old_request_id'), nested.get('old_receipt_id'), nested.get('request_id'),
        body.get('renewal') if isinstance(body.get('renewal'), str) else None,
        body.get('renew') if isinstance(body.get('renew'), str) else None,
        options.get('old_request_id'),
    )
    # 调用方只传旧回执自身的 request_id 时，它同时充当本次续签的幂等键。
    if old_request_id is None:
        old_request_id = own_request
    if old_request_id is not None:
        old_request_id = identifier(old_request_id, 'old_request_id')

    old_receipt = _first_text(
        body.get('old_receipt'), body.get('receipt'), body.get('receipt_digest'),
        nested.get('old_receipt'), nested.get('receipt'),
    )
    if old_receipt is not None:
        old_receipt = identifier(old_receipt, 'old_receipt')

    if old_request_id is None and old_receipt is None:
        raise Rejected('renewal-reference-required',
                       'a renewal must reference the issued receipt by old_request_id or old_receipt')

    talk_at = body.get('at')
    if talk_at is not None:
        talk_at = integer(talk_at, 'at')

    old_reference = old_request_id or f'receipt:{old_receipt}'
    payload = sha256(encode(body).encode()).hexdigest()
    return RenewalRequest(renewal_id, old_request_id, old_receipt, old_reference, talk_at, payload)


def _looks_like_renewal_value(value):
    return isinstance(value, str) and value.strip().lower().replace('_', '-') in (
        'renew', 'renewal', 'receipt-renewal', 'renew-receipt')


def is_renewal_intent(talk_request_body):
    """检索入口是否应把请求转交给续签流程。"""
    if not isinstance(talk_request_body, dict):
        return False
    if any(key in talk_request_body for key in
           ('renew', 'renewal', 'renewal_id', 'renew_request', 'renewal_of', 'renew_request_id')):
        return True
    if _looks_like_renewal_value(talk_request_body.get('action')) or \
            _looks_like_renewal_value(talk_request_body.get('mode')) or \
            _looks_like_renewal_value(talk_request_body.get('kind')):
        return True
    options = talk_request_body.get('options')
    if isinstance(options, dict) and any(
            key in options for key in ('renew', 'renewal', 'renewal_id', 'renewal_of')):
        return True
    return False
