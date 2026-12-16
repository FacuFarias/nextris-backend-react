ALTER TABLE nextris.clinicaparque_report_queue
    ADD COLUMN IF NOT EXISTS report_payload JSONB;
