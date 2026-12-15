"""Seguimiento: UN empujón y solo uno, marcado ANTES de enviar."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from app.followup import FollowupWorker, procesar_seguimiento
from app.consumo import ConsumoBloqueado
from app.llm import LlmExhausted, LlmReply
from app.profile import ProfileProvider
from app.state import utcnow
from app.turn import conversation_lock
from tests.conftest import (
    CRM_CONV_ID,
    CRM_URL,
    IDENTITY,
    crm_context,
    firmar,
    make_ctx,
    vaciar_cola,
)


async def preparar_conversacion(ctx, hace_horas: float = 5.0):
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "me interesa, luego te digo")
    await ctx.store.add_message(conv.id, "assistant", "va, ¿mañana o pasado?")
    await ctx.store.update_conversation(
        conv.id,
        crm_conversation_id=CRM_CONV_ID,
        greeted=True,
        followup_due_at=utcnow() - timedelta(hours=hace_horas - 4),
    )
    return conv


async def test_followup_un_solo_empujon(respx_mock):
    ctx = make_ctx()
    ctx.llm.replies = [LlmReply(content="¿Seguimos donde nos quedamos? 😊")]
    conv = await preparar_conversacion(ctx)
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json=crm_context())
    )
    messages = respx_mock.post(f"{CRM_URL}/api/bot/messages").mock(
        return_value=httpx.Response(200, json={"messageId": "m1"})
    )
    worker = FollowupWorker(ctx)

    await worker.tick()
    assert messages.call_count == 1
    assert ctx.store.conversations[conv.id].followup_sent is True

    # segundo barrido, y hasta un due_at fantasma: jamás un segundo empujón
    await ctx.store.update_conversation(
        conv.id, followup_due_at=utcnow() - timedelta(minutes=1)
    )
    await worker.tick()
    await worker.tick()
    assert messages.call_count == 1
    await ctx.crm.aclose()


async def test_followup_ventana_cerrada_se_omite_y_consume(respx_mock):
    ctx = make_ctx()
    conv = await preparar_conversacion(ctx)
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json=crm_context(window_open=False))
    )
    messages = respx_mock.post(f"{CRM_URL}/api/bot/messages").mock(
        return_value=httpx.Response(200, json={"messageId": "m1"})
    )
    worker = FollowupWorker(ctx)
    await worker.tick()
    assert messages.call_count == 0  # omitido con log
    # el claim ocurrió ANTES del envío: aunque "crashee" después, a lo sumo uno
    assert ctx.store.conversations[conv.id].followup_sent is True
    await worker.tick()
    assert messages.call_count == 0
    await ctx.crm.aclose()


async def test_followup_no_aplica_a_conversacion_cerrada(respx_mock):
    ctx = make_ctx()
    conv = await preparar_conversacion(ctx)
    await ctx.store.update_conversation(conv.id, phase="cerrada")
    context_route = respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json=crm_context())
    )
    worker = FollowupWorker(ctx)
    await worker.tick()
    assert context_route.call_count == 0  # ni siquiera se consideró
    assert ctx.store.conversations[conv.id].followup_sent is False
    await ctx.crm.aclose()


async def test_followup_llm_caido_se_omite_sin_reintento_futuro(respx_mock):
    from app.llm import LlmExhausted

    ctx = make_ctx()
    ctx.llm.raise_exc = LlmExhausted("apagado")
    conv = await preparar_conversacion(ctx)
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json=crm_context())
    )
    messages = respx_mock.post(f"{CRM_URL}/api/bot/messages").mock(
        return_value=httpx.Response(200, json={"messageId": "m1"})
    )
    worker = FollowupWorker(ctx)
    await worker.tick()
    assert messages.call_count == 0
    assert ctx.store.conversations[conv.id].followup_sent is True  # consumido
    await ctx.crm.aclose()


async def test_followup_espera_el_turno_vivo_y_se_calla_si_el_lead_escribio(respx_mock):
    """El empujón se reclama antes de enviarlo. Si mientras espera su turno el
    lead escribe, el "¿seguimos?" queda fuera de lugar — y encimado con la
    respuesta del turno vivo."""
    ctx = make_ctx()
    ctx.llm.replies = [LlmReply(content="¿Seguimos donde nos quedamos? 😊")]
    conv = await preparar_conversacion(ctx)
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(
        return_value=httpx.Response(200, json=crm_context())
    )
    messages = respx_mock.post(f"{CRM_URL}/api/bot/messages").mock(
        return_value=httpx.Response(200, json={"messageId": "m1"})
    )

    # Un turno del lead ya está en vuelo: tiene el candado tomado.
    async with conversation_lock(ctx, IDENTITY):
        tarea = asyncio.create_task(FollowupWorker(ctx).tick())
        await asyncio.sleep(0.05)
        assert messages.call_count == 0, "el empujón no esperó al turno vivo"
        # Ese turno registra el mensaje del lead y luego suelta el candado.
        await ctx.store.update_conversation(conv.id, last_inbound_at=utcnow())
    await tarea

    assert messages.call_count == 0  # ya hubo conversación: sin empujón
    await ctx.crm.aclose()

async def test_seguimiento_comercial_genera_con_contexto_y_devuelve_resultado_a_vocero(ctx, client, respx_mock, monkeypatch):
    monkeypatch.setenv("NEA_COMERCIAL_V1_ENABLED", "true")
    ctx.profile = ProfileProvider(ctx.crm)
    ctx.llm.replies = [LlmReply(content=json.dumps({"texto": "Podemos empezar por los pedidos del taller."}))]
    params = {"conversationId": CRM_CONV_ID}
    respx_mock.get(f"{CRM_URL}/api/bot/comercial", params={**params, "seguimientoId": "seg_aislado"}).mock(
        side_effect=[
            httpx.Response(200, json={"activo": True, "cotizacionId": "q-1", "historial": [
                {"direccion": "in", "texto": "Los pedidos atrasados son mi prioridad."},
            ]}),
            httpx.Response(200, json={"activo": False, "resultado": "seguimiento_encolado"}),
        ],
    )
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(return_value=httpx.Response(200, json=crm_context()))
    respx_mock.get(f"{CRM_URL}/api/bot/profile").mock(
        return_value=httpx.Response(200, json={"profile": {"name": "Lukas", "instructions": "Somos ModoNext."}})
    )
    respx_mock.get(f"{CRM_URL}/api/bot/comercial", params=params).mock(
        return_value=httpx.Response(200, json={
            "cotizaciones": [{"id": "q-1", "estado": "aprobada", "proyecto": "Taller"}],
            "ecp": {"memoria": [
                {"proyecto": "Taller", "valor": "Prefiere inversión única"},
                {"proyecto": "Otro", "valor": "Dato ajeno"},
            ]},
        })
    )
    resultados = respx_mock.post(f"{CRM_URL}/api/bot/comercial").mock(side_effect=[
        httpx.Response(200, json={"resultadoNegocio": "generacion_reservada"}),
        httpx.Response(200, json={"resultadoNegocio": "seguimiento_encolado"}),
    ])
    directo = respx_mock.post(f"{CRM_URL}/api/bot/messages")
    payload = {
        "dispatchId": "seg_aislado", "conversation": {"id": CRM_CONV_ID}, "contact": {"identity": IDENTITY},
        "seguimiento": {"cotizacionId": "q-1", "franja": 1, "vence": (utcnow() + timedelta(hours=1)).isoformat()},
    }
    payload.update({"messages": [], "organization": {"id": "org-sintetica"}})
    cuerpo = json.dumps(payload).encode()
    firma = {"x-vocero-signature": firmar(cuerpo, ctx.settings.dispatch_secret)}
    for _ in range(2):
        respuesta = await client.post("/vocero/dispatch", content=cuerpo, headers=firma)
        assert respuesta.status_code == 200
    await vaciar_cola(ctx)
    await procesar_seguimiento(ctx, payload)
    assert len(ctx.llm.calls) == 1
    assert ctx.llm.calls[0]["tools"] is None
    prompt = json.dumps(ctx.llm.calls[0]["messages"], ensure_ascii=False)
    assert "Somos ModoNext." in prompt
    assert "pedidos atrasados" in prompt
    assert "Prefiere inversión única" in prompt
    assert "Dato ajeno" not in prompt
    assert not directo.called
    assert resultados.call_count == 2
    entrega = json.loads(resultados.calls.last.request.content)
    assert entrega["action"] == "seguimiento_resultado"
    assert entrega["texto"] == "Podemos empezar por los pedidos del taller."

@pytest.mark.parametrize("transitorio", ["vocero", "modelo", "cuota"])
async def test_seguimiento_de_prospecto_recupera_capacidad_sin_bloquear_la_cola(ctx, client, respx_mock, monkeypatch, transitorio):
    monkeypatch.setenv("NEA_COMERCIAL_V1_ENABLED", "true")
    ctx.profile=ProfileProvider(ctx.crm)
    ctx.llm.replies=[LlmReply(content=json.dumps({"texto":"Podemos revisar cómo organizar tus entregas."}))]
    if transitorio=="modelo":
        ctx.llm.raise_exc=LlmExhausted("indisponible")
    if transitorio=="cuota":
        ctx.llm.raise_exc=ConsumoBloqueado("tokens:contacto", vence=utcnow()+timedelta(minutes=10))
    plan={"activo":True,"gestionId":"decision-1","proyecto":"Distribución","etapa":"asesoramiento",
          "historial":[{"direccion":"in","texto":"Me cuesta coordinar las entregas."}]}
    control=respx_mock.get(f"{CRM_URL}/api/bot/comercial",
                          params={"conversationId":CRM_CONV_ID,"seguimientoId":"seg-prospecto"})
    control.mock(side_effect=[httpx.Response(503),httpx.Response(200,json=plan)] if transitorio=="vocero"
                 else [httpx.Response(200,json=plan),httpx.Response(200,json=plan)])
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(return_value=httpx.Response(200,json=crm_context()))
    respx_mock.get(f"{CRM_URL}/api/bot/profile").mock(return_value=httpx.Response(200,json={
        "profile":{"name":"Lukas","instructions":"Somos ModoNext."}}))
    respx_mock.get(f"{CRM_URL}/api/bot/comercial",params={"conversationId":CRM_CONV_ID}).mock(
        return_value=httpx.Response(200,json={"cotizaciones":[]}))
    respuestas=[httpx.Response(200,json={"resultadoNegocio":"generacion_reservada","intento":1})]
    if transitorio!="vocero":
        respuestas.append(httpx.Response(200,json={"resultadoNegocio":"generacion_reservada","intento":2}))
    respuestas.append(httpx.Response(200,json={"resultadoNegocio":"seguimiento_encolado"}))
    resultado=respx_mock.post(f"{CRM_URL}/api/bot/comercial").mock(side_effect=respuestas)
    evento={"dispatchId":"seg-prospecto","conversation":{"id":CRM_CONV_ID},"contact":{"identity":IDENTITY},
            "messages":[],"organization":{"id":"org-sintetica"}, "seguimiento":{
                "gestionId":"decision-1","franja":1,"vence":(utcnow()+timedelta(hours=1)).isoformat()}}
    cuerpo=json.dumps(evento).encode()
    r=await client.post("/vocero/dispatch",content=cuerpo,
                        headers={"x-vocero-signature":firmar(cuerpo,ctx.settings.dispatch_secret)})
    assert r.status_code==200
    await vaciar_cola(ctx)
    trabajo=next(iter(ctx.store.dispatch_inbox.values()))
    assert trabajo["state"]=="queued"
    assert trabajo["available_at"]>utcnow()
    if transitorio=="cuota":
        assert trabajo["available_at"]==ctx.llm.raise_exc.vence
    ctx.llm.raise_exc=None
    trabajo["available_at"]=utcnow()-timedelta(seconds=1)
    await vaciar_cola(ctx)
    assert trabajo["state"]=="done"
    assert json.loads(resultado.calls.last.request.content)["texto"]=="Podemos revisar cómo organizar tus entregas."
    assert len(ctx.llm.calls)==(1 if transitorio=="vocero" else 2)


async def test_piloto_sin_contacto_en_lista_no_infiere_ni_despacha(ctx, respx_mock, monkeypatch):
    monkeypatch.setenv("NEA_COMERCIAL_V1_ENABLED", "true")
    respx_mock.get(f"{CRM_URL}/api/bot/comercial").mock(return_value=httpx.Response(200,json={
        "activo":True,"soloPiloto":True,"gestionId":"decision-1"}))
    resultado=respx_mock.post(f"{CRM_URL}/api/bot/comercial").mock(return_value=httpx.Response(200,json={
        "resultadoNegocio":"seguimiento_omitido"}))
    try:
        await procesar_seguimiento(ctx, {
            "dispatchId":"seg-piloto","conversation":{"id":CRM_CONV_ID},"contact":{"identity":IDENTITY},
            "seguimiento":{"gestionId":"decision-1","franja":1,"vence":(utcnow()+timedelta(hours=1)).isoformat()},
        })
        assert not ctx.llm.calls
        assert resultado.call_count==1
        assert json.loads(resultado.calls.last.request.content)["omision"]=="contacto_fuera_del_alcance"
    finally:
        await ctx.crm.aclose()


async def test_aviso_contextual_propone_un_complemento_sin_sustituir_hechos(ctx, respx_mock, monkeypatch):
    monkeypatch.setenv("NEA_COMERCIAL_V1_ENABLED", "true")
    ctx.profile=ProfileProvider(ctx.crm)
    ctx.llm.replies=[LlmReply(content=json.dumps({"texto":"Así puedes organizar las entregas mientras das clases."}))]
    respx_mock.get(f"{CRM_URL}/api/bot/context").respond(200,json=crm_context())
    respx_mock.get(f"{CRM_URL}/api/bot/profile").respond(200,json={"profile":{"instructions":"Somos ModoNext."}})
    respx_mock.get(f"{CRM_URL}/api/bot/comercial",params={
        "conversationId":CRM_CONV_ID,"seguimientoId":"aviso-1","historialLimite":str(ctx.settings.history_window),
    }).respond(200,json={"activo":True,"aviso":{"proyecto":"Recepción","tipo":"aprobacion",
        "hechos":"Total aprobado $1,799 MXN"},"historial":[{"direccion":"in","texto":"Doy clases todo el día."}]})
    respx_mock.get(f"{CRM_URL}/api/bot/comercial",params={"conversationId":CRM_CONV_ID}).respond(200,json={"cotizaciones":[]})
    resultado=respx_mock.post(f"{CRM_URL}/api/bot/comercial").mock(side_effect=[
        httpx.Response(200,json={"resultadoNegocio":"generacion_reservada","intento":1}),
        httpx.Response(200,json={"resultadoNegocio":"aviso_contextual_preparado"}),
    ])
    await procesar_seguimiento(ctx,{"dispatchId":"aviso-1","conversation":{"id":CRM_CONV_ID},
        "contact":{"identity":IDENTITY},"seguimiento":{"aviso":True,"franja":1,"historialConfigurable":True,
        "vence":(utcnow()+timedelta(minutes=10)).isoformat()}})
    assert json.loads(resultado.calls.last.request.content)["texto"] == "Así puedes organizar las entregas mientras das clases."
    assert ctx.llm.calls[0]["tools"] is None
    prompt=json.dumps(ctx.llm.calls[0]["messages"],ensure_ascii=False)
    assert "Total aprobado $1,799 MXN" in prompt and "Doy clases todo el día" in prompt
    await ctx.crm.aclose()
