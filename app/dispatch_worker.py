"""One bounded consumer per process; PostgreSQL serializes each organization."""
from __future__ import annotations

import os
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.crm import CrmError
from app.demo_contract import has_demo_scope
from app.dispatch_store import DispatchDeferred
from app.multiorg import organizacion_del_despacho

logger = logging.getLogger("nea.dispatch.worker")


async def handoff(ctx: Any, payload: dict[str, Any]) -> None:
    if has_demo_scope(payload):
        raise ValueError("demo_must_not_handoff_commercial")
    client = ctx.crm
    if ctx.settings.multi_org:
        org = organizacion_del_despacho(payload)
        if org is None or ctx.registro is None:
            raise ValueError("missing dispatch organization")
        client = ctx.registro.cliente(*org)
    await client.post_handoff(payload["conversation"]["id"], "error")


async def drain_one(ctx: Any) -> bool:
    from app.dispatch import EVENTO_OLVIDO, _procesar, olvidar
    async with ctx.store.claim_dispatch() as job:
        if job is None:
            return False

        conversacion = job.payload.get("conversation") or {}
        seguimiento = not has_demo_scope(job.payload) and isinstance(job.payload.get("seguimiento"), dict)
        comercial = (
            not getattr(ctx.settings, "cloud_mode", False) and conversacion.get("test") is not True
            and os.getenv("NEA_COMERCIAL_V1_ENABLED") == "true"
            and not has_demo_scope(job.payload)
        )

        async def fallo_operativo(motivo: str) -> None:
            if comercial:
                logger.error("dispatch_comercial_fallo dispatch_id=%s motivo=%s",
                             job.payload.get("dispatchId"), motivo)
            else:
                await handoff(ctx, job.payload)

        async def execute() -> None:
            if seguimiento:
                from app.followup import procesar_seguimiento
                await procesar_seguimiento(ctx,job.payload)
                return
            if has_demo_scope(job.payload):
                if os.environ.get("DEMO_CONSUMER_ENABLED") != "true":
                    raise ValueError("demo_capability_unavailable")
                from app.demo_consumer import process_demo
                await process_demo(ctx,job.payload)
                return
            if job.payload.get("type") == EVENTO_OLVIDO:
                # Not a turn: nothing to hand off, and replaying it is safe.
                await olvidar(ctx, job.payload)
                return
            expires = job.payload.get("expiresAt")
            expired = bool(expires and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= datetime.now(timezone.utc))
            if job.recovery or expired:
                await fallo_operativo("recuperado" if job.recovery else "vencido")
            else:
                try:
                    await _procesar(ctx, job.payload, durable=True)
                except Exception:
                    logger.exception("dispatch failed without replay")
                    await fallo_operativo("excepcion")

        task = asyncio.create_task(execute())
        try:
            async with asyncio.timeout(getattr(ctx.settings, "dispatch_turn_timeout_seconds", 300)):
                while not task.done():
                    await asyncio.wait({task}, timeout=20)
                    if not task.done():
                        await job.heartbeat()
                await task
        except DispatchDeferred as exc:
            if not seguimiento:
                raise
            await job.defer(exc.until)
            return True
        except CrmError:
            if not seguimiento:
                raise
            await job.defer(datetime.now(timezone.utc)+timedelta(minutes=3))
            return True
        except TimeoutError:
            if seguimiento:
                # Keep the durable claim recoverable. Vocero limits inference
                # attempts and owns the idempotent result.
                logger.warning("seguimiento agota tiempo dispatch_id=%s", job.payload.get("dispatchId"))
                await job.defer(datetime.now(timezone.utc)+timedelta(minutes=3))
                return True
            if not comercial:
                raise
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fallo_operativo("timeout")
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await job.finish()
        return True


async def run(ctx: Any) -> None:
    while True:
        try:
            if await drain_one(ctx):
                continue
        except Exception:
            logger.exception("dispatch remains durable for recovery")
        ctx.dispatch_wake.clear()
        try:
            await asyncio.wait_for(ctx.dispatch_wake.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
