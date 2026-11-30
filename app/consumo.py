"""Reserva local por intento antes de llamar a proveedores. Sin datos del mensaje."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import logging
import os
import re
from typing import Any
from uuid import UUID, uuid4


RECURSOS = frozenset({"tokens", "documentos", "imagenes", "transcripcion_segundos", "voz_segundos", "demostraciones"})
AMBITOS = ("organizacion", "contacto", "conversacion")
logger = logging.getLogger(__name__)


class ConsumoBloqueado(RuntimeError):
    pass


@dataclass(frozen=True)
class Politica:
    horas: int
    limites: dict[str, dict[str, int]]
    costo_por_unidad: dict[str, Decimal]

    @classmethod
    def parse(cls, crudo: str) -> Politica:
        d = json.loads(crudo)
        horas = d["horas"]
        limites = d["limites"]
        if type(horas) is not int or not 1 <= horas <= 744:
            raise ValueError("Periodo fuera de rango")
        if set(limites) != set(AMBITOS):
            raise ValueError("Configura los tres ámbitos de consumo")
        for limite in limites.values():
            if set(limite) != RECURSOS or any(type(v) is not int or not 0 <= v <= 1_000_000_000 for v in limite.values()):
                raise ValueError("Configura cada recurso con un entero no negativo")
        costo = {k: Decimal(str(v)) for k, v in d.get("costo_por_unidad_usd", {}).items()}
        if set(costo) - RECURSOS or any(not v.is_finite() or not 0 <= v <= 1 for v in costo.values()):
            raise ValueError("Costo unitario fuera de rango")
        return cls(horas, limites, costo)


def _huella(valor: str) -> str:
    return sha256(valor.encode()).hexdigest()


@dataclass(frozen=True)
class Consumo:
    pool: Any
    organizacion: str
    contacto: str
    conversacion: str
    politica: Politica

    @classmethod
    def del_turno(cls, ctx: Any, identidad: str, hilo: str | None) -> Consumo | None:
        crudo = os.getenv("NEA_CONSUMO_LIMITES")
        if crudo is None:
            return None
        org = (ctx.organizacion or ("", ""))[0] or ctx.settings.crm_organization or "instancia"
        return cls(ctx.store.pool, org, _huella(identidad), _huella(hilo or identidad), Politica.parse(crudo))

    async def reservar(self, recurso: str, unidades: int, *, operacion: UUID | None = None, limite_organizacion: int | None = None) -> UUID:
        operacion = operacion or uuid4()
        tarifa = self.politica.costo_por_unidad.get(recurso)
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('nea-consumo:' || $1, 0))", self.organizacion)
            if limite_organizacion is not None and await conn.fetchval("SELECT 1 FROM consumo_comercial WHERE id=$1", operacion):
                raise ConsumoBloqueado("sintesis:ya_reservada")
            totales = await conn.fetchrow(
                """
                SELECT coalesce(sum(unidades),0) AS organizacion,
                 coalesce(sum(unidades) FILTER (WHERE contacto=$3),0) AS contacto,
                 coalesce(sum(unidades) FILTER (WHERE conversacion=$4),0) AS conversacion
                FROM consumo_comercial WHERE organizacion=$1 AND recurso=$2 AND admitido
                  AND created_at >= clock_timestamp() - make_interval(hours => $5)
                """,
                self.organizacion, recurso, self.contacto, self.conversacion, self.politica.horas,
            )
            if limite_organizacion is not None:
                motivo = "organizacion" if totales["organizacion"] + unidades > limite_organizacion else None
            else:
                motivo = next((a for a in AMBITOS if totales[a] + unidades > self.politica.limites[a][recurso]), None)
            await conn.execute(
                """
                INSERT INTO consumo_comercial
                  (id,organizacion,contacto,conversacion,recurso,unidades,admitido,motivo,costo_estimado_usd)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                """,
                operacion, self.organizacion, self.contacto, self.conversacion, recurso, unidades,
                motivo is None, motivo, tarifa * unidades if tarifa is not None and motivo is None else None,
            )
        if motivo:
            raise ConsumoBloqueado(f"{recurso}:{motivo}")
        return operacion

    async def medir_sintesis(self, recurso: str, unidades: int) -> None:
        await self.pool.execute(
            """INSERT INTO consumo_comercial (id,organizacion,contacto,conversacion,recurso,unidades,admitido)
            VALUES ($1,$2,$3,$4,$5,$6,true)""",
            uuid4(), self.organizacion, self.contacto, self.conversacion, recurso, unidades,
        )


consumo_actual: ContextVar[Consumo | None] = ContextVar("consumo_actual", default=None)


async def reservar(recurso: str, unidades: int = 1) -> UUID | None:
    cuenta = consumo_actual.get()
    return await cuenta.reservar(recurso, max(1, unidades)) if cuenta else None


async def registrar(operacion: UUID | None, uso: Any) -> None:
    cuenta = consumo_actual.get()
    if not cuenta or not operacion or uso is None:
        return
    valor = getattr(uso, "cost", None)
    try:
        costo = Decimal(str(valor)) if valor is not None else None
    except InvalidOperation:
        costo = None
    if costo is not None and (not costo.is_finite() or not 0 <= costo < 100_000_000):
        costo = None
    tokens = getattr(uso, "total_tokens", None)
    try:
        await cuenta.pool.execute(
            "UPDATE consumo_comercial SET costo_proveedor_usd=$2,tokens_proveedor=$3 WHERE id=$1 AND organizacion=$4",
            operacion, costo, tokens if type(tokens) is int and 0 <= tokens < 2**63 else None, cuenta.organizacion,
        )
    except Exception:
        logger.warning("Consumo reservado; conciliación del proveedor pendiente para %s", operacion)


def tokens_estimados(mensajes: list[dict], herramientas: list[dict] | None, salida: int) -> int:
    texto = json.dumps([mensajes, herramientas], ensure_ascii=False)
    # Los bytes de base64 no son tokens de texto. Se reserva por cada imagen.
    limpio, imagenes = re.subn(r"data:image/[^;,]+;base64,[A-Za-z0-9+/=]+", "", texto)
    return len(limpio.encode()) + imagenes * 8192 + salida
