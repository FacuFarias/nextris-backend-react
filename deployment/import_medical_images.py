"""Import Clínica Parque signature/stamp pairs. Preview by default; --apply persists.

Example: venv/bin/python deployment/import_medical_images.py --apply --report /tmp/medical-images.json
"""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import unicodedata

from dotenv import load_dotenv
import psycopg2
from psycopg2.extras import RealDictCursor


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('medical_image_validation', ROOT / 'apps/services/medical_images.py')
validation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validation)


def write_report(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, default=str)


def import_images(connection, source, destination, *, apply=False, report_path=None):
    """Commit a verified batch, or perform an entirely read-only preview."""
    source, destination = Path(source), Path(destination)
    if apply and report_path is None:
        raise ValueError('La aplicación requiere un archivo de auditoría --report')
    if not source.is_dir():
        raise ValueError(f'No existe la carpeta de origen: {source}')
    report = {'status': 'preview', 'source': str(source), 'destination': str(destination), 'items': []}
    created = []
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            if apply:
                cursor.execute('LOCK TABLE nextris.tbuser_medical_data IN SHARE ROW EXCLUSIVE MODE')
            cursor.execute('''SELECT md.user_id, u.username, r.description AS role,
                    md.integration_id_1, md.firma_digital, md.sello_digital,
                    md.firma_habilitada, md.fecha_actualizacion
                FROM nextris.tbuser_medical_data md
                JOIN nextris.tbuser u ON u.guid = md.user_id
                LEFT JOIN nextris.isrole r ON r.guid = u.idrole
                WHERE md.integration_id_1 IS NOT NULL''')
            doctors = {}
            for row in cursor.fetchall():
                raw = str(row['integration_id_1']).strip()
                if re.fullmatch(r'[0-9]+', raw) and int(raw) > 0:
                    doctors.setdefault(str(int(raw)), []).append(dict(row))

            pairs = {}
            for path in sorted(source.iterdir()):
                if not path.is_file():
                    continue
                match = re.fullmatch(r'(s?)([0-9]+)\.gif', path.name, re.IGNORECASE)
                if not match or int(match[2]) <= 0:
                    report['items'].append({'file': path.name, 'status': 'unrecognized_file'})
                    continue
                key = str(int(match[2]))
                field = 'sello_digital' if match[1] else 'firma_digital'
                pairs.setdefault(key, {}).setdefault(field, []).append(path)

            for rad_id, files in sorted(pairs.items(), key=lambda item: int(item[0])):
                item = {'rad_id': rad_id, 'files': [p.name for paths in files.values() for p in paths]}
                report['items'].append(item)
                matches = doctors.get(rad_id, [])
                if len(matches) != 1:
                    item['status'] = 'unmatched' if not matches else 'duplicate_id'
                    continue
                before = matches[0]
                item.update(user=before['username'], before=before)
                role = ''.join(c for c in unicodedata.normalize('NFD', before['role'] or '')
                               if not unicodedata.combining(c)).strip().lower()
                if role != 'medico':
                    item['status'] = 'not_medical_user'
                    continue
                if any(len(files.get(field, [])) != 1 for field in ('firma_digital', 'sello_digital')):
                    item['status'] = 'incomplete_or_duplicate_pair'
                    continue
                contents, after = {}, {}
                try:
                    for field, paths in files.items():
                        with paths[0].open('rb') as stream:
                            content, extension = validation.validate_medical_image(stream, paths[0].name)
                        digest = hashlib.sha256(content).hexdigest()
                        filename = f'cp_{rad_id}_{field}_{digest[:20]}.{extension}'
                        contents[field] = content
                        after[field] = filename
                except ValueError as exc:
                    item.update(status='invalid_image', error=str(exc))
                    continue
                item['after'] = after
                if any(before[field] and before[field] != after[field] for field in after):
                    item['status'] = 'existing_image_conflict'
                    continue
                if any((destination / after[field]).exists() and
                       ((destination / after[field]).is_symlink() or
                        (destination / after[field]).read_bytes() != content)
                       for field, content in contents.items()):
                    item['status'] = 'destination_conflict'
                    continue
                if all(before[field] == after[field] and (destination / after[field]).is_file()
                       for field in after):
                    item['status'] = 'already_linked'
                    continue
                item['after']['firma_habilitada'] = True
                item['status'] = 'imported' if apply else 'ready'
                if not apply:
                    continue
                destination.mkdir(parents=True, exist_ok=True)
                for field, content in contents.items():
                    target = destination / after[field]
                    if not target.exists():
                        with target.open('xb') as stream:
                            created.append(target)
                            stream.write(content)
                cursor.execute('''UPDATE nextris.tbuser_medical_data
                    SET firma_digital=%s, sello_digital=%s, firma_habilitada=TRUE,
                        fecha_actualizacion=NOW() WHERE user_id=%s''',
                    (after['firma_digital'], after['sello_digital'], before['user_id']))
        report['status'] = 'applied' if apply else 'preview'
        report['created_files'] = [str(path) for path in created]
        if report_path:
            write_report(report_path, report)
        if apply:
            connection.commit()
        else:
            connection.rollback()
        return report
    except Exception:
        connection.rollback()
        for path in created:
            path.unlink(missing_ok=True)
        report['status'] = 'failed_rolled_back'
        if report_path:
            write_report(report_path, report)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('/var/www/firmas-y-sellos'))
    parser.add_argument('--destination', type=Path, default=ROOT / 'media/firmas')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.apply and not args.report:
        parser.error('--apply requiere --report para conservar los valores anteriores')
    load_dotenv(ROOT / '.env')
    connection = psycopg2.connect(user=os.getenv('DB_USER'), password=os.getenv('DB_PASS'),
        host=os.getenv('DB_HOST'), port=os.getenv('DB_PORT'), dbname=os.getenv('DB_NAME'))
    try:
        if not args.apply:
            connection.set_session(readonly=True)
        report = import_images(connection, args.source, args.destination,
                               apply=args.apply, report_path=args.report)
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    finally:
        connection.close()


if __name__ == '__main__':
    main()
