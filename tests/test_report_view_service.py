"""Offline tests for report resolution. No app startup or network access."""
import ast
from datetime import datetime
import importlib.util
from html import escape
from flask import Flask, jsonify, request
import os
import html
import re
import unicodedata
import smtplib
from email import message_from_string
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


external = load('external_subject', 'apps/services/infoparque.py')
namespace = dict(psycopg2=Mock(), InfoParqueClient=Mock(), positive_integer=external.positive_integer,
                 _report_plain_text=external._report_plain_text,
                 _ReportTextParser=external._ReportTextParser, escape=escape, datetime=datetime,
                 re=re, unicodedata=unicodedata)
tree = ast.parse((ROOT / 'apps/services/report_view_service.py').read_text())
exec(compile(ast.Module(body=[node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))],
                        type_ignores=[]), 'report_view_service.py', 'exec'), namespace)
resolve = namespace['resolve_report_view']
Unavailable = namespace['ReportViewUnavailable']


def report(accession='123_45', report_id=1, text='<p>Informe externo</p>'):
    return dict(id_informe=report_id, accession_number=accession,
                textos={'informe': {'as': 'Informe', 'contenido': text}},
                apendices=[{'texto': 'Addenda'}])


class ReportViewTests(unittest.TestCase):
    def setUp(self):
        self.guard = patch('socket.socket.connect', side_effect=AssertionError('Network forbidden'))
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.config = types.ModuleType('apps.home.services.config_service')
        self.config.ConfigService = Mock()
        self.config.ConfigService.get_db_config.return_value = {}
        self.modules = patch.dict(sys.modules, {'apps.home.services.config_service': self.config})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.db = Mock()
        self.cursor = Mock()
        self.db.cursor.return_value.__enter__ = Mock(return_value=self.cursor)
        self.db.cursor.return_value.__exit__ = Mock(return_value=False)
        namespace['psycopg2'].connect.return_value = self.db
        self.row = [1, 'already_read', '123', '123_45', None, None, None]
        self.client = Mock()
        self.client.patient_reports.return_value = dict(success=True, data=[report()])

    def run_resolve(self):
        self.cursor.fetchone.return_value = self.row
        return resolve('exam-id', client=self.client)

    def test_empty_saved_local_report_fetches_exact_remote_report(self):
        result = self.run_resolve()
        self.assertEqual(result, {'source': 'infoparque', 'report': report()})
        self.client.patient_reports.assert_called_once_with(123)
        self.db.close.assert_called_once()
        self.assertEqual(self.cursor.execute.call_count, 1)
        self.assertNotIn('UPDATE', self.cursor.execute.call_args[0][0])

    def test_signed_nextris_report_always_fetches_external(self):
        self.row[1] = 'pending'
        result = self.run_resolve()
        self.assertEqual(result, {'source': 'infoparque', 'report': report()})
        self.client.patient_reports.assert_called_once_with(123)
        # Viewing never reads or renders the local report, regardless of its contents.
        sql = self.cursor.execute.call_args[0][0]
        self.assertNotIn('tbreport', sql)
        self.assertNotIn('patient_type', sql)
        self.assertNotIn('workflow_state_source', sql)

    def test_already_read_without_isreported_can_fetch_remote(self):
        self.row[0] = 0
        self.assertEqual(self.run_resolve()['source'], 'infoparque')

    def test_ready_and_cancelled_never_fetch_remote(self):
        for state in ('pending', 'cancelled'):
            self.row[0:2] = [0, state]
            with self.assertRaises(Unavailable):
                self.run_resolve()
        self.client.patient_reports.assert_not_called()

    def test_invalid_identity_never_queries_remote(self):
        for index, value in ((2, 'NR123'), (2, '0')):
            original_row = self.row.copy()
            self.row[index] = value
            with self.assertRaises(Unavailable):
                self.run_resolve()
            self.row = original_row
        self.client.patient_reports.assert_not_called()

    def test_missing_or_changed_accession_offers_choices_without_guessing(self):
        remote = report('legacy-accession', report_id='0007')
        remote.update(fecha='2026-10-09', modalidad='CR', procedimientos='Colangiografía digital', profesional='Profesional')
        self.row[4:7] = ['XA', '20261009', 'COLANGIO']
        self.client.patient_reports.return_value['data'] = [remote]
        for accession in [None, '', 'different-accession']:
            self.row[3] = accession
            with self.assertRaises(Unavailable) as error:
                self.run_resolve()
            self.assertEqual(error.exception.code, 'EXTERNAL_REPORT_UNMATCHED')
            self.assertEqual(len(error.exception.alternatives), 1)
            choice = error.exception.alternatives[0]
            self.assertEqual(choice['id_informe'], '0007')
            self.assertEqual(choice['procedimientos'], 'Colangiografía digital')
            self.assertNotIn('textos', choice)
            self.assertNotIn('apendices', choice)
        self.client.patient_reports.assert_called_with(123)

    def test_third_option_returns_only_related_reports_on_selected_day(self):
        self.row[3:7] = [None, 'XA', '20261028', 'COLANGIO']
        current = dict(report('different', report_id='current'), fecha='2026-10-28',
                       modalidad='CR', procedimientos='Colangiografía digital')
        old = dict(report('old', report_id='old'), fecha='2026-10-09', modalidad='XA', procedimientos='Colangiografia digital')
        unrelated = dict(report('thorax', report_id='thorax'), fecha='2026-10-28', modalidad='CR', procedimientos='Rx torax frente')
        self.client.patient_reports.return_value['data'] = [old, unrelated, current]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual([choice['id_informe'] for choice in error.exception.alternatives], ['current'])
        self.assertEqual(error.exception.alternatives[0]['similarity_reasons'], ['Misma fecha', 'Procedimiento similar'])

    def test_third_option_uses_nearby_dates_only_for_similar_procedures(self):
        choose = namespace['similar_external_report_choices']
        nearby = dict(report(report_id='nearby'), fecha='2026-10-29', modalidad='CR', procedimientos='Colangiografia digital')
        far = dict(report(report_id='far'), fecha='2026-10-24', modalidad='XA', procedimientos='Colangiografia digital')
        unrelated = dict(report(report_id='unrelated'), fecha='2026-10-29', modalidad='XA', procedimientos='Rx torax frente')
        choices = choose([nearby, far, unrelated], modality='XA', study_date='20261028', study_description='COLANGIO')
        self.assertEqual([choice['id_informe'] for choice in choices], ['nearby'])
        self.assertIn('Fecha cercana (1 día)', choices[0]['similarity_reasons'])
        same_day = dict(nearby, id_informe='same-day', fecha='2026-10-28')
        self.assertEqual([choice['id_informe'] for choice in choose([nearby, same_day], modality='XA',
            study_date='20261028', study_description='COLANGIO')], ['same-day'])

    def test_third_option_prefers_procedure_over_unrelated_same_modality(self):
        choose = namespace['similar_external_report_choices']
        pelvis = dict(report(report_id='pelvis'), fecha='2026-10-28', modalidad='MR', procedimientos='Rmn de pelvis femenina')
        abdomen = dict(report(report_id='abdomen'), fecha='2026-10-28', modalidad='MR', procedimientos='Rmn de abdomen')
        choices = choose([pelvis, abdomen], modality='MR', study_date='20261028', study_description='RMN DE ABDOMEN SIN CONTRASTE')
        self.assertEqual([choice['id_informe'] for choice in choices], ['abdomen'])

    def test_third_option_is_empty_when_history_is_unrelated_or_context_missing(self):
        choose = namespace['similar_external_report_choices']
        old = dict(report(report_id='old'), fecha='2026-09-24', modalidad='CR', procedimientos='Rx torax frente')
        same_day = dict(old, id_informe='same-day', fecha='2026-10-28')
        self.assertEqual(choose([old, same_day], modality='MR', study_date='20261028', study_description='RMN DE PELVIS'), [])
        self.assertEqual(choose([old, same_day]), [])

    def test_third_option_is_limited_and_keeps_raw_ids_and_no_clinical_text(self):
        choose = namespace['similar_external_report_choices']
        values = [dict(report(report_id=f'{index:04}'), fecha='2026-10-28', modalidad='MR',
                       procedimientos='Rmn de abdomen') for index in range(10)]
        choices = choose(values, modality='MR', study_date='20261028', study_description='RMN ABDOMEN')
        self.assertEqual(len(choices), 5)
        self.assertEqual(choices[0]['id_informe'], '0000')
        self.assertTrue(all('textos' not in choice and 'apendices' not in choice for choice in choices))

    def test_missing_accession_never_automatically_matches_a_blank_external_accession(self):
        self.row[3] = None
        self.client.patient_reports.return_value['data'] = [report(None)]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.code, 'EXTERNAL_REPORT_UNMATCHED')

    def test_exact_accession_has_priority_over_modality_and_day(self):
        self.row[4:6] = ['MR', '20261009']
        exact = dict(report(), modalidad='CT', fecha='2026-10-01')
        other = dict(report('other', report_id=2), modalidad='MR', fecha='2026-10-09')
        self.client.patient_reports.return_value['data'] = [other, exact]
        self.assertEqual(self.run_resolve(), {'source': 'infoparque', 'report': exact})

    def test_unique_modality_day_opens_without_explicit_selection(self):
        selected = dict(report('external-legacy', report_id='0007'), modalidad='XA', fecha='2026-10-09')
        other_modality = dict(report('other', report_id=8), modalidad='CT', fecha='2026-10-09')
        other_day = dict(report('other-day', report_id=9), modalidad='XA', fecha='2026-10-10')
        self.client.patient_reports.return_value['data'] = [other_modality, selected, other_day, selected]
        for accession in [None, 'different-local-accession']:
            self.row[3:6] = [accession, ' xa ', '20261009']
            result = self.run_resolve()
            self.assertEqual(result['report'], selected)
            self.assertEqual(result['match_method'], 'modality_date')
        self.client.patient_reports.assert_called_with(123)

    def test_multiple_modality_day_matches_offer_third_option(self):
        self.row[3:6] = [None, 'RMN', '2026-10-09 08:30:00']
        matching = [dict(report('pelvis', report_id=7), modalidad='MR', fecha='2026-10-09'),
                    dict(report('abdomen', report_id=8), modalidad='MR', fecha='2026-10-09T15:00:00')]
        unrelated = dict(report('other', report_id=9), modalidad='CT', fecha='2026-10-09')
        self.client.patient_reports.return_value['data'] = matching + [unrelated]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.status, 409)
        self.assertEqual({choice['id_informe'] for choice in error.exception.alternatives}, {7, 8})

    def test_second_option_requires_both_valid_date_and_modality(self):
        selected = dict(report('different', report_id=7), modalidad='CR', fecha='2026-10-09')
        self.client.patient_reports.return_value['data'] = [selected]
        for modality, day in [('XA', '20261009'), ('CR', '20261010'), (None, '20261009'),
                              ('CR', None), ('CR', '20260230'), ('CR', '202610')]:
            self.row[3:6] = [None, modality, day]
            with self.assertRaises(Unavailable) as error:
                self.run_resolve()
            self.assertEqual(error.exception.code, 'EXTERNAL_REPORT_UNMATCHED')

    def test_empty_secondary_candidate_does_not_make_an_ambiguous_day_unique(self):
        self.row[3:6] = [None, 'MR', '20261009']
        first = dict(report('a', report_id=7), modalidad='MR', fecha='2026-10-09')
        second = dict(report('b', report_id=8, text=''), modalidad='MR', fecha='2026-10-09')
        self.client.patient_reports.return_value['data'] = [first, second]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.status, 409)

    def test_ambiguous_accession_is_refined_only_within_its_matches(self):
        self.row[4:6] = ['MR', '20261009']
        first = dict(report(report_id=7), modalidad='MR', fecha='2026-10-09')
        second = dict(report(report_id=8), modalidad='MR', fecha='2026-10-10')
        other = dict(report('unrelated', report_id=9), modalidad='MR', fecha='2026-10-09')
        self.client.patient_reports.return_value['data'] = [first, second, other]
        result = self.run_resolve()
        self.assertEqual(result['report'], first)
        self.assertEqual(result['match_method'], 'modality_date')

    def test_secondary_conflicting_duplicate_id_is_not_opened(self):
        self.row[3:6] = [None, 'MR', '20261009']
        first = dict(report('a', report_id=7), modalidad='MR', fecha='2026-10-09')
        second = dict(first, textos={'informe': {'contenido': 'Different'}})
        self.client.patient_reports.return_value['data'] = [first, second]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.status, 409)

    def test_explicit_report_id_is_patient_scoped_and_preserves_leading_zeros(self):
        self.row[3] = None
        self.cursor.fetchone.return_value = self.row
        selected = report(None, report_id='0007')
        self.client.patient_reports.return_value['data'] = [selected, report('unrelated', report_id='0008')]
        result = resolve('exam-id', client=self.client, external_report_id='0007')
        self.assertEqual(result['report'], selected)
        self.client.patient_reports.assert_called_once_with(123)
        for invalid in ['7', 'other-patient-report']:
            with self.assertRaises(Unavailable) as error:
                resolve('exam-id', client=self.client, external_report_id=invalid)
            self.assertEqual(error.exception.code, 'EXTERNAL_REPORT_NOT_FOUND')

    def test_invalid_explicit_id_is_rejected_before_external_call(self):
        self.cursor.fetchone.return_value = self.row
        for report_id in ['', ' ', '1' * 101]:
            with self.assertRaises(Unavailable) as error:
                resolve('exam-id', client=self.client, external_report_id=report_id)
            self.assertEqual(error.exception.status, 400)
        self.client.patient_reports.assert_not_called()

    def test_explicit_id_rejects_conflicting_duplicates_and_empty_reports(self):
        self.cursor.fetchone.return_value = self.row
        self.client.patient_reports.return_value['data'] = [report(report_id='0007'), report(report_id='0007', text='Different')]
        with self.assertRaises(Unavailable) as error:
            resolve('exam-id', client=self.client, external_report_id='0007')
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(namespace['external_report_choices'](self.client.patient_reports.return_value['data']), [])
        self.client.patient_reports.return_value['data'] = [report(report_id='0007', text='<p>&nbsp;</p>')]
        with self.assertRaises(Unavailable) as error:
            resolve('exam-id', client=self.client, external_report_id='0007')
        self.assertEqual(error.exception.code, 'EXTERNAL_REPORT_EMPTY')

    def test_choices_omit_empty_reports_and_keep_patient_history_order(self):
        older = dict(report(report_id='old'), fecha='2026-09-20')
        newer = dict(report(report_id='new'), fecha='2026-10-09')
        empty = report(report_id='empty', text='<script>not clinical content</script>')
        choices = namespace['external_report_choices']([older, empty, newer, newer])
        self.assertEqual([choice['id_informe'] for choice in choices], ['new', 'old'])

    def test_portal_can_query_external_report_without_local_finalization(self):
        self.row[0:2] = [0, 'pending']
        self.cursor.fetchone.return_value = self.row
        result = resolve('exam-id', client=self.client, require_local_finalized=False)
        self.assertEqual(result['report'], report())
        self.row[1] = 'cancelled'
        with self.assertRaises(Unavailable):
            resolve('exam-id', client=self.client, require_local_finalized=False)

    def test_no_exam(self):
        self.row = None
        with self.assertRaises(Unavailable):
            self.run_resolve()
        self.client.patient_reports.assert_not_called()
        self.db.close.assert_called_once()

    def test_external_timeout_returns_explicit_error(self):
        self.row[1] = 'pending'  # Signed in NextRIS: no local fallback on failure.
        self.client.patient_reports.return_value = dict(success=False, error='No disponible',
                                                       error_code='INFOPARQUE_UNAVAILABLE')
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.status, 502)

    def test_no_partial_accession_match(self):
        self.client.patient_reports.return_value['data'] = [report('123'), report('123_456')]
        with self.assertRaises(Unavailable):
            self.run_resolve()

    def test_ambiguous_match_is_rejected(self):
        self.client.patient_reports.return_value['data'] = [report(), report(report_id=2)]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.status, 409)

    def test_empty_external_report_is_rejected(self):
        self.client.patient_reports.return_value['data'] = [report(text='<p>&nbsp;</p>')]
        with self.assertRaises(Unavailable) as error:
            self.run_resolve()
        self.assertEqual(error.exception.code, 'EXTERNAL_REPORT_EMPTY')


class ReportReaderTests(unittest.TestCase):
    def test_plain_text_preserves_appendices_and_clinical_brackets(self):
        value = namespace['report_view_text'](report(text='<p>Medida [5 mm] &lt; 6 mm</p><script>bad()</script>'))
        self.assertIn('Medida [5 mm] < 6 mm', value)
        self.assertIn('Addenda', value)
        self.assertNotIn('bad()', value)

    def test_legacy_links_return_safe_html_without_pdf(self):
        app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        external_report = report(text='<p>Informe &lt;img onerror=evil()&gt;</p>')
        with app.test_request_context('/api/pdfs/by-exam/exam?download=true'):
            with patch.dict(namespace, resolve_report_view=Mock(return_value={'source': 'infoparque', 'report': external_report})):
                response = namespace['report_view_response']('exam')
        self.assertEqual(response.mimetype, 'text/html')
        self.assertIn('&lt;img onerror=evil()&gt;', response.get_data(as_text=True))
        self.assertNotIn('<img', response.get_data(as_text=True))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertNotIn('Content-Disposition', response.headers)

    def test_external_error_never_returns_local_content(self):
        app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        with app.test_request_context('/'):
            with patch.dict(namespace, resolve_report_view=Mock(side_effect=Unavailable('No disponible', status=502))):
                response, status = namespace['report_view_response']('exam')
        self.assertEqual(status, 502)
        self.assertFalse(response.json['success'])

    def test_retired_renderer_cannot_access_database_or_generate_pdf(self):
        retired = load('retired_pdf', 'apps/services/report_pdf_service.py')
        with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')):
            with self.assertRaises(retired.ReportPdfNotAvailable):
                retired.render_report_pdf('exam')


class ReportDeliveryTests(unittest.TestCase):
    def setUp(self):
        guard = patch('socket.socket.connect', side_effect=AssertionError('Network forbidden'))
        guard.start()
        self.addCleanup(guard.stop)
        self.app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        self.db = Mock()
        self.cursor = self.db.cursor.return_value
        self.smtp = Mock()
        smtp_patch = patch.object(smtplib, 'SMTP', return_value=self.smtp)
        smtp_patch.start()
        self.addCleanup(smtp_patch.stop)
        service = types.ModuleType('apps.services.report_view_service')
        service.ReportViewUnavailable = Unavailable
        service.resolve_report_view = Mock(return_value={'source': 'infoparque', 'report': report()})
        service.report_view_text = namespace['report_view_text']
        modules = patch.dict(sys.modules, {'apps.services.report_view_service': service})
        modules.start()
        self.addCleanup(modules.stop)
        self.service = service
        self.route_ns = dict(psycopg2=Mock(), get_db_config=lambda: {'database': 'synthetic'},
                             request=request, jsonify=jsonify, os=os, html=html, smtplib=smtplib,
                             MIMEMultipart=MIMEMultipart, MIMEText=MIMEText,
                             get_jwt_identity=lambda: 'synthetic-patient-user',
                             send_whatsapp_text=Mock(return_value=(True, 'ok')))
        self.route_ns['psycopg2'].connect.return_value = self.db

    def route(self, path, name):
        tree = ast.parse((ROOT / path).read_text())
        node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
        node.decorator_list = []
        exec(compile(ast.Module(body=[node], type_ignores=[]), path, 'exec'), self.route_ns)
        return self.route_ns[name]

    def email_row(self):
        return ['synthetic-report', 'Synthetic Patient', 'Synthetic Study', '123_45',
                'smtp.invalid', 587, 'synthetic-user', 'synthetic-password',
                'synthetic@example.invalid', 'NextRIS', False, None, False, None, False]

    def assert_email_without_attachments(self):
        message = message_from_string(self.smtp.sendmail.call_args[0][2])
        parts = list(message.walk())
        self.assertFalse(any(part.get_content_disposition() == 'attachment' for part in parts))
        text = '\n'.join(part.get_payload(decode=True).decode(part.get_content_charset() or 'utf-8')
                         for part in parts if part.get_content_type() == 'text/plain')
        self.assertIn('Informe externo', text)
        self.assertIn('Addenda', text)
        self.service.resolve_report_view.assert_called_once_with('synthetic-exam')

    def test_distribution_email_uses_external_report_without_pdf(self):
        self.cursor.fetchone.return_value = self.email_row()
        route = self.route('apps/api/distribution.py', 'send_report_email')
        with self.app.test_request_context('/', method='POST', json={'email': 'synthetic@example.invalid'}):
            response, status = route('synthetic-exam')
        self.assertEqual(status, 200, response.json)
        self.assert_email_without_attachments()

    def test_patient_email_keeps_ownership_check_and_has_no_pdf(self):
        self.cursor.fetchone.side_effect = [('synthetic-patient',), self.email_row()]
        route = self.route('apps/api/patient_portal.py', 'share_examination')
        with self.app.test_request_context('/', method='POST', json={'email': 'synthetic@example.invalid'}):
            response, status = route('synthetic-exam')
        self.assertEqual(status, 200, response.json)
        self.assertEqual(self.cursor.execute.call_args_list[1][0][1], ('synthetic-exam', 'synthetic-patient'))
        self.assert_email_without_attachments()

    def test_whatsapp_keeps_long_external_report_in_text_messages(self):
        self.cursor.fetchone.return_value = ['report', 'Synthetic Patient', 'Synthetic Study', '123_45',
                                             'https://example.invalid', 'synthetic-token', '123', True,
                                             None, False, 'NextRIS', None, False]
        self.service.resolve_report_view.return_value['report'] = report(text='x' * 9000)
        route = self.route('apps/api/distribution.py', 'send_report_whatsapp')
        with self.app.test_request_context('/', method='POST', json={'phone': '+12345678901'}):
            response, status = route('synthetic-exam')
        self.assertEqual(status, 200, response.json)
        messages = [call.args[-1] for call in self.route_ns['send_whatsapp_text'].call_args_list]
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(text) <= 3500 for text in messages))
        self.assertIn('x' * 9000, ''.join(messages))
        self.assertIn('Addenda', ''.join(messages))

    def test_external_failure_sends_nothing(self):
        self.cursor.fetchone.return_value = self.email_row()
        self.service.resolve_report_view.side_effect = Unavailable('External unavailable', status=502)
        route = self.route('apps/api/distribution.py', 'send_report_email')
        with self.app.test_request_context('/', method='POST', json={'email': 'synthetic@example.invalid'}):
            response, status = route('synthetic-exam')
        self.assertEqual(status, 502, response.json)
        self.smtp.sendmail.assert_not_called()
        self.db.commit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
