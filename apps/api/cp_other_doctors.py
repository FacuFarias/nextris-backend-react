"""Administrative catalogue for Clínica Parque doctors without login accounts."""

from pathlib import Path
import uuid

from flask import current_app, jsonify, request
from flask_jwt_extended import jwt_required
import psycopg2
from psycopg2.extras import RealDictCursor

from apps.api import api_blueprint
from apps.api.permissions import require_permission, require_any_permission
from apps.services.cp_other_doctors import normalize_rad_id, check_rad_id_available, load_professionals
from apps.services.medical_images import validate_medical_image


UPLOAD_DIR = Path(__file__).resolve().parents[2] / 'media' / 'firmas'


def connect():
    from apps.home.services.config_service import ConfigService
    return psycopg2.connect(**ConfigService.get_db_config())


@api_blueprint.route('/config/cp-other-doctors', methods=['GET'])
@jwt_required()
@require_permission('users.manage')
def list_cp_other_doctors():
    connection = None
    try:
        connection = connect()
        query = request.args.get('q', '').strip()
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute('''
                SELECT guid, name, rad_id, firma_digital IS NOT NULL AS has_signature,
                       sello_digital IS NOT NULL AS has_stamp
                FROM nextris.cp_other_doctors
                WHERE %s = '' OR name ILIKE %s OR rad_id ILIKE %s
                ORDER BY lower(name), rad_id
            ''', (query, '%' + query + '%', '%' + query + '%'))
            response = jsonify(success=True, data=cursor.fetchall())
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        current_app.logger.exception('Could not list CP other doctors')
        return jsonify(success=False, message='No se pudieron consultar los médicos'), 500
    finally:
        if connection:
            connection.close()


@api_blueprint.route('/config/cp-other-doctors/<uuid:doctor_id>', methods=['GET'])
@jwt_required()
@require_permission('users.manage')
def get_cp_other_doctor(doctor_id):
    from apps.services.patient_report_document import inline_image
    connection = None
    try:
        connection = connect()
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute('SELECT * FROM nextris.cp_other_doctors WHERE guid = %s', (str(doctor_id),))
            doctor = cursor.fetchone()
        if not doctor:
            return jsonify(success=False, message='Médico no encontrado'), 404
        data = dict(guid=doctor['guid'], name=doctor['name'], rad_id=doctor['rad_id'],
                    signature=inline_image(doctor['firma_digital'], signature=True),
                    stamp=inline_image(doctor['sello_digital'], signature=True))
        response = jsonify(success=True, data=data)
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        current_app.logger.exception('Could not read CP other doctor')
        return jsonify(success=False, message='No se pudo consultar el médico'), 500
    finally:
        if connection:
            connection.close()


@api_blueprint.route('/config/cp-other-doctors', methods=['POST'])
@api_blueprint.route('/config/cp-other-doctors/<uuid:doctor_id>', methods=['PUT'])
@jwt_required()
@require_permission('users.manage')
def save_cp_other_doctor(doctor_id=None):
    connection = None
    created_paths = []
    committed = False
    try:
        name = request.form.get('name', '').strip()
        if not name or len(name) > 255:
            raise ValueError('El nombre es obligatorio y admite hasta 255 caracteres')
        rad_id = normalize_rad_id(request.form.get('rad_id'))
        uploads = {}
        for field in ('firma_digital', 'sello_digital'):
            upload = request.files.get(field)
            if upload and upload.filename:
                try:
                    uploads[field] = validate_medical_image(upload.stream, upload.filename)
                except ValueError as error:
                    raise ValueError(f'{field}: {error}') from error
        connection = connect()
        with connection.cursor() as cursor:
            if doctor_id:
                cursor.execute('SELECT guid FROM nextris.cp_other_doctors WHERE guid = %s FOR UPDATE',
                               (str(doctor_id),))
                if not cursor.fetchone():
                    return jsonify(success=False, message='Médico no encontrado'), 404
            check_rad_id_available(cursor, rad_id, doctor_id=str(doctor_id) if doctor_id else None)
            filenames = {}
            if uploads:
                UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                for field, (content, extension) in uploads.items():
                    filename = f'{uuid.uuid4().hex}_cp_{field}.{extension}'
                    path = UPLOAD_DIR / filename
                    created_paths.append(path)
                    with path.open('xb') as stream:
                        stream.write(content)
                    filenames[field] = filename
            if doctor_id:
                cursor.execute('''
                    UPDATE nextris.cp_other_doctors SET name = %s, rad_id = %s,
                        firma_digital = COALESCE(%s, firma_digital),
                        sello_digital = COALESCE(%s, sello_digital), updated_at = NOW()
                    WHERE guid = %s
                ''', (name, rad_id, filenames.get('firma_digital'), filenames.get('sello_digital'), str(doctor_id)))
            else:
                doctor_id = str(uuid.uuid4())
                cursor.execute('''
                    INSERT INTO nextris.cp_other_doctors (guid, name, rad_id, firma_digital, sello_digital)
                    VALUES (%s, %s, %s, %s, %s)
                ''', (doctor_id, name, rad_id, filenames.get('firma_digital'), filenames.get('sello_digital')))
        connection.commit()
        committed = True
        return jsonify(success=True, data={'guid': str(doctor_id)}, message='Médico guardado correctamente')
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 400
    except psycopg2.errors.UniqueViolation:
        return jsonify(success=False, message='El Rad ID Clínica Parque ya está asignado a otro médico'), 409
    except Exception:
        current_app.logger.exception('Could not save CP other doctor')
        return jsonify(success=False, message='No se pudo guardar el médico'), 500
    finally:
        try:
            if connection:
                try:
                    if not committed:
                        connection.rollback()
                finally:
                    connection.close()
        finally:
            if not committed:
                for path in created_paths:
                    path.unlink(missing_ok=True)


@api_blueprint.route('/reports/professional-signatures', methods=['POST'])
@jwt_required()
@require_any_permission('patients.view', 'tabs.worklist.view', 'reports.write', 'distribution.view')
def get_professional_signatures():
    """Read-only presentation metadata; never assigns an author or signs a report."""
    from apps.services.patient_report_document import resolve_signatures
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='Se requieren los datos del profesional'), 400
    report = {}
    for field in ('profesional', 'profesional2', 'rad_id', 'rad_id2'):
        value = data.get(field)
        if value is not None and (not isinstance(value, (str, int)) or len(str(value)) > 255):
            return jsonify(success=False, message='Profesional inválido'), 400
        report[field] = value
    connection = None
    try:
        connection = connect()
        response = jsonify(success=True, data=resolve_signatures(report, load_professionals(connection)))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        current_app.logger.exception('Could not resolve CP professional signatures')
        return jsonify(success=False, message='No se pudieron consultar las firmas'), 500
    finally:
        if connection:
            connection.close()
