import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest

from app.consumo import AMBITOS, RECURSOS, Consumo, ConsumoBloqueado, Politica, consumo_actual, registrar

pytestmark = pytest.mark.skipif(os.getenv("COMERCIAL_TEST") != "1", reason="PostgreSQL sintético del ejecutor comercial")


async def test_conciliacion_transicion_y_ventana(caplog):
    dsn = os.environ["DATABASE_URL"]
    assert "127.0.0.1:55546/" in dsn
    async with asyncpg.create_pool(dsn) as pool:
        directorio = await pool.fetchval("show data_directory")
        assert "/tmp/comercial-pg-" in directorio.replace("\\", "/")
        migraciones = Path(__file__).resolve().parents[1] / "migrations"
        await pool.execute((migraciones / "011_consumo_comercial.sql").read_text())
        await pool.execute("insert into consumo_comercial(id,organizacion,contacto,conversacion,recurso,unidades,admitido) values($1,'org','c','h','tokens',99,true)", uuid4())
        nueva = (migraciones / "012_reserva_tokens.sql").read_text()
        await pool.execute(nueva)
        await pool.execute(nueva)
        limites = {a: dict.fromkeys(RECURSOS, 100) for a in AMBITOS}
        limites["organizacion"]["tokens"] = 200
        cuenta = Consumo(pool, "org", "c", "h", Politica(4, limites, {}))
        with caplog.at_level("INFO"), pytest.raises(ConsumoBloqueado, match="tokens:contacto"):
            await cuenta.reservar("tokens", 50, reserva_tokens=10)
        assert "unidad=reserva_historica acumulado=99 reserva=50" in caplog.text
        await pool.execute("update consumo_comercial set created_at=now()-interval '5 hours' where reserva_tokens is null")
        a = await cuenta.reservar("tokens", 190, reserva_tokens=91)
        with pytest.raises(ConsumoBloqueado, match="ya_reservada"):
            await cuenta.reservar("tokens", 190, reserva_tokens=91, operacion=a)
        token = consumo_actual.set(cuenta)
        try:
            await registrar(a, SimpleNamespace(cost="0.00012345"))
            with pytest.raises(ConsumoBloqueado, match="tokens:contacto"):
                await cuenta.reservar("tokens", 50, reserva_tokens=20)
            await registrar(a, SimpleNamespace(prompt_tokens=17, completion_tokens=3))
            await registrar(a, SimpleNamespace(total_tokens=1))
            row = await pool.fetchrow("select * from consumo_comercial where id=$1", a)
            assert (row["unidades"], row["reserva_tokens"], row["tokens_conciliados"]) == (190, 91, 20)
            assert str(row["costo_proveedor_usd"]) == "0.00012345"
            resultados = await asyncio.gather(*[cuenta.reservar("tokens", 90, reserva_tokens=45) for _ in range(2)], return_exceptions=True)
            assert sum(isinstance(x, ConsumoBloqueado) for x in resultados) == 1
            assert await pool.fetchval("select sum(coalesce(tokens_conciliados,reserva_tokens)) from consumo_comercial where admitido") == 65
            await pool.execute("update consumo_comercial set created_at=now()-interval '5 hours' where admitido")
            await cuenta.reservar("tokens", 220, reserva_tokens=100)
        finally:
            consumo_actual.reset(token)


@pytest.mark.parametrize(("turnos", "limite", "admitidos"), [
    (10, 1_000_000, 10), (20, 1_000_000, 20), (40, 1_000_000, 35),
    (10, 3_000_000, 10), (20, 3_000_000, 20), (40, 3_000_000, 40),
    (100, 3_000_000, 100), (110, 3_000_000, 105),
])
async def test_ventana_con_carga_observada(turnos, limite, admitidos):
    async with asyncpg.create_pool(os.environ["DATABASE_URL"]) as pool:
        org = f"escenario-{turnos}-{uuid4()}"
        limites = {a: dict.fromkeys(RECURSOS, limite) for a in AMBITOS}
        limites["organizacion"]["tokens"] = 100_000_000 if limite == 3_000_000 else 10_000_000
        cuenta = Consumo(pool, org, "c", "h", Politica(4, limites, {}))
        token = consumo_actual.set(cuenta)
        try:
            for _ in range(turnos):
                try:
                    operacion = await cuenta.reservar("tokens", 60_000, reserva_tokens=29_000)
                except ConsumoBloqueado:
                    break
                await registrar(operacion, SimpleNamespace(total_tokens=28_523))
            total = await pool.fetchval("select count(*) from consumo_comercial where organizacion=$1 and admitido", org)
            assert total == admitidos
        finally:
            consumo_actual.reset(token)
