"""Persistent queue for delayed Clínica Parque report transmissions.

The queue lives in PostgreSQL so it is safe to use with multiple Gunicorn
workers and survives an application restart.
"""

import json
import threading
import time
import uuid
from datetime import datetime, timedelta

import psycopg2

from apps.home.services.config_service import ConfigService


DEFAULT_DELAY_MINUTES = 15
POLL_INTERVAL_SECONDS = 10
MAX_ATTEMPTS = 5

_worker_started = False
_worker_lock = threading.Lock()


def _db_config():
    return ConfigService.get_db_config()


def ensure_report_queue_table(connection):
    """Create the queue table and indexes when the deployment has not run SQL yet."""
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS nextris.clinicaparque_report_queue (
                id UUID PRIMARY KEY,
                exam_id VARCHAR(100) NOT NULL,
                scheduled_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                locked_at TIMESTAMP WITHOUT TIME ZONE,
                created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                sent_at TIMESTAMP WITHOUT TIME ZONE
            )
            """
        )
        cursor.execute("ALTER TABLE nextris.clinicaparque_report_queue ADD COLUMN IF NOT EXISTS paused_at TIMESTAMP WITHOUT TIME ZONE")
        cursor.execute("ALTER TABLE nextris.clinicaparque_report_queue ADD COLUMN IF NOT EXISTS report_payload JSONB")
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cp_report_queue_pending
            ON nextris.clinicaparque_report_queue (scheduled_at)
            WHERE status = 'pending'
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cp_report_queue_exam_status
            ON nextris.clinicaparque_report_queue (exam_id, status)
            """
        )
        connection.commit()
    finally:
        cursor.close()


def _get_delay_minutes(connection):
    """Read the configured delay, falling back safely for older databases."""
    cursor = connection.cursor()
    try:
        try:
            cursor.execute("SAVEPOINT report_delay_read")
            cursor.execute(
                """
                SELECT report_send_delay_minutes
                FROM nextris.app_config
                WHERE id = 1
                """
            )
            value = cursor.fetchone()
            value = value[0] if value else DEFAULT_DELAY_MINUTES
            cursor.execute("RELEASE SAVEPOINT report_delay_read")
        except psycopg2.Error:
            cursor.execute("ROLLBACK TO SAVEPOINT report_delay_read")
            cursor.execute("RELEASE SAVEPOINT report_delay_read")
            value = DEFAULT_DELAY_MINUTES

        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return DEFAULT_DELAY_MINUTES
    finally:
        cursor.close()


def enqueue_report_send(exam_id, connection=None):
    """Schedule the report transmission after the configured delay.

    When a connection is supplied, the queue row is written in the caller's
    transaction. This makes signing and scheduling atomic.
    """
    owns_connection = connection is None
    if owns_connection:
        connection = psycopg2.connect(**_db_config())

    try:
        if owns_connection:
            ensure_report_queue_table(connection)
        # ensure_report_queue_table commits its DDL. The caller's transaction
        # is intentionally restarted before the queue row is written.
        from apps.api.clinicaparque import _send_report_to_external
        preview = _send_report_to_external(str(exam_id), connection=connection, preview_only=True)
        report_payload = json.dumps(preview.get('payload')) if preview.get('payload') else None
        delay_minutes = _get_delay_minutes(connection)
        scheduled_at = datetime.now() + timedelta(minutes=delay_minutes)
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT id
                FROM nextris.clinicaparque_report_queue
                WHERE exam_id = %s AND status IN ('pending', 'processing', 'paused')
                FOR UPDATE
                """,
                (str(exam_id),),
            )
            existing = cursor.fetchone()
            if existing:
                cursor.execute(
                    """
                    UPDATE nextris.clinicaparque_report_queue
                    SET scheduled_at = %s,
                        report_payload = %s::jsonb,
                        status = CASE WHEN status = 'paused' THEN 'paused' ELSE 'pending' END,
                        paused_at = CASE WHEN status = 'paused' THEN NOW() ELSE NULL END,
                        attempts = 0,
                        last_error = NULL,
                        locked_at = NULL,
                        sent_at = NULL
                    WHERE id = %s
                    """,
                    (scheduled_at, report_payload, existing[0]),
                )
                queue_id = existing[0]
            else:
                queue_id = uuid.uuid4()
                cursor.execute(
                    """
                    INSERT INTO nextris.clinicaparque_report_queue
                        (id, exam_id, scheduled_at, report_payload)
                    VALUES (%s, %s, %s, %s::jsonb)
                    """,
                    (queue_id, str(exam_id), scheduled_at, report_payload),
                )
            if owns_connection:
                connection.commit()
            return {
                'queue_id': str(queue_id),
                'delay_minutes': delay_minutes,
                'scheduled_at': scheduled_at.isoformat(),
            }
        finally:
            cursor.close()
    except Exception:
        if owns_connection:
            connection.rollback()
        raise
    finally:
        if owns_connection:
            connection.close()


def _claim_next(connection):
    cursor = connection.cursor()
    try:
        # Allow another worker to retry an item if the process that claimed it
        # disappeared while the external request was in flight.
        cursor.execute(
            """
            UPDATE nextris.clinicaparque_report_queue
            SET status = 'pending', locked_at = NULL
            WHERE status = 'processing'
              AND locked_at < NOW() - INTERVAL '15 minutes'
            """
        )
        cursor.execute(
            """
            UPDATE nextris.clinicaparque_report_queue AS queue
            SET status = 'processing',
                attempts = queue.attempts + 1,
                locked_at = NOW()
            WHERE queue.id = (
                SELECT id
                FROM nextris.clinicaparque_report_queue
                WHERE status = 'pending' AND scheduled_at <= NOW()
                ORDER BY scheduled_at, created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING queue.id, queue.exam_id, queue.report_payload
            """
        )
        row = cursor.fetchone()
        connection.commit()
        return row
    finally:
        cursor.close()


def _finish(connection, queue_id, success, error=None):
    cursor = connection.cursor()
    try:
        if success:
            cursor.execute(
                """
                UPDATE nextris.clinicaparque_report_queue
                SET status = 'sent', sent_at = NOW(), locked_at = NULL,
                    last_error = NULL
                WHERE id = %s
                """,
                (queue_id,),
            )
        else:
            cursor.execute(
                """
                UPDATE nextris.clinicaparque_report_queue
                SET status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'pending' END,
                    scheduled_at = CASE WHEN attempts >= %s THEN scheduled_at
                        ELSE NOW() + INTERVAL '5 minutes' END,
                    locked_at = NULL,
                    last_error = %s
                WHERE id = %s
                """,
                (MAX_ATTEMPTS, MAX_ATTEMPTS, str(error or 'Error desconocido'), queue_id),
            )
        connection.commit()
    finally:
        cursor.close()


def _process_one():
    connection = psycopg2.connect(**_db_config())
    try:
        ensure_report_queue_table(connection)
        row = _claim_next(connection)
        if not row:
            return False

        queue_id, exam_id, report_payload = row
        try:
            from apps.api.clinicaparque import _send_report_to_external

            result = _send_report_to_external(str(exam_id), execution_source='timer', queue_id=str(queue_id), payload_override=report_payload)
            _finish(connection, queue_id, bool(result.get('success')), result.get('error'))
        except Exception as error:
            _finish(connection, queue_id, False, error)
        return True
    finally:
        connection.close()


def send_queued_report_now(queue_id, version="latest"):
    """Claim the delivery atomically so the timer cannot send it as well."""
    if version not in ('same', 'latest'):
        raise ValueError('Versión de reporte inválida')
    connection = psycopg2.connect(**_db_config())
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                UPDATE nextris.clinicaparque_report_queue
                SET status = 'processing', attempts = 1, locked_at = NOW(), paused_at = NULL,
                    report_payload = CASE WHEN %s = 'latest' THEN NULL ELSE report_payload END
                WHERE id = %s AND status IN ('pending', 'failed', 'cancelled', 'paused')
                  AND (%s = 'latest' OR report_payload IS NOT NULL)
                RETURNING exam_id, report_payload
                """,
                (version, str(queue_id), version),
            )
            row = cursor.fetchone()
            connection.commit()
        finally:
            cursor.close()
        if not row:
            return None
        try:
            from apps.api.clinicaparque import _send_report_to_external

            result = _send_report_to_external(str(row[0]), payload_override=row[1] if version == 'same' else None, queue_id=str(queue_id))
        except Exception as error:
            _finish(connection, str(queue_id), False, error)
            raise
        _finish(connection, str(queue_id), bool(result.get('success')), result.get('error'))
        return result
    finally:
        connection.close()


def cancel_queued_report(queue_id):
    """Cancel only an unclaimed delivery; an in-flight send cannot be stopped."""
    connection = psycopg2.connect(**_db_config())
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT exam_id, report_payload FROM nextris.clinicaparque_report_queue WHERE id = %s AND status IN ('pending', 'failed', 'paused') FOR UPDATE", (str(queue_id),))
            row = cursor.fetchone()
            if row and not row[1]:
                from apps.api.clinicaparque import _send_report_to_external
                preview = _send_report_to_external(str(row[0]), connection=connection, preview_only=True)
                if preview.get('payload'):
                    cursor.execute("UPDATE nextris.clinicaparque_report_queue SET report_payload = %s::jsonb WHERE id = %s", (json.dumps(preview['payload']), str(queue_id)))
            cursor.execute(
                """
                UPDATE nextris.clinicaparque_report_queue
                SET status = 'cancelled', locked_at = NULL
                WHERE id = %s AND status IN ('pending', 'failed', 'paused')
                RETURNING id
                """,
                (str(queue_id),),
            )
            cancelled = cursor.fetchone() is not None
            connection.commit()
            return cancelled
        finally:
            cursor.close()
    finally:
        connection.close()


def set_queued_report_paused(queue_id, paused):
    """Freeze/resume the remaining delay atomically against worker claims."""
    connection = psycopg2.connect(**_db_config())
    try:
        cursor = connection.cursor()
        try:
            if paused:
                cursor.execute(
                    """
                    UPDATE nextris.clinicaparque_report_queue
                    SET status = 'paused', paused_at = NOW(), locked_at = NULL
                    WHERE id = %s AND status = 'pending'
                    RETURNING id
                    """, (str(queue_id),),
                )
            else:
                cursor.execute(
                    """
                    UPDATE nextris.clinicaparque_report_queue
                    SET status = 'pending',
                        scheduled_at = NOW() + GREATEST(scheduled_at - paused_at, INTERVAL '0 seconds'),
                        paused_at = NULL
                    WHERE id = %s AND status = 'paused'
                    RETURNING id
                    """, (str(queue_id),),
                )
            changed = cursor.fetchone() is not None
            connection.commit()
            return changed
        finally:
            cursor.close()
    finally:
        connection.close()


def _worker_loop():
    while True:
        try:
            _process_one()
        except Exception as error:
            print(f"[CLINICAPARQUE QUEUE] Error procesando cola: {error}")
        time.sleep(POLL_INTERVAL_SECONDS)


def start_report_queue_worker():
    """Start one daemon worker per application process.

    PostgreSQL row locking makes multiple Gunicorn workers safe: only one
    worker can claim a pending queue item.
    """
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        try:
            connection = psycopg2.connect(**_db_config())
            try:
                from apps.home.services.app_config_service import ensure_app_config_table

                ensure_app_config_table(connection)
                ensure_report_queue_table(connection)
            finally:
                connection.close()
        except Exception as error:
            # The worker will retry on its next loop once PostgreSQL is ready.
            print(f"[CLINICAPARQUE QUEUE] No se pudo inicializar la cola: {error}")
        _worker_started = True
        worker = threading.Thread(
            target=_worker_loop,
            name='clinicaparque-report-queue',
            daemon=True,
        )
        worker.start()
