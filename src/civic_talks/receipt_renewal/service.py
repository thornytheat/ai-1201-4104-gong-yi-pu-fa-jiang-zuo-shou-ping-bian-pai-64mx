"""续签账本：旧回执必须属于当前调用者，续签请求幂等落账。

* 旧回执从 ``issued`` 表按 ``(request_id, principal)`` 查找，查不到本人领过的
  旧回执时抛出 404，且不写入任何续签记录（续签不生效）；
* 同一 ``renewal_id`` 的重试无论目录是否换版，都返回首次落账的新回执，
  续签只生效一次；同一标识携带不同内容则 409；
* 首次续签生成的新回执同时写入 ``issued``，成为可再次交接/续签的一等回执。
"""

import time

from ..contracts import Rejected, decode, encode
from ..talk_revisions.index_storage import latest_talk_release, load_talk_release
from .contracts import parse_renewal_body
from .reconcile import build_renewal_receipt


def find_issued_receipt(store, request, principal):
    if request.old_request_id is not None:
        row = store.execute(
            'SELECT statement FROM issued WHERE request = ? AND principal = ?',
            (request.old_request_id, principal),
        ).fetchone()
        return row[0] if row is not None else None
    # 只持有回执摘要时，在本人领取过的回执中按摘要匹配。
    matches = []
    for (statement_text,) in store.execute(
            'SELECT statement FROM issued WHERE principal = ?', (principal,)):
        statement = decode(statement_text)
        if statement.get('receipt') == request.old_receipt:
            matches.append(statement_text)
    return matches[0] if len(matches) == 1 else None


def renew_receipt(owner, talk_request_body, actor):
    request = parse_renewal_body(talk_request_body)
    principal = actor.owner_key
    # 既接受 CourseSlotRegister（持有 chain），也接受 CourseSlotDesk 门面。
    register = owner if hasattr(owner, 'chain') else getattr(owner, 'talk_registry', owner)
    chain = register.chain

    with chain.open_talk_transaction(append=True) as store:
        existing = store.execute(
            'SELECT principal, payload, statement FROM receipt_renewals WHERE renewal_id = ?',
            (request.renewal_id,),
        ).fetchone()
        if existing is not None:
            stored_principal, stored_payload, stored_statement = existing
            if stored_principal != principal or stored_payload != request.payload:
                raise Rejected(
                    'renewal-id-in-use',
                    'The renewal identifier is already bound to a different reader or request',
                    409,
                )
            # 目录换版后的重试也原样返回首次续签结果：只生效一次。
            return decode(stored_statement)

        old_statement_text = find_issued_receipt(store, request, principal)
        if old_statement_text is None:
            raise Rejected(
                'renewal-receipt-not-found',
                f'No receipt {request.old_reference} was issued to this reader; '
                'the renewal did not take effect',
                404,
            )
        old_statement = decode(old_statement_text)
        if request.old_receipt is not None and old_statement.get('receipt') != request.old_receipt:
            raise Rejected(
                'renewal-receipt-mismatch',
                'The referenced receipt digest does not match the receipt issued to this reader',
                409,
            )

        talk_head = latest_talk_release(store)
        edition = load_talk_release(store, talk_head, talk_head)
        blocked_keys = {row[0] for row in store.execute('SELECT object_key FROM blocked_objects')}
        now = request.at if request.at is not None else old_statement.get('at')
        if not isinstance(now, int) or isinstance(now, bool):
            raise Rejected('invalid-renewal-clock', 'renewal evaluation time must be an integer Unix second')

        response = build_renewal_receipt(
            renewal_id=request.renewal_id,
            old_statement=old_statement,
            now=now,
            edition=edition,
            blocked_keys=blocked_keys,
        )
        statement = encode(response)
        store.execute(
            'INSERT INTO receipt_renewals '
            '(renewal_id, principal, old_reference, payload, evaluated_head, statement, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (request.renewal_id, principal, request.old_reference, request.payload,
             talk_head, statement, int(time.time())),
        )
        # 新回执同样进入回执簿，便于交接后被检索/再次续签引用；
        # 若续签键恰好与旧回执 request 相同，保留原回执不被覆盖。
        store.execute(
            'INSERT OR IGNORE INTO issued (request, principal, content, evaluated_head, statement) '
            'VALUES (?, ?, ?, ?, ?)',
            (request.renewal_id, principal, request.payload, talk_head, statement),
        )
        return response
