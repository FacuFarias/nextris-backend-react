"""Patient-authorized report presentation; clinical content remains in InfoParque."""

import base64
from io import BytesIO
from pathlib import Path

from PIL import Image, UnidentifiedImageError
import psycopg2
from psycopg2.extras import RealDictCursor

from apps.services.report_view_service import ReportViewUnavailable, resolve_report_view
from apps.services.cp_other_doctors import normalize_rad_id, load_professionals


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def inline_image(value, *, signature=False):
    """Read only configured local image directories, never URLs or arbitrary files."""
    if not value:
        return None
    allowed = PROJECT_ROOT / ('media/firmas' if signature else 'apps/static/assets/img')
    path = Path(str(value))
    if not path.is_absolute():
        path = allowed / path if signature and len(path.parts) == 1 else PROJECT_ROOT / path
    try:
        path = path.resolve()
        if not path.is_relative_to(allowed.resolve()) or path.stat().st_size > 5 * 1024 * 1024:
            return None
        with Image.open(path) as image:
            if image.width * image.height > 16_000_000:
                return None
            image.thumbnail((1600, 1600))
            output = BytesIO()
            image.convert('RGBA').save(output, format='PNG')
        return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode('ascii')
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def normalized_name(value):
    return ' '.join(str(value or '').split()).casefold()


def professional_names(user):
    """Exact display formats built from the stored given names and surnames."""
    name = str(user.get('name') or '').strip()
    surname = str(user.get('surname') or '').strip()
    names = [f'{name} {surname}', user.get('aclaracion_firma')]
    if name and surname:
        names.append(f'{surname}, {name}')
    return {normalized_name(value) for value in names if value}


def resolve_signatures(report, users):
    """Count both catalogues, including disabled/missing signatures, for homonyms.

    An explicit Rad ID takes precedence. An unknown/ambiguous ID must never
    silently select another professional through a name match.
    """
    signatures = []
    seen = set()
    for name_key, id_key in (('profesional', 'rad_id'), ('profesional2', 'rad_id2')):
        name = str(report.get(name_key) or '').strip()
        if not name:
            continue
        external_id = report.get(id_key)
        identity = (normalized_name(name), str(external_id or ''))
        if identity in seen:
            continue
        seen.add(identity)
        wanted = normalized_name(name)
        if external_id is not None and str(external_id).strip():
            try:
                rad_id = normalize_rad_id(external_id)
            except ValueError:
                rad_id = None
            matches = {}
            if rad_id:
                for user in users:
                    try:
                        candidate_id = normalize_rad_id(user.get('rad_id'))
                    except ValueError:
                        continue
                    if candidate_id == rad_id:
                        matches[str(user['guid'])] = user
        else:
            matches = {str(user['guid']): user for user in users if wanted in professional_names(user)}
        item = {'professional': name, 'available': False, 'image': None, 'stamp_image': None,
                'clarification': None, 'registration': None}
        if len(matches) == 1:
            user = next(iter(matches.values()))
            image = inline_image(user.get('firma_digital'), signature=True) if user.get('firma_habilitada') else None
            stamp = inline_image(user.get('sello_digital'), signature=True) if user.get('firma_habilitada') else None
            if image or stamp:
                item.update(available=bool(image), image=image, stamp_image=stamp, clarification=user.get('aclaracion_firma'),
                            registration=user.get('matricula_nacional'))
        signatures.append(item)
    return signatures


def filter_portal_report_choices(connection, patient_id, choices):
    """Do not expose known hidden/cancelled studies through the history picker.

    If any study is restricted, only expose reports with an explicit visible
    local accession. An absent/changed external accession must not bypass a hide.
    """
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute('''
            SELECT COALESCE(NULLIF(btrim(e.localacc), ''), ps.accession_no) AS accession,
                   (COALESCE(e.hidden_in_portal, 0) <> 0
                    OR COALESCE(e.clinicaparque_workflow_state, '') = 'cancelled') AS restricted
            FROM nextris.tbexamination e
            LEFT JOIN public.study ps ON ps.study_iuid = e.studyinstanceuid
            WHERE e.idpatient = %s
        ''', (str(patient_id),))
        studies = cursor.fetchall()
    accessions = set()
    visible_accessions = set()
    has_restricted = False
    for study in studies:
        accession = str(study.get('accession') or '').strip()
        known = bool(accession and accession != '*')
        if not study['restricted']:
            if known:
                visible_accessions.add(accession)
            continue
        has_restricted = True
        if known:
            accessions.add(accession)
    return [choice for choice in choices
            if str(choice.get('accession_number') or '').strip() not in accessions
            and (not has_restricted
                 or str(choice.get('accession_number') or '').strip() in visible_accessions)]


def resolve_patient_report_view(exam_id, patient_user_id, *, external_report_id=None):
    from apps.home.services.config_service import ConfigService

    connection = psycopg2.connect(**ConfigService.get_db_config())
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute('''
                SELECT dp.name, dp.surname, dp.patientid, dp.nationalcode, dp.guid AS patient_guid,
                       e.localacc, e.createdon, ps.study_date,
                       st.description AS study_type,
                       l.name AS institution_name, l.address, l.phone, l.mail, l.logo_path
                FROM nextris.tbuser_patient up
                JOIN nextris.datapatient dp ON dp.guid = up.datapatient_id
                JOIN nextris.tbexamination e ON e.idpatient = dp.guid
                LEFT JOIN nextris.isstudytype st ON st.guid = e.studytype_id
                LEFT JOIN nextris.isequipment eq ON eq.guid = e.idequipment
                LEFT JOIN nextris.tblocation l ON l.guid = COALESCE(e.location_id, eq.location_id)
                LEFT JOIN public.study ps ON ps.study_iuid = e.studyinstanceuid
                WHERE up.guid = %s AND e.guid = %s
                  AND COALESCE(e.hidden_in_portal, 0) = 0
                  AND COALESCE(e.clinicaparque_workflow_state, '') <> 'cancelled'
            ''', (str(patient_user_id), str(exam_id)))
            row = cursor.fetchone()
            if not row:
                raise ReportViewUnavailable('Informe no encontrado')

        # Do not query InfoParque or expose metadata before the ownership guard.
        options = {'require_local_finalized': False}
        if external_report_id is not None:
            options['external_report_id'] = external_report_id
        try:
            result = resolve_report_view(exam_id, **options)
        except ReportViewUnavailable as error:
            if error.alternatives is not None:
                error.alternatives = filter_portal_report_choices(connection, row['patient_guid'], error.alternatives)
            raise
        secondary_match = result.get('match_method') == 'modality_date'
        if external_report_id is not None or secondary_match:
            if not filter_portal_report_choices(connection, row['patient_guid'], [result['report']]):
                if secondary_match:
                    raise ReportViewUnavailable('No hay una asociación visible inequívoca para este informe',
                                                'EXTERNAL_REPORT_UNMATCHED', alternatives=[])
                raise ReportViewUnavailable('Informe no encontrado', 'EXTERNAL_REPORT_NOT_FOUND')
        signatures = resolve_signatures(result['report'], load_professionals(connection))
    finally:
        connection.close()

    return build_report_document(result, row, signatures, external_report_id=external_report_id)


def build_report_document(result, row, signatures, *, external_report_id=None):
    """Use the same letterhead, study data and signatures for every reader."""
    study_date = row['study_date'] or row['createdon']
    selected = external_report_id is not None
    fallback = selected or result.get('match_method') == 'modality_date'
    result['document'] = {
        'patient': {'name': ' '.join(filter(None, [row['surname'], row['name']])),
                    'identifier': row['patientid'], 'national_code': row['nationalcode']},
        'study': {'description': result['report'].get('procedimientos') if fallback else row['study_type'],
                  'accession_number': result['report'].get('accession_number') if fallback else row['localacc'],
                  'date': None if selected else str(study_date) if study_date else None},
        'institution': {'name': row['institution_name'], 'address': row['address'],
                        'phone': row['phone'], 'email': row['mail'],
                        'logo': inline_image(row['logo_path'])},
        'signatures': signatures,
    }
    return result


def resolve_case_report_view(study_uid):
    """Resolve only the study authorized by a validated public Case Link.

    Patient-history suggestions and arbitrary report selection are deliberately
    unavailable through this credential, which authorizes a single study.
    """
    from apps.home.services.config_service import ConfigService

    connection = psycopg2.connect(**ConfigService.get_db_config())
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute('''
                SELECT e.guid AS exam_guid, dp.name, dp.surname, dp.patientid,
                       dp.nationalcode, dp.guid AS patient_guid,
                       e.localacc, e.createdon, ps.study_date,
                       st.description AS study_type,
                       l.name AS institution_name, l.address, l.phone, l.mail, l.logo_path,
                       COALESCE(e.hidden_in_portal, 0) AS hidden,
                       e.clinicaparque_workflow_state AS workflow_state
                FROM nextris.tbexamination e
                JOIN nextris.datapatient dp ON dp.guid = e.idpatient
                LEFT JOIN nextris.isstudytype st ON st.guid = e.studytype_id
                LEFT JOIN nextris.isequipment eq ON eq.guid = e.idequipment
                LEFT JOIN nextris.tblocation l ON l.guid = COALESCE(e.location_id, eq.location_id)
                LEFT JOIN public.study ps ON ps.study_iuid = e.studyinstanceuid
                WHERE e.studyinstanceuid = %s
                ORDER BY e.createdon DESC
                LIMIT 1
            ''', (str(study_uid),))
            row = cursor.fetchone()
            if not row or row['hidden'] or row['workflow_state'] == 'cancelled':
                raise ReportViewUnavailable('Informe no encontrado')

        try:
            result = resolve_report_view(row['exam_guid'], require_local_finalized=False)
        except ReportViewUnavailable as error:
            # Suggestions can include other studies in the patient's history.
            error.alternatives = None
            raise
        if result.get('match_method') == 'modality_date':
            accession = str(result['report'].get('accession_number') or '').strip()
            with connection.cursor() as cursor:
                cursor.execute('''
                    SELECT 1 FROM nextris.tbexamination e
                    LEFT JOIN public.study ps ON ps.study_iuid = e.studyinstanceuid
                    WHERE e.idpatient = %s
                      AND e.studyinstanceuid IS DISTINCT FROM %s
                      AND COALESCE(NULLIF(btrim(e.localacc), ''), ps.accession_no) = %s
                    LIMIT 1
                ''', (str(row['patient_guid']), str(study_uid), accession))
                belongs_to_other_study = cursor.fetchone() if accession and accession != '*' else None
            if belongs_to_other_study or not filter_portal_report_choices(connection, row['patient_guid'], [result['report']]):
                raise ReportViewUnavailable('No se pudo vincular un informe con el estudio compartido',
                                            'EXTERNAL_REPORT_UNMATCHED')
        signatures = resolve_signatures(result['report'], load_professionals(connection))
        return build_report_document(result, row, signatures)
    finally:
        connection.close()
