-- NULL identifica reservas históricas medidas en bytes. unidades se conserva
-- como contrapeso temporal y para una reversión al binario anterior.
ALTER TABLE consumo_comercial ADD COLUMN IF NOT EXISTS reserva_tokens bigint
    CHECK (reserva_tokens > 0);
ALTER TABLE consumo_comercial ADD COLUMN IF NOT EXISTS tokens_conciliados bigint
    CHECK (tokens_conciliados >= 0);
