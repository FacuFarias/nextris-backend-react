"""Offline contract checks. Never import run.py, register blueprints or start workers.

Run only this file: venv/bin/python tests/test_infoparque_contract.py
HTTP, PostgreSQL and logging are replaced with mocks; sockets are blocked.
"""

import ast
import copy
import importlib.util
import json
import re
import sys
import types
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import MagicMock, Mock, patch

from flask import Flask, has_request_context, jsonify, request
import requests


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client_module = load_module('infoparque_contract_subject', 'apps/services/infoparque.py')
fields_module = load_module('report_fields_subject', 'apps/services/report_fields.py')
catalogue_module = load_module('cp_catalogue_subject', 'apps/services/cp_other_doctors.py')


def load_functions(path, names, namespace):
    """Load real function bodies without executing route registration/imports."""
    tree = ast.parse((ROOT / path).read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    for node in functions:
        node.decorator_list = []
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


def remote(report_id=456, accession='12345_678', date='2026-10-14'):
    return {'id_informe': report_id, 'accession_number': accession, 'fecha': date,
            'procedimientos': 'Ecografía', 'profesional': 'Profesional externo',
            'textos': {'otro_campo': {'as': 'Campo activo', 'contenido': '<p>Versión externa</p>'}},
            'apendices': [{'fecha': '2026-10-14 11:00:00', 'motivo': 'Actualización', 'texto': 'Texto'}]}


def local(guid='local-1', accession='12345_678', date='13/10/2026 09:00'):
    return {'guid': guid, 'accession_number': accession, 'fecha': date,
            'estudio': 'Versión local', 'con_imagen': 'Sí', 'studyinstanceuid': '1.2.3',
            'hidden_in_portal': 1, 'report_available': True}


def response(data, *, status=200, success=True, action=None):
    body = {'success': success, 'status': status, 'data': data}
    if action:
        body['action'] = action
    return Mock(status_code=status, json=Mock(return_value=body))


class OfflineTest(unittest.TestCase):
    def setUp(self):
        guard = patch('socket.socket.connect', side_effect=AssertionError('Network is forbidden in offline tests'))
        guard.start()
        self.addCleanup(guard.stop)


class ClientTests(OfflineTest):
    def test_get_uses_external_id_bearer_and_exact_path(self):
        transport = Mock(return_value=response([remote()]))
        result = client_module.InfoParqueClient('http://example.invalid/', 'test-token', transport).patient_reports('00123')
        self.assertTrue(result['success'])
        args, kwargs = transport.call_args
        self.assertEqual(args, ('GET', 'http://example.invalid/api/pacsv1/pacientes/123/informes'))
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer test-token')
        self.assertEqual(kwargs['headers']['Accept'], 'application/json')
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(result['data'][0]['textos'], remote()['textos'])
        self.assertEqual(result['data'][0]['apendices'], remote()['apendices'])

    def test_missing_token_never_attempts_http(self):
        transport = Mock()
        result = client_module.InfoParqueClient(token='', transport=transport).patient_reports(123)
        self.assertEqual(result['error_code'], 'INFOPARQUE_NOT_CONFIGURED')
        transport.assert_not_called()

    def test_invalid_patient_id_never_attempts_http(self):
        transport = Mock()
        for value in ('NR0001', 'a-guid', '0', '-1', '1.2', True, '', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                client_module.InfoParqueClient(token='test', transport=transport).patient_reports(value)
        transport.assert_not_called()

    def test_empty_history_is_success(self):
        result = client_module.InfoParqueClient(token='test', transport=Mock(return_value=response([]))).patient_reports(1)
        self.assertTrue(result['success'])
        self.assertEqual(result['data'], [])

    def test_timeout_is_unavailable(self):
        result = client_module.InfoParqueClient(token='test', transport=Mock(side_effect=requests.Timeout)).patient_reports(1)
        self.assertFalse(result['success'])
        self.assertEqual(result['external_status'], 0)

    def test_business_errors_preserve_status_code_and_message(self):
        for status, code in ((400, 'INVALID_PATIENT_ID'), (401, 'UNAUTHORIZED'), (404, 'PATIENT_NOT_FOUND'),
                             (409, 'REPORT_STATUS_INVALID'), (422, 'VALIDATION_ERROR'), (500, 'INTERNAL_ERROR')):
            body = {'success': False, 'status': status, 'error': {'code': code, 'message': 'Explicación'}}
            with self.subTest(status=status):
                result = client_module.InfoParqueClient(token='test', transport=Mock(return_value=Mock(
                    status_code=status, json=Mock(return_value=body)))).patient_reports(1)
                self.assertFalse(result['success'])
                self.assertEqual((result['external_status'], result['error_code'], result['error']), (status, code, 'Explicación'))

    def test_invalid_responses_are_not_empty_histories(self):
        for body in ([], {'success': True, 'status': 200, 'data': {}},
                     {'success': True, 'status': 200, 'data': [dict(remote(), textos={'bad': None})]},
                     {'success': True, 'status': 200, 'data': [dict(remote(), apendices=[None])]}):
            with self.subTest(body=body):
                result = client_module.InfoParqueClient(token='test', transport=Mock(return_value=Mock(
                    status_code=200, json=Mock(return_value=body)))).patient_reports(1)
                self.assertFalse(result['success'])
        result = client_module.InfoParqueClient(token='test', transport=Mock(return_value=Mock(
            status_code=200, text='<html>Error</html>', json=Mock(side_effect=ValueError)))).patient_reports(1)
        self.assertEqual(result['error_code'], 'INFOPARQUE_INVALID_RESPONSE')
        self.assertEqual(result['response_body'], {'raw_response': '<html>Error</html>'})

    def test_http_200_does_not_hide_business_rejection(self):
        body = {'success': False, 'status': 409, 'error': {'code': 'USER_INVALID', 'message': 'Profesional rechazado'}}
        transport = Mock(return_value=Mock(status_code=200, json=Mock(return_value=body)))
        result = client_module.InfoParqueClient(token='test', transport=transport).send_report({'accession_number': 'a'})
        self.assertFalse(result['success'])
        self.assertEqual(result['error_code'], 'USER_INVALID')
        self.assertEqual(result['response_body'], body)

    def test_send_requires_completed_confirmation_for_same_accession(self):
        payload = {'accession_number': '12345_678'}
        for action, accession, success in (('completed', '12345_678', True),
                                           (None, '12345_678', False), ('completed', 'other', False)):
            transport = Mock(return_value=response({'accession_number': accession}, action=action))
            with self.subTest(action=action, accession=accession):
                result = client_module.InfoParqueClient('http://example.invalid', 'test', transport).send_report(payload)
                self.assertEqual(result['success'], success)
                self.assertEqual(transport.call_args.args[:2], ('POST', 'http://example.invalid/api/pacsv1/informes'))
                self.assertEqual(transport.call_args.kwargs['json'], payload)
                self.assertEqual(transport.call_args.kwargs['headers']['Content-Type'], 'application/json')


class PayloadTests(OfflineTest):
    fields = {'study_reason': '<p>Motivo</p>', 'content': '<p>Relato</p>', 'conclusion': 'Conclusión'}

    def test_signing_removes_single_double_and_encoded_brackets(self):
        fields = {
            'study_reason': '<p>Motivo: [[Dolor]]</p>',
            'content': '<p>[Hallazgo] y [[otro]]\n&#91;Control&#93; &lbrack;normal&rbrack;</p>',
            'conclusion': '<strong>&#x5B;Sin lesiones&#x5D;</strong>',
        }
        original = copy.deepcopy(fields)
        cleaned = fields_module.remove_indicative_brackets(fields)
        self.assertEqual(cleaned, {
            'study_reason': '<p>Motivo: Dolor</p>',
            'content': '<p>Hallazgo y otro\nControl normal</p>',
            'conclusion': '<strong>Sin lesiones</strong>',
        })
        self.assertEqual(fields, original)

    def test_signing_validates_content_after_removing_empty_placeholders(self):
        cleaned = fields_module.remove_indicative_brackets(dict(self.fields, content='<p>[[ ]]</p>'))
        self.assertFalse(fields_module.fields_are_complete(cleaned))
        fields = dict(self.fields, content='<span data-label="[campo]">[Texto &amp; valor]</span>')
        self.assertEqual(fields_module.remove_indicative_brackets(fields)['content'],
                         '<span data-label="[campo]">Texto &amp; valor</span>')

    def test_exact_contract_and_medical_integration_id(self):
        result = client_module.build_report_payload('12345', '12345_678', '987', '2301', self.fields, 'DERECHA')
        self.assertEqual(result, {'orderId': '12345', 'accession_number': '12345_678', 'rad_id': 987,
                                 'procedure_code': 2301, 'lateralidad': 'D',
                                 'report': {'motivo': 'Motivo', 'relato': 'Relato', 'conclusion': 'Conclusión'}})

    def test_outbound_report_is_plain_text_without_mutating_saved_fields(self):
        fields = {
            'study_reason': '<p>Dolor &amp; tos&nbsp;crónica</p><p>Control</p>',
            'content': '<div><strong>Hallazgos:</strong><br>Sin lesiones<br/>Nueva línea</div><ul><li>Uno</li><li>Dos</li></ul>',
            'conclusion': '<!-- editor --><p>Normal: 2 &lt; 3 y 5 &gt; 4.</p><script>alert(1)</script><style>p {color:red}</style>',
        }
        original = copy.deepcopy(fields)
        payload = client_module.build_report_payload('o', 'a', '987', 1, fields)
        self.assertEqual(payload['report'], {
            'motivo': 'Dolor & tos crónica\nControl',
            'relato': 'Sin lesiones\nNueva línea\nUno\nDos',
            'conclusion': 'Normal: 2 < 3 y 5 > 4.',
        })
        self.assertEqual(fields, original)

    def test_outbound_section_titles_are_removed_and_saved_fields_preserved(self):
        for title in ('Impresiones', 'IMPREISONES'):
            fields = {
                'study_reason': '<p><strong>Motivo del estudio: </strong>Dolor</p>',
                'content': '<h2>HALLAZGOS</h2><p>Hallazgos compatibles con edema.</p>',
                'conclusion': f'<p><strong>{title}:</strong></p><p>Sin lesiones.</p>',
            }
            original = copy.deepcopy(fields)
            payload = client_module.build_report_payload('o', 'a', '987', 1, fields)
            self.assertEqual(payload['report'], {
                'motivo': 'Dolor', 'relato': 'Hallazgos compatibles con edema.',
                'conclusion': 'Sin lesiones.',
            })
            self.assertEqual(fields, original)

    def test_section_title_without_body_is_rejected(self):
        for field, title in (('study_reason', 'Motivo del estudio:'),
                             ('content', 'Hallazgos'), ('conclusion', 'Impresiones:')):
            with self.subTest(field=field), self.assertRaises(ValueError):
                client_module.build_report_payload('o', 'a', '987', 1, dict(self.fields, **{field: title}))

    def test_plain_text_preserves_clinical_comparisons_and_normalizes_whitespace(self):
        text = 'Medida < 5 mm\r\nControl\rSin\t cambios\u200b'
        payload = client_module.build_report_payload('o', 'a', '987', 1, dict(self.fields, content=text))
        self.assertEqual(payload['report']['relato'], 'Medida < 5 mm\nControl\nSin cambios')

    def test_historical_signed_reports_export_without_brackets(self):
        for text in ('<p>[[Sin lesiones]] [Control]</p>',
                     '<p>&#91;Sin lesiones&#93; &#x5b;Control&#x5d;</p>'):
            with self.subTest(text=text):
                fields = dict.fromkeys(self.fields, text)
                payload = client_module.build_report_payload('o', 'a', '987', 1, fields)
                self.assertEqual(set(payload['report'].values()), {'Sin lesiones Control'})
        with self.assertRaises(ValueError):
            client_module.build_report_payload('o', 'a', '987', 1, dict(self.fields, content='[[ ]]'))

    def test_paragraph_endings_preserve_empty_paragraph_spacing_in_json(self):
        for html, expected in (
            ('<p>Primero</p><p>Segundo</p>', 'Primero\nSegundo'),
            ('<p>Primero</p><p></p><p>Segundo</p>', 'Primero\n\nSegundo'),
            ('<p>Primero</p><p><br></p><p>Segundo</p>', 'Primero\n\n\nSegundo'),
        ):
            with self.subTest(html=html):
                payload = client_module.build_report_payload('o', 'a', '987', 1, dict(self.fields, content=html))
                self.assertEqual(payload['report']['relato'], expected)
                self.assertEqual(json.loads(json.dumps(payload))['report']['relato'], expected)

    def test_rad_id_requires_positive_numeric_integration_id(self):
        for value in (None, '', ' ', 'dr.perez', '0', '-1', '1.5', True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Rad ID Clínica Parque'):
                client_module.build_report_payload('o', 'a', value, 1, self.fields)
        payload = client_module.build_report_payload('o', 'a', ' 00987 ', 1, self.fields)
        self.assertEqual(payload['rad_id'], 987)
        self.assertIsInstance(payload['rad_id'], int)

    def test_optional_fields_and_laterality(self):
        for value, expected in ((None, None), ('', None), ('IZQUIERDA', 'I'), ('BILATERAL', 'B'), ('D', 'D')):
            result = client_module.build_report_payload('o', 'a', '987', 1, self.fields, value)
            self.assertEqual(result.get('lateralidad'), expected)
            self.assertNotIn('rad_id2', result)
            self.assertNotIn('diagnostico', result['report'])

    def test_no_fabricated_required_values(self):
        for field in self.fields:
            for empty in (' ', '<p><br></p>', '&nbsp;', '<script>oculto</script>', '<!-- comentario -->', None):
                with self.subTest(field=field, empty=empty), self.assertRaises(ValueError):
                    client_module.build_report_payload('o', 'a', '987', 1, dict(self.fields, **{field: empty}))
        for code in ('CT-TORAX', '0', '-1'):
            with self.assertRaises(ValueError):
                client_module.build_report_payload('o', 'a', '987', code, self.fields)
        with self.assertRaises(ValueError):
            client_module.build_report_payload('', 'a', '987', 1, self.fields)

    def test_legacy_report_is_consolidated_without_losing_sections(self):
        fields = fields_module.canonical_fields_from_row(None, None, None, legacy_technique='Técnica',
                   legacy_findings='Sin lesiones visibles.', legacy_impressions='Estudio normal.', legacy_conclusion='Conclusión', reason_fallback='Motivo')
        payload = client_module.build_report_payload('o', 'a', '987', 1, fields)
        for text in ('Técnica', 'Sin lesiones visibles.', 'Estudio normal.'):
            self.assertIn(text, payload['report']['relato'])


class HistoryTests(OfflineTest):
    def test_external_precedence_retains_local_reference_without_mutation(self):
        original = [local()]
        snapshot = copy.deepcopy(original)
        combined = client_module.combine_history(original, [remote()])
        self.assertEqual(len(combined), 1)
        self.assertEqual(combined[0]['source'], 'infoparque')
        self.assertEqual(combined[0]['local_exam_id'], 'local-1')
        self.assertEqual(combined[0]['studyinstanceuid'], '1.2.3')
        self.assertEqual(combined[0]['external_report'], remote())
        self.assertEqual(original, snapshot)

    def test_union_sorted_and_external_only_has_no_fake_local_actions(self):
        combined = client_module.combine_history([local('latest', 'different', '16/10/2026 10:00')], [remote()])
        self.assertEqual([item['source'] for item in combined], ['nextris', 'infoparque'])
        external = combined[1]
        self.assertIsNone(external['guid'])
        self.assertIsNone(external['local_exam_id'])
        self.assertIsNone(external['studyinstanceuid'])
        self.assertEqual(external['con_imagen'], 'No')

    def test_empty_accessions_do_not_match_and_ids_are_distinct(self):
        combined = client_module.combine_history([local(accession='')], [remote(accession=''), remote(789, '')])
        self.assertEqual(len(combined), 3)
        self.assertEqual(len({item['id'] for item in combined}), 3)


class RouteLogicTests(OfflineTest):
    def test_report_send_preserves_business_conflicts_instead_of_bad_gateway(self):
        load_functions('apps/api/clinicaparque.py', {'_report_send_response'}, self.namespace)
        for external, expected in ((400, 400), (404, 404), (409, 409), (422, 422), (0, 502), (500, 502), (401, 502)):
            with self.subTest(external=external), self.app.app_context():
                result = client_module.InfoParqueClient._failure(
                    external, 'REPORT_STATUS_INVALID', 'El informe no puede recibir actualizaciones')
                body, status = self.namespace['_report_send_response'](result)
                self.assertEqual(status, expected)
                self.assertEqual(body.get_json()['external_status'], external)
                self.assertEqual(body.get_json()['error'], result['error'])

    def test_saving_signed_reports_cannot_restore_brackets(self):
        self.namespace.update(
            get_db_config=lambda: {'host': 'mock-only'},
            request=request, ensure_workflow_schema=Mock(),
            normalize_report_payload=fields_module.normalize_report_payload,
            remove_indicative_brackets=fields_module.remove_indicative_brackets,
        )
        load_functions('apps/api/reports.py', {'save_report'}, self.namespace)
        for signed in (0, 1):
            with self.subTest(signed=signed):
                self.cursor.fetchone.return_value = ('pending', signed)
                fields = {'study_reason': '[Motivo]', 'content': '[[Contenido]]', 'conclusion': '[Conclusión]'}
                with self.app.test_request_context(method='PUT', json=fields):
                    body, status = self.namespace['save_report']('local-1')
                self.assertEqual(status, 200, body.get_json())
                saved = self.cursor.execute.call_args.args[1][:3]
                self.assertEqual(saved, ('Motivo', 'Contenido', 'Conclusión') if signed else tuple(fields.values()))

    def test_signature_persists_clean_text_before_queueing(self):
        self.namespace.update(
            get_db_config=lambda: {'host': 'mock-only'},
            request=request, ensure_workflow_schema=Mock(), get_jwt_identity=lambda: 'doctor',
            canonical_fields_from_row=fields_module.canonical_fields_from_row,
            fields_are_complete=fields_module.fields_are_complete,
            remove_indicative_brackets=fields_module.remove_indicative_brackets,
        )
        self.cursor.fetchone.side_effect = [
            ('acc', 'patient', 'Name', 'Surname', 'patient-guid', 0, 'pending'),
            ('report-guid',),
            ('[Motivo]', '<p>[[Contenido]]</p>', '[Conclusión]', None, None, None, None, None, None),
        ]
        queue = types.ModuleType('apps.services.clinicaparque_report_queue')
        queue.enqueue_report_send = Mock(return_value={'delay_minutes': 15, 'scheduled_at': '2026-10-20T20:00:00'})
        load_functions('apps/api/reports.py', {'sign_report'}, self.namespace)
        with patch.dict(sys.modules, {'apps.services.clinicaparque_report_queue': queue,
                                     'apps.home.routes': types.ModuleType('apps.home.routes')}), self.app.test_request_context(method='POST', json={}):
            result = self.namespace['sign_report']('local-1')
        body = result[0] if isinstance(result, tuple) else result
        self.assertTrue(body.get_json()['success'], body.get_json())
        writes = [call for call in self.cursor.execute.call_args_list if 'UPDATE nextris.tbreport' in call.args[0]]
        self.assertEqual(writes[0].args[1], ('doctor', 'Motivo', '<p>Contenido</p>', 'Conclusión', 'local-1'))
        queue.enqueue_report_send.assert_called_once()

    def setUp(self):
        super().setUp()
        self.app = Flask(__name__, root_path=str(ROOT), instance_path='/tmp/nextris-infoparque-tests',
                         static_folder=None)  # No NextRIS app factory or workers.
        self.cursor = MagicMock()
        self.connection = MagicMock()
        self.connection.cursor.return_value = self.cursor
        self.cursor.__enter__.return_value = self.cursor
        self.pg = types.SimpleNamespace(connect=Mock(return_value=self.connection))
        self.log = Mock()
        self.namespace = {'jsonify': jsonify, 'json': json, 'psycopg2': self.pg,
                          'get_db_config': lambda: {}, 'datetime': datetime}

    def history(self, patient, result=None):
        self.cursor.fetchone.return_value = patient
        self.cursor.fetchall.return_value = [('local-1', 'Eco', datetime(2026, 10, 13), '12345_678', 1,
                                               'Autor', 1, 'US', 'Solicitante', True, 'Sede', 0, '1.2.3')]
        factory = Mock()
        if result is not None:
            factory.return_value.patient_reports.return_value = result
        module = types.ModuleType('apps.services.infoparque')
        module.InfoParqueClient = factory
        module.combine_history = client_module.combine_history
        module.positive_integer = client_module.positive_integer
        logs = types.ModuleType('apps.api.clinicaparque')
        logs._log_communication = self.log
        load_functions('apps/api/patients.py', {'_read_patient_history', 'get_patient_combined_history'}, self.namespace)
        with patch.dict(sys.modules, {'apps.services.infoparque': module, 'apps.api.clinicaparque': logs}), self.app.test_request_context():
            body, status = self.namespace['get_patient_combined_history']('patient-guid')
        return body.get_json(), status, factory

    def test_history_uses_patientid_and_only_selects(self):
        result = {'success': True, 'data': [remote()], 'error_code': None, 'error': None,
                  'external_status': 200, 'response_body': {'success': True}}
        body, status, factory = self.history(('123', 'F'), result)
        self.assertEqual(status, 200)
        factory.return_value.patient_reports.assert_called_once_with(123)
        self.assertEqual(body['data'][0]['source'], 'infoparque')
        self.assertEqual(body['infoparque']['status'], 'ok')
        self.assertTrue(all(call.args[0].strip().startswith('SELECT') for call in self.cursor.execute.call_args_list))
        self.connection.commit.assert_not_called()
        self.log.assert_called_once()
        self.assertEqual(self.log.call_args.kwargs['http_method'], 'GET')

    def test_ineligible_and_missing_patients_do_not_call_infoparque(self):
        for patient in (('123', 'T'), ('123', 'N'), ('NR1', 'F'), ('0', 'F'), ('123', None), None):
            with self.subTest(patient=patient):
                body, status, factory = self.history(patient)
                factory.assert_not_called()
                self.assertEqual(status, 404 if patient is None else 200)
                if patient:
                    self.assertEqual(body['infoparque']['status'], 'not_applicable')

    def test_remote_failure_returns_local_with_explicit_status(self):
        result = client_module.InfoParqueClient._failure(401, 'UNAUTHORIZED', 'Credencial rechazada')
        body, status, _ = self.history(('123', 'F'), result)
        self.assertEqual(status, 200)
        self.assertEqual(body['data'][0]['source'], 'nextris')
        self.assertEqual(body['infoparque']['status'], 'unavailable')

    def test_sender_uses_mock_db_and_client_without_creating_share_links(self):
        self.cursor.fetchone.return_value = ('12345_678', '123', 'Paciente', '12345', '2301', 'DERECHA',
              '987', '[Motivo]', '<p>[[Contenido]]</p>', '[Conclusión]', None, None, None, None, 'Razón', None, 1, 'pending')
        factory = Mock()
        factory.return_value.send_report.return_value = {'success': True, 'external_status': 200, 'error': None, 'response_body': {}}
        self.namespace.update(InfoParqueClient=factory, build_report_payload=client_module.build_report_payload,
                              canonical_fields_from_row=fields_module.canonical_fields_from_row, _log_communication=self.log)
        load_functions('apps/api/clinicaparque.py', {'_send_report_to_external'}, self.namespace)
        result = self.namespace['_send_report_to_external']('local-1')
        self.assertTrue(result['success'])
        payload = factory.return_value.send_report.call_args.args[0]
        self.assertEqual(payload['rad_id'], 987)
        self.assertEqual(payload['report'], {'motivo': 'Motivo', 'relato': 'Contenido', 'conclusion': 'Conclusión'})
        sql = self.cursor.execute.call_args.args[0]
        self.assertIn('md.integration_id_1', sql)
        self.assertIn('md.user_id = u.guid', sql)
        self.assertNotIn('u.username', sql)
        self.assertEqual(payload['procedure_code'], 2301)
        self.assertNotIn('viewer_link', payload)
        self.connection.close.assert_called_once()
        self.connection.commit.assert_not_called()
        self.assertEqual(json.loads(self.log.call_args.kwargs['request_body']), payload)

    def test_original_replay_keeps_payload_while_latest_reads_current_fields(self):
        self.test_sender_uses_mock_db_and_client_without_creating_share_links()
        factory = self.namespace['InfoParqueClient']
        original = copy.deepcopy(factory.return_value.send_report.call_args.args[0])
        current = list(self.cursor.fetchone.return_value)
        current[8] = 'Contenido actualizado'
        self.cursor.fetchone.return_value = current
        self.connection.commit.reset_mock()
        result = self.namespace['_send_report_to_external']('local-1', payload_override=original, queue_id='queue-id')
        self.assertTrue(result['success'])
        self.assertEqual(factory.return_value.send_report.call_args.args[0], original)
        snapshot_sql, snapshot_params = self.cursor.execute.call_args.args
        self.assertIn('report_payload =', snapshot_sql)
        self.assertEqual(json.loads(snapshot_params[0]), original)
        self.connection.commit.assert_called_once()
        self.assertEqual(json.loads(self.log.call_args.kwargs['request_body']), original)
        self.namespace['_send_report_to_external']('local-1')
        self.assertEqual(factory.return_value.send_report.call_args.args[0]['report']['relato'], 'Contenido actualizado')

    def test_original_replay_still_rejects_wrong_order_and_unsigned_or_blocked_study(self):
        self.test_sender_uses_mock_db_and_client_without_creating_share_links()
        factory = self.namespace['InfoParqueClient']
        original = copy.deepcopy(factory.return_value.send_report.call_args.args[0])
        good = list(self.cursor.fetchone.return_value)
        for position, value in ((3, 'different-order'), (16, 0), (17, 'cancelled'), (17, 'already_read')):
            with self.subTest(position=position):
                current = good.copy()
                current[position] = value
                self.cursor.fetchone.return_value = current
                factory.reset_mock()
                result = self.namespace['_send_report_to_external']('local-1', payload_override=original)
                self.assertFalse(result['success'])
                factory.return_value.send_report.assert_not_called()

    def test_logger_works_outside_request_context(self):
        self.namespace.update(uuid=uuid, request=request, has_request_context=has_request_context)
        self.namespace['get_db_config'] = lambda: {'host': 'mock-only'}
        load_functions('apps/api/clinicaparque.py', {'_log_communication', '_resolve_communication_executor'}, self.namespace)
        self.namespace['_log_communication']('/clinicaparque/reports/send', request_body='{}', success=True)
        self.connection.commit.assert_called_once()
        self.assertIsNone(self.cursor.execute.call_args.args[1][12])
        self.assertEqual(self.cursor.execute.call_args.args[1][-1], 'system')

    def test_invalid_or_unsigned_report_never_reaches_transport(self):
        good = ['12345_678', '123', 'Paciente', '12345', '2301', None, '987',
                'Motivo', 'Contenido', 'Conclusión', None, None, None, None, None, None, 1, 'pending']
        for position, value in ((3, None), (4, 'CT-TORAX'), (6, None), (6, 'dr.perez'), (6, '0'), (6, '-1'), (8, '<p><br></p>'),
                                (16, 0), (17, 'cancelled'), (17, 'already_read')):
            with self.subTest(position=position, value=value):
                row = good.copy()
                row[position] = value
                self.cursor.fetchone.return_value = row
                factory = Mock()
                self.namespace.update(InfoParqueClient=factory, build_report_payload=client_module.build_report_payload,
                                      canonical_fields_from_row=fields_module.canonical_fields_from_row, _log_communication=self.log)
                load_functions('apps/api/clinicaparque.py', {'_send_report_to_external'}, self.namespace)
                result = self.namespace['_send_report_to_external']('local-1')
                self.assertFalse(result['success'])
                factory.assert_not_called()

    def test_preview_matches_delivery_payload_without_transport_log_or_mutation(self):
        self.cursor.fetchone.return_value = ('a', '123', 'Paciente', 'o', '1', None, '987',
                '[Motivo]', '<p>[[Contenido]]</p>', '[Conclusión]', None, None, None, None, None, None, 1, 'pending')
        factory = Mock()
        factory.return_value.send_report.return_value = {'success': True, 'external_status': 200, 'error': None, 'response_body': {}}
        self.namespace.update(InfoParqueClient=factory, build_report_payload=client_module.build_report_payload,
                              canonical_fields_from_row=fields_module.canonical_fields_from_row, _log_communication=self.log)
        load_functions('apps/api/clinicaparque.py', {'_send_report_to_external'}, self.namespace)
        preview = self.namespace['_send_report_to_external']('local-1', preview_only=True)
        self.assertTrue(preview['success'])
        factory.assert_not_called()
        self.log.assert_not_called()
        self.connection.commit.assert_not_called()
        self.assertTrue(all(call.args[0].strip().startswith('SELECT') for call in self.cursor.execute.call_args_list))
        self.connection.close.assert_called_once()
        self.assertEqual(preview['payload']['report'], {'motivo': 'Motivo', 'relato': 'Contenido', 'conclusion': 'Conclusión'})
        self.namespace['_send_report_to_external']('local-1', execution_source='timer')
        factory.return_value.send_report.assert_called_once_with(preview['payload'])
        self.assertEqual(self.log.call_args.kwargs['execution_source'], 'timer')

    def test_invalid_preview_explains_validation_without_sending_or_logging(self):
        self.cursor.fetchone.return_value = ('a', '123', 'Paciente', 'o', '1', None, None,
                'Motivo', 'Contenido', 'Conclusión', None, None, None, None, None, None, 1, 'pending')
        factory = Mock()
        self.namespace.update(InfoParqueClient=factory, build_report_payload=client_module.build_report_payload,
                              canonical_fields_from_row=fields_module.canonical_fields_from_row, _log_communication=self.log)
        load_functions('apps/api/clinicaparque.py', {'_send_report_to_external'}, self.namespace)
        preview = self.namespace['_send_report_to_external']('local-1', preview_only=True)
        self.assertFalse(preview['success'])
        self.assertIsNone(preview['payload'])
        self.assertIn('Rad ID Clínica Parque', preview['error'])
        factory.assert_not_called()
        self.log.assert_not_called()
        self.connection.commit.assert_not_called()
        self.connection.close.assert_called_once()

    def test_sender_preserves_caller_transaction(self):
        self.cursor.fetchone.return_value = ('a', '123', 'Paciente', 'o', '1', None, '987',
                'Motivo', 'Contenido', 'Conclusión', None, None, None, None, None, None, 1, 'pending')
        factory = Mock()
        factory.return_value.send_report.return_value = {'success': True, 'external_status': 200, 'error': None, 'response_body': {}}
        self.namespace.update(InfoParqueClient=factory, build_report_payload=client_module.build_report_payload,
                              canonical_fields_from_row=fields_module.canonical_fields_from_row, _log_communication=self.log)
        load_functions('apps/api/clinicaparque.py', {'_send_report_to_external'}, self.namespace)
        result = self.namespace['_send_report_to_external']('local-1', connection=self.connection)
        self.assertTrue(result['success'])
        self.connection.commit.assert_not_called()
        self.connection.rollback.assert_not_called()
        self.connection.close.assert_not_called()


class MedicalDataTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__, root_path=str(ROOT), instance_path='/tmp/nextris-infoparque-tests',
                         static_folder=None)
        self.cursor = MagicMock()
        self.connection = MagicMock()
        self.connection.cursor.return_value = self.cursor
        self.pg = types.SimpleNamespace(connect=Mock(return_value=self.connection))
        self.namespace = {
            'request': request, 'jsonify': jsonify, 're': re, 'psycopg2': self.pg,
            'get_db_config': lambda: {'host': 'mock-only'}, 'ensure_user_medical_table': Mock(),
            'check_rad_id_available': catalogue_module.check_rad_id_available,
        }
        load_functions('apps/api/config.py', {'get_user_medical_data', 'save_user_medical_data'}, self.namespace)

    def save(self, fields, exists=True):
        self.cursor.fetchone.side_effect = [(1,), None]  # User exists; Rad ID is unassigned.
        data = {'aclaracion_firma': 'Dr. Ejemplo', 'matricula_nacional': 'MN123', **fields}
        with self.app.test_request_context(method='POST', data=data):
            body, status = self.namespace['save_user_medical_data']('doctor-guid')
        return body.get_json(), status

    def test_read_returns_saved_id_or_empty_for_unconfigured_doctors(self):
        for row, expected in ((('Dr. Ejemplo', 'MN123', None, False, '987', None), '987'),
                              (('Dr. Ejemplo', 'MN123', None, False, None, None), ''), (None, '')):
            with self.subTest(row=row):
                self.cursor.fetchone.return_value = row
                with self.app.test_request_context():
                    body, status = self.namespace['get_user_medical_data']('doctor-guid')
                self.assertEqual(status, 200)
                self.assertEqual(body.get_json()['data']['integration_id_1'], expected)

    def test_save_sets_id_for_new_and_existing_medical_profiles(self):
        for exists in (False, True):
            with self.subTest(exists=exists):
                self.cursor.reset_mock()
                body, status = self.save({'integration_id_1': ' 00987 '}, exists=exists)
                self.assertEqual(status, 200, body)
                self.assertEqual(self.cursor.execute.call_args.args[1], ('987', 'doctor-guid'))
                self.connection.commit.assert_called()

    def test_empty_id_clears_mapping_and_omitted_id_preserves_it(self):
        body, status = self.save({'integration_id_1': ''})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.cursor.execute.call_args.args[1], (None, 'doctor-guid'))
        self.cursor.reset_mock()
        body, status = self.save({})
        self.assertEqual(status, 200, body)
        self.assertTrue(all('integration_id_1' not in call.args[0]
                            for call in self.cursor.execute.call_args_list))

    def test_invalid_id_is_rejected_before_connecting_to_database(self):
        for value in ('dr.perez', '0', '-5', '1.5', '1e2', '9' * 101):
            with self.subTest(value=value):
                body, status = self.save({'integration_id_1': value})
                self.assertEqual(status, 400, body)
                self.pg.connect.assert_not_called()

    def test_inbound_physician_lookup_prioritizes_integration_id(self):
        self.cursor.fetchone.return_value = ('doctor-guid',)
        load_functions('apps/api/clinicaparque.py', {'_resolve_external_physician'}, self.namespace)
        result = self.namespace['_resolve_external_physician'](self.cursor, 987)
        self.assertEqual(result, 'doctor-guid')
        sql, values = self.cursor.execute.call_args.args
        self.assertIn('md.integration_id_1 = %s', sql)
        self.assertIn('ORDER BY (md.integration_id_1 = %s) DESC NULLS LAST', sql)
        self.assertEqual(values, ('987',) * 4)

    def test_inbound_report_assigns_author_resolved_by_integration_id(self):
        self.cursor.fetchone.side_effect = [('doctor-guid',), ('report-guid', 'Motivo', 'Texto', 'Conclusión')]
        self.namespace.update(
            Any=Any, Mapping=Mapping, normalize_report_payload=fields_module.normalize_report_payload,
            has_value=fields_module.has_value,
        )
        load_functions('apps/services/clinicaparque_workflow.py', {'_upsert_optional_report'}, self.namespace)
        self.namespace['_upsert_optional_report'](self.cursor, 'exam-guid', {'content': 'Nuevo texto'}, rad_id=987)
        lookup = self.cursor.execute.call_args_list[0]
        self.assertIn('md.integration_id_1 = %s', lookup.args[0])
        self.assertEqual(lookup.args[1], ('987',) * 4)
        update = self.cursor.execute.call_args
        self.assertIn('iduser = %s', update.args[0])
        self.assertIn('doctor-guid', update.args[1])


if __name__ == '__main__':
    unittest.main(verbosity=2)
