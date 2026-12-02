from dataclasses import replace
from pathlib import Path

from .contracts import AttendanceNeed, decode
from .talk_revisions.service import CourseSlotRegister
from .topic_filters.service import parse_talk_query, review_program_dictionary
from .bulletin_terms.service import index_course_slot, retrieve_course_slots
from .seat_windows.service import screen_course_slots, visible_course_slots 
from .lecture_recency.service import context_for_course_slots 
from .speaker_rotation.service import order_talk_matches
from .opening_slate.service import write_opening_slate
from .receipt_renewal.contracts import is_renewal_intent

TITLE = '公益普法讲座首屏编排'
PACKAGE = 'civic_talks'
TALK_LOOKUP = '/api/talks/frontpage'
TALK_EXPOSURE_ENABLED = False


class CourseSlotDesk:
    def __init__(self, path):
        self.talk_registry = CourseSlotRegister(path, index_course_slot, retire_course_slot_withdrawals=False, validate=check_talk_publication)

    def health(self):
        talk_edition_id = self.talk_registry.current_talk()
        return {'service': PACKAGE, 'status': 'ready' if talk_edition_id else 'waiting-for-catalog', 'release': talk_edition_id}

    def seed(self, path):
        bundle = decode(Path(path).read_text(encoding='utf-8'))
        return self.talk_registry.publish(bundle['initial'])

    def search(self, talk_request_body, actor):
        # 排班员从普法讲座检索入口续签旧回执：请求带续签标记时走续签账本，
        # 而不是重新编排首屏。普通检索请求的行为保持不变。
        if is_renewal_intent(talk_request_body):
            return self.renew_receipt(talk_request_body, actor)
        attendance_need = AttendanceNeed.from_body(talk_request_body, actor)

        def evaluate_talk(talk_edition, traffic, prior_talk_receipt):
            talk_query = parse_talk_query(attendance_need, talk_edition.talk_rules)

            talk_visible, talk_exclusions = visible_course_slots(talk_edition, talk_query)
            pool = retrieve_course_slots(talk_query, talk_edition, talk_visible)
            talk_eligible_pool = screen_course_slots(pool.talk_matches, talk_query, talk_edition.talk_rules)
            if talk_exclusions:
                talk_eligible_pool = replace(talk_eligible_pool, talk_rejections=talk_eligible_pool.talk_rejections | talk_exclusions)
            contextual = context_for_course_slots(talk_eligible_pool.talk_eligible, talk_query, talk_edition, traffic)
            selected = order_talk_matches(contextual, talk_query, talk_edition.talk_rules)
            return write_opening_slate(talk_edition, talk_query, pool, talk_eligible_pool, contextual, selected)

        return self.talk_registry.decide(attendance_need, talk_request_body, evaluate_talk)

    def renew_receipt(self, talk_request_body, actor):
        """续签本人领过的旧首屏回执，返回逐场次对账后的新回执。"""
        return self.talk_registry.renew_receipt(talk_request_body, actor)

    # 便于按业务动作名调用：desk.renew(body, actor) / desk.renewal(body, actor)。
    renew = renew_receipt
    renewal = renew_receipt


def check_talk_publication(talk_rules):
    review_program_dictionary(talk_rules)
