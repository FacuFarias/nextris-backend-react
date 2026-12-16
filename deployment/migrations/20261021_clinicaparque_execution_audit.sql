BEGIN;
SET LOCAL lock_timeout = '5s';

-- Snapshot the actual executor independently of the report's signing physician.
-- Historical rows stay NULL: their executor was not recorded.
ALTER TABLE nextris.communication_logs
    ADD COLUMN IF NOT EXISTS executed_by_user_id VARCHAR(50),
    ADD COLUMN IF NOT EXISTS executed_by_name VARCHAR(255),
    ADD COLUMN IF NOT EXISTS executed_by_username VARCHAR(100),
    ADD COLUMN IF NOT EXISTS execution_source VARCHAR(30);

COMMIT;
