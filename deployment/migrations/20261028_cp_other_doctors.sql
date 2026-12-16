BEGIN;

CREATE TABLE IF NOT EXISTS nextris.cp_other_doctors (
    guid VARCHAR(50) PRIMARY KEY,
    name VARCHAR(255) NOT NULL CHECK (btrim(name) <> ''),
    rad_id VARCHAR(100) NOT NULL UNIQUE CHECK (rad_id ~ '^[1-9][0-9]{0,99}$'),
    firma_digital VARCHAR(500),
    sello_digital VARCHAR(500),
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE nextris.cp_other_doctors IS
    'Profesionales de Clínica Parque sin cuenta de usuario, para informes externos.';

COMMIT;
