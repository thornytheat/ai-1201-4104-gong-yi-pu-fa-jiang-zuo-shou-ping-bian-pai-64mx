"""把旧回执的指引条目与当前目录版本逐场次对账。

对账坚持“逐条判定、不整单背书”：

* ``carry-forward`` —— 当前行仍在、截止时间与旧指引一致且报名窗口开放，
  旧单继续覆盖该场次，居民手里的旧指引无需重领；
* ``reissued`` —— 截止时间（或行版本）已改写但仍可报名，只为这一条生成新指引；
* ``expired`` / ``withdrawn`` / ``unavailable`` —— 旧条目失效，逐条写明原因。
"""

from collections import Counter
from hashlib import sha256

from ..contracts import Rejected, encode, integer
from .contracts import (CARRY_FORWARD, EXPIRED, REISSUED, RENEWAL_REVIEW, RENEWED,
                       TIME_REASONS, UNAVAILABLE, WITHDRAWN)


def receipt_digest(response):
    # 与首屏回执一致：摘要不覆盖自身的 request_id 字段。
    body = {field: value for field, value in response.items() if field != 'request_id'}
    return sha256(encode(body).encode()).hexdigest()[:24]


def extract_legacy_lines(old_statement):
    """从旧回执的 ``booking_by_presenter`` 提取已发给居民的指引条目。

    首屏回执的 ``booking_by_presenter`` 与 ``items`` 一一对应，是“旧单上的
    截止时间条目”的权威来源；``items`` 提供行版本与开场时间做溯源。
    """
    items_by_key = {}
    for item in old_statement.get('items', []) or []:
        if isinstance(item, dict) and isinstance(item.get('opening_session'), str):
            items_by_key[item['opening_session']] = item

    lines = []
    booking = old_statement.get('booking_by_presenter')
    if isinstance(booking, dict):
        for family, entries in booking.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get('course'), str):
                    continue
                course = entry['course']
                item = items_by_key.get(course, {})
                lines.append({
                    'opening_session': course,
                    'family': str(family) if family is not None else item.get('family') or course,
                    'old_booking_until': entry.get('booking_until'),
                    'old_seats': entry.get('seats'),
                    'old_row_version': item.get('row_version'),
                    'starts_at': item.get('starts_at'),
                    'lecture_title': item.get('lecture_title'),
                    'legacy_guidance': {
                        'course': course,
                        'booking_until': entry.get('booking_until'),
                        'seats': entry.get('seats'),
                    },
                })
    return lines


def _window_checks(record, now, rules):
    """返回当前行在续签时刻的阻断原因；脏数据被逐条掩码而不是炸掉整单。"""
    reasons = []
    state = record.get('booking_state')
    if state != 'open':
        reasons.append('booking-closed' if state in ('closed', 'paused', 'withdrawn') else 'malformed-state')
    try:
        live_from = integer(record.get('course_slot_live_from'), 'course_slot_live_from')
        live_until = integer(record.get('course_slot_live_until'), 'course_slot_live_until')
        if live_from >= live_until:
            reasons.append('invalid-effective-window')
        elif not live_from <= now < live_until:
            reasons.append('outside-effective-window')

        opens = integer(record.get('registration_opens'), 'registration_opens')
        closes = integer(record.get('registration_closes'), 'registration_closes')
        starts = integer(record.get('starts_at'), 'starts_at')
        if not opens <= now < min(closes, starts):
            if now < opens:
                reasons.append('registration-not-open')
            elif now >= starts:
                reasons.append('session-started')
            else:
                reasons.append('registration-closed')

        stock = integer(record.get('seats'), 'seats', maximum=100_000)
        enrolled = integer(record.get('enrolled', 0), 'enrolled', maximum=100_000)
        held = integer(record.get('held', 0), 'held', maximum=100_000)
        if enrolled + held > stock:
            reasons.append('inconsistent-seat-count')
            available = None
        else:
            available = stock - enrolled - held
            if available < 1:
                reasons.append('insufficient-open-seats')

        notice_minutes = integer(rules.get('minimum_notice_minutes', 0),
                                  'minimum_notice_minutes', maximum=1680)
        if starts - now < notice_minutes * 60:
            reasons.append('session-too-soon')
    except Rejected as error:
        reasons.append('malformed-' + error.code.removeprefix('invalid-'))
        return reasons, None, None
    return reasons, closes, available


def assess_legacy_line(line, record, now, rules, blocked_keys):
    course = line['opening_session']
    verdict = {
        'opening_session': course,
        'lecture_title': line.get('lecture_title'),
        'family': line['family'],
        'disposition': UNAVAILABLE,
        'reasons': [],
        'old': {
            'row_version': line.get('old_row_version'),
            'booking_until': line.get('old_booking_until'),
            'seats': line.get('old_seats'),
        },
        'current': None,
        'guidance': None,
    }

    if record is None:
        verdict['disposition'] = WITHDRAWN
        verdict['reasons'] = ['permanently-revoked' if course in blocked_keys else 'record-withdrawn']
        verdict['invalid'] = True
        return verdict

    reasons, closes, available = _window_checks(record, now, rules)
    new_row_version = record.get('_revision')
    old_deadline = line.get('old_booking_until')
    deadline_changed = closes is not None and old_deadline != closes
    row_changed = isinstance(line.get('old_row_version'), int) and new_row_version != line['old_row_version']

    verdict['current'] = {
        'row_version': new_row_version,
        'registration_closes': closes,
        'starts_at': record.get('starts_at'),
        'seats_available': available,
    }

    if not reasons:
        if deadline_changed:
            verdict['disposition'] = REISSUED
            change_reasons = ['deadline-updated']
            if row_changed:
                change_reasons.append('row-version-advanced')
            verdict['reasons'] = change_reasons
            verdict['guidance'] = {
                'course': course,
                'booking_until': closes,
                'seats': available if available is not None else line.get('old_seats'),
            }
            verdict['invalid'] = False
        else:
            verdict['disposition'] = CARRY_FORWARD
            verdict['reasons'] = ['row-version-advanced'] if row_changed else []
            # 旧指引打印的截止时间与当前登记截止一致，继续作为交接依据。
            verdict['guidance'] = dict(line['legacy_guidance'])
            verdict['invalid'] = False
        return verdict

    # 当前已不可报名：若旧截止时间本身已被改写，旧条目就是写着旧时间的失效条目。
    if deadline_changed:
        reasons = ['deadline-updated'] + reasons
    time_blocked = any(code in TIME_REASONS for code in reasons)
    verdict['reasons'] = reasons
    # 时间窗/规则时限关闭按失效处理；容量、脏数据等其他阻断归为不可用并逐条留因。
    verdict['disposition'] = EXPIRED if time_blocked else UNAVAILABLE
    verdict['invalid'] = True
    return verdict


def group_guidance(verdicts, disposition, guidance_key='guidance'):
    groups = {}
    flat = []
    for verdict in verdicts:
        if verdict['disposition'] != disposition:
            continue
        entry = verdict.get(guidance_key)
        if not isinstance(entry, dict):
            continue
        flat.append(dict(entry))
        groups.setdefault(verdict['family'], []).append(dict(entry))
    return flat, groups


def renewal_handoff(rules, reason_counts):
    messages = rules.get('program_handoff_directory', {})
    if not isinstance(messages, dict):
        raise Rejected('invalid-handoff-rules', 'handoff messages must be an object')
    action = messages.get('renewal-review') or messages.get('renewal')
    if action is None:
        for code, _ in reason_counts.most_common():
            if code in messages:
                action = messages[code]
                break
    if action is None:
        action = messages.get('default')
    if action is None:
        return None
    if not isinstance(action, dict) or set(action) != {'team', 'action'} or any(
        not isinstance(value, str) or not 0 < len(value) < 200 for value in action.values()
    ):
        raise Rejected('invalid-handoff-rules', 'a handoff requires a team and action')
    return dict(action)


def build_renewal_receipt(*, renewal_id, old_statement, now, edition, blocked_keys):
    lines = extract_legacy_lines(old_statement)
    records = {record['id']: record for record in edition.course_slot_records if isinstance(record, dict)}
    verdicts = [
        assess_legacy_line(line, records.get(line['opening_session']), now,
                           edition.talk_rules, blocked_keys)
        for line in lines
    ]

    carry_flat, carry_groups = group_guidance(verdicts, CARRY_FORWARD)
    reissued_flat, reissued_groups = group_guidance(verdicts, REISSUED)
    invalid_records = [
        {'opening_session': v['opening_session'], 'family': v['family'],
         'disposition': v['disposition'], 'reasons': list(v['reasons'])}
        for v in verdicts if v.get('invalid')
    ]

    still_servable = [v['opening_session'] for v in verdicts if v['disposition'] == CARRY_FORWARD]
    reissued_sessions = [v['opening_session'] for v in verdicts if v['disposition'] == REISSUED]
    invalid_sessions = [v['opening_session'] for v in verdicts if v.get('invalid')]

    reason_counts = Counter()
    for verdict in verdicts:
        reason_counts.update(verdict['reasons'])

    actionable = bool(carry_flat or reissued_flat)
    state = RENEWED if actionable else RENEWAL_REVIEW
    notes = []
    if not lines:
        reason_counts['no-legacy-guidance'] += 1
        notes.append('old-receipt-has-no-booking-lines')
    if reissued_flat:
        notes.append('reissue-changed-guidance-only')
    if carry_flat:
        notes.append('carry-forward-unchanged-guidance')

    response = {
        'state': state,
        'kind': 'receipt-renewal',
        'renewal_id': renewal_id,
        'request_id': renewal_id,
        'old_request_id': old_statement.get('request_id'),
        'old_receipt': old_statement.get('receipt'),
        'old_state': old_statement.get('state'),
        'at': now,
        'release': edition.talk_edition_id,
        'live_release': edition.talk_head_version,
        'old_release': old_statement.get('release'),
        'neighborhood': old_statement.get('neighborhood'),
        # 逐场次对账明细：续签结果的权威部分。
        'lines': verdicts,
        # “旧单还能办哪些场次”的直接答案：只有 carry-forward 的场次。
        'still_servable': still_servable,
        'legacy_sessions': list(still_servable),
        'carry_forward_sessions': list(still_servable),
        # 仍有效的旧指引原文（居民手里的指引，无需重领）。
        'carry_forward': carry_flat,
        'legacy_booking_by_presenter': carry_groups,
        # 仅截止时间漂移且仍可报名的场次：只换这一条新指引。
        'reissued': reissued_flat,
        'reissued_sessions': reissued_sessions,
        'refreshed_sessions': list(reissued_sessions),
        # 失效场次及原因。
        'invalid': invalid_records,
        'invalid_sessions': invalid_sessions,
        'expired_sessions': [
            v['opening_session'] for v in verdicts if v['disposition'] == EXPIRED
        ],
        # 新回执交接包：只含需要重新发到居民手里的换发指引。
        'booking_by_presenter': reissued_groups,
        'counts': {
            'legacy_lines': len(verdicts),
            'carry_forward': len(carry_flat),
            'reissued': len(reissued_flat),
            'invalid': len(invalid_records),
        },
        'reasons': dict(sorted(reason_counts.items())),
        'notes': notes,
    }
    if state == RENEWAL_REVIEW:
        action = renewal_handoff(edition.talk_rules, reason_counts)
        if action is not None:
            response['handoff'] = action
    response['receipt'] = receipt_digest(response)
    return response
