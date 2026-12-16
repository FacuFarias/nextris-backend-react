ALTER TABLE nextris.clinicaparque_report_queue
    ADD COLUMN IF NOT EXISTS paused_at TIMESTAMP WITHOUT TIME ZONE;
