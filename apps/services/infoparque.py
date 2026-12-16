"""InfoParque PACS client and read-time history reconciliation.

No application startup, database writes or workers are performed by this module.
"""

import os
import re
from datetime import datetime, timezone
from html.parser import HTMLParser

import requests


REPORTS_PATH = '/api/pacsv1/informes'


class _ReportTextParser(HTMLParser):
    """Keep clinical text and line boundaries, without HTML formatting."""

    blocks = {'p', 'div', 'li', 'ul', 'ol', 'blockquote', 'pre', 'tr',
              'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def boundary(self):
        if self.parts and not self.parts[-1].endswith('\n'):
            self.parts.append('\n')

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag == 'br':
            self.parts.append('\n')
        elif tag in self.blocks:
            self.boundary()
        elif tag in {'td', 'th'} and self.parts and not self.parts[-1].endswith((' ', '\n')):
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == 'p':
            # Each paragraph contributes its own line ending, including empty
            # paragraphs used by the editor to separate report sections.
            self.parts.append('\n')
        elif tag in self.blocks:
            self.boundary()

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _report_plain_text(value):
    if not isinstance(value, str):
        return ''
    parser = _ReportTextParser()
    parser.feed(value)
    parser.close()
    text = ''.join(parser.parts).replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace('\u200b', '').replace('\xa0', ' ')
    # Also covers historical signatures and brackets encoded as HTML entities.
    text = text.replace('[', '').replace(']', '')
    return re.sub(r'[^\S\n]+', ' ', text).strip()


def positive_integer(value):
    text = str(value or '').strip()
    if not re.fullmatch(r'[0-9]+', text) or int(text) <= 0:
        raise ValueError('Se requiere un identificador entero mayor que cero')
    return int(text)


def _report_section_text(value, field):
    """Remove template section labels only at the start of a text line."""
    text = _report_plain_text(value)
    labels = {
        'study_reason': r'(?:motivo|raz[oó]n)\s+(?:del\s+)?estudio',
        'content': r'hallazgos',
        'conclusion': r'impresiones|impreisones',
    }
    # A colon or a complete heading line distinguishes labels from clinical prose.
    return re.sub(
        rf'(?im)^[^\S\n]*(?:{labels[field]})[^\S\n]*(?::[^\S\n]*|(?=\n|$))',
        '', text,
    ).strip()


def build_report_payload(order_id, accession_number, integration_id_1, procedure_code,
                         fields, laterality=None):
    """Translate canonical fields using the author's Clínica Parque identifier."""
    required = {'orderId': order_id, 'accession_number': accession_number}
    payload = {}
    for key, value in required.items():
        if value is None or not str(value).strip():
            raise ValueError(f'{key} es obligatorio para enviar a InfoParque')
        payload[key] = str(value).strip()
    try:
        payload['rad_id'] = positive_integer(integration_id_1)
    except ValueError as exc:
        raise ValueError('Configure Rad ID Clínica Parque (integration_id_1) del médico autor con un entero mayor que cero') from exc
    try:
        payload['procedure_code'] = positive_integer(procedure_code)
    except ValueError as exc:
        raise ValueError('procedure_code debe ser un entero mayor que cero') from exc
    report = {}
    for local, external in (('study_reason', 'motivo'), ('content', 'relato'), ('conclusion', 'conclusion')):
        value = _report_section_text(fields.get(local), local)
        if not value:
            raise ValueError(f'report.{external} debe contener texto')
        report[external] = value
    payload['report'] = report
    if laterality is not None and str(laterality).strip():
        mapping = {'D': 'D', 'DERECHA': 'D', 'I': 'I', 'IZQUIERDA': 'I', 'B': 'B', 'BILATERAL': 'B'}
        code = mapping.get(str(laterality).strip().upper())
        if not code:
            raise ValueError('Lateralidad no reconocida para InfoParque')
        payload['lateralidad'] = code
    return payload


def _valid_history(data):
    if not isinstance(data, list):
        return False
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get('id_informe'), (int, str)):
            return False
        if not str(item['id_informe']).strip():
            return False
        if not isinstance(item.get('textos', {}), dict) or not isinstance(item.get('apendices', []), list):
            return False
        if any(not isinstance(section, dict) or not isinstance(section.get('contenido', ''), str)
               or not isinstance(section.get('as', ''), str) for section in item.get('textos', {}).values()):
            return False
        if any(not isinstance(appendix, dict) or any(not isinstance(appendix.get(key, ''), str)
               for key in ('fecha', 'motivo', 'texto')) for appendix in item.get('apendices', [])):
            return False
        if any(value is not None and not isinstance(value, str) for key, value in item.items()
               if key in ('fecha', 'profesional', 'profesional2', 'procedimientos', 'solicitante',
                          'accession_number', 'categoria', 'modalidad', 'materiales')):
            return False
    return True


class InfoParqueClient:
    def __init__(self, base_url=None, token=None, transport=None):
        self.base_url = (base_url or os.getenv('INFOPARQUE_BASE_URL') or 'http://192.168.0.237').rstrip('/')
        self.token = token if token is not None else os.getenv('INFOPARQUE_TOKEN', '')
        self.transport = transport or requests.request

    def _request(self, method, path, payload=None):
        if not self.token.strip():
            return self._failure(0, 'INFOPARQUE_NOT_CONFIGURED', 'Falta configurar INFOPARQUE_TOKEN')
        headers = {'Authorization': f'Bearer {self.token}', 'Accept': 'application/json'}
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        try:
            response = self.transport(method, self.base_url + path, headers=headers,
                                      json=payload, timeout=10 if method == 'GET' else 30,
                                      allow_redirects=False)
        except requests.RequestException:
            return self._failure(0, 'INFOPARQUE_UNAVAILABLE', 'No se pudo conectar con InfoParque')
        try:
            body = response.json()
        except ValueError:
            return self._failure(response.status_code, 'INFOPARQUE_INVALID_RESPONSE', 'Respuesta no JSON de InfoParque',
                                 {'raw_response': response.text[:2000]})
        if not isinstance(body, dict):
            return self._failure(response.status_code, 'INFOPARQUE_INVALID_RESPONSE', 'Respuesta inválida de InfoParque', body)
        if response.status_code != 200 or body.get('success') is not True or body.get('status') != 200:
            error = body.get('error') if isinstance(body.get('error'), dict) else {}
            return self._failure(response.status_code, error.get('code') or 'INFOPARQUE_ERROR',
                                 error.get('message') or 'InfoParque rechazó la solicitud', body)
        return {'success': True, 'external_status': response.status_code, 'data': body.get('data'),
                'response_body': body, 'error': None, 'error_code': None}

    @staticmethod
    def _failure(status, code, message, body=None):
        return {'success': False, 'external_status': status, 'data': None,
                'response_body': body, 'error_code': code, 'error': message}

    def patient_reports(self, patient_id):
        patient_id = positive_integer(patient_id)
        result = self._request('GET', f'/api/pacsv1/pacientes/{patient_id}/informes')
        if result['success'] and not _valid_history(result['data']):
            return self._failure(200, 'INFOPARQUE_INVALID_RESPONSE', 'Historial inválido de InfoParque', result['response_body'])
        return result

    def send_report(self, payload):
        result = self._request('POST', REPORTS_PATH, payload)
        if result['success']:
            data = result['data']
            if result['response_body'].get('action') != 'completed' or not isinstance(data, dict) or data.get('accession_number') != payload['accession_number']:
                return self._failure(200, 'INFOPARQUE_INVALID_RESPONSE', 'InfoParque no confirmó el informe enviado', result['response_body'])
        return result


def _date_key(value):
    if not value:
        return float('-inf')
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        for fmt in ('%d/%m/%Y %H:%M', '%d/%m/%Y'):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return float('-inf')
    return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()


def combine_history(local_history, external_history):
    """Inputs belong to one patient. External reports replace local display only."""
    local = [dict(item, id=f"nextris:{item['guid']}", source='nextris', local_exam_id=item['guid'])
             for item in local_history]
    matches = {}
    for item in local:
        accession = str(item.get('accession_number') or '').strip()
        if accession:
            matches.setdefault(accession, item)
    remote = []
    seen_ids = set()
    external_accessions = set()
    for report in external_history:
        report_id = str(report['id_informe'])
        if report_id in seen_ids:
            continue
        seen_ids.add(report_id)
        accession = str(report.get('accession_number') or '').strip()
        if accession:
            external_accessions.add(accession)
        linked = matches.get(accession, {})
        remote.append({
            'id': f'infoparque:{report_id}', 'source': 'infoparque',
            'guid': linked.get('guid'), 'local_exam_id': linked.get('guid'),
            'id_informe': report['id_informe'], 'accession_number': accession,
            'estudio': report.get('procedimientos') or 'Sin descripción',
            'medico_autor': report.get('profesional') or 'No asignado',
            'medico_referente': report.get('solicitante') or 'No asignado',
            'fecha': report.get('fecha') or '', 'modalidad': report.get('modalidad') or 'N/A',
            'con_imagen': linked.get('con_imagen', 'No'), 'isreported': 1, 'report_available': True,
            'ubicacion': linked.get('ubicacion', 'InfoParque'),
            'hidden_in_portal': linked.get('hidden_in_portal', 0),
            'studyinstanceuid': linked.get('studyinstanceuid'), 'external_report': report,
        })
    combined = remote + [item for item in local if str(item.get('accession_number') or '').strip() not in external_accessions]
    return sorted(combined, key=lambda item: _date_key(item.get('fecha')), reverse=True)
