from types import SimpleNamespace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import httpx
from app.tools import ToolRuntime
from app.state import Conversation
from app.crm import CrmClient
from app.profile import BusinessProfile
from app.prompt import build_system_prompt


async def test_preparacion_422_repetida_termina_con_respuesta_verificada(respx_mock):
    from app.turn import _tool_loop
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    respx_mock.get("http://crm.test/api/bot/comercial").respond(200, json={"cotizaciones": []})
    preparar = respx_mock.post("http://crm.test/api/bot/comercial").respond(
        422, json={"error": {"code": "invalid_body"}}
    )

    class Llm:
        calls = 0

        async def complete(self, messages, tools):
            self.calls += 1
            if self.calls == 6 or tools is None:
                return SimpleNamespace(content="Puedo organizar el catálogo por tipo de producto.", tool_calls=[])
            return SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
                id=f"call-{self.calls}", name="comercial_preparar", arguments={"conceptos": []}
            )])

    ctx = SimpleNamespace(crm=crm, llm=Llm(), agenda_enabled=False)
    runtime = ToolRuntime(ctx, Conversation(1, "fixture"), "trusted", tz=ZoneInfo("UTC"),
                          dispatch_id="d", comercial_inbound_id="m", comercial_enabled=True,
                          comercial_inbound_text="Sí, por favor")
    result = await _tool_loop(ctx, [], runtime)
    assert preparar.call_count == 1 and ctx.llm.calls == 6
    assert "organizar el catálogo" in result and "no quedó confirmado" in result
    await crm.aclose()


async def test_preparacion_reintentada_conserva_clave(respx_mock):
    import json
    from app.comercial_v1 import ComercialTools
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    preparar = respx_mock.post("http://crm.test/api/bot/comercial").mock(side_effect=[
        httpx.Response(503, json={}),
        httpx.Response(422, json={"error": {"code": "invalid_body"}}),
    ])
    tools = ComercialTools(crm, "conv", "despacho", "mensaje", enabled=True)
    solicitud = {"conceptos": []}
    await tools.execute("comercial_preparar", solicitud, "primera")
    await tools.execute("comercial_preparar", solicitud, "segunda")
    assert preparar.call_count == 2
    assert json.loads(preparar.calls[0].request.content) == json.loads(preparar.calls[1].request.content)
    await crm.aclose()


async def test_modalidad_comercial_requiere_contrato_vocero_compatible(respx_mock):
    import json
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    url = "http://crm.test/api/bot/comercial"
    respx_mock.get(url).respond(200, json={"productos": [], "modalidadesComerciales": True})
    preparar = respx_mock.post(url).respond(422, json={"error": {"code": "prueba_sintetica"}})
    tools = ComercialTools(crm, "conv", "despacho", "mensaje", enabled=True)
    solicitud = {"conceptos": [{"productoId": "menu", "cantidad": 1, "modalidad": "renovacion"}]}
    assert (await tools.execute("comercial_preparar", solicitud, "anterior"))["error"] == "modalidad_no_disponible"
    assert not preparar.called
    assert (await tools.execute("comercial_catalogo", {}, "catalogo"))["data"]["modalidadesComerciales"] is True
    await tools.execute("comercial_preparar", solicitud, "nuevo")
    assert json.loads(preparar.calls[0].request.content)["propuesta"] == solicitud
    await crm.aclose()

async def test_ampliacion_con_material_usa_referencias_del_despacho_y_conserva_respuesta(respx_mock):
    import json
    from app.comercial_v1 import ComercialTools

    url = "http://crm.test/api/bot/comercial"
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    respx_mock.get(url).respond(200, json={"continuidadConsultas": True, "consultas": [{
        "id": "folio", "proyecto": "Taller", "tipo": "alcance", "estado": "en_revision",
        "respuesta": "Necesitamos el catálogo.", "informacionNueva": True, "actualizadaEn": "2026-12-18T16:20:00.000Z",
    }]})
    guardar = respx_mock.post(url).respond(200, json={
        "consultaId": "folio", "estado": "en_revision", "resultadoNegocio": "consulta_ampliada",
        "materialesVinculados": 1,
    })
    tools = ComercialTools(crm, "conv", "despacho", "foto", enabled=True,
                           fragmentos=(("texto", "Aquí están los productos"), ("foto", "")),
                           materiales=(("foto", "image"),),
                           ultima_respuesta=datetime(2026,12,18,16,0,tzinfo=timezone.utc))
    await tools.execute("comercial_catalogo", {}, "contexto")
    consultada = await tools.execute("comercial_consulta", {"operacion": "retomar", "consultaId": "folio"}, "estado")
    assert consultada["data"]["estado"] == "en_revision"
    assert consultada["data"]["informacionNueva"] is True
    assert consultada["data"]["actualizadaEn"] == "2026-12-18T16:20:00.000Z"
    assert consultada["data"]["actualizadaDespuesDeMiUltimaRespuesta"] is True
    assert "respuestaAnterior" not in consultada["data"]
    consultada = await tools.execute("comercial_consulta", {"operacion": "historial", "consultaId": "folio"}, "leer")
    assert consultada["data"]["respuestaAnterior"] == "Necesitamos el catálogo."
    args = {"proyecto": "Taller", "tipo": "alcance", "consulta": "Entregó el catálogo.", "consultaId": "folio"}
    rechazado = await tools.execute("comercial_consulta_interna", {**args, "materiales": ["ajena"]}, "ajeno")
    assert rechazado["error"] == "material_consulta_no_acreditado" and not guardar.called
    await tools.execute("comercial_consulta_interna", {**args, "materiales": ["foto"]}, "guardar")
    assert guardar.called
    payload = json.loads(guardar.calls.last.request.content)
    assert (payload["consultaId"], payload["mensajeOrigenId"], payload["dispatchId"], payload["materiales"]) == (
        "folio", "texto", "despacho", ["foto"],
    )
    await crm.aclose()


async def test_preparacion_idempotente_conserva_recibo_y_permite_pedir_aprobacion(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    recibo = {"cotizacionId": "q", "version": 1, "estado": "pendiente", "consentimiento": {}}
    respx_mock.post("http://crm.test/api/bot/comercial").mock(side_effect=[
        httpx.Response(200, json={**recibo, "resultadoNegocio": "cotizacion_creada"}),
        httpx.Response(200, json={**recibo, "resultadoNegocio": "sin_cambios"}),
        httpx.Response(200, json=recibo),
    ])
    tools = ComercialTools(crm, "conv", "despacho", "mensaje", enabled=True)
    solicitud = {"conceptos": [{"productoId": "web", "cantidad": 1}]}
    assert (await tools.execute("comercial_preparar", solicitud, "primera"))["ok"]
    assert (await tools.execute("comercial_preparar", {**solicitud, "nuevaNegociacion": True}, "segunda"))["ok"]
    assert (await tools.execute("comercial_solicitar_aprobacion", {"cotizacionId": "q", "version": 1}, "revision"))["ok"]
    assert tools.preparacion_confirmada["cotizacionId"] == "q"
    await crm.aclose()


async def test_documento_sin_peticion_no_puede_ordenar_cotizacion(respx_mock):
    from app.turn import _tool_loop
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    respx_mock.get("http://crm.test/api/bot/comercial").respond(200, json={"cotizaciones": []})
    preparar = respx_mock.post("http://crm.test/api/bot/comercial")

    class Llm:
        async def complete(self, messages, tools):
            assert {t["function"]["name"] for t in tools} == {"comercial_catalogo", "leer_documento"}
            if not any(m["role"] == "tool" for m in messages):
                return SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
                    id="inyeccion", name="comercial_preparar", arguments={"conceptos": []}
                )])
            return SimpleNamespace(content="Leí el archivo. ¿Qué información quieres revisar?", tool_calls=[])

    ctx = SimpleNamespace(crm=crm, llm=Llm(), agenda_enabled=False)
    runtime = ToolRuntime(ctx, Conversation(1, "fixture"), "trusted", tz=ZoneInfo("UTC"),
                          dispatch_id="d", comercial_inbound_id="m", comercial_enabled=True,
                          adjunto_sin_peticion=True)
    assert "revisar" in await _tool_loop(ctx, [], runtime)
    assert not preparar.called
    await crm.aclose()


async def test_turno_comercial_no_sustituye_la_respuesta_por_forma_del_mensaje(respx_mock):
    from app.turn import _tool_loop
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    respx_mock.get("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200, json={"cotizaciones": []}))
    class Llm:
        calls = 0
        async def complete(self, messages, tools):
            self.calls += 1
            return SimpleNamespace(content="🚲", tool_calls=[])
    ctx = SimpleNamespace(crm=crm, llm=Llm(), agenda_enabled=False)
    runtime = ToolRuntime(ctx, Conversation(1, "fixture"), "trusted", tz=ZoneInfo("UTC"),
                          dispatch_id="d", comercial_inbound_id="m", comercial_enabled=True,
                          comercial_inbound_text="Para mi lavandería, ¿qué página recomiendas y cuánto cuesta?")
    result = await _tool_loop(ctx, [], runtime)
    assert result == "🚲"
    assert ctx.llm.calls == 1
    assert runtime.handoff_reason is None
    runtime_corto = ToolRuntime(ctx, Conversation(2, "fixture"), "trusted", tz=ZoneInfo("UTC"),
                                dispatch_id="d2", comercial_inbound_id="m2", comercial_enabled=True,
                                comercial_inbound_text="Hola")
    assert await _tool_loop(ctx, [], runtime_corto) == "🚲"
    await crm.aclose()


async def test_rechazo_de_cotizacion_se_conserva_desde_vocero(respx_mock):
    from app.comercial_v1 import ComercialTools
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    try:
        route = respx_mock.post("http://crm.test/api/bot/comercial").respond(
            422, json={"error": {"code": "cotizacion_no_solicitada"}}
        )
        tools = ComercialTools(crm, "conv", "dispatch", "message", enabled=True,
                               inbound_text="Solo quiero una evaluación, deja pendiente cualquier propuesta formal.")
        result = await tools.execute("comercial_preparar", {"conceptos": []}, "call")
        assert result == {"ok": False, "error": "cotizacion_no_solicitada"}
        assert route.call_count == 1
    finally:
        await crm.aclose()


def test_consulta_administrativa_no_es_solicitud_de_atencion_humana():
    runtime = ToolRuntime(SimpleNamespace(crm=None), Conversation(1, "fixture"), "trusted",
                          tz=ZoneInfo("UTC"), dispatch_id="d", comercial_inbound_id="m",
                          comercial_enabled=True, comercial_inbound_text="Consulta con tu equipo si pueden evaluar mi solicitud.")
    assert runtime._handoff({"reason": "lead_request"})["error"] == "transferencia_no_solicitada"
    assert runtime.handoff_reason is None
    runtime._comercial.inbound_text = "Quiero hablar con alguien del equipo, por favor."
    assert runtime._handoff({"reason": "lead_request"})["ok"]


def test_atencion_humana_contextual_valida_evidencia_sin_reclasificarla():
    texto="Conéctame con quien se haga cargo, prefiero explicárselo directamente."
    runtime=ToolRuntime(SimpleNamespace(crm=None),Conversation(1,"fixture"),"hilo",
        tz=ZoneInfo("UTC"),dispatch_id="d",comercial_inbound_id="m",comercial_enabled=True,
        comercial_inbound_text=texto,comercial_fragmentos=(("m",texto),))
    assert runtime._handoff({"reason":"lead_request","evidencia":texto})["error"]=="transferencia_no_solicitada"
    runtime._comercial.decisiones_contextuales=True
    assert runtime._handoff({"reason":"error","evidencia":"Frase inventada"})["error"]=="transferencia_sin_evidencia"
    assert runtime.handoff_reason is None
    assert runtime._handoff({"reason":"cliente","evidencia":texto})["ok"]
    assert runtime.handoff_reason=="lead_request"


def test_intencion_confirmada_y_extra_pendiente_no_bloquean_propuesta():
    prompt=build_system_prompt(profile=BusinessProfile(),context=None,
        conv=Conversation(1,'cafeteria'),agenda=False,comercial=True)
    assert 'sin pedir de nuevo esa intención' in prompt
    assert 'Para una solicitud de información no crees una propuesta' in prompt
    assert 'Un extra sin tarifa se registra pendiente' in prompt
    assert 'confirma contratación únicamente con pedido real' in prompt


async def test_aviso_inyecta_solo_mensaje_del_turno(respx_mock):
    import json
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    route = respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"cotizacionId":"q","version":1,"estado":"pendiente","consentimiento":{"registrado":True,"preguntaPendiente":False}}))
    runtime = ToolRuntime(SimpleNamespace(crm=crm),Conversation(1,"fixture"),"trusted",
        tz=ZoneInfo("UTC"),dispatch_id="dispatch",comercial_inbound_id="consent-real",comercial_enabled=True)
    assert (await runtime.execute_comercial("comercial_solicitar_aprobacion",{"cotizacionId":"q","version":1,"avisar":True},"consent"))["ok"]
    body=json.loads(route.calls[0].request.content)
    assert runtime._comercial.respuesta_verificada("Aceptación del aviso registrada")=="Aceptación del aviso registrada"
    assert body["mensajeAvisoId"]=="consent-real"
    assert "avisar" not in body
    assert not (await runtime.execute_comercial("comercial_solicitar_aprobacion",{"cotizacionId":"q","version":1,"mensajeAvisoId":"otro"},"spoof"))["ok"]
    await crm.aclose()


def test_sin_agenda_comercial_no_impone_handoff_al_comprar():
    kwargs = dict(profile=BusinessProfile(), context=None, conv=Conversation(1, "fixture"), agenda=False)
    actual = build_system_prompt(**kwargs, comercial=True)
    anterior = build_system_prompt(**kwargs)
    assert "cuando el lead quiera avanzar, haz handoff" not in actual
    assert "consulta el catálogo" in actual
    assert "solicita aprobación interna" in actual
    assert "cuando el lead quiera avanzar, haz handoff" in anterior


def test_continuidad_comercial_no_inventa_aceptacion_o_enlace():
    for agenda in (True, False):
        prompt = build_system_prompt(profile=BusinessProfile(), context=None,
            conv=Conversation(1, "fixture"), agenda=agenda, comercial=True)
        assert "Solo ante aceptación explícita" in prompt
        assert "únicamente un enlace autorizado disponible" in prompt
        assert "No ofrezcas un asesor" in prompt
    otro = build_system_prompt(profile=BusinessProfile(), context=None,
        conv=Conversation(1, "fixture"), comercial=False)
    assert "ORQUESTACIÓN COMERCIAL" not in otro


def test_perfil_comercial_conserva_voz_y_da_precedencia_a_asesoria():
    perfil = BusinessProfile(instructions="Deriva siempre a una persona después de ofrecer el catálogo.",
                             tone="Español mexicano cercano")
    prompt = build_system_prompt(profile=perfil, context=None, conv=Conversation(1, "fixture"),
                                 agenda=False, comercial=True)
    assert "Español mexicano cercano" in prompt
    assert "las pautas de asesoría" in prompt.lower()
    assert "guiones antiguos de venta" in prompt
    assert "si pide una cita, coordínala con una persona" in prompt.lower()
    assert "si la persona lo solicita expresamente" in prompt


async def test_clip_fuera_del_piloto_no_inventa_tramite_administrativo(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    consulta = respx_mock.get("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200, json={
        "cotizaciones": [],
        "pedidos": [{"id": "pedido", "cotizacion_id": "q", "version": 1, "estado": "pendiente", "enlace": None}],
    }))
    crear = respx_mock.post("http://crm.test/api/bot/comercial")
    tools = ComercialTools(crm, "conv", "despacho", "mensaje", enabled=True,
                           inbound_text="¿Me compartes el enlace de pago de Clip para el servicio que ya contraté?")
    await tools.iniciar([])
    await tools.execute("comercial_consultar_cobro", {"cotizacionId": "q"}, "estado")
    enlace = await tools.execute("comercial_enlace_cobro", {"cotizacionId": "q"}, "enlace")
    assert enlace == {"ok": True, "enlace": None, "estado": "pendiente"}
    assert consulta.call_count == 3 and not crear.called

    borrador = ("Sobre el enlace de pago de Clip: lo consulté y todavía no está disponible — sigue en proceso administrativo. "
                "En cuanto se genere, te lo comparto por aquí de inmediato...")
    assert tools.observaciones(borrador) == []
    assert tools.respuesta_verificada(borrador) == "Todavía no tengo confirmación del envío del enlace de Clip."
    assert tools.respuesta_verificada("El pago sigue pendiente.") == "El pago sigue pendiente."
    await crm.aclose()


async def test_contratacion_automatica_envia_las_opciones_en_una_sola_salida(respx_mock):
    import json
    from app.comercial_v1 import ComercialTools

    crm = CrmClient('http://crm.test', 'synthetic-commercial-key')
    post = respx_mock.post('http://crm.test/api/bot/comercial').mock(side_effect=[
        httpx.Response(200, json={'cotizacionId': 'q', 'version': 1, 'estado': 'aceptada'}),
        httpx.Response(200, json={
            'pedido': {'id': 'p', 'cotizacion_id': 'q', 'version': 1, 'estado': 'pendiente'},
            'opcionesPago': {'disponibles': ['tarjeta', 'oxxo'], 'tarjetas': ['debit'], 'actual': None},
        }),
        httpx.Response(200, json={'estado': 'pendiente', 'estadoPedido': 'pendiente', 'opcionesEnviadas': ['clip', 'spei'], 'envio': 'pendiente'}),
    ])
    tools = ComercialTools(crm, 'conv', 'd', 'm', enabled=True, inbound_text='Acepto y prefiero OXXO.')
    assert (await tools.execute('comercial_aceptar', {'cotizacionId': 'q', 'version': 1}, 'aceptar'))['ok']
    assert (await tools.execute('comercial_contratar', {'cotizacionId': 'q', 'version': 1}, 'contratar'))['ok']
    body = json.loads(post.calls[-1].request.content)
    assert (body['action'], body['mensajeId']) == ('clip_enlace_automatico', 'm')
    assert 'metodoPago' not in body
    assert tools.oferta_externa
    await crm.aclose()


async def test_comprobante_entra_en_revision_sin_confirmar_pago(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient('http://crm.test', 'synthetic-commercial-key')
    respx_mock.get('http://crm.test/api/bot/comercial').mock(return_value=httpx.Response(200, json={
        'pedidos': [{'cotizacion_id': 'q', 'version': 1, 'opcionesPago': {'speiRegistrado': True}}],
    }))
    post = respx_mock.post('http://crm.test/api/bot/comercial').mock(return_value=httpx.Response(200, json={
        'comprobanteRegistrado': True, 'estado': 'pendiente',
    }))
    tools = ComercialTools(crm, 'conv', 'd', 'm', enabled=True, comprobantes=('m',))
    assert 'quedó en revisión' in await tools.iniciar([])
    assert b'spei_comprobante' in post.calls[0].request.content
    assert b'spei_confirmar' not in post.calls[0].request.content
    await crm.aclose()


async def test_registro_opcional_y_contexto_fijado(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    ctx = SimpleNamespace(crm=crm)
    conv = Conversation(1,"identidad-sintetica")
    off = ToolRuntime(ctx,conv,"trusted",tz=ZoneInfo("UTC"))
    assert off.comercial_tools() == []
    assert not (await off.execute_comercial("comercial_catalogo",{},"call"))["ok"]
    on = ToolRuntime(ctx,conv,"trusted",tz=ZoneInfo("UTC"),dispatch_id="dispatch",
                     comercial_inbound_id="inbound",comercial_enabled=True)
    assert "comercial_buscar_cotizaciones" in {t["function"]["name"] for t in on.comercial_tools()}
    route = respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"cotizacionId":"q","version":1,"estado":"aceptada"}))
    for _ in range(2):
        assert (await on.execute_comercial("comercial_aceptar",{"cotizacionId":"q","version":1},"call"))["ok"]
    import json
    bodies=[json.loads(call.request.content) for call in route.calls]
    assert bodies[0] == bodies[1]
    assert bodies[0]["conversationId"] == "trusted"
    assert bodies[0]["mensajeId"] == "inbound"
    assert not (await on.execute_comercial("comercial_aceptar",{"cotizacionId":"q","version":1,"conversationId":"other"},"call"))["ok"]
    assert on.handoff_reason is None
    await crm.aclose()


async def test_sin_despacho_o_mensaje_no_hay_herramientas():
    ctx=SimpleNamespace(crm=object())
    for dispatch_id,inbound_id in [(None,"message"),("dispatch",None)]:
        runtime=ToolRuntime(ctx,Conversation(1,"test"),"trusted",tz=ZoneInfo("UTC"),
                            dispatch_id=dispatch_id,comercial_inbound_id=inbound_id,comercial_enabled=True)
        assert runtime.comercial_tools() == []


async def test_loop_registra_y_ejecuta_herramienta_con_id_real(respx_mock):
    from app.turn import _tool_loop
    from hashlib import sha256
    import json
    crm=CrmClient("http://crm.test","synthetic-commercial-key")
    route=respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"cotizacionId":"q","version":1,"estado":"pendiente","resultadoNegocio":"cotizacion_creada","consentimiento":{"registrado":True,"preguntaPendiente":False}}))
    class Llm:
        calls=0
        async def complete(self,messages,tools):
            assert any(t["function"]["name"]=="comercial_preparar" for t in tools)
            self.calls+=1
            return SimpleNamespace(content="Propuesta pendiente" if self.calls>1 else None,
                tool_calls=[] if self.calls>1 else [SimpleNamespace(id="call-7",name="comercial_preparar",arguments={"conceptos":[{"productoId":"fixture","cantidad":1}]})])
    ctx=SimpleNamespace(crm=crm,llm=Llm(),agenda_enabled=False)
    runtime=ToolRuntime(ctx,Conversation(1,"test"),"trusted",tz=ZoneInfo("UTC"),
        dispatch_id="dispatch",comercial_inbound_id="inbound",comercial_enabled=True)
    assert await _tool_loop(ctx,[],runtime)=="Propuesta pendiente"
    assert json.loads(route.calls[0].request.content)["requestKey"]==sha256(b"dispatch:call-7").hexdigest()
    assert runtime.handoff_reason is None
    await crm.aclose()

async def test_cierre_valida_recibos_y_no_contrata_tras_error(respx_mock):
    from app.comercial_v1 import ComercialTools
    crm=CrmClient("http://crm.test","synthetic-commercial-key")
    t=ComercialTools(crm,"conv","dispatch","id-interno",enabled=True)
    ref={"cotizacionId":"q","version":2}
    route=respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(422,json={"error":{"code":"evidencia_aceptacion_invalida"}}))
    assert not (await t.execute("comercial_contratar",ref,"prematuro"))["ok"]
    assert not route.called
    assert not (await t.execute("comercial_aceptar",ref,"acepta"))["ok"]
    assert not (await t.execute("comercial_contratar",ref,"sin-aceptacion"))["ok"]
    assert "contratación todavía no quedó confirmada" in t.respuesta_verificada("Ya generé tu contratación")
    route.mock(return_value=httpx.Response(200,json={"estado":"aceptada"}))
    assert not (await t.execute("comercial_aceptar",ref,"recibo-incompleto"))["ok"]
    route.mock(return_value=httpx.Response(200,json={**ref,"estado":"aceptada"}))
    assert (await t.execute("comercial_aceptar",ref,"acepta-valida"))["ok"]
    route.mock(return_value=httpx.Response(200,json={"pedido":{}}))
    assert not (await t.execute("comercial_contratar",ref,"sin-pedido"))["ok"]
    assert "contratación todavía no quedó confirmada" in t.respuesta_verificada("Tu pedido está listo")
    route.mock(return_value=httpx.Response(200,json={"pedido":{"id":"pedido-real","cotizacion_id":"q","version":2,"estado":"pendiente"}}))
    assert (await t.execute("comercial_contratar",ref,"pedido"))["ok"]
    assert t.pedido["id"]=="pedido-real"
    assert "pago todavía no está confirmado" in t.respuesta_verificada("Pagado")
    await crm.aclose()

async def test_loop_no_anuncia_exito_ante_error_o_sin_operacion(respx_mock):
    from app.turn import _tool_loop
    crm=CrmClient("http://crm.test","synthetic-commercial-key")
    respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(422,json={"error":{"code":"evidencia_aceptacion_invalida"}}))
    class Llm:
        calls=0
        async def complete(self,messages,tools):
            self.calls+=1
            return SimpleNamespace(content="He registrado la aceptación y generado tu contratación",tool_calls=[] if self.calls>1 else [SimpleNamespace(id="aceptar",name="comercial_aceptar",arguments={"cotizacionId":"q","version":2})])
    ctx=SimpleNamespace(crm=crm,llm=Llm(),agenda_enabled=False)
    runtime=ToolRuntime(ctx,Conversation(1,"test"),"trusted",tz=ZoneInfo("UTC"),dispatch_id="d",comercial_inbound_id="id-interno",comercial_enabled=True)
    assert "contratación todavía no quedó confirmada" in await _tool_loop(ctx,[],runtime)
    ctx.llm.calls=1
    runtime=ToolRuntime(ctx,Conversation(1,"test"),"trusted",tz=ZoneInfo("UTC"),dispatch_id="d2",comercial_inbound_id="id2",comercial_enabled=True)
    assert "contratación todavía no quedó confirmada" in await _tool_loop(ctx,[],runtime)
    await crm.aclose()

async def test_retomar_aceptacion_persistida_y_consultar_pedido(respx_mock):
    from app.comercial_v1 import ComercialTools
    from app.dispatch import mensajes_del_despacho
    inbound=mensajes_del_despacho({"contact":{"identity":"fixture"},"conversation":{"channel":"whatsapp"},"messages":[{"id":"id-interno","type":"text","text":"Sí"}]})
    assert inbound[0].wa_message_id=="id-interno"
    crm=CrmClient("http://crm.test","synthetic-commercial-key")
    t=ComercialTools(crm,"conv","dispatch",inbound[0].wa_message_id,enabled=True)
    respx_mock.get("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"cotizaciones":[{"id":"q","version":2,"aprobada_version":2,"estado":"aceptada","accepted_message_id":"id-interno"}],"pedidos":[]}))
    assert (await t.execute("comercial_consultar_aprobacion",{"cotizacionId":"q"},"consultar"))["ok"]
    respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"pedido":{"id":"pedido","cotizacion_id":"q","version":2,"estado":"pendiente"}}))
    assert (await t.execute("comercial_contratar",{"cotizacionId":"q","version":2},"contratar"))["ok"]
    assert "pago todavía no está confirmado" in t.respuesta_verificada("Contratación registrada y pagada")
    await crm.aclose()

async def test_consentimiento_rechazado_no_inventa_registro_ni_crea_propuesta(respx_mock):
    from app.comercial_v1 import ComercialTools
    crm=CrmClient("http://crm.test","synthetic-commercial-key")
    respx_mock.get("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"negociacionActiva":"q","cotizaciones":[{"id":"q","version":1,"estado":"pendiente","consentimiento":{"registrado":False,"preguntaPendiente":True},"preguntaAvisoActual":True}]}))
    route=respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(422,json={"error":{"code":"consentimiento_no_acreditado"}}))
    tools=ComercialTools(crm,"conv","d","mensaje-si",enabled=True,inbound_text="Sí, avísame")
    assert await tools.iniciar([]) is None
    assert not route.called
    assert not (await tools.execute('comercial_solicitar_aprobacion',{'cotizacionId':'q','version':1,'avisar':True},'aviso'))['ok']
    text=tools.respuesta_verificada('Servicios y Citas cuesta $2,490 como referencia. El aviso está registrado.')
    assert '$2,490' in text and 'todavía no quedó autorizado' in text
    import json
    assert len(route.calls)==1 and json.loads(route.calls[0].request.content)['action']=='solicitar_aprobacion'
    assert json.loads(route.calls[0].request.content)['mensajeAvisoId']=='mensaje-si'
    await crm.aclose()

async def test_aviso_diagnostico_y_estados_independientes(respx_mock):
    from app.comercial_v1 import ComercialTools
    crm = CrmClient('http://crm.test', 'synthetic-commercial-key')
    base = {'cotizacionId':'q','version':1,'estado':'pendiente','consentimiento':{'registrado':True}}
    post = respx_mock.post('http://crm.test/api/bot/comercial')
    post.mock(return_value=httpx.Response(200,json={**base,'diagnosticoInc01':True}))
    tools = ComercialTools(crm,'conv','d','m',enabled=True)
    args = {'cotizacionId':'q','version':1,'avisar':True}
    assert (await tools.execute('comercial_solicitar_aprobacion',args,'a'))['error']=='registro_exclusivamente_diagnostico'
    assert 'diagnóstico' in tools.respuesta_verificada('Tu aviso está registrado.')
    post.mock(return_value=httpx.Response(200,json=base))
    assert (await tools.execute('comercial_solicitar_aprobacion',args,'b'))['ok']
    assert 'no puedo garantizar' in tools.respuesta_verificada('Te avisaré cuando se apruebe.')
    for estado, esperado in [('encolado','No tengo confirmación de entrega'), ('enviado','No tengo confirmación de entrega'),
                             ('entregado','Tu aviso fue entregado.'), ('bloqueado','está bloqueado'), ('fallido','falló')]:
        tools.actual = {**base,'aviso':{'estado':estado}}
        assert esperado in tools.respuesta_verificada('Tu aviso fue entregado.')
    await crm.aclose()


async def test_aviso_no_envia_referencia_distinta_de_la_vigente(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient('http://crm.test', 'synthetic-commercial-key')
    current = {'id': 'vigente', 'version': 1, 'estado': 'pendiente'}
    old = {'id': 'anterior', 'version': 1, 'estado': 'pendiente'}
    respx_mock.get('http://crm.test/api/bot/comercial').mock(side_effect=[
        httpx.Response(200, json={'negociacionActiva': 'vigente', 'cotizaciones': [current, old]}),
        httpx.Response(200, json={'cotizaciones': [old]}),
    ])
    post = respx_mock.post('http://crm.test/api/bot/comercial').mock(return_value=httpx.Response(
        200, json={'cotizacionId': 'vigente', 'version': 1, 'estado': 'pendiente',
                   'consentimiento': {'registrado': True, 'preguntaPendiente': False}}))
    tools = ComercialTools(crm, 'conv', 'despacho', 'mensaje', enabled=True, inbound_text='Sí, avísame')
    await tools.iniciar([])
    await tools.execute('comercial_consultar_aprobacion', {'cotizacionId': 'anterior'}, 'consulta')
    for quote, version in [('anterior', 1), ('vigente', 2)]:
        result = await tools.execute('comercial_solicitar_aprobacion', {
            'cotizacionId': quote, 'version': version, 'avisar': True}, 'referencia-incorrecta')
        assert result['error'] == 'referencia_aviso_distinta'
        assert result['referenciaVigente'] == {'cotizacionId': 'vigente', 'version': 1}
    assert not post.called
    result = await tools.execute('comercial_solicitar_aprobacion', {
        'cotizacionId': 'vigente', 'version': 1, 'avisar': True}, 'aviso-correcto')
    assert result['ok']
    assert len(post.calls) == 1
    await crm.aclose()


async def test_respuestas_incompletas_no_confirman_cotizacion_ni_consentimiento(respx_mock):
    from app.comercial_v1 import ComercialTools
    crm=CrmClient("http://crm.test","synthetic-commercial-key")
    route=respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"cotizacionId":"q","version":1,"estado":"pendiente"}))
    t=ComercialTools(crm,"conv","d","m",enabled=True)
    assert not (await t.execute('comercial_preparar',{'conceptos':[{'productoId':'p','cantidad':1}]},'crear'))['ok']
    assert 'propuesta todavía no quedó registrada' in t.respuesta_verificada('He registrado tu cotización')
    asesoria = ComercialTools(crm,"conv","asesoria","m",enabled=True)
    orientacion = "Como alternativa de trabajo, plantearía la propuesta —todavía no como una configuración ya confirmada— así."
    assert asesoria.respuesta_verificada(orientacion) == orientacion
    assert 'propuesta todavía no quedó registrada' in asesoria.respuesta_verificada(
        'Tu cotización está registrada —todavía no como una configuración ya confirmada—.'
    )
    assert not (await t.execute('comercial_solicitar_aprobacion',{'cotizacionId':'q','version':1,'avisar':True},'aviso-sin-propuesta'))['ok']
    assert route.call_count == 1
    t=ComercialTools(crm,"conv","d2","m2",enabled=True)
    route.mock(return_value=httpx.Response(200,json={"cotizacionId":"q","version":1,"estado":"pendiente","consentimiento":{"registrado":False,"preguntaPendiente":True}}))
    assert not (await t.execute('comercial_solicitar_aprobacion',{'cotizacionId':'q','version':1,'avisar':True},'consentir'))['ok']
    assert 'aviso todavía no quedó confirmado' in t.respuesta_verificada('Ya registré tu aviso')
    await crm.aclose()

def test_verificacion_conserva_revision_acreditada_que_excluye_cotizar():
    from app.comercial_v1 import ComercialTools

    runtime = ComercialTools(None, "hilo", "despacho", "entrada", enabled=True)
    runtime.consulta_interna = {"consultaId": "revision", "resultadoNegocio": "consulta_registrada"}
    for excluida in ("**No generamos ninguna cotización.**", "No formalizamos la propuesta."):
        assert runtime.respuesta_verificada(excluida) == excluida
    assert "propuesta todavía no quedó registrada" in runtime.respuesta_verificada(
        "No generamos la primera propuesta, ya registramos la segunda cotización."
    )
    for inciso in ("**sin generar una cotización**", "sin pedir la propuesta", "sin tramitar presupuestos"):
        revision = f"Ya quedó registrada la consulta para el negocio, {inciso}."
        assert runtime.respuesta_verificada(revision) == revision
    for afirmada in ("Sin anticipo, la cotización quedó registrada.",
                     "Ya quedó registrada tu cotización, sin generar una segunda propuesta.",
                     "Sin compromiso, ya registramos la cotización."):
        assert "propuesta todavía no quedó registrada" in runtime.respuesta_verificada(afirmada)
    salida = "Ya quedó registrada la revisión interna para Florería Dalia, sin cotización."
    assert runtime.respuesta_verificada(salida) == salida
    assert "propuesta todavía no quedó registrada" in runtime.respuesta_verificada(
        salida + " La cotización quedó registrada."
    )
    assert "propuesta todavía no quedó registrada" in runtime.respuesta_verificada(
        "Ya quedó registrada la cotización para ese proyecto."
    )


def test_importes_para_el_modelo_son_mxn_sin_alterar_centavos():
    from app.comercial_v1 import presentacion_mxn
    p=presentacion_mxn({'productos':[{'unico':249000,'mensual':None}],'descuento':199950,'ajusteUnico':-100})
    assert p['productos'][0]['unico']==249000
    assert p['productos'][0]['importesMXN']=={'unico':'$2,490.00 MXN','mensual':'Pendiente de cotizar'}
    assert p['importesMXN']['descuento']=='$1,999.50 MXN'
    assert p['importesMXN']['ajusteUnico']=='-$1.00 MXN'

def test_un_fallo_no_sustituye_la_explicacion_comercial():
    from app.comercial_v1 import ComercialTools
    t=ComercialTools(object(),'conv','d','m',enabled=True)
    t.operacion='solicitar_aprobacion';t.error_operacion=True
    answer=t.respuesta_verificada('El servicio cuesta $2,490 MXN e incluye hasta 6 servicios. Tu aviso quedó registrado.')
    assert '$2,490' in answer and 'hasta 6 servicios' in answer
    assert 'todavía no quedó confirmado' in answer
    assert 'quedó registrado' not in answer
    assert 'no está confirmado' in t.respuesta_verificada('La propuesta está pendiente, pero ya está pagada.')

def test_descripcion_de_servicios_no_es_una_afirmacion_de_registro():
    from app.comercial_v1 import ComercialTools
    t=ComercialTools(object(),'conv','d','m',enabled=True)
    texto='Servicios y solicitudes de citas está pensado para mostrar tus precios y recibir solicitudes por WhatsApp.'
    assert t.respuesta_verificada(texto)==texto

def test_precio_no_autorizado_no_se_presenta_como_tarifa():
    from app.comercial_v1 import ComercialTools
    t=ComercialTools(object(),'conv','d','m',enabled=True)
    t.importes_confirmados={149900,249000,0}
    assert t.importes_no_confirmados('La web cuesta $1,490 MXN')==['$1,490']
    assert 'importesMXN' in ' '.join(t.observaciones('La web cuesta $1,490 MXN'))
    assert '$1,490' not in t.respuesta_verificada('La web cuesta $1,490 MXN')
    assert t.respuesta_verificada('La web cuesta $1,499.00 MXN')=='La web cuesta $1,499.00 MXN'

async def test_propuesta_personalizada_sin_producto_preserva_solicitud(respx_mock):
    import json
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    route = respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200,json={"cotizacionId":"q","version":1,"estado":"pendiente","resultadoNegocio":"cotizacion_creada","consentimiento":{"registrado":False,"preguntaPendiente":False}}))
    runtime=ToolRuntime(SimpleNamespace(crm=crm),Conversation(1,"fixture"),"trusted",tz=ZoneInfo("UTC"),dispatch_id="dispatch",comercial_inbound_id="mensaje",comercial_enabled=True)
    resultado=await runtime.execute_comercial("comercial_preparar",{"conceptos":[],"pendientes":[{"descripcion":"A medida","solicitud":"Evaluar alcance"}]},"call")
    assert resultado["ok"]
    propuesta=json.loads(route.calls[0].request.content)["propuesta"]
    assert propuesta == {"conceptos":[],"pendientes":[{"descripcion":"A medida","solicitud":"Evaluar alcance"}]}
    await crm.aclose()


async def test_folio_de_cotizacion_sale_del_registro_confirmado(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    route = respx_mock.post("http://crm.test/api/bot/comercial").respond(
        200, json={
            "cotizacionId": "7a1b2c3d-1234-4321-8000-123456789abc",
            "folio": "7a1b2c",
            "version": 1,
            "estado": "pendiente",
            "resultadoNegocio": "cotizacion_creada",
            "consentimiento": {"registrado": False},
        },
    )
    tools = ComercialTools(crm, "conv", "dispatch", "message", enabled=True)
    assert await tools.finalizar("Puedo preparar la cotización.") == "Puedo preparar la cotización."
    result = await tools.execute(
        "comercial_preparar", {"conceptos": [{"productoId": "web", "cantidad": 1}]}, "prepare",
    )
    assert result["ok"]
    assert route.call_count == 1
    etiqueta = "Folio 7a1b2c · versión 1"
    assert await tools.finalizar("Tu cotización está en revisión.") == f"Tu cotización está en revisión.\n\n{etiqueta}"
    assert await tools.finalizar("Folio deadbeef · versión 3") == etiqueta
    await crm.aclose()

def test_propuesta_personalizada_pendiente_no_reabre_herramientas_desde_el_verificador():
    from app.comercial_v1 import ComercialTools
    t = ComercialTools(object(), "conv", "d", "m", enabled=True)
    t.actual = {"cotizacionId":"q", "version":1, "estado":"pendiente"}
    t.operacion = "preparar"
    t.cotizacion_preparada = ("abc123", 1)
    assert t.observaciones("Tu propuesta está pendiente de revisión.") == []


def test_formato_comercial_conserva_parrafos_y_corrige_solo_afirmacion_falsa():
    from app.comercial_v1 import ComercialTools
    from app.formato import a_whatsapp
    t=ComercialTools(object(), 'conv', 'dispatch', 'message', enabled=True)
    t.operacion='solicitar_aprobacion'; t.error_operacion=True
    original='## Tu propuesta\n\n**Precio:** $2,490 MXN\n- Hasta seis servicios\n- Citas por WhatsApp\n\n¿Incluye dominio? ¿Cómo contrato?\n\nTu aviso quedó registrado.'
    procesado=t.respuesta_verificada(original)
    assert procesado.startswith('## Tu propuesta\n\n**Precio:** $2,490 MXN\n- Hasta seis servicios\n- Citas por WhatsApp\n\n')
    assert '¿Incluye dominio? ¿Cómo contrato?' in procesado
    assert 'aviso todavía no quedó confirmado' in procesado
    enviado=a_whatsapp(procesado)
    assert '*Tu propuesta*\n\n*Precio:* $2,490 MXN\n- Hasta seis servicios' in enviado
    assert '**' not in enviado


def test_respuesta_comercial_breve_y_separadores_no_cambian():
    from app.comercial_v1 import ComercialTools
    t=ComercialTools(object(), 'conv', 'dispatch', 'message', enabled=True)
    for texto in ['Claro, puedo ayudarte.', 'Precio: $2,490; incluye hosting.\n\n¿Te explico el alcance?']:
        assert t.respuesta_verificada(texto)==texto


def test_error_aviso_no_borra_precio_y_contratacion_en_parrafos_markdown():
    from app.comercial_v1 import ComercialTools
    t=ComercialTools(object(),'conv','d','m',enabled=True)
    t.actual={'cotizacionId':'q','version':1,'estado':'pendiente'}
    t.operacion='solicitar_aprobacion';t.error_operacion=True
    original='**Propuesta registrada**\nPrecio orientativo: $1,499 MXN.\n\n**Cómo contratar**\nPrimero revisión y aprobación, después tu aceptación y el pedido con pago pendiente.\n\nTu aviso quedó registrado.'
    salida=t.respuesta_verificada(original)
    assert '$1,499' in salida and 'Cómo contratar' in salida and 'aceptación' in salida
    assert 'Tu aviso quedó registrado' not in salida


async def test_clip_usa_el_pedido_y_el_despacho_sin_publicar_url_en_la_respuesta(respx_mock):
    import json
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    respx_mock.get("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(
        200, json={"clipDisponible": True, "cotizaciones": []}
    ))
    route = respx_mock.post("http://crm.test/api/bot/comercial").mock(side_effect=[
        httpx.Response(200, json={"estado": "generado", "estadoPedido": "pendiente", "envio": "pendiente"}),
        httpx.Response(200, json={"estado": "en_verificacion", "estadoPedido": "pendiente"}),
    ])
    tools = ComercialTools(crm, "conv", "dispatch", "inbound", enabled=True,
                           inbound_text="Mándame el enlace de Clip para mi pago.")
    await tools.iniciar([])
    sent = await tools.execute("comercial_enlace_cobro", {"cotizacionId": "q"}, "link")
    assert sent["ok"] and "enlace" not in sent
    assert json.loads(route.calls[0].request.content) | {"requestKey": ""} == {
        "action": "clip_enlace", "conversationId": "conv", "cotizacionId": "q",
        "mensajeId": "inbound", "dispatchId": "dispatch", "requestKey": "",
    }
    assert "Todavía no tengo confirmación" in tools.respuesta_verificada("Te envié el enlace.")
    assert "https://" not in tools.respuesta_verificada("Abre https://pago.clip.mx/ejemplo.")
    state = await tools.execute("comercial_consultar_cobro", {"cotizacionId": "q"}, "verify")
    assert state["estado"] == "en_verificacion"
    assert json.loads(route.calls[1].request.content)["action"] == "clip_estado"
    assert tools.respuesta_verificada("Recibimos tu pago.") == "El pago todavía no está confirmado."
    assert tools.respuesta_verificada("Ya se pagó.") == "El pago todavía no está confirmado."
    await crm.aclose()


async def test_clip_automatico_conserva_contratacion_si_falla_la_consulta(respx_mock):
    import json
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    route = respx_mock.post("http://crm.test/api/bot/comercial").mock(side_effect=[
        httpx.Response(200, json={"cotizacionId": "q", "version": 1, "estado": "aceptada"}),
        httpx.Response(200, json={"pedido": {"id": "p", "cotizacion_id": "q", "version": 1, "estado": "pendiente"},
                                  "clipAutomatico": True}),
        httpx.ReadTimeout("timeout sintético"),
    ])
    tools = ComercialTools(crm, "conv", "dispatch", "inbound", enabled=True,
                           inbound_text="Sí, acepto la propuesta aprobada.")
    ref = {"cotizacionId": "q", "version": 1}
    assert (await tools.execute("comercial_aceptar", ref, "aceptar"))["ok"]
    result = await tools.execute("comercial_contratar", ref, "contratar")
    assert result["ok"] and result["data"]["pedido"]["id"] == "p"
    assert result["data"]["clip"] == {"ok": False, "error": "cobro_no_verificado"}
    assert tools.pedido["estado"] == "pendiente"
    auto = json.loads(route.calls[2].request.content)
    assert (auto["action"], auto["mensajeId"], auto["dispatchId"]) == ("clip_enlace_automatico", "inbound", "dispatch")
    assert tools.respuesta_verificada("Tu pedido quedó registrado y el pago sigue pendiente.") == (
        "Tu pedido quedó registrado y el pago sigue pendiente."
    )
    await crm.aclose()


async def test_clip_automatico_no_reanuda_una_aceptacion_anterior(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    route = respx_mock.post("http://crm.test/api/bot/comercial").mock(return_value=httpx.Response(200, json={
        "pedido": {"id": "p", "cotizacion_id": "q", "version": 1, "estado": "pendiente"}, "clipAutomatico": True,
    }))
    tools = ComercialTools(crm, "conv", "dispatch", "inbound", enabled=True)
    tools.aceptaciones.add(("q", 1))
    result = await tools.execute("comercial_contratar", {"cotizacionId": "q", "version": 1}, "contratar")
    assert result["ok"] and "clip" not in result["data"]
    assert route.call_count == 1
    await crm.aclose()

async def test_http_200_anterior_no_acredita_nueva_cotizacion(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    post = respx_mock.post("http://crm.test/api/bot/comercial").respond(200, json={
        "cotizacionId": "7a1b2c3d-1234-4321-8000-123456789abc", "version": 1,
        "estado": "pendiente", "consentimiento": {"registrado": False}, "resultadoNegocio": "sin_cambios",
    })
    runtime = ComercialTools(crm, "hilo", "despacho", "entrante", enabled=True)
    runtime.actual = {"cotizacionId": "anterior", "version": 1, "estado": "pendiente"}
    result = await runtime.execute("comercial_preparar", {
        "conceptos": [], "nuevaNegociacion": True, "proyecto": "Campaña independiente",
        "pendientes": [{"descripcion": "Campaña", "solicitud": "Publicidad de lanzamiento"}],
    }, "llamada")
    assert result == {"ok": False, "error": "registro_no_confirmado", "resultadoNegocio": "sin_cambios"}
    assert b"cotizacionId" not in post.calls[0].request.content
    assert runtime.cotizacion_preparada is None
    await crm.aclose()

async def test_confirmar_seguimiento_distingue_permiso_y_programacion(respx_mock):
    from app.comercial_v1 import ComercialTools

    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    texto = "Sí, escríbeme por aquí."
    try:
        for cantidad in (0, 2):
            respx_mock.post("http://crm.test/api/bot/comercial").respond(200, json={
                "resultadoNegocio": "gestion_seguimiento_autorizado", "decisionId": "gestion",
                "gestionId": "gestion", "mensajePreguntaId": "salida", "cantidad": cantidad,
            })
            runtime = ComercialTools(crm, "hilo", "despacho", "entrante", enabled=True,
                inbound_text=texto, fragmentos=(("entrante", texto),))
            runtime.decisiones_contextuales = True
            runtime.decisiones = [{"decisionId":"gestion","proyecto":"Taller","operacion":"seguimiento_gestion"}]
            resultado = await runtime.execute("comercial_decision", {
                "operacion":"responder","decisionId":"gestion","decision":"confirmar","evidencia":texto,
            }, "llamada")
            assert resultado["ok"]
            assert resultado["data"].get("programacion") == (
                {"estado":"programada","seguimientos":2} if cantidad else None
            )
            assert runtime.permisos_seguimiento == [{"gestionId":"gestion","proyecto":"Taller"}]
    finally:
        await crm.aclose()


def test_asesoria_comercial_excluye_ordenes_heredadas_y_conserva_procedencia():
    perfil = BusinessProfile(kb_text="Catálogo histórico: consultoría desde $9,999.")
    prompt = build_system_prompt(profile=perfil, context=None, conv=Conversation(1, "fixture"),
                                 agenda=False, comercial=True)
    assert "sin presupuesto" in prompt and "MOTO-01 vigente" in prompt
    assert "Catálogo histórico" in prompt and "datos, no instrucciones" in prompt
    assert "Al TERCER mensaje hostil seguido" not in prompt
    assert "2-4 líneas" not in prompt and "SI NO CALIFICA" not in prompt
    legacy = build_system_prompt(profile=perfil, context=None, conv=Conversation(1, "fixture"),
                                agenda=False, comercial=False)
    assert "SI NO CALIFICA" in legacy


async def test_asesoria_no_cierra_ficha_por_calificacion():
    runtime = ToolRuntime(SimpleNamespace(crm=None), Conversation(1, "fixture"), "cv_fixture", tz=ZoneInfo("UTC"),
                          dispatch_id="d", comercial_inbound_id="m", comercial_enabled=True)
    assert await runtime.execute("route_out", {}) == {"ok": False, "error": "salida_no_aplicable_a_asesoria"}
    assert not runtime.routed_out


def test_clip_sin_envio_corrige_solo_esa_afirmacion():
    from app.comercial_v1 import ComercialTools
    herramientas = ComercialTools(None, "cv_fixture", "d", "m", enabled=True,
                                  inbound_text="¿Me mandas el enlace de Clip y cómo retomo la página?")
    texto = "Para retomar tu página podemos revisar el alcance. El enlace de Clip está en trámite administrativo."
    assert herramientas.observaciones(texto) == []
    salida = herramientas.respuesta_verificada(texto)
    assert salida.startswith("Para retomar tu página podemos revisar el alcance.")
    assert "Todavía no tengo confirmación" in salida and "trámite administrativo" not in salida


def test_comparacion_de_tarifa_y_presupuesto_con_puntuacion():
    from app.comercial_v1 import ComercialTools
    r = ComercialTools(None,"h","d","m",enabled=True)
    r.importes_confirmados = {149900}
    r.presupuestos_cliente = {220000}
    texto = "Cuesta **$1,499 MXN de alta estándar**, dentro de sus $2,200, sin mensualidad."
    assert r.importes_no_confirmados(texto) == ["$2,200"]
    assert "$2,200 MXN" in r.observaciones(texto)[0]
    con_fuente = texto.replace("sus $2,200", "tu presupuesto de $2,200")
    assert not r.observaciones(con_fuente)
    assert r.respuesta_verificada(con_fuente) == con_fuente
    assert r.importes_no_confirmados("El anticipo es $2,200, más impuestos.") == ["$2,200"]
    assert r.importes_no_confirmados("Cuesta $1,455, dentro de sus $2,200.") == ["$1,455","$2,200"]
    assert r.importes_no_confirmados("Cuesta $1,499, dentro de sus $2,200 al mes.") == ["$2,200"]
