CREATE TABLE IF NOT EXISTS consumo_comercial (
    id uuid PRIMARY KEY,
    organizacion text NOT NULL,
    contacto text NOT NULL,
    conversacion text NOT NULL,
    recurso text NOT NULL,
    unidades bigint NOT NULL CHECK (unidades > 0),
    admitido boolean NOT NULL,
    motivo text,
    costo_estimado_usd numeric(18,8),
    costo_proveedor_usd numeric(18,8),
    tokens_proveedor bigint,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS consumo_comercial_periodo
    ON consumo_comercial (organizacion, recurso, created_at) WHERE admitido;
