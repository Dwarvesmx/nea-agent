"""Seguimiento: UN empujón suave si el lead se quedó callado.

Loop asyncio cada 60 s. Un empujón a las `FOLLOWUP_HOURS` (default 4) si la
fase lo amerita (hubo conversación, sin resultado, sin handoff). `followup_sent`
se marca ANTES de enviar: a lo sumo uno, incluso con crash a media operación.
Ventana cerrada o IA pausada → se omite con log (v1 no maneja plantillas).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from app.crm import CrmConflict, CrmError, es_caida
from app.dispatch_store import DispatchDeferred
from app.formato import a_whatsapp
from app.llm import LlmExhausted
from app.profile import resolve_profile
from app.prompt import FOLLOWUP_INSTRUCTION, build_system_prompt, zona_del_negocio
from app.state import AppContext, Conversation, utcnow
from app.multiorg import ctx_de_organizacion
from app.turn import conversation_lock
from app.turn import _agent_tz
from app.config import canonical_identity
from app.consumo import Consumo, ConsumoBloqueado, consumo_actual

logger = logging.getLogger("nea.followup")


class FollowupWorker:
    INTERVAL = 60.0

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.INTERVAL)
            try:
                await self.tick()
            except Exception:
                logger.exception("followup: fallo en el barrido")

    async def tick(self, now: datetime | None = None) -> None:
        if self._ctx.settings.cloud_mode or os.getenv("NEA_COMERCIAL_V1_ENABLED") == "true":
            return  # Cloud coordination is opt-in and durable in the CRM, never a second sender.
        now = now or utcnow()
        for conv in await self._ctx.store.due_followups(now):
            # Claim atómico ANTES de enviar: jamás un segundo empujón.
            if not await self._ctx.store.claim_followup(conv.id):
                continue
            try:
                # Mismo candado que los turnos: sin él, el empujón puede salir
                # encimado con la respuesta de un turno vivo (dos mensajes del
                # agente a la vez). El valor se copia ANTES del candado porque
                # el Store puede devolver el mismo objeto vivo (MemoryStore) y
                # compararlo contra sí mismo no detectaría nada.
                ultimo_inbound = conv.last_inbound_at
                # De quién es esta conversación. El seguimiento despierta
                # horas después del turno, cuando ya no hay despacho del que
                # sacarlo: sale de la fila misma.
                ctx = ctx_de_organizacion(
                    self._ctx, conv.organization_id, conv.organization_slug
                )
                if ctx is None:
                    logger.error(
                        "followup %s: sin organización conocida — omitido",
                        conv.wa_identity,
                    )
                    continue
                async with conversation_lock(self._ctx, conv.wa_identity):
                    await self._push(ctx, conv, ultimo_inbound)
            except Exception:
                logger.exception(
                    "followup de %s falló — queda consumido (a lo sumo uno)",
                    conv.wa_identity,
                )

    async def _push(
        self,
        ctx: AppContext,
        conv: Conversation,
        ultimo_inbound: datetime | None,
    ) -> None:
        # Si mientras esperábamos el candado el lead escribió, el empujón sobra:
        # ya hay conversación viva y "¿seguimos?" quedaría fuera de lugar.
        fresca = await ctx.store.get_or_create_conversation(
            conv.wa_identity, conv.organization_id, conv.organization_slug
        )
        if fresca.last_inbound_at != ultimo_inbound:
            logger.info(
                "followup %s: el lead escribió mientras tanto — omitido",
                conv.wa_identity,
            )
            return
        # Tras un reinicio, el cliente del CRM no recuerda qué conversación
        # es cuál —esa memoria la llena el despacho, y aquí no hay despacho—,
        # así que se la devolvemos desde lo que Nea sí guardó. Sin esto, todo
        # seguimiento posterior a un redespliegue se omitía por "sin contexto".
        registrar = getattr(ctx.crm, "registrar", None)
        if callable(registrar) and conv.crm_conversation_id:
            registrar(conv.wa_identity, conv.crm_conversation_id)

        try:
            context = await ctx.crm.get_context(conv.wa_identity)
        except CrmError as exc:
            logger.warning("followup %s: CRM inaccesible (%s) — omitido", conv.wa_identity, exc)
            return
        if context is None:
            logger.warning("followup %s: sin contexto — omitido", conv.wa_identity)
            return
        info = context.get("conversation") or {}
        crm_conv_id = info.get("id") or conv.crm_conversation_id
        if not crm_conv_id:
            logger.warning("followup %s: sin conversationId — omitido", conv.wa_identity)
            return
        if not info.get("aiEnabled", False):
            logger.info("followup %s: IA pausada — omitido", conv.wa_identity)
            return
        if not info.get("windowOpen", False):
            logger.info(
                "followup %s: ventana de 24 h cerrada — omitido con registro",
                conv.wa_identity,
            )
            return

        # El empujón se piensa a cuenta de SU miembro, igual que el turno: por
        # el CRM, con la credencial de esta organización. Si el CRM no ofrece
        # pensar, no se piensa — usar la llave del entorno le cobraría al
        # dueño de la plataforma el consumo de sus miembros.
        if ctx.settings.multi_org:
            config_ia = getattr(ctx.crm, "credenciales_llm", lambda: None)()
            if not config_ia:
                logger.warning(
                    "followup %s: el CRM no ofrece IA — omitido",
                    conv.wa_identity,
                )
                return
            if ctx.registro is None:
                logger.warning("followup %s: sin registro de organización — omitido", conv.wa_identity)
                return
            ctx = replace(
                ctx,
                llm=ctx.registro.llm(
                    conv.organization_id,
                    conv.organization_slug,
                    config_ia,
                    ctx.settings,
                ),
            )

        system = build_system_prompt(
            profile=await resolve_profile(ctx),
            context=context,
            conv=conv,
            offered=[],
            tz=zona_del_negocio(context, _agent_tz(ctx.settings)),
            recordatorios=bool(getattr(ctx.crm, "supports_agenda_v2", False)),
        )
        history = await ctx.store.recent_messages(
            conv.id, ctx.settings.history_window
        )
        messages: list[dict[str, Any]] = (
            [{"role": "system", "content": system}]
            + [{"role": m.role, "content": m.content} for m in history]
            + [{"role": "system", "content": FOLLOWUP_INSTRUCTION}]
        )
        try:
            reply = await ctx.llm.complete(messages, tools=None)
        except LlmExhausted as exc:
            logger.warning("followup %s: LLM agotado (%s) — omitido", conv.wa_identity, exc)
            return
        # Igual que el turno: WhatsApp no pinta Markdown (app/formato.py), y
        # el historial guarda lo que el lead de verdad recibió.
        text = a_whatsapp((reply.content or "").strip())
        if not text:
            logger.warning("followup %s: LLM sin texto — omitido", conv.wa_identity)
            return
        import os
        if os.getenv("NEA_DURABLE_RESPONSE_IDS", "false").lower() == "true":
            from app.turn import _send
            if not await _send(ctx, conv.id, str(crm_conv_id), text):
                return
        else:
            try:
                await ctx.crm.send_message(str(crm_conv_id), text)
            except CrmConflict as exc:
                logger.info("followup %s: bloqueado por el CRM (%s)", conv.wa_identity, exc.code)
                return
            except CrmError as exc:
                logger.warning("followup %s: envío falló (%s)", conv.wa_identity, exc)
                return
        await ctx.store.add_message(conv.id, "assistant", text)
        logger.info("followup %s: empujón único enviado", conv.wa_identity)


async def procesar_seguimiento(ctx:AppContext, payload:dict[str,Any]) -> None:
    """Genera una propuesta de texto. Solo Vocero decide si puede encolarla."""
    if ctx.settings.cloud_mode or ctx.settings.multi_org or os.getenv("NEA_COMERCIAL_V1_ENABLED")!="true":
        return
    hilo=payload["conversation"]["id"]
    identidad=payload["contact"]["identity"]
    tarea=payload["dispatchId"]
    contexto=payload["seguimiento"]
    crm=ctx.crm
    registrar=getattr(crm,"registrar",None)
    if callable(registrar):
        registrar(identidad,hilo)

    async def comando(action:str, **datos):
        response=await crm._request("POST","/api/bot/comercial",json={
            "action":action,"requestKey":tarea,"conversationId":hilo,"dispatchId":tarea,**datos,
        })
        if es_caida(response.status_code):
            raise CrmError("Vocero no confirmó el estado del seguimiento")
        return response.json() if response.status_code==200 else {}

    permitidos = ctx.settings.allowed_identities
    if permitidos and canonical_identity(identidad) not in permitidos:
        await comando("seguimiento_resultado", omision="contacto_fuera_del_alcance")
        return
    vence = datetime.fromisoformat(contexto["vence"].replace("Z","+00:00"))
    if vence<=datetime.now(timezone.utc):
        await comando("seguimiento_resultado",omision="ventana_vencida")
        return
    params = {"conversationId":hilo,"seguimientoId":tarea}
    if contexto.get("historialConfigurable") is True:
        params["historialLimite"] = str(ctx.settings.history_window)
    permisos=await crm._request("GET","/api/bot/comercial",params=params)
    if es_caida(permisos.status_code):
        raise CrmError("Vocero no pudo comprobar el seguimiento")
    if permisos.status_code!=200:
        return
    control=permisos.json()
    if control.get("soloPiloto") is True and canonical_identity(identidad) not in ctx.settings.tester_identities:
        await comando("seguimiento_resultado", omision="contacto_fuera_del_alcance")
        return
    es_aviso = contexto.get("aviso") is True
    aviso = control.get("aviso") if es_aviso else None
    referencia = "gestionId" if contexto.get("gestionId") else "cotizacionId"
    vigente = isinstance(aviso,dict) if es_aviso else control.get(referencia)==contexto.get(referencia)
    if not control.get("activo") or not vigente:
        if not control.get("resultado"):
            await comando("seguimiento_resultado",omision="contexto_no_disponible")
        return
    contacto=await crm.get_context(identidad)
    if not contacto or (contacto.get("conversation") or {}).get("id")!=hilo:
        await comando("seguimiento_resultado",omision="contexto_no_disponible")
        return
    datos=await crm._request("GET","/api/bot/comercial",params={"conversationId":hilo})
    if es_caida(datos.status_code):
        raise CrmError("Vocero no pudo entregar el contexto comercial")
    if datos.status_code!=200:
        await comando("seguimiento_resultado",omision="contexto_no_disponible")
        return
    comercial=datos.json()
    propuesta=next((q for q in comercial.get("cotizaciones",[]) if q.get("id")==control.get("cotizacionId")),None)
    if not es_aviso and referencia=="cotizacionId" and (not propuesta or propuesta.get("estado")!="aprobada"):
        await comando("seguimiento_resultado",omision="contexto_no_disponible")
        return
    perfil = await resolve_profile(ctx)
    if not perfil.has_knowledge:
        await comando("seguimiento_resultado", omision="perfil_no_disponible")
        return
    reserva = await comando("seguimiento_reservar")
    if reserva.get("resultadoNegocio") != "generacion_reservada":
        await comando("seguimiento_resultado", omision="modelo_no_disponible")
        return
    objetivo_reservado=reserva.get("objetivo")
    if isinstance(objetivo_reservado,dict) and any(
        objetivo_reservado.get(campo)!=control.get(campo)
        for campo in ("cotizacionId","gestionId","etapa","version")
    ):
        await comando("seguimiento_resultado",omision="etapa_modificada")
        return
    proyecto=(aviso or {}).get("proyecto") or control.get("proyecto") or (propuesta or {}).get("proyecto")
    memoria=[d for d in (comercial.get("ecp") or {}).get("memoria",[])
             if proyecto and d.get("proyecto")==proyecto]
    conv=Conversation(id=0,wa_identity=identidad,greeted=True)
    prompt=build_system_prompt(profile=perfil,context=contacto,conv=conv,offered=[],
                               tz=zona_del_negocio(contacto,_agent_tz(ctx.settings)),comercial=True)
    mensajes=[{"role":"system","content":prompt}]
    mensajes.extend({"role":"user" if m["direccion"]=="in" else "assistant","content":m["texto"]}
                    for m in control.get("historial",[]) if m.get("texto"))
    if es_aviso:
        mensajes.append({"role":"system","content":(
            "Vocero enviará los hechos comerciales acreditados que siguen. Escribe solamente un complemento útil y "
            "específico que relacione la solución con la necesidad de este cliente o explique cómo avanzar. "
            "Conserva los hechos de Vocero: evita repetir sus cifras y condiciones, prometer resultados o afirmar "
            "nuevos estados comerciales. Si falta información, ofrece aclararla. No incluyas enlaces, importes "
            "ni una segunda solicitud de aceptación. Devuelve solo JSON con el campo texto; deja texto vacío "
            "si no hay una contribución concreta. "+json.dumps({"proyecto":proyecto,"tipo":aviso.get("tipo"),
                "aviso_acreditado":aviso.get("hechos"),"memoria":memoria},ensure_ascii=False))})
    else:
        mensajes.append({"role":"system","content":(
        "Valora si es útil continuar esta gestión autorizada. El mensaje debe facilitar un paso concreto sin repetir asesoría "
        "ni presionar. Si es el último seguimiento, deja abierta la conversación. Respeta pausas y compromisos de contacto. "
        "No uses herramientas, enlaces de cobro, promociones ni afirmaciones de operaciones. "
        "En asesoramiento, facilita avanzar o concretar la necesidad. Si falta información, explica cómo aportarla. "
        "En asistencia contractual o de pago, ofrece ayuda sin exigir un pago ni afirmar adeudos o contrataciones. "
        "No inventes precios ni avances. Considera el resultado de la franja anterior antes de redactar otra. "
        "Responde solo JSON con un campo texto; usa texto vacío si no aporta valor. "
        "Hechos verificados del proyecto: "+json.dumps({
            "proyecto":proyecto,"etapa":control.get("etapa","propuesta"),"franja":contexto["franja"],
            "memoria":memoria,"seguimientoAnterior":control.get("anterior"),
        },ensure_ascii=False))})
    token=consumo_actual.set(Consumo.del_turno(ctx,canonical_identity(identidad),hilo))
    try:
        respuesta=await ctx.llm.complete(mensajes,tools=None)
        cuerpo=json.loads(respuesta.content or "")
        texto=cuerpo.get("texto") if isinstance(cuerpo,dict) else None
    except ConsumoBloqueado as exc:
        if reserva.get("intento")==1 and exc.vence and datetime.now(timezone.utc)<exc.vence<vence:
            raise DispatchDeferred(exc.vence) from exc
        await comando("seguimiento_resultado",omision="cuota_agotada")
        return
    except LlmExhausted as exc:
        reintento=datetime.now(timezone.utc)+timedelta(minutes=3)
        if reserva.get("intento")==1 and reintento<vence:
            raise DispatchDeferred(reintento) from exc
        await comando("seguimiento_resultado",omision="modelo_no_disponible")
        return
    except ValueError:
        await comando("seguimiento_resultado",omision="modelo_no_disponible")
        return
    finally:
        consumo_actual.reset(token)
    if es_aviso and isinstance(texto,str):
        from app.comercial_v1 import ComercialTools
        verificador = ComercialTools(crm, hilo, tarea, "")
        if verificador.importes_no_confirmados(texto, exigir_fuente=True) or "://" in texto:
            texto = None
    if isinstance(texto,str) and texto.strip() and len(texto.encode("utf-16-le"))//2<=4096:
        contenido = a_whatsapp(texto.strip())
        try:
            await comando("seguimiento_resultado", texto=contenido)
        except CrmError:
            # A response may have been lost after commit. Repeat the same
            # idempotent result once, keeping the already generated text.
            await comando("seguimiento_resultado", texto=contenido)
    else:
        await comando("seguimiento_resultado",omision="sin_valor_para_cliente")
