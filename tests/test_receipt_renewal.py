"""M8 回执续签回归：旧回执按当前目录逐场次对账后换发新回执。

覆盖任务叙述中的全部边界：
- 查不到本人领过的旧回执，续签不生效（且按调用者隔离）；
- 报名规则/截止时间更新后，写着旧截止时间的条目逐条失效；
- 同一续签请求在目录换版后重试也只生效一次；
- 单场临开改截止时间时只换那一条指引，其余场次沿用旧单；
- 整单换发会让仍可报名的人重领指引，只换一条又不能把整张旧单背书为有效；
- 续签结果明确写出旧单还能办哪些场次。
"""

import json
import os
import subprocess
import sys
import threading
from http.client import HTTPConnection
from pathlib import Path

from tests.fixtures_local import CatalogCase
from civic_talks.contracts import CourseSlotReader, Rejected
from civic_talks.portal import CourseSlotDesk
from civic_talks.server import Credentials, make_server

WORKSPACE = Path(__file__).resolve().parents[1]

#: 旧回执判定时刻（与样例请求一致）；新截止时间 1796103600 = 旧截止提前 30 分钟。
OLD_AT = 1796100000
SHIFTED_CLOSE = 1796103600
RENEW_AT = 1796102000
OLD_DEADLINE = 1796105400


class TestReceiptRenewal(CatalogCase):

    def front_receipt(self, request_id='front-river-1', reader=None):
        return self.portal.search(
            self.talk_request_body(request_id=request_id, at=OLD_AT),
            reader or self.reader,
        )

    def shift_river_deadline(self, closes=SHIFTED_CLOSE, base=1, operation_id='deadline-shift-river'):
        river = self.sample['initial']['upsert'][0]
        return self.portal.talk_registry.publish(
            {'base': base, 'operation_id': operation_id,
             'upsert': [river | {'registration_closes': closes}]})

    def renewal_body(self, old_request_id='front-river-1', renewal_id='renew-1',
                     at=RENEW_AT, **extra):
        body = {'renewal_id': renewal_id, 'old_request_id': old_request_id, 'at': at}
        body.update(extra)
        return body

    def renew(self, body=None, reader=None):
        return self.portal.renew_receipt(body or self.renewal_body(), reader or self.reader)

    def ledger_count(self, renewal_id):
        with self.portal.talk_registry.chain.open_talk_transaction() as store:
            return store.execute('SELECT COUNT(*) FROM receipt_renewals WHERE renewal_id=?',
                                 (renewal_id,)).fetchone()[0]

    def test_changed_session_is_reissued_while_other_sessions_stay_on_old_order(self):
        old = self.front_receipt()
        self.assertEqual(old['state'], 'slate-programmed')
        self.assertEqual(set(old['booking_by_presenter']), {'central-series', 'lease-new'})

        self.shift_river_deadline()
        result = self.renew()

        self.assertEqual(result['state'], 'renewed')
        self.assertEqual(result['kind'], 'receipt-renewal')
        self.assertEqual(result['release'], 2)
        self.assertEqual(len(result['receipt']), 24)
        # 续签结果必须写明：旧单还能办的只有未改截止时间的 lease-new。
        self.assertEqual(result['still_servable'], ['lease-new'])
        self.assertEqual(result['legacy_sessions'], ['lease-new'])
        self.assertEqual(result['carry_forward_sessions'], ['lease-new'])

        by_session = {line['opening_session']: line for line in result['lines']}
        river = by_session['river-intro']
        lease = by_session['lease-new']

        self.assertEqual(river['disposition'], 'reissued')
        self.assertIn('deadline-updated', river['reasons'])
        self.assertEqual(river['old']['booking_until'], OLD_DEADLINE)
        self.assertEqual(river['current']['registration_closes'], SHIFTED_CLOSE)
        self.assertEqual(river['current']['row_version'], 2)

        self.assertEqual(lease['disposition'], 'carry-forward')
        self.assertEqual(lease['reasons'], [])
        self.assertEqual(lease['old']['booking_until'], OLD_DEADLINE)
        self.assertEqual(lease['current']['registration_closes'], OLD_DEADLINE)
        self.assertEqual(lease['current']['row_version'], 1)

        # 只换一条：新指引包仅含改期场次的新截止时间，不整单重发。
        self.assertEqual(result['reissued'], [
            {'course': 'river-intro', 'booking_until': SHIFTED_CLOSE, 'seats': 9}])
        self.assertEqual(result['reissued_sessions'], ['river-intro'])
        self.assertEqual(result['refreshed_sessions'], ['river-intro'])
        self.assertEqual(result['booking_by_presenter'], {
            'central-series': [{'course': 'river-intro', 'booking_until': SHIFTED_CLOSE, 'seats': 9}]})

        # 其余场次沿用居民手里的旧指引，原样回显。
        self.assertEqual(result['carry_forward'], [
            {'course': 'lease-new', 'booking_until': OLD_DEADLINE, 'seats': 7}])
        self.assertEqual(result['legacy_booking_by_presenter'], {
            'lease-new': [{'course': 'lease-new', 'booking_until': OLD_DEADLINE, 'seats': 7}]})

        self.assertEqual(result['invalid'], [])
        self.assertEqual(result['invalid_sessions'], [])
        self.assertEqual(result['counts'],
                         {'legacy_lines': 2, 'carry_forward': 1, 'reissued': 1, 'invalid': 0})

    def test_missing_receipt_owned_by_reader_blocks_renewal_without_effect(self):
        with self.assertRaises(Rejected) as caught:
            self.renew(self.renewal_body(renewal_id='renew-missing', old_request_id='never-issued'))
        self.assertEqual(caught.exception.code, 'renewal-receipt-not-found')
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(self.ledger_count('renew-missing'), 0)

        # 本人领过的回执按调用者隔离：别人的旧回执查不到。
        alice = CourseSlotReader('alice-scheduler', ('public',))
        self.portal.search(self.talk_request_body(request_id='alice-front'), alice)
        with self.assertRaises(Rejected) as caught:
            self.renew(self.renewal_body(renewal_id='renew-as-bob', old_request_id='alice-front'),
                       self.reader)
        self.assertEqual(caught.exception.code, 'renewal-receipt-not-found')
        self.assertEqual(self.ledger_count('renew-as-bob'), 0)

        # 本人续签自己的回执在目录未变时全部沿用。
        alice_result = self.portal.renew_receipt(
            self.renewal_body(renewal_id='alice-renew', old_request_id='alice-front', at=OLD_AT),
            alice)
        self.assertEqual(alice_result['still_servable'], ['river-intro', 'lease-new'])

    def test_same_renewal_retried_after_catalog_revision_change_effects_once(self):
        self.front_receipt(request_id='front-once')
        self.shift_river_deadline()
        body = self.renewal_body(old_request_id='front-once', renewal_id='renew-once')

        first = self.renew(body)
        self.assertEqual(first['release'], 2)

        # 目录再换一版（规则/备注 settings 发布产生 release 3）。
        self.amend_talk(2, talk_rules={'notes': 'catalog-version-three'},
                        operation_id='change-2-notes')

        retried = self.renew(dict(body))
        # 重试返回首次续签的新回执，不随当前版本重算，也不产生第二条续签。
        self.assertEqual(retried, first)
        self.assertEqual(retried['release'], 2)
        self.assertEqual(self.ledger_count('renew-once'), 1)
        with self.portal.talk_registry.chain.open_talk_transaction() as store:
            issued = store.execute(
                'SELECT COUNT(*) FROM issued WHERE request = ?', ('renew-once',)).fetchone()[0]
        self.assertEqual(issued, 1)

        # 同一续签标识携带不同内容是冲突，而不是第二次生效。
        with self.assertRaises(Rejected) as caught:
            self.renew(self.renewal_body(renewal_id='renew-once', at=1796109999))
        self.assertEqual(caught.exception.code, 'renewal-id-in-use')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.ledger_count('renew-once'), 1)

        # 新的续签请求在新版本上正常计算。
        fresh = self.renew(self.renewal_body(renewal_id='renew-fresh',
                                             old_request_id='front-once'))
        self.assertEqual(fresh['release'], 3)
        self.assertEqual(fresh['reissued_sessions'], ['river-intro'])

    def test_stale_deadline_entry_is_invalid_once_new_deadline_passed(self):
        self.front_receipt(request_id='front-past')
        self.shift_river_deadline(closes=1796101000, operation_id='deadline-early-river')

        result = self.renew(self.renewal_body(old_request_id='front-past',
                                             renewal_id='renew-past', at=1796102000))
        river = result['lines'][0]
        self.assertEqual(river['disposition'], 'expired')
        self.assertIn('deadline-updated', river['reasons'])
        self.assertIn('registration-closed', river['reasons'])
        self.assertEqual(result['invalid_sessions'], ['river-intro'])
        self.assertEqual(result['expired_sessions'], ['river-intro'])
        self.assertEqual(result['reissued'], [])
        # 未改期的场次旧单仍然可办。
        self.assertEqual(result['still_servable'], ['lease-new'])

    def test_later_clock_closes_every_old_line(self):
        self.front_receipt(request_id='front-late')
        result = self.renew(self.renewal_body(old_request_id='front-late',
                                             renewal_id='renew-late', at=1796106000))
        self.assertEqual(result['state'], 'review-renewal')
        self.assertEqual(result['still_servable'], [])
        self.assertEqual(set(result['invalid_sessions']), {'river-intro', 'lease-new'})
        self.assertIn('handoff', result)
        self.assertEqual(result['handoff']['team'], 'Lecture Registrar')

    def test_updated_registration_rules_invalidate_old_deadline_entries(self):
        # 报名规则更新：最短提前报名时间拉长到 600 分钟，旧回执时刻距开课仅约 105 分钟。
        self.front_receipt(request_id='front-rules')
        self.amend_talk(talk_rules={'minimum_notice_minutes': 600})

        result = self.renew(self.renewal_body(old_request_id='front-rules',
                                             renewal_id='renew-rules', at=OLD_AT))
        self.assertEqual(result['state'], 'review-renewal')
        self.assertEqual(result['counts'],
                         {'legacy_lines': 2, 'carry_forward': 0, 'reissued': 0, 'invalid': 2})
        self.assertEqual(result['reasons']['session-too-soon'], 2)
        self.assertTrue(all(line['disposition'] in ('expired', 'unavailable')
                            for line in result['lines']))
        self.assertIn('handoff', result)

    def test_withdrawn_and_revoked_sessions_are_masked_per_line(self):
        self.front_receipt(request_id='front-remove')
        self.portal.talk_registry.publish(
            {'base': 1, 'operation_id': 'remove-lease-session', 'remove': ['lease-new']})
        result = self.renew(self.renewal_body(old_request_id='front-remove',
                                             renewal_id='renew-remove'))
        by_session = {line['opening_session']: line for line in result['lines']}
        self.assertEqual(by_session['lease-new']['disposition'], 'withdrawn')
        self.assertEqual(by_session['lease-new']['reasons'], ['record-withdrawn'])
        self.assertEqual(by_session['river-intro']['disposition'], 'carry-forward')
        self.assertEqual(result['still_servable'], ['river-intro'])

        self.front_receipt(request_id='front-ban')
        self.portal.talk_registry.publish(
            {'base': 2, 'operation_id': 'ban-river-session', 'ban': ['river-intro']})
        banned = self.renew(self.renewal_body(old_request_id='front-ban',
                                              renewal_id='renew-ban'))
        river = next(line for line in banned['lines'] if line['opening_session'] == 'river-intro')
        self.assertEqual(river['disposition'], 'withdrawn')
        self.assertEqual(river['reasons'], ['permanently-revoked'])
        # 永久撤回在回滚后依然生效由 M1 保证；续签此处只如实标注。

    def test_renewal_accepts_the_old_receipt_document_and_digest_reference(self):
        old = self.front_receipt(request_id='front-doc')
        self.shift_river_deadline(operation_id='deadline-for-doc')

        as_document = self.portal.renew_receipt(
            dict(old, renewal_id='renew-from-document', at=RENEW_AT), self.reader)
        self.assertEqual(as_document['old_request_id'], 'front-doc')
        self.assertEqual(as_document['reissued_sessions'], ['river-intro'])

        by_digest = self.portal.renew_receipt(
            {'renewal_id': 'renew-by-digest', 'old_receipt': old['receipt'], 'at': RENEW_AT},
            self.reader)
        self.assertEqual(by_digest['old_request_id'], 'front-doc')
        self.assertEqual(by_digest['renewal_id'], 'renew-by-digest')

        with self.assertRaises(Rejected) as caught:
            self.portal.renew_receipt(
                {'renewal_id': 'renew-bad-digest', 'old_request_id': 'front-doc',
                 'old_receipt': '0' * 24, 'at': RENEW_AT}, self.reader)
        self.assertEqual(caught.exception.code, 'renewal-receipt-mismatch')

    def test_renewal_state_recovers_in_a_new_process(self):
        self.front_receipt(request_id='front-restart')
        self.shift_river_deadline(operation_id='deadline-before-restart')
        body = self.renewal_body(old_request_id='front-restart', renewal_id='renew-restart')
        first = self.renew(body)

        reopened = CourseSlotDesk(self.path)
        replayed = reopened.renew_receipt(dict(body), self.reader)
        self.assertEqual(replayed, first)
        # 新进程仍能按本人身份找到旧回执并发起新的续签。
        second = reopened.renew_receipt(
            self.renewal_body(old_request_id='front-restart', renewal_id='renew-restart-2'),
            self.reader)
        self.assertEqual(second['release'], 2)
        self.assertEqual(second['reissued_sessions'], ['river-intro'])

    def test_alternative_request_shapes_and_method_aliases(self):
        self.front_receipt(request_id='front-aliases')
        self.shift_river_deadline(operation_id='deadline-for-aliases')

        # 只给旧回执 request_id 与时刻：该 id 同时充当续签幂等键，旧回执不被覆盖。
        minimal = self.portal.renew({'request_id': 'front-aliases', 'at': RENEW_AT}, self.reader)
        self.assertEqual(minimal['renewal_id'], 'front-aliases')
        self.assertEqual(minimal['old_request_id'], 'front-aliases')
        self.assertEqual(minimal['still_servable'], ['lease-new'])
        with self.portal.talk_registry.chain.open_talk_transaction() as store:
            old_row = store.execute(
                'SELECT statement FROM issued WHERE request = ?', ('front-aliases',)).fetchone()
        self.assertEqual(json.loads(old_row[0])['state'], 'slate-programmed')

        # operation_id 作为续签幂等键，request_id 指向旧回执。
        op_shape = self.portal.renew({'operation_id': 'op-renew-alias',
                                      'request_id': 'front-aliases', 'at': RENEW_AT}, self.reader)
        self.assertEqual(op_shape['renewal_id'], 'op-renew-alias')
        self.assertEqual(op_shape['old_request_id'], 'front-aliases')
        self.assertEqual(op_shape['reissued_sessions'], ['river-intro'])

        # desk.renew / desk.renewal 业务别名与主入口一致。
        via_alias = self.portal.renewal(
            self.renewal_body(renewal_id='alias-method', old_request_id='front-aliases'), self.reader)
        self.assertEqual(via_alias['renewal_id'], 'alias-method')
        self.assertEqual(self.portal.renew(
            self.renewal_body(renewal_id='alias-method-2', old_request_id='front-aliases'),
            self.reader)['renewal_id'], 'alias-method-2')

    def test_broken_current_rows_are_masked_per_line_not_whole_order(self):
        self.front_receipt(request_id='front-broken')

        # river-intro 当前行的截止时间写成脏值：只掩码该条，lease-new 照常沿用。
        broken_river = self.sample['initial']['upsert'][0] | {'registration_closes': 'late'}
        self.portal.talk_registry.publish(
            {'base': 1, 'operation_id': 'broken-river-deadline', 'upsert': [broken_river]})
        result = self.renew(self.renewal_body(old_request_id='front-broken',
                                             renewal_id='renew-broken', at=OLD_AT))
        by_session = {line['opening_session']: line for line in result['lines']}
        self.assertEqual(by_session['river-intro']['disposition'], 'unavailable')
        self.assertIn('malformed-integer', by_session['river-intro']['reasons'])
        self.assertEqual(by_session['lease-new']['disposition'], 'carry-forward')
        self.assertEqual(result['still_servable'], ['lease-new'])

    def test_capacity_break_on_one_line_does_not_endorse_the_whole_old_order(self):
        self.front_receipt(request_id='front-capacity')
        # 只把 river-intro 的报名数改成超过容量（截止时间不变）：该条不可办，
        # 但不能因此把整张旧单判为有效；lease-new 仍由旧单覆盖。
        overbooked = self.sample['initial']['upsert'][0] | {'enrolled': 500}
        self.portal.talk_registry.publish(
            {'base': 1, 'operation_id': 'overbooked-river', 'upsert': [overbooked]})
        capacity = self.renew(self.renewal_body(old_request_id='front-capacity',
                                               renewal_id='renew-capacity', at=OLD_AT))
        river = next(line for line in capacity['lines'] if line['opening_session'] == 'river-intro')
        self.assertEqual(river['disposition'], 'unavailable')
        self.assertIn('inconsistent-seat-count', river['reasons'])
        self.assertEqual(capacity['still_servable'], ['lease-new'])
        self.assertEqual(capacity['counts'],
                         {'legacy_lines': 2, 'carry_forward': 1, 'reissued': 0, 'invalid': 1})


class TestRenewalHttpEntry(CatalogCase):

    def setUp(self):
        super().setUp()
        authority = Credentials('runtime-proof-key', ())
        self.http = make_server(self.portal, credentials=authority)
        thread = threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01},
                                  daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.origin = f'http://127.0.0.1:{self.http.server_port}'

    def call(self, path, data=None):
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        payload = None if data is None else json.dumps(data).encode()
        connection = HTTPConnection('127.0.0.1', self.http.server_port, timeout=5)
        connection.request('POST' if data is not None else 'GET', path, body=payload, headers=headers)
        response = connection.getresponse()
        body = json.loads(response.read())
        connection.close()
        return response.status, body

    def test_routes_advertise_renewal_endpoints(self):
        status, routes = self.call('/routes')
        self.assertEqual(status, 200)
        self.assertIn('/api/receipts/renew', routes['routes']['POST'])
        self.assertIn('/api/talks/renew', routes['routes']['POST'])

    def test_http_renewal_round_trip_and_idempotent_retry(self):
        # 旧回执经检索入口由匿名读者（HTTP 无凭据）领取。
        status, old = self.call('/api/talks/frontpage',
                                self.talk_request_body(request_id='http-front-1'))
        self.assertEqual(status, 200)
        self.assertEqual(old['request_id'], 'http-front-1')

        river = self.sample['initial']['upsert'][0]
        self.portal.talk_registry.publish(
            {'base': 1, 'operation_id': 'http-deadline-shift',
             'upsert': [river | {'registration_closes': SHIFTED_CLOSE}]})

        body = {'renewal_id': 'http-renew-1', 'old_request_id': 'http-front-1', 'at': RENEW_AT}
        status, renewed = self.call('/api/receipts/renew', body)
        self.assertEqual(status, 200)
        self.assertEqual(renewed['state'], 'renewed')
        self.assertEqual(renewed['still_servable'], ['lease-new'])
        self.assertEqual(renewed['reissued'][0]['booking_until'], SHIFTED_CLOSE)

        status, retried = self.call('/api/receipts/renew', dict(body))
        self.assertEqual(status, 200)
        self.assertEqual(retried, renewed)

        status, missing = self.call('/api/receipts/renew',
                                    {'renewal_id': 'http-missing', 'old_request_id': 'ghost'})
        self.assertEqual(status, 404)
        self.assertEqual(missing['error'], 'renewal-receipt-not-found')

        status, alias = self.call('/api/talks/renew',
                                   {'renewal_id': 'http-alias-1', 'old_request_id': 'http-front-1',
                                    'at': RENEW_AT})
        self.assertEqual(status, 200)
        self.assertEqual(alias['kind'], 'receipt-renewal')

        status, alias_route = self.call('/api/renewals',
                                        {'renewal_id': 'http-alias-2',
                                         'previous': 'http-front-1', 'at': RENEW_AT})
        self.assertEqual(status, 200)
        self.assertEqual(alias_route['old_request_id'], 'http-front-1')

        # 检索入口本身也接受续签标记并转交续签流程。
        status, via_search = self.call('/api/talks/frontpage',
                                       {'renewal_id': 'http-marker-1',
                                        'old_request_id': 'http-front-1', 'at': RENEW_AT})
        self.assertEqual(status, 200)
        self.assertEqual(via_search['kind'], 'receipt-renewal')
        self.assertEqual(via_search['renewal_id'], 'http-marker-1')


class TestRenewalCli(CatalogCase):

    def test_cli_renew_command_prints_new_receipt(self):
        db = self.path
        env = dict(os.environ)
        env['PYTHONPATH'] = str(WORKSPACE / 'src') + os.pathsep + env.get('PYTHONPATH', '')
        base_request = WORKSPACE / 'sample_data' / 'frontpage_renewal_base.json'
        renewal_doc = WORKSPACE / 'sample_data' / 'renewal.json'

        def run(args):
            return subprocess.run([sys.executable, '-m', 'civic_talks', '--db', str(db), *args],
                                  cwd=WORKSPACE, env=env, capture_output=True, text=True, timeout=30)

        seeded = run(['seed', '--sample', str(WORKSPACE / 'sample_data' / 'field_catalog.json')])
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        searched = run(['--subject', 'cli-scheduler', 'request', str(base_request)])
        self.assertEqual(searched.returncode, 0, searched.stderr)
        published = run(['publish', str(WORKSPACE / 'sample_data' / 'deadline_change.json')])
        self.assertEqual(published.returncode, 0, published.stderr)
        renewed = run(['--subject', 'cli-scheduler', 'renew', str(renewal_doc)])
        self.assertEqual(renewed.returncode, 0, renewed.stderr)
        report = json.loads(renewed.stdout)
        self.assertEqual(report['kind'], 'receipt-renewal')
        self.assertEqual(report['still_servable'], ['lease-new'])
        self.assertEqual(report['reissued'][0]['booking_until'], SHIFTED_CLOSE)

        # 同一续签文档重跑：CLI 走幂等账本，输出与首次一致。
        again = run(['--subject', 'cli-scheduler', 'renew', str(renewal_doc)])
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), report)
