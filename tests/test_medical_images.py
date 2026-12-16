"""Medical image tests. Set MEDICAL_IMAGE_DB_TESTS=1 for isolated PostgreSQL temp tables."""
import io
import os
from pathlib import Path
import re
import tempfile
import types
import unittest
import uuid
from unittest.mock import MagicMock, Mock

from flask import Flask, jsonify, request
from PIL import Image
import psycopg2
from dotenv import load_dotenv

from test_infoparque_contract import load_functions, load_module, ROOT

images = load_module('medical_images_subject', 'apps/services/medical_images.py')
catalogue = load_module('cp_catalogue_subject', 'apps/services/cp_other_doctors.py')
importer = load_module('medical_images_importer_subject', 'deployment/import_medical_images.py')


def picture(format='GIF', size=(20, 10)):
    stream = io.BytesIO()
    Image.new('RGB', size, 'white').save(stream, format=format)
    return stream.getvalue()


class ValidationTests(unittest.TestCase):
    def test_formats_and_limits(self):
        for extension, format in [('png', 'PNG'), ('jpg', 'JPEG'), ('jpeg', 'JPEG'), ('gif', 'GIF')]:
            content = picture(format)
            self.assertEqual(images.validate_medical_image(io.BytesIO(content), 'test.' + extension),
                             (content, extension))
        for content, name in [(b'bad', 'test.gif'), (picture(), 'test.png'), (picture(), 'test.svg'),
                              (b'x' * (images.MAX_BYTES + 1), 'test.gif'),
                              (picture(size=(4001, 4000)), 'large.gif')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                images.validate_medical_image(io.BytesIO(content), name)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source, self.dest = self.root / 'source', self.root / 'dest'
        self.source.mkdir()
        for name in ['63.gif', 's63.gif', '565.gif', 's565.gif']:
            (self.source / name).write_bytes(picture())
        self.row = dict(user_id='doctor', username='doctor', role='Medico', integration_id_1='63',
                        firma_digital=None, sello_digital=None, firma_habilitada=False, fecha_actualizacion=None)
        self.db = MagicMock()
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.cursor.fetchall.side_effect = lambda: [self.row.copy()]

    def run_import(self, apply=False):
        return importer.import_images(self.db, self.source, self.dest, apply=apply,
                                      report_path=self.root / 'audit.json' if apply else None)

    def test_preview_does_not_write_and_apply_is_repeatable_with_audit(self):
        preview = self.run_import()
        self.assertEqual([item['status'] for item in preview['items']], ['ready', 'unmatched'])
        self.assertFalse(self.dest.exists())
        self.db.commit.assert_not_called()
        report = self.run_import(True)
        self.assertEqual([item['status'] for item in report['items']], ['imported', 'unmatched'])
        self.assertEqual(len(list(self.dest.iterdir())), 2)
        self.assertIsNone(report['items'][0]['before']['firma_digital'])
        self.assertEqual((self.root / 'audit.json').stat().st_mode & 0o777, 0o600)
        self.row.update(report['items'][0]['after'])
        self.cursor.execute.reset_mock()
        repeat = self.run_import(True)
        self.assertEqual(repeat['items'][0]['status'], 'already_linked')
        self.assertFalse(any('UPDATE' in call.args[0] for call in self.cursor.execute.call_args_list))
        self.assertEqual(len(list(self.dest.iterdir())), 2)
        self.assertEqual(len(list(self.source.iterdir())), 4)

    def test_conflicts_duplicates_and_incomplete_pairs_are_skipped(self):
        self.row['firma_digital'] = 'custom.png'
        self.assertEqual(self.run_import()['items'][0]['status'], 'existing_image_conflict')
        self.row['firma_digital'] = None
        self.cursor.fetchall.side_effect = lambda: [self.row.copy(), dict(self.row, user_id='other')]
        self.assertEqual(self.run_import()['items'][0]['status'], 'duplicate_id')
        self.cursor.fetchall.side_effect = lambda: [self.row.copy()]
        (self.source / 's63.gif').unlink()
        self.assertEqual(self.run_import()['items'][0]['status'], 'incomplete_or_duplicate_pair')
        self.assertFalse(self.dest.exists())

    def test_commit_failure_removes_new_files(self):
        self.db.commit.side_effect = RuntimeError('Synthetic commit failure')
        with self.assertRaises(RuntimeError):
            self.run_import(True)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.db.rollback.assert_called()


class CursorProxy:
    def __init__(self, cursor):
        self.cursor = cursor
    def execute(self, query, values=None):
        return self.cursor.execute(query.replace('nextris.', 'pg_temp.'), values)
    def __getattr__(self, name):
        return getattr(self.cursor, name)
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.cursor.close()


class ConnectionProxy:
    def __init__(self, db):
        self.db = db
    def cursor(self, *args, **kwargs):
        return CursorProxy(self.db.cursor(*args, **kwargs))
    def __getattr__(self, name):
        return getattr(self.db, name)
    def close(self):
        pass


@unittest.skipUnless(os.getenv('MEDICAL_IMAGE_DB_TESTS') == '1', 'PostgreSQL temp-table tests opt in')
class MedicalDataDatabaseTests(unittest.TestCase):
    def setUp(self):
        load_dotenv(ROOT / '.env')
        self.db = psycopg2.connect(user=os.getenv('DB_USER'), password=os.getenv('DB_PASS'),
            host=os.getenv('DB_HOST'), port=os.getenv('DB_PORT'), dbname=os.getenv('DB_NAME'))
        self.addCleanup(self.db.close)
        with self.db.cursor() as c:
            c.execute('CREATE TEMP TABLE cp_other_doctors (guid TEXT PRIMARY KEY, rad_id TEXT UNIQUE)')
            c.execute('CREATE TEMP TABLE tbuser (guid VARCHAR(50) PRIMARY KEY, username TEXT, idrole TEXT)')
            c.execute("INSERT INTO tbuser VALUES ('doctor', 'synthetic-doctor', 'medical')")
            c.execute('CREATE TEMP TABLE isrole (guid TEXT, description TEXT)')
            c.execute("INSERT INTO isrole VALUES ('medical', 'Medico')")
            c.execute('''CREATE TEMP TABLE tbuser_medical_data (
                user_id VARCHAR(50) UNIQUE REFERENCES tbuser(guid),
                aclaracion_firma VARCHAR(255), matricula_nacional VARCHAR(100),
                firma_digital VARCHAR(500), sello_digital VARCHAR(500), firma_habilitada BOOLEAN,
                integration_id_1 VARCHAR(100), fecha_creacion TIMESTAMP, fecha_actualizacion TIMESTAMP)''')
        self.db.commit()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.uploads = Path(self.temp.name)
        self.proxy = ConnectionProxy(self.db)
        self.pg = types.SimpleNamespace(connect=Mock(return_value=self.proxy))
        self.namespace = dict(request=request, jsonify=jsonify, re=re, os=os, uuid=uuid,
            psycopg2=self.pg, get_db_config=lambda: {'host': 'synthetic'},
            ensure_user_medical_table=lambda db: None, validate_medical_image=images.validate_medical_image,
            check_rad_id_available=catalogue.check_rad_id_available,
            _get_signature_upload_dir=lambda: str(self.uploads))
        load_functions('apps/api/config.py', {'save_user_medical_data', 'get_user_medical_data'}, self.namespace)
        self.app = Flask(__name__, root_path=str(ROOT), instance_path=str(self.uploads / 'instance'))

    def save(self, fields=None):
        fields = fields or {}
        with self.app.test_request_context(method='POST', data=dict(
                aclaracion_firma='Dra. Sintética', matricula_nacional='SYN123', **fields)):
            body, status = self.namespace['save_user_medical_data']('doctor')
        return body.get_json(), status

    def get(self):
        with self.app.test_request_context():
            body, status = self.namespace['get_user_medical_data']('doctor')
        self.assertEqual(status, 200)
        return body.get_json()['data']

    def file(self, filename='image.gif'):
        return io.BytesIO(picture()), filename

    def test_upload_preserve_replace_and_explicit_enable(self):
        self.assertEqual(self.save({'firma_digital': self.file(), 'sello_digital': self.file()})[1], 200)
        first = self.get()
        self.assertTrue(first['firma_habilitada'])
        self.assertTrue(first['firma_digital'] and first['sello_digital'])
        self.assertEqual(len(list(self.uploads.iterdir())), 2)
        self.assertEqual(self.save()[1], 200)
        self.assertEqual(self.get(), first)
        self.assertEqual(self.save({'firma_habilitada': 'false'})[1], 200)
        self.assertFalse(self.get()['firma_habilitada'])
        self.assertEqual(self.save({'sello_digital': self.file()})[1], 200)
        second = self.get()
        self.assertEqual(second['firma_digital'], first['firma_digital'])
        self.assertNotEqual(second['sello_digital'], first['sello_digital'])
        self.assertFalse(second['firma_habilitada'])
        self.assertEqual(self.save({'firma_digital': self.file()})[1], 200)
        self.assertFalse(self.get()['firma_habilitada'])
        self.assertEqual(self.save({'firma_habilitada': 'true'})[1], 200)
        self.assertTrue(self.get()['firma_habilitada'])

    def test_stamp_first_and_first_signature_enables_unless_explicitly_disabled(self):
        self.assertEqual(self.save({'sello_digital': self.file()})[1], 200)
        self.assertFalse(self.get()['firma_habilitada'])
        self.assertIsNone(self.get()['firma_digital'])
        self.assertEqual(self.save({'firma_digital': self.file(), 'firma_habilitada': 'false'})[1], 200)
        self.assertFalse(self.get()['firma_habilitada'])
        with self.db.cursor() as c:
            c.execute('DELETE FROM pg_temp.tbuser_medical_data')
        self.db.commit()
        self.assertEqual(self.save()[1], 200)
        self.assertEqual(self.save({'firma_digital': self.file()})[1], 200)
        self.assertTrue(self.get()['firma_habilitada'])

    def test_importer_updates_only_matched_doctor_and_is_idempotent_in_postgres(self):
        self.assertEqual(self.save({'integration_id_1': '63'})[1], 200)
        source = self.uploads / 'source'
        source.mkdir()
        for name in ['63.gif', 's63.gif', '565.gif', 's565.gif']:
            (source / name).write_bytes(picture())
        audit = self.uploads / 'audit.json'
        imported = importer.import_images(self.proxy, source, self.uploads,
                                           apply=True, report_path=audit)
        self.assertEqual([item['status'] for item in imported['items']], ['imported', 'unmatched'])
        before = self.get()
        self.assertTrue(before['firma_habilitada'])
        self.assertTrue((self.uploads / before['sello_digital']).is_file())
        repeated = importer.import_images(self.proxy, source, self.uploads,
                                          apply=True, report_path=self.uploads / 'repeat.json')
        self.assertEqual(repeated['items'][0]['status'], 'already_linked')
        self.assertEqual(before, self.get())

    def test_invalid_second_file_and_db_failure_leave_no_new_files(self):
        result, status = self.save({'firma_digital': self.file(),
                                   'sello_digital': (io.BytesIO(b'not an image'), 'bad.gif')})
        self.assertEqual(status, 400, result)
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertIsNone(self.get()['firma_digital'])
        self.proxy.commit = Mock(side_effect=RuntimeError('Synthetic failure'))
        result, status = self.save({'firma_digital': self.file()})
        self.assertEqual(status, 500, result)
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertIsNone(self.get()['firma_digital'])


if __name__ == '__main__':
    unittest.main()
