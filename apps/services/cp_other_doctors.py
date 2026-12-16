"""Clínica Parque professional catalogue, independent of authentication users."""

import re

from psycopg2.extras import RealDictCursor


def normalize_rad_id(value):
    value = str(value or '').strip()
    if len(value) > 100 or not re.fullmatch(r'[0-9]+', value) or int(value) <= 0:
        raise ValueError('Rad ID Clínica Parque debe ser un entero mayor que cero (máximo 100 dígitos)')
    return str(int(value))


def check_rad_id_available(cursor, rad_id, *, doctor_id=None, user_id=None):
    """Serialize both management APIs before checking IDs across both catalogues.

    The transaction lock is held until the caller commits or rolls back.
    Existing user IDs may have legacy leading zeros, so compare normalized digits.
    """
    cursor.execute('SELECT pg_advisory_xact_lock(704281028)')
    cursor.execute('''
        SELECT 1 FROM nextris.cp_other_doctors
        WHERE rad_id = %s AND (%s IS NULL OR guid <> %s)
        UNION ALL
        SELECT 1 FROM nextris.tbuser_medical_data
        WHERE integration_id_1 ~ '^[0-9]+$'
          AND ltrim(integration_id_1, '0') = %s
          AND (%s IS NULL OR user_id <> %s)
        LIMIT 1
    ''', (rad_id, doctor_id, doctor_id, rad_id, user_id, user_id))
    if cursor.fetchone():
        raise ValueError('El Rad ID Clínica Parque ya está asignado a otro médico')


def load_professionals(connection):
    """Use distinct identity namespaces so a UUID collision cannot hide a homonym."""
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute('''
            SELECT 'user:' || u.guid AS guid, u.name, u.surname, md.aclaracion_firma,
                   md.matricula_nacional, md.firma_digital, md.firma_habilitada,
                   md.sello_digital, md.integration_id_1 AS rad_id
            FROM nextris.tbuser u
            LEFT JOIN nextris.tbuser_medical_data md ON md.user_id = u.guid
            UNION ALL
            SELECT 'cp:' || guid, name, '', name, NULL, firma_digital, TRUE,
                   sello_digital, rad_id
            FROM nextris.cp_other_doctors
        ''')
        return cursor.fetchall()
