"""Offline queue checks: no app factory, workers, database or external delivery.

Run: venv/bin/python tests/test_clinicaparque_report_queue.py
"""
import ast
import json
import sys
import types
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from flask import Flask, has_request_context, jsonify, request
from flask_jwt_extended import JWTManager, create_access_token, get_jwt, get_jwt_identity, verify_jwt_in_request

ROOT = Path(__file__).resolve().parents[1]


def functions(path, names, namespace):
    tree = ast.parse((ROOT / path).read_text())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), path, 'exec'), namespace)


class ReportQueueTests(unittest.TestCase):
    def setUp(self):
        self.cursor = MagicMock()
        self.connection = MagicMock()
        self.connection.cursor.return_value = self.cursor
        self.finish = Mock()
        self.sender = Mock(return_value={'success': True, 'external_status': 200})
        self.module = types.ModuleType('apps.api.clinicaparque')
        self.module._send_report_to_external = self.sender
        self.namespace = {
            'psycopg2': types.SimpleNamespace(connect=Mock(return_value=self.connection)),
            '_db_config': lambda: {}, '_finish': self.finish, 'json': json,
        }
        functions('apps/services/clinicaparque_report_queue.py', {'send_queued_report_now', '_claim_next', 'cancel_queued_report', 'set_queued_report_paused', '_process_one'}, self.namespace)

    def send(self):
        with patch.dict(sys.modules, {'apps.api.clinicaparque': self.module}):
            return self.namespace['send_queued_report_now']('queue-id')

    def test_success_consumes_queue_instead_of_leaving_timer_pending(self):
        self.cursor.fetchone.return_value = ('exam-id', None)
        self.assertTrue(self.send()['success'])
        self.connection.commit.assert_called_once()
        self.sender.assert_called_once_with('exam-id', payload_override=None, queue_id='queue-id')
        self.finish.assert_called_once_with(self.connection, 'queue-id', True, None)
        claim_sql = self.cursor.execute.call_args.args[0]
        self.assertIn("status IN ('pending', 'failed', 'cancelled', 'paused')", claim_sql)
        self.assertIn("status = 'processing'", claim_sql)
        self.assertIn('attempts = 1', claim_sql)
        self.connection.close.assert_called_once()

    def test_already_claimed_or_sent_does_not_send_again(self):
        self.cursor.fetchone.return_value = None
        self.assertIsNone(self.send())
        self.sender.assert_not_called()
        self.finish.assert_not_called()
        self.connection.close.assert_called_once()

    def test_business_error_updates_same_queue_with_error(self):
        self.cursor.fetchone.return_value = ('exam-id', None)
        self.sender.return_value = {'success': False, 'error': 'Informe bloqueado', 'external_status': 409}
        self.assertFalse(self.send()['success'])
        self.finish.assert_called_once_with(self.connection, 'queue-id', False, 'Informe bloqueado')

    def test_transport_exception_releases_claim_through_existing_retry_policy(self):
        self.cursor.fetchone.return_value = ('exam-id', None)
        error = RuntimeError('Synthetic transport error')
        self.sender.side_effect = error
        with self.assertRaises(RuntimeError):
            self.send()
        self.finish.assert_called_once_with(self.connection, 'queue-id', False, error)
        self.connection.close.assert_called_once()

    def test_cancel_removes_pending_delivery_without_sending_report(self):
        self.cursor.fetchone.side_effect = [('exam-id', {'report': {}}), ('queue-id',)]
        self.assertTrue(self.namespace['cancel_queued_report']('queue-id'))
        self.connection.commit.assert_called_once()
        self.sender.assert_not_called()
        sql, params = self.cursor.execute.call_args.args
        self.assertIn("status = 'cancelled'", sql)
        self.assertIn("status IN ('pending', 'failed', 'paused')", sql)
        self.assertEqual(params, ('queue-id',))
        self.connection.close.assert_called_once()

    def test_cancel_does_not_change_already_claimed_or_completed_delivery(self):
        self.cursor.fetchone.return_value = None
        self.assertFalse(self.namespace['cancel_queued_report']('queue-id'))
        self.sender.assert_not_called()
        self.connection.close.assert_called_once()

    def test_cancel_closes_connection_when_database_fails(self):
        self.cursor.execute.side_effect = RuntimeError('Synthetic database failure')
        with self.assertRaises(RuntimeError):
            self.namespace['cancel_queued_report']('queue-id')
        self.connection.commit.assert_not_called()
        self.cursor.close.assert_called_once()
        self.connection.close.assert_called_once()

    def test_retry_same_passes_original_snapshot_and_latest_does_not(self):
        original = {'report': {'relato': 'Original version'}}
        for version, expected in (('same', original), ('latest', None)):
            with self.subTest(version=version):
                self.sender.reset_mock()
                self.cursor.fetchone.return_value = ('exam-id', original)
                with patch.dict(sys.modules, {'apps.api.clinicaparque': self.module}):
                    self.namespace['send_queued_report_now']('queue-id', version=version)
                self.sender.assert_called_once_with('exam-id', payload_override=expected, queue_id='queue-id')

    def test_invalid_retry_version_never_claims_or_sends(self):
        with self.assertRaises(ValueError):
            self.namespace['send_queued_report_now']('queue-id', version='unknown')
        self.cursor.execute.assert_not_called()
        self.sender.assert_not_called()

    def test_pause_and_resume_preserve_delay_without_transport(self):
        for paused, expected in ((True, "status = 'pending'"), (False, "status = 'paused'")):
            with self.subTest(paused=paused):
                self.cursor.fetchone.return_value = ('queue-id',)
                self.assertTrue(self.namespace['set_queued_report_paused']('queue-id', paused))
                sql, params = self.cursor.execute.call_args.args
                self.assertIn(expected, sql)
                self.assertEqual(params, ('queue-id',))
                if not paused:
                    self.assertIn("GREATEST(scheduled_at - paused_at, INTERVAL '0 seconds')", sql)
                self.sender.assert_not_called()

    def test_pause_resume_reject_stale_state(self):
        self.cursor.fetchone.return_value = None
        for paused in (True, False):
            self.assertFalse(self.namespace['set_queued_report_paused']('queue-id', paused))
        self.sender.assert_not_called()

    def test_worker_labels_each_automatic_attempt_as_timer(self):
        self.namespace['_claim_next'] = Mock(return_value=('queue-id', 'exam-id', {'report': {'relato': 'Original'}}))
        self.namespace['ensure_report_queue_table'] = Mock()
        with patch.dict(sys.modules, {'apps.api.clinicaparque': self.module}):
            self.assertTrue(self.namespace['_process_one']())
        self.sender.assert_called_once_with('exam-id', execution_source='timer', queue_id='queue-id', payload_override={'report': {'relato': 'Original'}})


class LoggedReportRetryTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, root_path=str(ROOT), instance_path='/tmp/nextris-retry-tests', static_folder=None)
        self.cursor = MagicMock()
        self.connection = MagicMock()
        self.connection.cursor.return_value = self.cursor
        self.cursor.__enter__.return_value = self.cursor
        self.original = {'orderId': 'order', 'accession_number': 'accession', 'report': {'relato': 'Original'}}
        self.cursor.fetchone.return_value = ('accession', 'order', json.dumps(self.original))
        self.cursor.fetchall.side_effect = [[('exam-id',)], []]
        self.sender = Mock(return_value={'success': True})
        self.finish = Mock()
        self.module = types.ModuleType('apps.services.clinicaparque_report_queue')
        self.module._finish = self.finish
        self.namespace = dict(request=request, jsonify=jsonify, json=json, uuid=uuid,
                              psycopg2=types.SimpleNamespace(connect=Mock(return_value=self.connection)),
                              get_db_config=lambda: {}, _send_report_to_external=self.sender,
                              _report_send_response=lambda result: (jsonify(result), 200))
        functions('apps/api/clinicaparque.py', {'clinicaparque_resend_logged_report'}, self.namespace)

    def retry(self, version):
        with patch.dict(sys.modules, {'apps.services.clinicaparque_report_queue': self.module}), self.app.test_request_context(method='POST', json={'version': version}):
            return self.namespace['clinicaparque_resend_logged_report']('log-id')

    def test_original_is_loaded_from_selected_log_and_timer_is_consumed_before_send(self):
        _, status = self.retry('same')
        self.assertEqual(status, 200)
        self.assertEqual(self.sender.call_args.args, ('exam-id',))
        self.assertEqual(self.sender.call_args.kwargs['payload_override'], self.original)
        self.connection.commit.assert_called_once()
        self.finish.assert_called_once()
        self.assertTrue(any("status = 'cancelled'" in call.args[0] for call in self.cursor.execute.call_args_list))

    def test_latest_uses_current_report_instead_of_logged_snapshot(self):
        _, status = self.retry('latest')
        self.assertEqual(status, 200)
        self.assertIsNone(self.sender.call_args.kwargs['payload_override'])

    def test_in_flight_delivery_is_not_duplicated(self):
        self.cursor.fetchall.side_effect = [[('exam-id',)], [('queue-id', 'processing')]]
        _, status = self.retry('latest')
        self.assertEqual(status, 409)
        self.sender.assert_not_called()
        self.connection.commit.assert_not_called()

    def test_missing_original_is_not_silently_replaced_with_latest(self):
        self.cursor.fetchone.return_value = ('accession', 'order', '{"exam_id": "exam-id"}')
        _, status = self.retry('same')
        self.assertEqual(status, 409)
        self.sender.assert_not_called()


class ExecutionAuditTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, root_path=str(ROOT), instance_path='/tmp/nextris-executor-tests', static_folder=None)
        self.app.config['JWT_SECRET_KEY'] = 'synthetic-key-for-offline-executor-tests-only'
        JWTManager(self.app)
        self.cursor = MagicMock()
        self.cursor.fetchone.return_value = ('synthetic-operator', 'Synthetic Operator')
        self.connection = MagicMock()
        self.connection.cursor.return_value = self.cursor
        self.namespace = dict(
            has_request_context=has_request_context, request=request, get_jwt=get_jwt, get_jwt_identity=get_jwt_identity,
            psycopg2=types.SimpleNamespace(connect=Mock(return_value=self.connection)), get_db_config=lambda: {'host': 'mock-only'},
            uuid=uuid, datetime=datetime,
        )
        functions('apps/api/clinicaparque.py', {'_resolve_communication_executor', '_log_communication'}, self.namespace)

    def headers(self, claims=None):
        with self.app.app_context():
            token = create_access_token(identity='synthetic-user-id', additional_claims=claims or {})
        return {'Authorization': f'Bearer {token}'}

    def test_queries_and_failed_manual_sends_capture_verified_user_snapshot(self):
        for method, success in (('GET', True), ('POST', False)):
            with self.subTest(method=method), self.app.test_request_context(headers=self.headers()):
                verify_jwt_in_request()
                self.namespace['_log_communication']('/clinicaparque/reports/send', http_method=method, success=success)
                params = self.cursor.execute.call_args.args[1]
                self.assertEqual(params[-4:], ('synthetic-user-id', 'Synthetic Operator', 'synthetic-operator', 'user'))
                self.assertEqual(params[2], method)
                self.assertEqual(params[10], success)
        self.assertEqual(self.connection.commit.call_count, 2)

    def test_timer_never_borrows_signer_or_active_user_identity(self):
        with self.app.test_request_context(headers=self.headers()):
            verify_jwt_in_request()
            executor = self.namespace['_resolve_communication_executor'](self.cursor, 'timer')
        self.assertEqual(executor, (None, None, None, 'timer'))
        self.cursor.execute.assert_not_called()

    def test_impersonated_request_records_actual_initiating_operator(self):
        with self.app.test_request_context(headers=self.headers({'impersonator_id': 'actual-operator'})):
            verify_jwt_in_request()
            executor = self.namespace['_resolve_communication_executor'](self.cursor)
        self.assertEqual(executor[0], 'actual-operator')
        self.assertEqual(self.cursor.execute.call_args.args[1], ('actual-operator',))

    def test_unverified_header_is_not_used_for_attribution(self):
        with self.app.test_request_context(headers=self.headers()):
            executor = self.namespace['_resolve_communication_executor'](self.cursor)
        self.assertEqual(executor, (None, None, None, 'external_api'))
        self.cursor.execute.assert_not_called()

    def test_background_process_is_recorded_without_user(self):
        executor = self.namespace['_resolve_communication_executor'](self.cursor)
        self.assertEqual(executor, (None, None, None, 'system'))


class CommunicationLogTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, root_path=str(ROOT), instance_path='/tmp/nextris-queue-tests', static_folder=None)
        self.cursor = MagicMock()
        self.connection = MagicMock()
        self.connection.cursor.return_value = self.cursor
        self.namespace = {
            'request': request, 'jsonify': jsonify, 'json': json,
            'psycopg2': types.SimpleNamespace(connect=Mock(return_value=self.connection)),
            'get_db_config': lambda: {'host': 'mock-only'},
        }
        functions('apps/api/clinicaparque.py', {
            '_communication_direction', '_serialize_communication_log',
            '_communication_entries_sql', 'clinicaparque_communication_logs', 'clinicaparque_queued_report_preview',
        }, self.namespace)

    def test_preview_resolves_queue_and_only_reads_current_payload(self):
        self.cursor.fetchone.return_value = ('exam-id', 'pending')
        prepare = Mock(return_value={'payload': {'report': {'relato': 'Synthetic content'}}, 'error': None})
        self.namespace['_send_report_to_external'] = prepare
        with self.app.test_request_context():
            response, status = self.namespace['clinicaparque_queued_report_preview']('queue-id')
        self.assertEqual(status, 200)
        self.assertEqual(response.get_json()['data']['payload']['report']['relato'], 'Synthetic content')
        prepare.assert_called_once_with('exam-id', preview_only=True)
        self.assertTrue(self.cursor.execute.call_args.args[0].startswith('SELECT'))
        self.connection.commit.assert_not_called()

    def test_missing_or_sent_queue_has_no_preview(self):
        prepare = Mock()
        self.namespace['_send_report_to_external'] = prepare
        for row, expected in ((None, 404), (('exam-id', 'sent'), 409)):
            self.cursor.fetchone.return_value = row
            with self.app.test_request_context():
                response, status = self.namespace['clinicaparque_queued_report_preview']('queue-id')
            self.assertEqual(status, expected)
            self.assertFalse(response.get_json()['success'])
        prepare.assert_not_called()

    def test_waiting_is_not_reported_as_http_success_and_has_timer_data(self):
        row = ('queue:1', datetime(2026, 10, 21, 15), '/clinicaparque/reports/send', 'POST',
               'synthetic-patient', 'Synthetic Patient', 'synthetic-accession', 'synthetic-order',
               None, None, None, None, None, None, None,
               '1', 'pending', datetime(2026, 10, 21, 15, 15), 0, 899)
        item = self.namespace['_serialize_communication_log'](row)
        self.assertIsNone(item['success'])
        self.assertIsNone(item['response_status'])
        self.assertEqual(item['direction'], 'Enviado')
        self.assertEqual(item['report_queue']['remaining_seconds'], 899)
        self.assertEqual(item['report_queue']['scheduled_at'], '2026-10-21T15:15:00Z')
        expired = self.namespace['_serialize_communication_log']((*row[:-1], -5))
        self.assertEqual(expired['report_queue']['remaining_seconds'], 0)
        self.assertIsNone(item['executed_by_user_id'])

    def test_list_and_detail_expose_same_executor_without_inventing_historical_user(self):
        base = ('log-id', datetime(2026, 10, 21), '/clinicaparque/reports/send', 'POST',
                None, None, None, None, 404, False, 'Synthetic error', None, 5, '{}', '{}')
        row = base + (None,) * 5 + ('user-id', 'Synthetic Operator', 'operator', 'user')
        for include_body in (False, True):
            item = self.namespace['_serialize_communication_log'](row, include_body=include_body)
            self.assertEqual(item['executed_by_name'], 'Synthetic Operator')
            self.assertEqual(item['execution_source'], 'user')
        historical = self.namespace['_serialize_communication_log'](base + (None,) * 9)
        self.assertIsNone(historical['executed_by_user_id'])
        self.assertIsNone(historical['execution_source'])

    def test_filter_and_pagination_apply_to_combined_queue_and_http_history(self):
        self.cursor.fetchone.return_value = (23,)
        self.cursor.fetchall.side_effect = [[], [], []]
        with self.app.test_request_context('/?success=waiting&search=synthetic&page=2&per_page=10'):
            response, status = self.namespace['clinicaparque_communication_logs']()
        self.assertEqual(status, 200)
        data = response.get_json()['data']
        self.assertEqual((data['total'], data['pages'], data['page']), (23, 3, 2))
        queries = self.cursor.execute.call_args_list
        for call in queries[1:3]:
            self.assertIn('UNION ALL', call.args[0])
            self.assertIn("queue_status = 'pending'", call.args[0])
            self.assertEqual(call.args[1][:5], ['%synthetic%'] * 5)
        self.assertEqual(queries[2].args[1][-2:], [10, 10])

    def test_cancelled_deliveries_remain_visible_and_can_be_filtered(self):
        self.cursor.fetchone.return_value = (1,)
        self.cursor.fetchall.side_effect = [[], [], []]
        with self.app.test_request_context('/?success=cancelled'):
            response, status = self.namespace['clinicaparque_communication_logs']()
        self.assertEqual(status, 200)
        self.assertEqual(response.get_json()['data']['total'], 1)
        for call in self.cursor.execute.call_args_list[1:3]:
            self.assertIn("queue_status = 'cancelled'", call.args[0])
            self.assertIn("q.status IN ('pending', 'processing', 'failed', 'cancelled', 'paused')", call.args[0])


if __name__ == '__main__':
    unittest.main(verbosity=2)
