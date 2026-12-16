BEGIN;

LOCK TABLE nextris.isseverity IN SHARE ROW EXCLUSIVE MODE;

INSERT INTO nextris.isseverity (guid, description)
SELECT 'f6f507b4-18fb-4ee0-91bd-e0dc0cdeb2b5', 'Urgente'
WHERE NOT EXISTS (
    SELECT 1 FROM nextris.isseverity WHERE description ILIKE '%urgente%'
);

COMMIT;
