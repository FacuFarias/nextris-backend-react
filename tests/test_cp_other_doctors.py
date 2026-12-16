"""Isolated catalogue API tests; optional PostgreSQL checks use TEMP tables only."""
from functools import wraps
import io
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch
import uuid

from flask import Blueprint, Flask, jsonify
from flask_jwt_extended import JWTManager, create_access_token, get_jwt_identity, get_jwt
from PIL import Image
import psycopg2
from dotenv import load_dotenv

from test_infoparque_contract import load_module, load_functions, ROOT
from test_medical_images import ConnectionProxy


catalogue = load_module('cp_catalogue_test_subject', 'apps/services/cp_other_doctors.py')
images = load_module('cp_images_test_subject', 'apps/services/medical_images.py')
blueprint = Blueprint('cp_test', __name__)
api = types.ModuleType('apps.api')
api.api_blueprint = blueprint
permissions = types.ModuleType('apps.api.permissions')
permission_namespace = dict(wraps=wraps, jsonify=jsonify, get_jwt_identity=get_jwt_identity,
    get_jwt=get_jwt, normalize_permission_code=lambda value: value,
    get_user_permission_codes=lambda user: {'users.manage', 'patients.view'} if user == 'admin' else set())
load_functions('apps/api/permissions.py', {'require_any_permission', 'require_permission'}, permission_namespace)
permissions.require_permission = permission_namespace['require_permission']
permissions.require_any_permission = permission_namespace['require_any_permission']
with patch.dict(sys.modules, {'apps.api': api, 'apps.api.permissions': permissions,
        'apps.services.cp_other_doctors': catalogue, 'apps.services.medical_images': images}):
    subject = load_module('cp_api_test_subject', 'apps/api/cp_other_doctors.py')


def image_file():
    stream = io.BytesIO()
    Image.new('RGB', (20, 10), 'white').save(stream, format='PNG')
    stream.seek(0)
    return stream


class CatalogueApiTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        self.app.config.update(TESTING=True, JWT_SECRET_KEY='cp-test-secret-with-at-least-32-bytes')
        JWTManager(self.app)
        self.app.register_blueprint(blueprint, url_prefix='/api')
        self.client = self.app.test_client()
        self.endpoint = '/api/config/cp-other-doctors'
        with self.app.app_context():
            self.headers = {'Authorization': 'Bearer ' + create_access_token(identity='admin')}
        self.db = MagicMock()
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = None
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for patcher in [patch.object(subject, 'connect', return_value=self.db),
                        patch.object(subject, 'UPLOAD_DIR', Path(self.temp.name)),
                        patch('socket.socket.connect', side_effect=AssertionError('Offline test'))]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def save(self, data=None, doctor_id=None):
        fields = {'name': 'Dra. Ana Pérez', 'rad_id': '00063', **(data or {})}
        method = self.client.put if doctor_id else self.client.post
        return method(self.endpoint + ('/' + doctor_id if doctor_id else ''), data=fields, headers=self.headers)

    def test_jwt_and_manage_permission_required_before_database(self):
        for method in [self.client.get, self.client.post]:
            self.assertEqual(method(self.endpoint).status_code, 401)
        with self.app.app_context():
            for identity, claims in [('staff', {}), ('admin', {'user_type': 'patient'})]:
                headers = {'Authorization': 'Bearer ' + create_access_token(identity=identity, additional_claims=claims)}
                self.assertEqual(self.client.get(self.endpoint, headers=headers).status_code, 403)
                self.assertEqual(self.client.post(self.endpoint, headers=headers).status_code, 403)
        subject.connect.assert_not_called()

    def test_invalid_fields_and_files_never_open_database(self):
        for data in [{'name': ' '}, {'name': 'a' * 256}, {'rad_id': '0'}, {'rad_id': '-1'},
                     {'rad_id': '9' * 101}, {'firma_digital': (io.BytesIO(b'bad'), 'bad.png')}]:
            self.assertEqual(self.save(data).status_code, 400)
        subject.connect.assert_not_called()

    def test_duplicate_id_and_missing_doctor_do_not_write_files(self):
        self.cursor.fetchone.return_value = (1,)
        response = self.save({'firma_digital': (image_file(), 'firma.png')})
        self.assertEqual(response.status_code, 400)
        self.assertIn('ya está asignado', response.json['message'])
        self.db.commit.assert_not_called()
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        self.cursor.fetchone.return_value = None
        self.assertEqual(self.save(doctor_id=str(uuid.uuid4())).status_code, 404)

    def test_create_without_login_and_commit_failure_cleans_new_uploads(self):
        response = self.save({'firma_digital': (image_file(), 'firma.png'), 'sello_digital': (image_file(), 'sello.png')})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 2)
        sql, values = self.cursor.execute.call_args.args
        self.assertIn('INSERT INTO nextris.cp_other_doctors', sql)
        self.assertEqual(values[2], '63')
        self.assertFalse(any('INSERT INTO nextris.tbuser' in call.args[0] for call in self.cursor.execute.call_args_list))
        self.db.commit.side_effect = RuntimeError('Synthetic failure')
        response = self.save({'firma_digital': (image_file(), 'replacement.png')})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(list(Path(self.temp.name).iterdir())), 2)
        self.db.rollback.assert_called()

    def test_update_preserves_images_and_checks_other_catalogue(self):
        self.cursor.fetchone.side_effect = [('doctor',), None]
        response = self.save(doctor_id=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200)
        sql, values = self.cursor.execute.call_args.args
        self.assertIn('COALESCE(%s, firma_digital)', sql)
        self.assertEqual(values[2:4], (None, None))
        self.assertTrue(any('tbuser_medical_data' in call.args[0] for call in self.cursor.execute.call_args_list))


@unittest.skipUnless(os.getenv('CP_DOCTORS_DB_TESTS') == '1', 'PostgreSQL TEMP-table tests opt in')
class CatalogueDatabaseTests(unittest.TestCase):
    def setUp(self):
        load_dotenv(ROOT / '.env')
        self.db = psycopg2.connect(user=os.getenv('DB_USER'), password=os.getenv('DB_PASS'),
            host=os.getenv('DB_HOST'), port=os.getenv('DB_PORT'), dbname=os.getenv('DB_NAME'))
        self.addCleanup(self.db.close)
        with self.db.cursor() as cursor:
            cursor.execute('CREATE TEMP TABLE tbuser (guid TEXT PRIMARY KEY, name TEXT, surname TEXT)')
            cursor.execute('''CREATE TEMP TABLE tbuser_medical_data (
                user_id TEXT, aclaracion_firma TEXT, matricula_nacional TEXT, firma_digital TEXT,
                firma_habilitada BOOLEAN, sello_digital TEXT, integration_id_1 TEXT)''')
            migration = (ROOT / 'deployment/migrations/20261028_cp_other_doctors.sql').read_text()
            cursor.execute(migration.replace('CREATE TABLE IF NOT EXISTS nextris.', 'CREATE TEMP TABLE ')
                           .replace('nextris.', 'pg_temp.'))
        self.proxy = ConnectionProxy(self.db)

    def test_cross_catalogue_duplicates_canonicalization_and_union(self):
        with self.db.cursor() as cursor:
            cursor.execute("INSERT INTO tbuser VALUES ('local', 'Ana', 'Pérez')")
            cursor.execute("INSERT INTO tbuser_medical_data (user_id, integration_id_1) VALUES ('local', '00063')")
            cursor.execute("INSERT INTO cp_other_doctors (guid, name, rad_id) VALUES ('external', 'Juan López', '64')")
        with self.proxy.cursor() as cursor:
            for rad_id in ['63', '64']:
                with self.assertRaises(ValueError):
                    catalogue.check_rad_id_available(cursor, rad_id)
            catalogue.check_rad_id_available(cursor, '63', user_id='local')
            catalogue.check_rad_id_available(cursor, '64', doctor_id='external')
            catalogue.check_rad_id_available(cursor, '65')
        professionals = catalogue.load_professionals(self.proxy)
        self.assertEqual({row['guid'] for row in professionals}, {'user:local', 'cp:external'})
        self.assertEqual(len(professionals), 2)
        self.assertEqual(next(row for row in professionals if row['guid'] == 'cp:external')['rad_id'], '64')

    def test_api_round_trip_preserves_images_and_creates_no_users(self):
        app = Flask(__name__, root_path=str(ROOT), instance_path=str(ROOT / 'instance'))
        app.config.update(TESTING=True, JWT_SECRET_KEY='cp-db-test-secret-with-at-least-32-bytes')
        JWTManager(app)
        app.register_blueprint(blueprint, url_prefix='/api')
        with app.app_context():
            headers = {'Authorization': 'Bearer ' + create_access_token(identity='admin')}
        with tempfile.TemporaryDirectory() as temp, patch.object(subject, 'connect', return_value=self.proxy), \
                patch.object(subject, 'UPLOAD_DIR', Path(temp)):
            client = app.test_client()
            response = client.post('/api/config/cp-other-doctors', headers=headers,
                data={'name': 'Profesional externo', 'rad_id': '00065',
                      'firma_digital': (image_file(), 'firma.png'), 'sello_digital': (image_file(), 'sello.png')})
            self.assertEqual(response.status_code, 200, response.json)
            doctor_id = response.json['data']['guid']
            endpoint = '/api/config/cp-other-doctors/' + doctor_id
            response = client.put(endpoint, headers=headers, data={'name': 'Nombre actualizado', 'rad_id': '65'})
            self.assertEqual(response.status_code, 200, response.json)
            with self.db.cursor() as cursor:
                cursor.execute('SELECT name, rad_id, firma_digital, sello_digital FROM cp_other_doctors')
                row = cursor.fetchone()
                self.assertEqual(row[:2], ('Nombre actualizado', '65'))
                self.assertTrue(all((Path(temp) / filename).exists() for filename in row[2:]))
                cursor.execute('SELECT count(*) FROM tbuser')
                self.assertEqual(cursor.fetchone()[0], 0)
            response = client.get('/api/config/cp-other-doctors?q=actualizado', headers=headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(response.json['data'][0]['guid'], doctor_id)
            self.assertTrue(response.json['data'][0]['has_signature'])
            response = client.post('/api/config/cp-other-doctors', headers=headers,
                data={'name': 'Duplicado', 'rad_id': '65'})
            self.assertEqual(response.status_code, 400)
            with self.db.cursor() as cursor:
                cursor.execute('INSERT INTO tbuser_medical_data (user_id, integration_id_1) VALUES (%s, %s)', ('local', '00066'))
            self.db.commit()
            response = client.post('/api/config/cp-other-doctors', headers=headers,
                data={'name': 'Duplicado local', 'rad_id': '66'})
            self.assertEqual(response.status_code, 400)


if __name__ == '__main__':
    unittest.main()
