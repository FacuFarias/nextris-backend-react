"""Offline patient document/JWT tests. No application startup, network or real DB."""
import importlib.util
from pathlib import Path
import ast
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

from flask import Blueprint, Flask, jsonify, current_app, request
from flask_jwt_extended import JWTManager, create_access_token
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


external = load('patient_external_subject', 'apps/services/infoparque.py')
with patch.dict(sys.modules, {'apps.services.infoparque': external}):
    reports = load('patient_reports_subject', 'apps/services/report_view_service.py')
catalogue = load('cp_catalogue_subject', 'apps/services/cp_other_doctors.py')
with patch.dict(sys.modules, {'apps.services.report_view_service': reports,
                             'apps.services.cp_other_doctors': catalogue}):
    subject = load('patient_document_subject', 'apps/services/patient_report_document.py')


def physician(guid='doctor-1', **changes):
    return dict(guid=guid, name='Ana', surname='Pérez', aclaracion_firma='Dra. Ana Pérez',
                matricula_nacional='MN 123', firma_habilitada=True,
                firma_digital='signature.png', **changes)


class PatientDocumentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for path in ['media/firmas/signature.png', 'apps/static/assets/img/logo.png']:
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            Image.new('RGBA', (20, 10), (0, 0, 0, 255)).save(target)
        patcher = patch.object(subject, 'PROJECT_ROOT', self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unique_full_name_or_clarification_and_two_professionals(self):
        second = physician('doctor-2')
        second.update(name='Juan', surname='López', aclaracion_firma='Dr. Juan López')
        for name in ['  ANA   PÉREZ ', 'Dra. Ana Pérez']:
            result = subject.resolve_signatures({'profesional': name, 'profesional2': 'Juan López'},
                                                [physician(), second])
            self.assertEqual(len(result), 2)
            self.assertTrue(all(item['available'] for item in result))
            self.assertEqual(result[0]['professional'], name.strip())
            self.assertEqual(result[0]['registration'], 'MN 123')
            self.assertTrue(result[0]['image'].startswith('data:image/png;base64,'))

    def test_unavailable_and_ambiguous_names_never_attach_a_signature(self):
        disabled = physician()
        disabled['firma_habilitada'] = False
        missing = physician()
        missing['firma_digital'] = 'missing.png'
        homonym = physician('doctor-2')
        homonym['firma_habilitada'] = False
        for name, users in [('Ana Pérez', []), ('Ana Pérez', [disabled]), ('Ana Pérez', [missing]),
                            ('Ana Pérez', [physician(), homonym]), ('Ana Pere', [physician()])]:
            with self.subTest(name=name, users=len(users)):
                result = subject.resolve_signatures({'profesional': name}, users)[0]
                self.assertFalse(result['available'])
                self.assertIsNone(result['image'])
                self.assertIsNone(result['registration'])
                self.assertEqual(result['professional'], name)

    def test_external_surname_comma_given_names_resolves_signature_and_stamp(self):
        doctor = physician(sello_digital='signature.png')
        doctor.update(name='Ana María', surname='Pérez López')
        name = 'PÉREZ LÓPEZ, ANA MARÍA'
        result = subject.resolve_signatures({'profesional': name}, [doctor])[0]
        self.assertTrue(result['available'])
        self.assertIsNotNone(result['image'])
        self.assertIsNotNone(result['stamp_image'])
        self.assertEqual(result['professional'], name)
        self.assertEqual(result['clarification'], doctor['aclaracion_firma'])

    def test_surname_comma_format_counts_homonyms_in_other_supported_formats(self):
        doctor = physician(sello_digital='signature.png')
        name = 'Pérez, Ana'
        for homonym in [dict(doctor, guid='doctor-2', firma_habilitada=False),
                        dict(doctor, guid='doctor-2', name=name, surname='', firma_digital=None),
                        dict(doctor, guid='doctor-2', name='Otra', surname='Persona',
                             aclaracion_firma=name, firma_habilitada=False)]:
            result = subject.resolve_signatures({'profesional': name}, [doctor, homonym])[0]
            self.assertFalse(result['available'])
            self.assertIsNone(result['image'])
            self.assertIsNone(result['stamp_image'])

    def test_surname_comma_format_requires_complete_exact_identity_and_enabled_signature(self):
        doctor = physician(sello_digital='signature.png')
        for name in ['Pérez, An', 'Perez, Ana', 'Pérez Ana', 'Pérez, Dra. Ana']:
            result = subject.resolve_signatures({'profesional': name}, [doctor])[0]
            self.assertFalse(result['available'])
            self.assertIsNone(result['stamp_image'])
        doctor['firma_habilitada'] = False
        result = subject.resolve_signatures({'profesional': 'Pérez, Ana'}, [doctor])[0]
        self.assertFalse(result['available'])
        self.assertIsNone(result['image'])
        self.assertIsNone(result['stamp_image'])

    def test_stamp_and_signature_are_independent_and_share_identity_and_enabled_guard(self):
        doctor = physician(sello_digital='signature.png')
        result = subject.resolve_signatures({'profesional': 'Ana Pérez'}, [doctor])[0]
        self.assertTrue(result['available'])
        self.assertTrue(result['stamp_image'].startswith('data:image/png;base64,'))
        doctor['firma_digital'] = 'missing.png'
        result = subject.resolve_signatures({'profesional': 'Ana Pérez'}, [doctor])[0]
        self.assertFalse(result['available'])
        self.assertIsNotNone(result['stamp_image'])
        self.assertEqual(result['registration'], 'MN 123')
        doctor['firma_digital'], doctor['sello_digital'] = 'signature.png', 'missing.png'
        result = subject.resolve_signatures({'profesional': 'Ana Pérez'}, [doctor])[0]
        self.assertTrue(result['available'])
        self.assertIsNone(result['stamp_image'])
        doctor['sello_digital'] = 'signature.png'
        for users in ([dict(doctor, firma_habilitada=False)], [doctor, physician('homonym')]):
            result = subject.resolve_signatures({'profesional': 'Ana Pérez'}, users)[0]
            self.assertIsNone(result['image'])
            self.assertIsNone(result['stamp_image'])
        doctor['sello_digital'] = '../../secret.png'
        result = subject.resolve_signatures({'profesional': 'Ana Pérez'}, [doctor])[0]
        self.assertIsNone(result['stamp_image'])

    def test_image_paths_are_restricted_and_invalid_images_are_omitted(self):
        self.assertIsNotNone(subject.inline_image('apps/static/assets/img/logo.png'))
        self.assertIsNotNone(subject.inline_image(str(self.root / 'media/firmas/signature.png'), signature=True))
        (self.root / 'secret.png').write_bytes((self.root / 'media/firmas/signature.png').read_bytes())
        (self.root / 'media/firmas/link.png').symlink_to(self.root / 'secret.png')
        (self.root / 'media/firmas/bad.png').write_text('not an image')
        for value in ['../../secret.png', str(self.root / 'secret.png'), 'link.png', 'bad.png',
                      'https://example.invalid/image.png', 'missing.png']:
            self.assertIsNone(subject.inline_image(value, signature=True), value)

    def test_external_doctor_and_cross_catalogue_homonym_resolution(self):
        external = dict(guid='cp:doctor-1', name='Dra. Ana Pérez', surname='',
                        aclaracion_firma='Dra. Ana Pérez', rad_id='63', firma_habilitada=True,
                        firma_digital='signature.png', sello_digital='signature.png')
        report = {'profesional': 'Dra. Ana Pérez'}
        result = subject.resolve_signatures(report, [external])[0]
        self.assertTrue(result['available'])
        self.assertIsNotNone(result['stamp_image'])
        self.assertIsNone(result['registration'])
        # A local user and a CP-only doctor with the same name are ambiguous.
        self.assertFalse(subject.resolve_signatures(report, [external, physician()])[0]['available'])
        report['rad_id'] = '00063'
        self.assertTrue(subject.resolve_signatures(report, [external, physician()])[0]['available'])
        for invalid in ['999', 'bad', '0']:
            report['rad_id'] = invalid
            self.assertFalse(subject.resolve_signatures(report, [external])[0]['available'])
        report['rad_id'] = '63'
        duplicate = dict(external, guid='user:doctor-2')
        self.assertFalse(subject.resolve_signatures(report, [external, duplicate])[0]['available'])


class PatientReportRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blueprint = Blueprint('patient_document_test', __name__)
        api = types.ModuleType('apps.api')
        api.api_blueprint = cls.blueprint
        share = types.ModuleType('apps.api.viewer_share_service')
        share.create_for_exam = MagicMock()
        verification = load('document_email_subject', 'apps/services/patient_email_verification.py')
        with patch.dict(sys.modules, {'apps.api': api, 'apps.api.viewer_share_service': share,
                                     'apps.services.patient_email_verification': verification}):
            load('patient_portal_route_subject', 'apps/api/patient_portal.py')

    def setUp(self):
        self.app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        self.app.config.update(TESTING=True, JWT_SECRET_KEY='patient-document-test-key-at-least-32-bytes')
        JWTManager(self.app)
        self.app.register_blueprint(self.blueprint, url_prefix='/api')
        self.client = self.app.test_client()
        with self.app.app_context():
            self.headers = {'Authorization': 'Bearer ' + create_access_token(identity='patient-user')}
        config = types.ModuleType('apps.home.services.config_service')
        config.ConfigService = MagicMock()
        config.ConfigService.get_db_config.return_value = {}
        modules = patch.dict(sys.modules, {'apps.services.patient_report_document': subject,
                                          'apps.services.report_view_service': reports,
                                          'apps.home.services.config_service': config})
        modules.start()
        self.addCleanup(modules.stop)
        guard = patch('socket.socket.connect', side_effect=AssertionError('Network forbidden'))
        guard.start()
        self.addCleanup(guard.stop)
        self.db = MagicMock()
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.row = dict(name='Paciente', surname='Ejemplo', patientid='123', patient_guid='patient-data', nationalcode='12345678',
                        localacc='123_45', createdon='2026-10-22', study_date='20261021',
                        study_type='Estudio local', institution_name='Sede del estudio', address='Calle 123',
                        phone='555123', mail='sede@example.invalid', logo_path=None)
        self.cursor.fetchone.return_value = self.row
        self.cursor.fetchall.return_value = []
        self.report = dict(id_informe=1, accession_number='123_45', profesional='Ana Pérez',
                           textos={'relato': {'contenido': 'Informe externo'}}, apendices=[])
        self.external = MagicMock(return_value={'source': 'infoparque', 'report': self.report})
        for patcher in [patch.object(subject.psycopg2, 'connect', return_value=self.db),
                        patch.object(subject, 'resolve_report_view', self.external)]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, headers=None, query=None):
        return self.client.get('/api/patient-portal/examinations/exam-id/report',
                               headers=self.headers if headers is None else headers, query_string=query)

    def test_jwt_required_before_any_database_or_external_access(self):
        self.assertEqual(self.get({}).status_code, 401)
        self.db.cursor.assert_not_called()
        self.external.assert_not_called()

    def test_authorized_response_preserves_external_report_and_adds_metadata(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        data = response.json['data']
        self.assertEqual(data['report'], self.report)
        self.assertEqual(data['source'], 'infoparque')
        self.assertEqual(data['document']['institution']['name'], 'Sede del estudio')
        self.assertEqual(data['document']['patient']['name'], 'Ejemplo Paciente')
        self.assertEqual(data['document']['study']['date'], '20261021')
        self.assertFalse(data['document']['signatures'][0]['available'])
        self.assertNotIn('logo_path', str(data))
        self.external.assert_called_once_with('exam-id', require_local_finalized=False)
        self.db.close.assert_called_once()

    def test_ownership_visibility_and_completion_guard_precedes_external_lookup(self):
        self.cursor.fetchone.return_value = None
        response = self.get()
        self.assertEqual(response.status_code, 404)
        self.external.assert_not_called()
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        sql, params = self.cursor.execute.call_args[0]
        self.assertIn('up.guid = %s AND e.guid = %s', sql)
        self.assertIn('COALESCE(e.hidden_in_portal, 0) = 0', sql)
        self.assertIn("<> 'cancelled'", sql)
        self.assertNotIn('e.isreported', sql)
        self.assertIn('COALESCE(e.location_id, eq.location_id)', sql)
        self.assertEqual(params, ('patient-user', 'exam-id'))
        self.db.close.assert_called_once()

    def test_external_missing_ambiguous_and_unavailable_have_no_document_or_local_fallback(self):
        for status in [404, 409, 502]:
            self.external.side_effect = reports.ReportViewUnavailable('Error externo', status=status)
            response = self.get()
            self.assertEqual(response.status_code, status)
            self.assertFalse(response.json['success'])
            self.assertNotIn('data', response.json)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_missing_institution_and_signature_do_not_prevent_reading(self):
        for key in ['institution_name', 'address', 'phone', 'mail', 'study_date', 'createdon', 'study_type']:
            self.row[key] = None
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json['data']['document']['institution']['name'])

    def test_explicit_selection_keeps_ownership_guard_and_uses_external_metadata(self):
        self.report.update(id_informe='0007', fecha='2026-10-09', procedimientos='Estudio elegido', accession_number=None)
        response = self.get(query={'external_report_id': '0007'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['data']['document']['study'], {
            'description': 'Estudio elegido', 'accession_number': None, 'date': None})
        self.external.assert_called_once_with('exam-id', require_local_finalized=False, external_report_id='0007')
        self.cursor.fetchone.return_value = None
        self.external.reset_mock()
        self.assertEqual(self.get(query={'external_report_id': '0007'}).status_code, 404)
        self.external.assert_not_called()

    def test_choices_filter_hidden_cancelled_and_unidentified_studies(self):
        choices = [dict(id_informe='visible', accession_number='visible-accession', fecha='2026-10-09'),
                   dict(id_informe='hidden', accession_number='hidden-accession', fecha='2026-10-09'),
                   dict(id_informe='unknown', accession_number=None, fecha='2026-10-10'),
                   dict(id_informe='undated', accession_number=None, fecha=None)]
        self.external.side_effect = reports.ReportViewUnavailable('No asociado', 'EXTERNAL_REPORT_UNMATCHED', alternatives=choices)
        self.cursor.fetchall.return_value = [dict(accession='visible-accession', restricted=False),
                                             dict(accession='hidden-accession', restricted=True),
                                             dict(accession='*', restricted=True)]
        response = self.get()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json['alternatives'], [choices[0]])
        self.assertNotIn('data', response.json)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        sql, params = self.cursor.execute.call_args.args
        self.assertIn('hidden_in_portal', sql)
        self.assertIn("= 'cancelled'", sql)
        self.assertEqual(params, ('patient-data',))

    def test_explicit_selection_cannot_open_a_hidden_report(self):
        self.cursor.fetchall.return_value = [dict(accession='123_45', restricted=True)]
        response = self.get(query={'external_report_id': '1'})
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('data', response.json)

    def test_modality_date_match_uses_external_accession_and_keeps_real_study_date(self):
        self.report.update(procedimientos='Estudio externo', accession_number='legacy-accession')
        self.external.return_value['match_method'] = 'modality_date'
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['data']['match_method'], 'modality_date')
        self.assertEqual(response.json['data']['document']['study'], {
            'description': 'Estudio externo', 'accession_number': 'legacy-accession', 'date': '20261021'})

    def test_modality_date_match_cannot_bypass_hidden_report_controls(self):
        self.external.return_value['match_method'] = 'modality_date'
        self.cursor.fetchall.return_value = [dict(accession='123_45', restricted=True)]
        response = self.get()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json['code'], 'EXTERNAL_REPORT_UNMATCHED')
        self.assertEqual(response.json['alternatives'], [])
        self.assertNotIn('data', response.json)

    def test_unknown_external_reports_are_not_replaced_by_local_text(self):
        self.external.side_effect = reports.ReportViewUnavailable('No encontrado', 'EXTERNAL_REPORT_NOT_FOUND')
        response = self.get(query={'external_report_id': 'another-patient-id'})
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('alternatives', response.json)


class CaseReportTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        self.app.config['TESTING'] = True
        self.db = MagicMock()
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.row = dict(exam_guid='case-exam', name='Paciente', surname='Sintético', patientid='123',
                        nationalcode='12345678', patient_guid='patient-data', localacc='123_45',
                        createdon='2026-10-22', study_date='20261021', study_type='Estudio local',
                        institution_name='Sede', address=None, phone=None, mail=None, logo_path=None,
                        hidden=0, workflow_state='pending')
        self.cursor.fetchone.return_value = self.row
        self.report = dict(id_informe=1, accession_number='123_45', profesional='Ana Pérez',
                           textos={'relato': {'contenido': 'Informe externo'}}, apendices=[])
        self.external = MagicMock(return_value={'source': 'infoparque', 'report': self.report})
        config = types.ModuleType('apps.home.services.config_service')
        config.ConfigService = MagicMock()
        config.ConfigService.get_db_config.return_value = {}
        for patcher in [patch.dict(sys.modules, {'apps.home.services.config_service': config,
                                                'apps.services.patient_report_document': subject,
                                                'apps.services.report_view_service': reports}),
                        patch.object(subject.psycopg2, 'connect', return_value=self.db),
                        patch.object(subject, 'resolve_report_view', self.external),
                        patch.object(subject, 'load_professionals', return_value=[]),
                        patch('socket.socket.connect', side_effect=AssertionError('Network forbidden'))]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_case_document_uses_portal_lookup_without_local_finalization_or_portal_account(self):
        data = subject.resolve_case_report_view('1.2.3')
        self.external.assert_called_once_with('case-exam', require_local_finalized=False)
        self.assertEqual(data['report'], self.report)
        self.assertEqual(data['document']['patient']['name'], 'Sintético Paciente')
        self.assertEqual(data['document']['institution']['name'], 'Sede')
        self.assertEqual(data['document']['study']['date'], '20261021')
        sql, params = self.cursor.execute.call_args.args
        self.assertIn('e.studyinstanceuid = %s', sql)
        self.assertNotIn('tbuser_patient', sql)
        self.assertNotIn('isreported', sql)
        self.assertNotIn('tbreport', sql)
        self.assertEqual(params, ('1.2.3',))
        self.db.close.assert_called_once()

    def test_missing_hidden_or_cancelled_case_never_queries_external_service(self):
        for row in [None, dict(self.row, hidden=1), dict(self.row, workflow_state='cancelled')]:
            self.cursor.fetchone.return_value = row
            with self.assertRaises(reports.ReportViewUnavailable):
                subject.resolve_case_report_view('1.2.3')
        self.external.assert_not_called()

    def test_case_never_exposes_other_history_suggestions(self):
        self.external.side_effect = reports.ReportViewUnavailable('Informe no asociado', alternatives=[
            dict(id_informe=99, accession_number='another-study')])
        with self.assertRaises(reports.ReportViewUnavailable) as raised:
            subject.resolve_case_report_view('1.2.3')
        self.assertIsNone(raised.exception.alternatives)

    def test_modality_date_fallback_cannot_open_report_of_another_known_study(self):
        self.external.return_value['match_method'] = 'modality_date'
        self.report['accession_number'] = 'other-study-accession'
        self.cursor.fetchone.side_effect = [self.row, (1,)]
        with self.assertRaises(reports.ReportViewUnavailable):
            subject.resolve_case_report_view('1.2.3')

    def test_unique_modality_date_fallback_uses_portal_document_and_visibility_guard(self):
        self.external.return_value['match_method'] = 'modality_date'
        self.report.update(accession_number='legacy-accession', procedimientos='Estudio externo')
        self.cursor.fetchone.side_effect = [self.row, None]
        self.cursor.fetchall.return_value = []
        data = subject.resolve_case_report_view('1.2.3')
        self.assertEqual(data['document']['study'], dict(description='Estudio externo',
                         accession_number='legacy-accession', date='20261021'))
        self.cursor.fetchone.side_effect = [self.row, None]
        self.cursor.fetchall.return_value = [dict(accession='legacy-accession', restricted=True)]
        with self.assertRaises(reports.ReportViewUnavailable):
            subject.resolve_case_report_view('1.2.3')

    def route_namespace(self, name):
        tree = ast.parse((ROOT / 'apps/api/general.py').read_text())
        node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
        node.decorator_list = []
        namespace = dict(jsonify=jsonify, current_app=current_app, request=request,
                         _get_public_case_scope=MagicMock(return_value={'study_iuid': '1.2.3'}))
        exec(compile(ast.Module(body=[node], type_ignores=[]), 'general.py', 'exec'), namespace)
        return namespace

    def test_public_endpoint_rechecks_link_and_ignores_arbitrary_report_or_exam_parameters(self):
        namespace = self.route_namespace('get_public_case_report')
        with self.app.test_request_context('/?external_report_id=other&exam_id=other'), \
                patch.object(subject, 'resolve_case_report_view') as resolve:
            resolve.return_value = {'report': self.report}
            response = namespace['get_public_case_report']('code')
            self.assertEqual(response.status_code, 200)
            resolve.assert_called_once_with('1.2.3')
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            # Invalid/revoked/expired/wrong-type tokens all fail scope validation.
            namespace['_get_public_case_scope'].return_value = None
            resolve.reset_mock()
            response = namespace['get_public_case_report']('invalid')
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            resolve.assert_not_called()

    def test_public_endpoint_returns_external_errors_without_history_or_document(self):
        namespace = self.route_namespace('get_public_case_report')
        for status in [404, 409, 502]:
            with self.app.test_request_context('/'), patch.object(subject, 'resolve_case_report_view',
                    side_effect=reports.ReportViewUnavailable('No disponible', status=status,
                        alternatives=[dict(id_informe='other-study')])):
                response = namespace['get_public_case_report']('code')
                self.assertEqual(response.status_code, status)
                self.assertNotIn('alternatives', response.json)
                self.assertNotIn('data', response.json)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')


if __name__ == '__main__':
    unittest.main()
