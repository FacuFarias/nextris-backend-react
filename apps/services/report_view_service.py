"""Resolve a report for read-only viewing without importing external text into NextRIS."""

from html import escape
from datetime import datetime
import re
import unicodedata

import psycopg2

from apps.services.infoparque import InfoParqueClient, positive_integer, _report_plain_text, _ReportTextParser


class ReportViewUnavailable(Exception):
    def __init__(self, message, code='REPORT_NOT_AVAILABLE', status=404, *, alternatives=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.alternatives = alternatives


def external_report_choices(reports):
    """Only presentation metadata for an explicit selection, never clinical text."""
    choices = {}
    conflicting_ids = set()
    seen = {}
    for report in reports:
        report_id = str(report.get('id_informe') or '').strip()
        if not report_id or not any(_report_plain_text(section.get('contenido'))
                                    for section in report.get('textos', {}).values()):
            continue
        if report_id in seen and seen[report_id] != report:
            conflicting_ids.add(report_id)
        seen[report_id] = report
        choices[report_id] = {key: report.get(key) for key in (
            'id_informe', 'fecha', 'procedimientos', 'profesional', 'profesional2',
            'accession_number', 'modalidad')}
    return sorted((choice for key, choice in choices.items() if key not in conflicting_ids),
                  key=lambda choice: str(choice.get('fecha') or ''), reverse=True)


def select_external_report_by_id(reports, report_id):
    """The caller fetched this history using the verified patient's identity."""
    matches = [report for report in reports if str(report.get('id_informe')) == report_id]
    if not matches:
        raise ReportViewUnavailable('El informe seleccionado no está disponible para este paciente',
                                    'EXTERNAL_REPORT_NOT_FOUND')
    if any(report != matches[0] for report in matches[1:]):
        raise ReportViewUnavailable('Clínica Parque devolvió datos contradictorios para ese informe',
                                    'EXTERNAL_REPORT_AMBIGUOUS', 409)
    report = matches[0]
    if not any(_report_plain_text(section.get('contenido')) for section in report.get('textos', {}).values()):
        raise ReportViewUnavailable('El informe de Clínica Parque no contiene texto disponible',
                                    'EXTERNAL_REPORT_EMPTY')
    return report


def report_study_day(value):
    """Compare calendar dates, accepting DICOM dates and ISO date/time values."""
    value = str(value or '').strip()
    for pattern, length in (('%Y-%m-%d', 10), ('%Y%m%d', 8)):
        if len(value) < length:
            continue
        try:
            return datetime.strptime(value[:length], pattern).date().isoformat()
        except ValueError:
            continue
    return None


def report_modality(value):
    value = str(value or '').strip().upper()
    # Local modality codes include RMN. Keep CR, DX and XA distinct.
    return {'RMN': 'MR', 'MRI': 'MR', 'TAC': 'CT', 'TC': 'CT'}.get(value, value)


def procedure_tokens(value):
    value = ''.join(char for char in unicodedata.normalize('NFKD', str(value or '').lower())
                    if not unicodedata.combining(char))
    generic = {'de', 'del', 'la', 'el', 'los', 'las', 'con', 'sin', 'por', 'para',
               'estudio', 'procedimiento', 'digital', 'contraste', 'multislice',
               'rmn', 'mri', 'res', 'tac', 'eco', 'ecografia', 'radiologia',
               'radiografia', 'tomografia', 'resonancia', 'magnetica'}
    return set(token for token in re.findall(r'[a-z0-9]+', value) if len(token) >= 3 and token not in generic)


def procedure_similarity(study_description, report_description):
    source, target = procedure_tokens(study_description), procedure_tokens(report_description)
    if not source or not target:
        return 0.0
    # Prefixes allow a short PACS title such as COLANGIO to match COLANGIOGRAFIA.
    return sum(max((1.0 if token == other else 0.85
                    if min(len(token), len(other)) >= 5 and (token.startswith(other) or other.startswith(token))
                    else 0.0 for other in target), default=0.0) for token in source) / len(source)


def similar_external_report_choices(reports, *, modality=None, study_date=None, study_description=None,
                                    identified=False, limit=5):
    """Small, contextual manual suggestions; this never selects a report to open."""
    day, modality = report_study_day(study_date), report_modality(modality)
    target_date = datetime.strptime(day, '%Y-%m-%d').date() if day else None
    ranked = []
    for choice in external_report_choices(reports):
        candidate_day = report_study_day(choice.get('fecha'))
        candidate_date = datetime.strptime(candidate_day, '%Y-%m-%d').date() if candidate_day else None
        distance = abs((candidate_date - target_date).days) if target_date and candidate_date else None
        same_modality = bool(modality and report_modality(choice.get('modalidad')) == modality)
        similarity = procedure_similarity(study_description, choice.get('procedimientos'))
        if not identified:
            if target_date:
                if distance is None or distance > 3:
                    continue
                if distance == 0:
                    if not same_modality and similarity < 0.5:
                        continue
                elif similarity < 0.5:
                    continue
            elif similarity < 0.75 or (modality and not same_modality):
                continue
        reasons = []
        if identified:
            reasons.append('Mismo número de acceso')
        if distance == 0:
            reasons.append('Misma fecha')
        elif distance is not None and distance <= 3:
            reasons.append(f'Fecha cercana ({distance} día{"s" if distance != 1 else ""})')
        if similarity >= 0.5:
            reasons.append('Procedimiento similar')
        if same_modality:
            reasons.append('Misma modalidad')
        ranked.append((distance, similarity, same_modality, dict(choice, similarity_reasons=reasons)))
    # Prefer the selected day as a group; only expand +/-3 days if that group is empty.
    if not identified and target_date and any(item[0] == 0 for item in ranked):
        ranked = [item for item in ranked if item[0] == 0]
    if not identified and any(item[1] >= 0.5 for item in ranked):
        ranked = [item for item in ranked if item[1] >= 0.5]
    ranked.sort(key=lambda item: (item[0] if item[0] is not None else float('inf'), -item[1], not item[2]))
    return [item[3] for item in ranked[:limit]]


def select_external_report_with_method(reports, accession, *, modality=None, study_date=None, study_description=None):
    """Priority: exact accession, unique modality/day, then explicit selection."""
    matches = {str(report['id_informe']): report for report in reports
               if accession and str(report.get('accession_number') or '').strip() == accession}
    if len(matches) == 1:
        report = select_external_report_by_id(reports, next(iter(matches)))
        return report, 'accession'

    # Refine ambiguous accession matches rather than selecting an unrelated accession.
    candidates = [report for report in reports if str(report['id_informe']) in matches] if matches else reports
    modality, day = report_modality(modality), report_study_day(study_date)
    secondary = [report for report in candidates
                 if modality and day and report_modality(report.get('modalidad')) == modality
                 and report_study_day(report.get('fecha')) == day]
    secondary_ids = {str(report['id_informe']) for report in secondary}
    if len(secondary_ids) == 1:
        # Includes empty/conflicting duplicates in validation, never choosing by omission.
        report = select_external_report_by_id(reports, next(iter(secondary_ids)))
        return report, 'modality_date'
    if len(secondary_ids) > 1:
        raise ReportViewUnavailable('Hay varios informes de Clínica Parque con la misma modalidad y fecha',
                                    'EXTERNAL_REPORT_AMBIGUOUS', 409,
                                    alternatives=similar_external_report_choices(secondary, modality=modality,
                                        study_date=day, study_description=study_description))
    if matches:
        raise ReportViewUnavailable('Clínica Parque devolvió varios informes para este número de acceso',
                                    'EXTERNAL_REPORT_AMBIGUOUS', 409,
                                    alternatives=similar_external_report_choices(candidates, modality=modality,
                                        study_date=day, study_description=study_description, identified=True))
    raise ReportViewUnavailable('No se pudo vincular automáticamente un informe de Clínica Parque con este estudio',
                                'EXTERNAL_REPORT_UNMATCHED', alternatives=similar_external_report_choices(reports,
                                    modality=modality, study_date=day, study_description=study_description))


def select_external_report(reports, accession, *, modality=None, study_date=None, study_description=None):
    return select_external_report_with_method(reports, accession, modality=modality, study_date=study_date,
                                             study_description=study_description)[0]


def resolve_report_view(exam_id, *, client=None, require_local_finalized=True, external_report_id=None):
    from apps.home.services.config_service import ConfigService

    connection = psycopg2.connect(**ConfigService.get_db_config())
    try:
        with connection.cursor() as cursor:
            cursor.execute('''
                SELECT COALESCE(e.isreported, 0), e.clinicaparque_workflow_state,
                       dp.patientid, e.localacc,
                       CASE WHEN pm.modality_count > 1 THEN NULL
                            ELSE COALESCE(pm.modality, NULLIF(btrim(m.externalcode), '')) END,
                       COALESCE(NULLIF(ps.study_date, ''), to_char(e.createdon, 'YYYYMMDD')),
                       COALESCE(NULLIF(btrim(st.description), ''), ps.study_desc)
                FROM nextris.tbexamination e
                JOIN nextris.datapatient dp ON dp.guid = e.idpatient
                LEFT JOIN nextris.isstudytype st ON st.guid = e.studytype_id
                LEFT JOIN nextris.ismodality m ON m.guid = st.modality_id
                LEFT JOIN public.study ps ON ps.study_iuid = e.studyinstanceuid
                LEFT JOIN LATERAL (
                    SELECT count(DISTINCT upper(NULLIF(btrim(s.modality), ''))) AS modality_count,
                           min(upper(NULLIF(btrim(s.modality), ''))) AS modality
                    FROM public.series s
                    WHERE s.study_fk = ps.pk
                      AND upper(btrim(s.modality)) NOT IN ('SR', 'PR', 'KO', 'SEG', 'DOC')
                ) pm ON TRUE
                WHERE e.guid = %s
            ''', (str(exam_id),))
            row = cursor.fetchone()
    finally:
        connection.close()
    if not row:
        raise ReportViewUnavailable('Estudio no encontrado', 'EXAM_NOT_FOUND')
    if row[1] == 'cancelled' or (require_local_finalized and not (row[0] or row[1] == 'already_read')):
        raise ReportViewUnavailable('Este estudio no tiene un informe finalizado disponible')
    try:
        patient_id = positive_integer(row[2])
    except ValueError:
        raise ReportViewUnavailable('El paciente no tiene un identificador válido de Clínica Parque') from None
    accession = str(row[3] or '').strip()
    if external_report_id is not None:
        external_report_id = str(external_report_id).strip()
        if not external_report_id or len(external_report_id) > 100:
            raise ReportViewUnavailable('Identificador de informe inválido', 'INVALID_EXTERNAL_REPORT_ID', 400)
    result = (client or InfoParqueClient()).patient_reports(patient_id)
    if not result['success']:
        raise ReportViewUnavailable(result['error'] or 'No se pudo consultar Clínica Parque',
                                    result['error_code'] or 'INFOPARQUE_UNAVAILABLE', 502)
    if external_report_id is not None:
        return {'source': 'infoparque', 'report': select_external_report_by_id(result['data'], external_report_id)}
    report, method = select_external_report_with_method(result['data'], accession, modality=row[4], study_date=row[5],
                                                       study_description=row[6])
    view = {'source': 'infoparque', 'report': report}
    if method == 'modality_date':
        view['match_method'] = method
    return view


def report_view_text(report):
    """Plain text for sharing, preserving the external report and its appendices."""
    def plain(value):
        parser = _ReportTextParser()
        parser.feed(str(value or ''))
        parser.close()
        return ''.join(parser.parts).strip()

    parts = [report.get('procedimientos'), report.get('fecha'),
             report.get('profesional'), report.get('profesional2'),
             report.get('accession_number')]
    for key, section in report.get('textos', {}).items():
        parts.append(f"{section.get('as') or key}\n{plain(section.get('contenido'))}")
    for appendix in report.get('apendices', []):
        parts.append('\n'.join(filter(None, ['Apéndice', appendix.get('fecha'),
                     appendix.get('motivo'), plain(appendix.get('texto'))])))
    return '\n\n'.join(str(part) for part in parts if part)


def report_view_response(exam_id):
    """HTML reader for existing report links; no local report or PDF is generated."""
    from flask import Response, jsonify

    try:
        report = resolve_report_view(exam_id)['report']
    except ReportViewUnavailable as error:
        return jsonify({'success': False, 'message': str(error), 'code': error.code}), error.status
    response = Response(
        '<!doctype html><html lang="es"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Informe · Clínica Parque</title>'
        '<style>body{font:16px/1.6 system-ui;margin:2rem auto;padding:0 1rem;max-width:60rem}'
        'pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit}</style>'
        '<main><h1>Informe · Clínica Parque</h1><pre>'
        + escape(report_view_text(report)) + '</pre></main></html>',
        mimetype='text/html',
    )
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
