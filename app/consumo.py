"""Reserva local por intento antes de llamar a proveedores. Sin datos del mensaje."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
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
    def __init__(self, motivo: str, *, vence: datetime | None = None):
        super().__init__(motivo)
        self.vence = vence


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

    async def reservar(self, recurso: str, unidades: int, *, operacion: UUID | None = None, limite_organizacion: int | None = None, reserva_tokens: int | None = None) -> UUID:
        operacion = operacion or uuid4()
        tarifa = self.politica.costo_por_unidad.get(recurso)
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('nea-consumo:' || $1, 0))", self.organizacion)
            if await conn.fetchval("SELECT 1 FROM consumo_comercial WHERE id=$1", operacion):
                raise ConsumoBloqueado(f"{recurso}:ya_reservada")
            filas = await conn.fetch(
                """
                SELECT unidades, reserva_tokens, tokens_conciliados,
                       contacto=$3 AS mismo_contacto, conversacion=$4 AS misma_conversacion,
                       created_at + make_interval(hours => $5) AS vence
                FROM consumo_comercial WHERE organizacion=$1 AND recurso=$2 AND admitido
                  AND created_at > statement_timestamp() - make_interval(hours => $5)
                ORDER BY created_at
                """,
                self.organizacion, recurso, self.contacto, self.conversacion, self.politica.horas,
            )
            bloqueo = None
            for ambito in (AMBITOS if limite_organizacion is None else AMBITOS[:1]):
                vigentes = [fila for fila in filas if ambito == "organizacion" or fila["mismo_contacto" if ambito == "contacto" else "misma_conversacion"]]
                limite = self.politica.limites[ambito][recurso] if limite_organizacion is None else limite_organizacion
                controles = [("unidades", unidades, [(f["unidades"], f["vence"]) for f in vigentes])]
                if reserva_tokens is not None:
                    controles = [("tokens", reserva_tokens, [(f["tokens_conciliados"] if f["tokens_conciliados"] is not None else f["reserva_tokens"], f["vence"]) for f in vigentes if f["reserva_tokens"] is not None])]
                    historicas = [f for f in vigentes if f["reserva_tokens"] is None]
                    if historicas:
                        controles.append(("reserva_historica", unidades, [(f["unidades"], f["vence"]) for f in vigentes]))
                for unidad, solicitud, cargos in controles:
                    acumulado = sum(cargo for cargo, _ in cargos)
                    if acumulado + solicitud <= limite:
                        continue
                    vence = None
                    saldo = acumulado
                    for cargo, fecha in cargos:
                        saldo -= cargo
                        if saldo + solicitud <= limite:
                            vence = fecha
                            break
                    if unidad == "reserva_historica" and solicitud > limite:
                        vence = historicas[-1]["vence"]
                    bloqueo = (ambito, unidad, acumulado, solicitud, vence)
                    break
                if bloqueo:
                    break
            motivo = bloqueo[0] if bloqueo else None
            await conn.execute(
                """
                INSERT INTO consumo_comercial
                  (id,organizacion,contacto,conversacion,recurso,unidades,admitido,motivo,costo_estimado_usd,reserva_tokens,created_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,clock_timestamp())
                """,
                operacion, self.organizacion, self.contacto, self.conversacion, recurso, unidades,
                motivo is None, motivo, tarifa * (reserva_tokens if reserva_tokens is not None else unidades) if tarifa is not None and motivo is None else None, reserva_tokens,
            )
        if bloqueo:
            ambito, unidad, acumulado, solicitud, vence = bloqueo
            logger.info("cuota_bloqueada recurso=%s ambito=%s unidad=%s acumulado=%s reserva=%s motivo=%s recuperacion_estimada=%s", recurso, ambito, unidad, acumulado, solicitud, "limite_ventana", vence.isoformat() if vence else "indeterminada")
            raise ConsumoBloqueado(f"{recurso}:{motivo}", vence=vence)
        return operacion

    async def medir_sintesis(self, recurso: str, unidades: int) -> None:
        await self.pool.execute(
            """INSERT INTO consumo_comercial (id,organizacion,contacto,conversacion,recurso,unidades,admitido)
            VALUES ($1,$2,$3,$4,$5,$6,true)""",
            uuid4(), self.organizacion, self.contacto, self.conversacion, recurso, unidades,
        )


consumo_actual: ContextVar[Consumo | None] = ContextVar("consumo_actual", default=None)


async def reservar(recurso: str, unidades: int = 1, *, reserva_tokens: int | None = None) -> UUID | None:
    cuenta = consumo_actual.get()
    return await cuenta.reservar(recurso, max(1, unidades), reserva_tokens=reserva_tokens) if cuenta else None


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
    if tokens is None:
        entrada, salida = getattr(uso, "prompt_tokens", None), getattr(uso, "completion_tokens", None)
        if type(entrada) is int and type(salida) is int and entrada >= 0 and salida >= 0:
            tokens = entrada + salida
    tokens = tokens if type(tokens) is int and 0 < tokens < 2**63 else None
    try:
        async with cuenta.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('nea-consumo:' || $1, 0))", cuenta.organizacion)
            await conn.execute(
                """UPDATE consumo_comercial SET
                    costo_proveedor_usd=coalesce(costo_proveedor_usd,$2),
                    tokens_proveedor=coalesce(tokens_proveedor,$3),
                    tokens_conciliados=CASE WHEN reserva_tokens IS NOT NULL THEN coalesce(tokens_conciliados,$3) END
                    WHERE id=$1 AND organizacion=$4 AND admitido""",
                operacion, costo, tokens, cuenta.organizacion,
            )
    except Exception:
        logger.warning("Consumo reservado; conciliación del proveedor pendiente para %s", operacion)


def estimar_reserva(mensajes: list[dict], herramientas: list[dict] | None, salida: int) -> tuple[int, int]:
    texto = json.dumps([mensajes, herramientas], ensure_ascii=False)
    # Los bytes de base64 no son tokens de texto. Se reserva por cada imagen.
    limpio, imagenes = re.subn(r"data:image/[^;,]+;base64,[A-Za-z0-9+/=]+", "", texto)
    bytes_texto = len(limpio.encode())
    multimedia = imagenes * 8192
    # Aproximación conservadora para JSON y prosa en español. La respuesta del
    # proveedor aporta la medida definitiva, incluida la entrada cacheada.
    return bytes_texto + multimedia + salida, (bytes_texto + 1) // 2 + multimedia + salida
