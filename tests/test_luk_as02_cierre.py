import json
import asyncio
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from app.comercial_v1 import ComercialTools
from app.crm import CrmClient
from app.state import Conversation
from app.tools import ToolRuntime
from app.turn import _tool_loop
from tests.presupuesto_luk_as02 import BASE, MODELO, TOPE_USD, LimiteOpenRouter, Medidor, MedidorPiloto, PresupuestoLaboratorio

async def test_aprobacion_usa_recibo_contextual_con_version_exacta(respx_mock):
    url = "https://crm.invalid/api/bot/comercial"
    crm = CrmClient("https://crm.invalid", "clave-sintetica")
    evidencia = "Va, me avisas porfa. Ojalá podamos empezar pronto"
    ruta = respx_mock.post(url).respond(200,json={
        "decisionId":"pregunta","mensajePreguntaId":"salida","resultadoNegocio":"aviso_aprobacion_autorizado",
        "cotizacionId":"cotizacion","version":1,
    })
    runtime=ComercialTools(crm,"hilo","despacho","respuesta",enabled=True,fragmentos=(("respuesta",evidencia),))
    runtime.decisiones_contextuales=runtime.aviso_aprobacion_contextual=True
    runtime.decisiones=[{"decisionId":"pregunta","cotizacionId":"cotizacion","version":1,"operacion":"aviso_aprobacion"}]
    args={"operacion":"responder","decisionId":"pregunta","decision":"confirmar","evidencia":evidencia,
          "cotizacionId":"cotizacion","version":1}
    assert not (await runtime.execute("comercial_decision",{**args,"version":2},"version-ajena"))["ok"]
    assert not (await runtime.execute("comercial_decision",{**args,"evidencia":"No está en el mensaje"},"x"))["ok"]
    assert (await runtime.execute("comercial_decision",args,"y"))["ok"]
    assert json.loads(ruta.calls.last.request.content)["action"]=="decision_responder"
    assert "si se aprueba" in runtime.decision_recibo
    runtime.cotizacion_consultada=("abc123",1)
    asesoramiento="Puedes reunir las fotos que quieras usar para mostrar tu trabajo."
    assert await runtime.finalizar(asesoramiento)==asesoramiento
    await crm.aclose()


async def test_presupuesto_acumulado_comparte_reservas_y_conserva_incertidumbre(tmp_path):
    archivo = tmp_path / "laboratorio.sqlite"
    a = Medidor(archivo)
    b = Medidor(archivo)
    solicitudes = await asyncio.gather(
        asyncio.to_thread(a.reservar, Decimal("2.1"), TOPE_USD),
        asyncio.to_thread(b.reservar, Decimal("2.1"), TOPE_USD),
        return_exceptions=True,
    )
    aprobado = next(x for x in solicitudes if isinstance(x,int))
    assert sum(isinstance(x,PresupuestoLaboratorio) for x in solicitudes) == 1
    b.conciliar(aprobado,Decimal("1.25"))
    b.conciliar(aprobado,Decimal("0"))
    saldo = TOPE_USD - Decimal("1.25")
    a.reservar(saldo - Decimal(".20"),saldo)
    with pytest.raises(PresupuestoLaboratorio):
        Medidor(archivo).reservar(Decimal(".21"),saldo)


def test_tramo_sol_comparte_saldo_y_respeta_reservas_historicas(tmp_path):
    libro = tmp_path / "laboratorio.sqlite"
    medidor = Medidor(libro)
    historico = medidor.reservar(Decimal("3.6"), TOPE_USD)
    medidor.conciliar(historico, Decimal("3.6"))
    ancla = medidor.reservar(Decimal("0.25"), TOPE_USD)
    with pytest.raises(PresupuestoLaboratorio):
        MedidorPiloto(libro, ancla + 1, Decimal("0.19"))
    primero = MedidorPiloto(libro, ancla, Decimal("0.19"))
    segundo = MedidorPiloto(libro, ancla, Decimal("0.19"))
    intento = primero.reservar(Decimal("0.13"), TOPE_USD)
    with pytest.raises(PresupuestoLaboratorio):
        segundo.reservar(Decimal("0.03"), TOPE_USD)
    primero.conciliar(intento, Decimal("0.04"))
    segundo.reservar(Decimal("0.10"), TOPE_USD)
    assert segundo.saldo_piloto() == (2, 40_000_000, 100_000_000)


async def test_guardia_monetaria_bloquea_antes_del_post(tmp_path):
    contador = 0
    saldo_proveedor = Decimal("1")
    limite_proveedor = TOPE_USD
    periodo = "daily"
    limite = LimiteOpenRouter("clave-ficticia","sintetico",tmp_path/"ledger.sqlite")
    await limite.control.aclose()

    def responder(req):
        nonlocal contador
        ruta=req.url.path
        if ruta.endswith("/key"):
            return httpx.Response(200,json={"data":{"limit":str(limite_proveedor),"limit_remaining":str(saldo_proveedor),"limit_reset":periodo}})
        if ruta.endswith("/endpoints"):
            return httpx.Response(200,json={"data":{"endpoints":[{
                "tag":"sintetico","context_length":1_000_000,"max_completion_tokens":16384,
                "pricing":{"prompt":"0.0000006","completion":"0.000001"},
            }]}})
        contador += 1
        return httpx.Response(200,json={"usage":{}})  # diagnóstico incierto

    transporte=httpx.MockTransport(responder)
    async with httpx.AsyncClient(base_url=BASE,transport=transporte) as limite.control:
        with pytest.raises(PresupuestoLaboratorio, match="acumulado"):
            await limite.comprobar()
        periodo = None
        limite_proveedor = TOPE_USD + Decimal(".01")
        with pytest.raises(PresupuestoLaboratorio, match="acumulado"):
            await limite.comprobar()
        limite_proveedor = TOPE_USD
        await limite.comprobar()
        hooks={"request":[limite.antes],"response":[limite.despues]}
        async with httpx.AsyncClient(transport=transporte,event_hooks=hooks) as cliente:
            cuerpo={"model":MODELO,"messages":[{"role":"user","content":"Sintético"}],"max_tokens":8192,"provider":limite.ruta}
            with pytest.raises(PresupuestoLaboratorio):
                await cliente.post(f"{BASE}/chat/completions",json={**cuerpo,"messages":[{"role":"user","content":"x"*1_000_000}]})
            await cliente.post(f"{BASE}/chat/completions",json=cuerpo)
            with pytest.raises(PresupuestoLaboratorio):
                await cliente.post(f"{BASE}/chat/completions",json=cuerpo)
            with pytest.raises(PresupuestoLaboratorio):
                await cliente.post(f"{BASE}/chat/completions",json={**cuerpo,"max_tokens":1025})
    assert contador == 1


async def test_memoria_deja_el_turno_abierto_para_continuar(respx_mock):
    crm = CrmClient("http://crm.test","ficticia")
    respx_mock.get("http://crm.test/api/bot/comercial").respond(200,json={"cotizaciones":[],"ecp":{"nombre":"Rosa","memoria":[]}})
    registro = respx_mock.post("http://crm.test/api/bot/comercial").respond(200,json={"resultadoNegocio":"memoria_actualizada","datos":1})

    class Modelo:
        llamadas = 0
        async def complete(self,messages,tools):
            self.llamadas += 1
            if self.llamadas == 2:
                assert messages[-1]["role"] == "tool"
                return SimpleNamespace(content="Puedes mostrar tres fragancias de entrada.", tool_calls=[])
            assert any(t["function"]["name"]=="comercial_memoria" for t in tools)
            assert any("Memoria comercial" in m.get("content","") for m in messages)
            return SimpleNamespace(content="",tool_calls=[SimpleNamespace(
                id="memoria",name="comercial_memoria",arguments={
                    "datos":[{"campo":"giro","clase":"hecho_cliente","valor":"vendo perfumes","evidencia":"vendo perfumes"}],
                })])

    ctx = SimpleNamespace(crm=crm,llm=Modelo(),agenda_enabled=False)
    runtime = ToolRuntime(ctx,Conversation(1,"sintetica"),"hilo",dispatch_id="d",comercial_inbound_id="m",
                          comercial_enabled=True,comercial_inbound_text="También vendo perfumes")
    assert "tres fragancias" in await _tool_loop(ctx,[],runtime)
    assert ctx.llm.llamadas == 2
    assert registro.call_count == 1
    assert b'"mensajeOrigenId":"m"' in registro.calls[0].request.content
    assert b'"respuesta"' not in registro.calls[0].request.content
    await crm.aclose()


async def test_recupera_resolucion_por_proyecto_sin_repetir_una_comunicada():
    runtime = ComercialTools(object(),"hilo","d","m",enabled=True)
    runtime.consultas = [
        {"proyecto":"Perfumes artesanales","tipo":"alcance","estado":"resuelta","respuesta":"Podemos revisar una pieza."},
        {"proyecto":"Perfumes tienda","tipo":"precio","estado":"comunicada","respuesta":"Tarifa por confirmar."},
    ]
    consulta = await runtime.execute("comercial_consultar_interna",{"proyecto":"perfumes"},"a")
    assert consulta["error"] == "seleccionar_consulta"
    resultado = await runtime.execute("comercial_consultar_interna",{"proyecto":"perfumes","tipo":"alcance"},"b")
    assert resultado["data"]["textoParaCliente"] == "Sobre «Perfumes artesanales»: Podemos revisar una pieza."
    otra = await runtime.execute("comercial_consultar_interna",{"proyecto":"perfumes tienda"},"c")
    assert "textoParaCliente" not in otra["data"]
    por_precio = await runtime.execute("comercial_consulta",{
        "operacion":"retomar","proyecto":"Perfumes artesanales","tipo":"precio",
    },"precio")
    assert por_precio["data"]["tipoSolicitadoSinCoincidencia"] == "precio"
    assert por_precio["data"]["textoParaCliente"] == "Sobre «Perfumes artesanales»: Podemos revisar una pieza."
    reordenada = await runtime.execute("comercial_consultar_interna",{"proyecto":"Artesanales: publicidad de perfumes"},"d")
    assert reordenada["data"]["estado"] == "resuelta"


async def test_seguimiento_explicito_confirma_recibo_sin_promesa(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-key")
    try:
        respx_mock.get("http://crm.test/api/bot/comercial").respond(200, json={
            "cotizaciones": [], "nuevoProyectoPendiente": True, "seguimientoConsultas": True,
            "consultas": [{"id":"consulta", "proyecto":"Difusión", "tipo":"alcance", "estado":"pendiente"}],
        })
        registro = respx_mock.post("http://crm.test/api/bot/comercial").respond(200, json={
            "consultaId":"consulta", "resultadoNegocio":"seguimiento_registrado",
        })
        runtime = ComercialTools(crm,"hilo","d","m",enabled=True,
                                 inbound_text="Avísame por WhatsApp cuando haya respuesta sobre difusión.")
        assert await runtime.iniciar([]) is None
        assert not registro.called
        assert (await runtime.execute("comercial_consulta_seguimiento", {"consultaId":"consulta"}, "tc"))["ok"]
        assert "Registré tu solicitud de seguimiento" in runtime.respuesta_verificada(None)
        respuesta = "Tu autorización de seguimiento quedó registrada. Podemos empezar por la zona donde te conocen."
        assert await runtime.finalizar(respuesta) == respuesta
        assert registro.call_count == 1
        assert b'"action":"consulta_seguimiento"' in registro.calls[0].request.content
        assert b'"mensajeOrigenId":"m"' in registro.calls[0].request.content
        otro = ComercialTools(crm,"hilo","d2","m2",enabled=True,
                              inbound_text="Solicito una nueva evaluación. Avísame por WhatsApp cuando haya respuesta sobre difusión.")
        assert await otro.iniciar([]) is None
        assert registro.call_count == 1
    finally:
        await crm.aclose()


def test_recibo_de_consulta_conserva_respuesta_y_protege_pago():
    runtime = ComercialTools(None,"hilo","d","m",enabled=True,
                             inbound_text="Solo necesito esa consulta, sin cotizar todavía.")
    runtime.consulta_interna = {"resultadoNegocio":"consulta_registrada"}
    natural = "Ya consulté al equipo. Conviene empezar por la zona donde más te conocen."
    assert runtime.respuesta_verificada(natural) == natural
    assert "pago quedó confirmado" not in (runtime.respuesta_verificada("El pago quedó confirmado.") or "")
    assert "quedó registrada" in runtime.respuesta_verificada(None)
    runtime.inbound_text = "Consulta con el equipo y dime qué opciones tengo."
    respuesta = "Podemos revisar si te conviene empezar por una campaña pequeña."
    assert runtime.respuesta_verificada(respuesta) == respuesta


def test_verificador_no_introduce_estado_de_pago_en_consulta_informativa():
    runtime = ComercialTools(None,"hilo","d","m",enabled=True,inbound_text="¿Qué incluye el servicio?")
    respuesta = "Incluye diseño y asesoría. El pago quedó confirmado."
    assert runtime.respuesta_verificada(respuesta).strip() == "Incluye diseño y asesoría."
    runtime.inbound_text = "¿Se confirmó mi pago?"
    assert "El pago todavía no está confirmado." in runtime.respuesta_verificada(respuesta)


def test_busqueda_por_caracteristica_incluida_sin_confundir_exclusiones():
    runtime = ComercialTools(None, "hilo", "despacho", "entrada", enabled=True)
    runtime.catalogo_actual = [
        {"id": "uno", "nombre": "Solución A", "caracteristicas": ["Búsqueda por categorías"], "compatibles": ["dos"]},
        {"id": "otro", "nombre": "Solución B", "exclusiones": ["Búsqueda por categorías"]},
    ]
    resultado = runtime.catalogo_para_modelo({"texto": "busqueda categorias"})
    assert [p["id"] for p in resultado["productos"]] == ["uno"]
    assert resultado["productos"][0]["compatibles"] == ["dos"]
    resultado = runtime.catalogo_para_modelo({"texto": "MOTO-01 necesito búsqueda por categorias para mi tienda"})
    assert [p["id"] for p in resultado["productos"]] == ["uno"]
    indice = runtime.catalogo_para_modelo({"texto": "MOTO-01"})
    assert indice["productos"][0] == {"id":"uno","nombre":"Solución A"}


async def test_recibo_seguimiento_prevalece_sobre_error_previo():
    runtime = ComercialTools(object(),"hilo","d","m",enabled=True)
    runtime.error_operacion = True
    runtime.operacion = "consulta_interna"
    runtime.seguimiento_confirmado = True
    respuesta = await runtime.finalizar("Quedó registrada tu solicitud.")
    assert "Registré tu solicitud de seguimiento" in respuesta and "propuesta" not in respuesta


async def test_memoria_envia_hecho_literal_aunque_una_interpretacion_exceda_el_contrato(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-key")
    try:
        post = respx_mock.post("http://crm.test/api/bot/comercial").respond(
            200, json={"resultadoNegocio": "memoria_actualizada"}
        )
        runtime = ComercialTools(crm, "hilo", "d", "m", enabled=True,
                                 inbound_text="Anoto las citas de mano")
        runtime.ecp_disponible = True
        evidencia = "Anoto las citas de mano"
        resultado = await runtime.execute("comercial_memoria", {"datos": [
            {"campo": "recursos", "clase": "hecho_cliente", "evidencia": evidencia},
            {"campo": "interes", "clase": "interpretacion", "evidencia": evidencia, "valor": "Interés " * 24},
            {"campo": "preferencia", "clase": "hecho_cliente", "evidencia": "No cotizar."},
            {"campo": "preferencia", "clase": "hecho_cliente", "evidencia": "Avisar por WhatsApp."},
        ]}, "tc-memoria")
        assert resultado["ok"]
        assert json.loads(post.calls[0].request.content)["datos"] == [
            {"campo": "recursos", "clase": "hecho_cliente", "evidencia": evidencia, "valor": evidencia},
        ]
    finally:
        await crm.aclose()


async def test_version_historica_no_bloquea_consulta_independiente(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-key")
    try:
        post = respx_mock.post("http://crm.test/api/bot/comercial").respond(200, json={
            "consultaId": "consulta", "proyecto": "Integración", "estado": "pendiente",
            "resultadoNegocio": "consulta_registrada", "seguimientoSolicitado": True,
        })
        runtime = ComercialTools(crm, "hilo", "d", "m", enabled=True,
                                 inbound_text="Revisa el alcance anterior. Por separado consulta por la integración.")
        runtime.version_historica_consultada = True
        consulta = await runtime.execute("comercial_consulta_interna", {
            "proyecto": "Integración", "tipo": "disponibilidad",
            "consulta": "Confirmar disponibilidad de integración",
        }, "tc-consulta")
        assert consulta["ok"]
        assert post.call_count == 1
        assert "permiso" in runtime.respaldo_cuota()
    finally:
        await crm.aclose()


async def test_permiso_de_consulta_confirmado_no_repite_escritura_ni_se_confunde_con_cotizacion():
    runtime = ComercialTools(None, "hilo", "d", "m", enabled=True)
    runtime.consulta_interna = {"consultaId": "consulta", "seguimientoSolicitado": True}
    resultado = await runtime.execute("comercial_consulta_seguimiento", {"consultaId": "consulta"}, "tc")
    assert resultado["ok"]
    assert resultado["data"]["reutilizado"] is True
    assert not (await runtime.execute("comercial_consulta_seguimiento", {"consultaId": "otra"}, "tc2"))["ok"]
    texto = "Tu permiso de aviso quedó registrado. Tu solicitud quedó registrada para revisión."
    assert runtime.respuesta_verificada(texto) == texto
    assert "no quedó autorizado" in runtime.respuesta_verificada("El consentimiento de la cotización quedó registrado.")
    runtime.inbound_text = "¿Se confirmó mi pago?"
    assert "no está confirmado" in runtime.respuesta_verificada("El pago quedó confirmado.")


def test_presupuesto_del_cliente_no_se_confunde_con_precio():
    runtime = ComercialTools(None,"hilo","d","m",enabled=True,inbound_text="Puedo invertir $500 MXN ahora.")
    runtime.importes_confirmados = {249000}
    assert runtime.importes_no_confirmados("Tienes $500 MXN disponibles. El servicio parte de $2,490 MXN.") == []
    assert runtime.importes_no_confirmados("El servicio cuesta $500 MXN.") == ["$500"]
    assert runtime.importes_no_confirmados("Tienes $500 MXN de anticipo.") == ["$500"]


def test_reparacion_conserva_presupuesto_y_separa_precio_sin_fuente():
    runtime = ComercialTools(None,"hilo","d","m",enabled=True,
                             inbound_text="Tengo $3,000 MXN para arrancar.")
    runtime.importes_confirmados = {249000}
    borrador = "Tomaríamos tus **$3,000 MXN** como tope inicial. Paga $700 MXN al mes."
    presupuesto, precio = runtime.observaciones(borrador)
    assert "tu presupuesto de $3,000 MXN" in presupuesto
    assert "$700" not in presupuesto and "$700" in precio and "$3,000" not in precio
    assert runtime.observaciones("Usaríamos tu presupuesto de $3,000 MXN para evaluar el alcance.") == []
    respuesta = "Tu presupuesto de **$3,000 MXN** sería el tope para plantear el arranque."
    assert runtime.respuesta_verificada(respuesta) == respuesta
    assert "importe por confirmar" in runtime.respuesta_verificada("El servicio cuesta $3,000 MXN.")
    assert "importe por confirmar" in runtime.respuesta_verificada("Tienes **$3,000 MXN** de anticipo.")


async def test_busca_consulta_por_asunto_si_dos_comparten_titulo():
    runtime = ComercialTools(None,"hilo","d","m",enabled=True)
    runtime.consultas = [
        {"id":"inventario","proyecto":"Taller central","tipo":"alcance","estado":"pendiente","objeto":["integracion","inventario"]},
        {"id":"galeria","proyecto":"Taller central","tipo":"alcance","estado":"pendiente","objeto":["galeria","fotografias"]},
    ]
    respuesta = await runtime.execute("comercial_consultar_interna",{"proyecto":"Integrar inventario"},"a")
    assert respuesta["data"]["consultaId"] == "inventario"
    respuesta = await runtime.execute("comercial_consultar_interna",{"proyecto":"Taller central: integrar inventario"},"c")
    assert respuesta["data"]["consultaId"] == "inventario"
    ambigua = await runtime.execute("comercial_consultar_interna",{"proyecto":"Taller central"},"b")
    assert ambigua["error"] == "seleccionar_consulta"


@pytest.mark.parametrize("respuesta", ["sí", "adelante", "me interesa"])
async def test_interes_comercial_en_hilo_largo_conserva_turno(ctx, client, respx_mock, monkeypatch, respuesta):
    from tests.conftest import CRM_URL, IDENTITY, despachar, mock_crm_basics
    monkeypatch.setenv("NEA_COMERCIAL_V1_ENABLED", "true")
    ctx.settings.stall_max_turns = 2
    mock_crm_basics(respx_mock)
    respx_mock.get(f"{CRM_URL}/api/bot/comercial").respond(200, json={"productos": [], "cotizaciones": []})
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "Estoy comparando opciones para mi tienda.")
    await ctx.store.add_message(conv.id, "assistant", "¿Quieres que comparemos qué incluye cada una?")
    await despachar(client, ctx, esperar=True, text=respuesta)
    assert ctx.llm.calls
    assert (await ctx.store.get_or_create_conversation(IDENTITY)).stalled_at is None
    mensajes = ctx.llm.calls[0]["messages"]
    assert any(m["role"] == "user" and m["content"] == respuesta for m in mensajes)
    assert not any("UNA línea cálida de cierre" in str(m["content"]) for m in mensajes)


async def test_imagen_permanece_en_mensaje_del_cliente_con_alerta(ctx, client, respx_mock, monkeypatch):
    from app.media import MediaPart
    from tests.conftest import despachar, mock_crm_basics
    from unittest.mock import AsyncMock
    ctx.settings.stall_max_turns = 1
    mock_crm_basics(respx_mock)
    imagen = "data:image/png;base64,dGVzdA=="
    monkeypatch.setattr("app.turn.media.describe_item", AsyncMock(return_value=MediaPart("Foto de muestra", imagen)))
    await despachar(client, ctx, esperar=True, msg_type="image")
    mensajes = ctx.llm.calls[0]["messages"]
    assert any(m["role"] == "system" and "UNA línea cálida de cierre" in m["content"] for m in mensajes)
    assert [m["role"] for m in mensajes if isinstance(m["content"], list)] == ["user"]


def test_consulta_preexistente_con_cuota_agotada_informa_estado():
    runtime = ComercialTools(None, "hilo", "despacho", "entrada", enabled=True)
    runtime.consulta_interna = {"consultaId": "consulta", "proyecto": "Nueva sucursal",
                               "resultadoNegocio": "sin_cambios", "estado": "en_revision"}
    assert runtime.respaldo_cuota() == "Tu consulta sobre Nueva sucursal sigue en revisión."


async def test_ecp_respeta_limite_explicito_por_encima_del_recorte_anterior(respx_mock, monkeypatch):
    monkeypatch.setenv("NEA_ECP_MAX_BYTES", "32768")
    crm = CrmClient("http://crm.test", "ficticia")
    memoria = [{"campo":"recursos", "valor":"material de catálogo "*7,
                "proyecto":f"Proyecto {i}", "clase":"hecho_cliente"} for i in range(110)]
    respx_mock.get("http://crm.test/api/bot/comercial").respond(
        200, json={"cotizaciones":[], "ecp":{"nombre":"Rosa","memoria":memoria}}
    )
    runtime = ComercialTools(crm, "hilo", "d", "m", enabled=True, inbound_text="Revisemos los recursos.")
    mensajes = []
    try:
        await runtime.iniciar(mensajes)
        proyeccion = next(m["content"] for m in mensajes if m["content"].startswith("Memoria comercial"))
        assert "Proyecto 109" in proyeccion
        assert 16384 < len(proyeccion.encode("utf-8")) < 32768
    finally:
        await crm.aclose()


async def test_aprobacion_puede_reutilizar_referencia_del_recibo_del_turno(respx_mock):
    crm = CrmClient("http://crm.test", "ficticia")
    registro = respx_mock.post("http://crm.test/api/bot/comercial").respond(200, json={
        "cotizacionId":"q", "version":2, "estado":"pendiente", "consentimiento":{"registrado":True},
    })
    runtime = ComercialTools(crm, "hilo", "d", "m", enabled=True, inbound_text="Sí, avísame.")
    try:
        assert (await runtime.execute("comercial_solicitar_aprobacion", {"avisar":True}, "tc"))["error"] == "referencia_cotizacion_necesaria"
        runtime.preparacion_confirmada = {"cotizacionId":"q", "version":2}
        assert (await runtime.execute("comercial_solicitar_aprobacion", {"avisar":True}, "tc2"))["ok"]
        body = json.loads(registro.calls[0].request.content)
        assert (body["cotizacionId"], body["version"], body["mensajeAvisoId"]) == ("q", 2, "m")
    finally:
        await crm.aclose()


async def test_busqueda_vacia_no_oculta_recibo_de_consulta_independiente():
    runtime = ComercialTools(None, "hilo", "despacho", "entrada", enabled=True)
    runtime.busqueda = {"coincidencias": 0, "cotizaciones": []}
    runtime.consulta_interna = {"resultadoNegocio": "consulta_registrada", "seguimientoSolicitado": True}
    texto = "Registré la evaluación. Tu autorización de aviso quedó registrada."
    assert await runtime.finalizar(texto) == texto


async def test_ecp_prioriza_presupuesto_segun_proyecto_al_recortar(respx_mock, monkeypatch):
    monkeypatch.setenv("NEA_ECP_MAX_BYTES", "1024")
    crm = CrmClient("http://crm.test", "ficticia")
    memoria = [{"campo":"recursos", "valor":"material de catálogo "*7,
                "proyecto":f"Proyecto {i}", "clase":"hecho_cliente"} for i in range(20)]
    memoria.extend([
        {"campo":"presupuesto", "valor":"$2,500 MXN", "proyecto":"Cafetería Norte", "clase":"hecho_cliente"},
        {"campo":"flexibilidad", "valor":"puedo ampliar la inversión", "proyecto":"Cafetería Norte", "clase":"hecho_cliente"},
    ])
    respx_mock.get("http://crm.test/api/bot/comercial").respond(
        200, json={"cotizaciones":[], "ecp":{"nombre":"Prospecto", "memoria":memoria}}
    )
    runtime = ComercialTools(crm, "hilo", "d", "m", enabled=True, inbound_text="Retomo la cafetería.")
    mensajes = []
    try:
        await runtime.iniciar(mensajes)
        contexto = next(m["content"] for m in mensajes if m["content"].startswith("Memoria comercial"))
        proyeccion = json.loads(contexto[contexto.index('{"nombre"'):])
        assert [d["campo"] for d in proyeccion["memoria"][:2]] == ["presupuesto", "flexibilidad"]
        assert all(d["proyecto"] == "Cafetería Norte" for d in proyeccion["memoria"][:2])
        assert len(proyeccion["memoria"]) < len(memoria)
    finally:
        await crm.aclose()


def test_recuperacion_conserva_recibo_de_consulta_tras_error_independiente():
    runtime = ToolRuntime(SimpleNamespace(crm=None), Conversation(1, "sintetica"), "hilo",
                          dispatch_id="d", comercial_inbound_id="m", comercial_enabled=True)
    runtime._comercial.consulta_interna = {"resultadoNegocio":"consulta_registrada", "seguimientoSolicitado": True}
    runtime.comercial_ultimo_resultado = {"ok":False, "error":"memoria_sin_evidencia"}
    instruccion = runtime.comercial_recuperacion()
    assert "consulta_registrada" in instruccion and "seguimientoSolicitado" in instruccion


async def test_consulta_y_aviso_en_un_recibo_sin_folio_historico(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-key")
    try:
        respx_mock.get("http://crm.test/api/bot/comercial").respond(200,json={
            "cotizaciones":[], "seguimientoConsultas":True,"evidenciaAvisoResolucion":True,
        })
        post=respx_mock.post("http://crm.test/api/bot/comercial").respond(200,json={
            "consultaId":"inventario","proyecto":"Taller Norte","estado":"pendiente",
            "resultadoNegocio":"consulta_registrada","avisoResultado":"registrado","seguimientoSolicitado":True,
        })
        runtime=ComercialTools(crm,"hilo","d","m",enabled=True,
            inbound_text="¿Podrían revisar el inventario? Les autorizo avisarme por WhatsApp.")
        await runtime.iniciar([])
        runtime.cotizacion_consultada=("abcdef",1)
        respuesta=await runtime.execute("comercial_consulta_interna",{
            "proyecto":"Taller Norte","tipo":"alcance","consulta":"Revisar integración de inventario",
            "avisoResolucion":{"canal":"whatsapp","asunto":"revisar el inventario",
                              "autorizacion":"Les autorizo avisarme por WhatsApp"},
        },"tc")
        assert respuesta["data"]["seguimientoSolicitado"]
        assert json.loads(post.calls[0].request.content)["mensajeOrigenId"] == "m"
        assert post.call_count == 1
        salida=await runtime.finalizar("Podemos preparar primero un flujo sencillo y luego evaluar el inventario.")
        assert "folio" not in salida.lower()
        assert "flujo sencillo" in salida
    finally:
        await crm.aclose()


def test_mismo_importe_en_presupuesto_y_precio_se_verifica_por_ocurrencia():
    runtime=ComercialTools(None,"hilo","d","m",enabled=True,inbound_text="Quiero comparar alternativas.")
    runtime.importes_confirmados.add(149900)
    runtime.presupuestos_cliente.add(250000)
    respuesta=runtime.respuesta_verificada("Tendría sentido invertir más de tus $2,500. El precio es $2,500.")
    assert respuesta == "Tendría sentido invertir más de tus $2,500. El precio es importe por confirmar."


async def test_acredita_presupuesto_del_lote_vigente_sin_convertirlo_en_tarifa(respx_mock):
    crm = CrmClient("https://crm.invalid","clave-sintetica")
    evidencia = "Podemos invertir unos $2,200 al arrancar si nos quita trabajo"
    presupuesto = {"campo":"presupuesto","clase":"hecho_cliente","evidencia":evidencia,"proyecto":"Curso de cerámica"}
    ruta = respx_mock.post("https://crm.invalid/api/bot/comercial")
    try:
        ruta.respond(200,json={"resultadoNegocio":"memoria_actualizada","datos":1})
        runtime = ComercialTools(crm,"hilo","despacho","entrada",enabled=True,inbound_text=evidencia)
        runtime.ecp_disponible = True
        runtime.importes_confirmados = {149900}
        assert (await runtime.execute("comercial_memoria",{"datos":[presupuesto]},"guardar"))["ok"]
        respuesta = ("Con **$2,200 MXN para arrancar** y sin saber si podrán sostener una mensualidad, "
                     "probaría primero las respuestas guardadas.")
        assert not runtime.observaciones(respuesta)
        assert runtime.respuesta_verificada(respuesta) == respuesta
        assert runtime.importes_no_confirmados("Con $2,200 MXN al mes puedes contratar.") == ["$2,200"]
        assert runtime.importes_no_confirmados("Con $2,200 de anticipo, empezamos.") == ["$2,200"]
        assert runtime.importes_no_confirmados("Con $2,200 para la instalación, podemos empezar.") == ["$2,200"]
        assert runtime.respuesta_verificada("Tu tarifa es $2,200 MXN.") == "Tu tarifa es importe por confirmar."

        ruta.respond(200,json={"resultadoNegocio":"memoria_actualizada","datos":1,"descartados":1})
        parcial = ComercialTools(crm,"hilo","otro","entrada",enabled=True,inbound_text=evidencia)
        parcial.ecp_disponible = True
        parcial.importes_confirmados = {149900}
        assert (await parcial.execute("comercial_memoria",{"datos":[presupuesto]},"parcial"))["ok"]
        assert parcial.importes_no_confirmados(respuesta) == ["$2,200"]
    finally:
        await crm.aclose()


def test_respaldo_conserva_recibos_de_consultas_independientes():
    runtime=ComercialTools(None,"hilo","d","m",enabled=True)
    runtime.operaciones_confirmadas={
        "uno":{"ok":True,"data":{"consultaId":"interno-a","proyecto":"Inventario",
              "resultadoNegocio":"consulta_registrada","seguimientoSolicitado":True}},
        "dos":{"ok":True,"data":{"consultaId":"interno-b","proyecto":"Fotografía",
              "resultadoNegocio":"consulta_ampliada"}},
    }
    respaldo=runtime.respaldo_cuota()
    assert "Registré la consulta de Inventario" in respaldo
    assert "Amplié la consulta de Fotografía" in respaldo
    assert respaldo.count("permiso")==1
    assert "interno-" not in respaldo
    salida=runtime.respuesta_verificada(
        "En Inventario podemos empezar con una prueba. El aviso por WhatsApp todavía no quedó autorizado. "
        "Para Fotografía falta confirmar disponibilidad. No solicité aviso por WhatsApp para esta consulta."
    )
    assert "empezar con una prueba" in salida and "falta confirmar disponibilidad" in salida
    assert "todavía no quedó autorizado" not in salida
    assert "Registré tu permiso para avisarte por WhatsApp sobre Inventario" in salida
    assert "WhatsApp sobre Fotografía" not in salida


async def test_memoria_de_rafaga_acredita_cada_hecho_en_su_mensaje(respx_mock):
    crm=CrmClient("http://crm.test","synthetic-key")
    try:
        post=respx_mock.post("http://crm.test/api/bot/comercial").mock(
            side_effect=[
                httpx.Response(200,json={"resultadoNegocio":"memoria_actualizada","datos":1}),
                httpx.Response(200,json={"resultadoNegocio":"memoria_actualizada","datos":1}),
            ]
        )
        runtime=ComercialTools(crm,"hilo","d","m2",enabled=True,
            inbound_text="vendo tamales",fragmentos=(("m1","vendo tamales"),("m2","que me marquen")))
        runtime.ecp_disponible=True
        datos=[{"campo":"giro","clase":"hecho_cliente","evidencia":"vendo tamales"},
               {"campo":"preferencia","clase":"hecho_cliente","evidencia":"que me marquen"}]
        salida=await runtime.execute("comercial_memoria",{"datos":datos},"memoria")
        assert salida["data"]["datos"]==2
        assert [json.loads(c.request.content)["mensajeOrigenId"] for c in post.calls]==["m1","m2"]
    finally:
        await crm.aclose()


async def test_herramienta_consolidada_de_consulta_mantiene_facultades(respx_mock):
    crm=CrmClient("http://crm.test","synthetic-key")
    try:
        runtime=ComercialTools(crm,"hilo","d","m",enabled=True,inbound_text="Queremos evaluar el inventario")
        runtime.consultas=[{"id":"consulta","proyecto":"Taller Norte","tipo":"alcance","estado":"pendiente"}]
        herramientas=[t["function"]["name"] for t in runtime.schemas()]
        assert "comercial_consulta" in herramientas
        assert not {"comercial_consulta_interna","comercial_consultar_interna","comercial_consulta_seguimiento"} & set(herramientas)
        resultado=await runtime.execute("comercial_consulta",{"operacion":"retomar","proyecto":"Taller Norte"},"leer")
        assert resultado["data"]["consultaId"]=="consulta"
        identificada=await runtime.execute("comercial_consulta",{"operacion":"retomar","consultaId":"consulta"},"leer_id")
        assert identificada["data"]["consultaId"]=="consulta"
        rechazo=await runtime.execute("comercial_consulta",{"operacion":"retomar","proyecto":"Taller Norte","avisoResolucion":{}},"intento")
        assert not rechazo["ok"]
    finally:
        await crm.aclose()


def test_pedidos_del_negocio_no_se_confunden_con_una_contratacion_de_modonext():
    runtime=ComercialTools(None,"hilo","d","m",enabled=True,inbound_text="Se me pierden pedidos.")
    asesoramiento="Primero separaría las consultas de los pedidos confirmados. La idea sería que los pedidos queden registrados."
    assert runtime.respuesta_verificada(asesoramiento)==asesoramiento
    assert "todavía no quedó confirmada" in runtime.respuesta_verificada("Tu pedido está listo.")


async def test_decision_contextual_usa_objeto_del_servidor_y_acredita_fragmento_literal(respx_mock):
    crm=CrmClient("http://crm.test","synthetic-key")
    try:
        post=respx_mock.post("http://crm.test/api/bot/comercial").respond(
            200,json={"decisionId":"decision","consultaId":"consulta","mensajePreguntaId":"salida",
                      "resultadoNegocio":"seguimiento_registrado"})
        mensaje="Hagámoslo así"
        runtime=ComercialTools(crm,"hilo","despacho","otro",enabled=True,
            fragmentos=(("entrada",mensaje),("otro","Una pregunta más")))
        runtime.decisiones_contextuales=True
        runtime.decisiones=[{"decisionId":"decision","consultaId":"consulta","operacion":"aviso_resolucion"}]
        args={"operacion":"responder","decisionId":"decision","consultaId":"consulta",
              "evidencia":mensaje,"decision":"confirmar","gestion":"aviso_resolucion"}
        ajeno=await runtime.execute("comercial_decision",{**args,"consultaId":"distinta"},"ajeno")
        assert ajeno["error"]=="decision_no_vigente"
        hecho=await runtime.execute("comercial_decision",args,"confirmar")
        assert hecho["ok"] and runtime.seguimiento_confirmado and len(post.calls)==1
        body=json.loads(post.calls.last.request.content)
        assert body["mensajeOrigenId"]=="entrada" and "consultaId" not in body
        assert body["dispatchId"]=="despacho"
        assert "gestion" not in body
        assert runtime._origen_evidencia_decision(mensaje+"\nUna pregunta más")=="otro"
    finally:
        await crm.aclose()


async def test_posponer_con_recibo_y_evidencia_del_fragmento_original(respx_mock):
    crm=CrmClient("http://crm.test","synthetic-key")
    try:
        post=respx_mock.post("http://crm.test/api/bot/comercial").respond(
            200,json={"resultadoNegocio":"propuesta_pospuesta","cotizacionId":"web","version":1,"estado":"pospuesta"})
        runtime=ComercialTools(crm,"hilo","d","m2",enabled=True,fragmentos=(
            ("m1","Deja la web para después"),("m2","¿Cuánto cuesta la tarjeta?")))
        args={"operacion":"posponer","cotizacionId":"web","version":1,"evidencia":"Deja la web para después"}
        sin_capacidad=await runtime.execute("comercial_continuidad_propuesta",args,"sin")
        assert sin_capacidad["error"]=="no_disponible"
        runtime.continuidad_propuestas=True
        rechazo=await runtime.execute("comercial_continuidad_propuesta",{**args,"evidencia":"Texto no presente"},"falsa")
        assert rechazo["error"]=="decision_sin_evidencia"
        assert runtime.respaldo_cuota() is None
        salida=await runtime.execute("comercial_continuidad_propuesta",args,"real")
        assert salida["ok"]
        assert len(post.calls)==1
        assert json.loads(post.calls.last.request.content)["mensajeOrigenId"]=="m1"
        assert "en pausa" in runtime.respaldo_cuota()
    finally:
        await crm.aclose()


async def test_referencia_implicita_orienta_el_ecp_y_no_habilita_mutaciones(respx_mock):
    crm=CrmClient("http://crm.test","synthetic-key")
    try:
        respx_mock.get("http://crm.test/api/bot/comercial").respond(200,json={
            "cotizaciones":[],"seguimientoConsultas":True,"consultas":[
                {"id":"interno","proyecto":"Taller Norte","tipo":"alcance","estado":"pendiente"}],
            "ecp":{"memoria":[
                {"proyecto":"Bazar Sur","campo":"presupuesto","clase":"hecho_cliente","valor":"$500"},
                {"proyecto":"Taller Norte","campo":"siguiente_paso","clase":"hecho_cliente","valor":"primero revisar inventario"},
            ]},
        })
        runtime=ComercialTools(crm,"hilo","d","m",enabled=True,inbound_text="¿Y lo de antes cómo va?")
        mensajes=[{"role":"user","content":"Para Taller Norte prefiero revisar inventario."},
                 {"role":"assistant","content":"Podemos empezar por ahí."},
                 {"role":"user","content":"¿Y lo de antes cómo va?"}]
        await runtime.iniciar(mensajes)
        ecp=next(m["content"] for m in mensajes if m["content"].startswith("Memoria comercial"))
        assert '"referenciaReciente":"Taller Norte"' in ecp
        assert ecp.index("primero revisar inventario")<ecp.index("$500")
        assert runtime.proyecto_mencionado is None
        runtime.version_historica_consultada=True
        res=await runtime.execute("comercial_consulta",{"operacion":"retomar","proyecto":"Taller Norte"},"r")
        assert res["data"]["consultaId"]=="interno"
        rechazo=await runtime.execute("comercial_aceptar",{"cotizacionId":"q","version":1},"no")
        assert rechazo["error"]=="version_historica_solo_consulta"
    finally:
        await crm.aclose()


async def test_novedad_fuera_de_seis_y_presupuesto_de_otro_proyecto(respx_mock):
    from datetime import datetime, timezone
    crm = CrmClient("http://crm.test", "ficticia")
    consultas = [dict(id=str(i), proyecto=f"Tienda {i}", estado="pendiente") for i in range(8)]
    consultas[-1].update(estado="resuelta", actualizadaEn="2026-12-18T14:30:00Z", respuesta="Evaluación autorizada")
    consultas[0]["actualizadaEn"] = "fecha inválida"
    memoria = [dict(proyecto="Tienda 2", clase="hecho_cliente", campo="presupuesto", valor="$900")]
    respx_mock.get("http://crm.test/api/bot/comercial").respond(
        200, json={"consultas":consultas, "ecp":{"memoria":memoria,"proyectos":[]}})
    runtime = ComercialTools(crm,"hilo","d","m",enabled=True,inbound_text="¿Hay algo nuevo para Tienda 7?",
                              ultima_respuesta=datetime(2026,12,18,13,tzinfo=timezone.utc))
    mensajes = []
    try:
        await runtime.iniciar(mensajes)
        bloque = next(m["content"] for m in mensajes if m["content"].startswith("Memoria comercial"))
        indice = json.loads(bloque[bloque.index("{"):])["consultas"]
        assert indice[0]["id"] == "7"
        assert indice[0]["actualizadaDespuesDeMiUltimaRespuesta"]
        assert "actualizadaDespuesDeMiUltimaRespuesta" not in next(x for x in indice if x["id"]=="0")
        assert "Evaluación autorizada" not in bloque
        assert not runtime.presupuestos_cliente
        estado = await runtime.execute("comercial_consulta",{"operacion":"retomar","consultaId":"7"},"leer")
        assert estado["data"]["actualizadaDespuesDeMiUltimaRespuesta"]
        assert "Evaluación autorizada" in estado["data"]["textoParaCliente"]
    finally:
        await crm.aclose()


async def test_revocacion_invalida_vista_del_turno_sin_borrar_recibo(respx_mock):
    crm = CrmClient("http://crm.test","synthetic-key")
    try:
        runtime = ComercialTools(crm,"hilo","d","m",enabled=True,
                                 fragmentos=(("m","Prefiero volver yo"),))
        runtime.decisiones_contextuales = runtime.seguimiento_consultas = True
        runtime.consultas = [dict(id=x, proyecto=x, estado="pendiente", seguimientoSolicitado=True,
                                 seguimientoVigente=True) for x in ("a","b")]
        recibo = dict(consultaId="a", proyecto="a", estado="pendiente", resultadoNegocio="consulta_registrada",
                      seguimientoSolicitado=True)
        runtime.consulta_interna = recibo
        runtime.operaciones_confirmadas["a"] = {"ok":True,"data":recibo}
        respx_mock.post("http://crm.test/api/bot/comercial").respond(
            200,json={"consultaId":"a","resultadoNegocio":"seguimiento_revocado"})
        resultado = await runtime.execute("comercial_decision",
            {"operacion":"revocar","consultaId":"a","evidencia":"Prefiero volver yo"},"revocar")
        assert resultado["ok"]
        for ref in ("a","b"):
            lectura = await runtime.execute("comercial_consulta",{"operacion":"retomar","consultaId":ref},ref)
            assert lectura["data"]["seguimientoVigente"] is (ref=="b")
        assert recibo["seguimientoSolicitado"] is True
        assert "cancelé" in runtime.respaldo_cuota()
        assert "registrado tu permiso" not in runtime.respaldo_cuota()
        assert "aviso" not in runtime.respaldo_consulta()
    finally:
        await crm.aclose()


def test_saldo_proveedor_retrasado_conserva_reservas(tmp_path, monkeypatch):
    from tests import presupuesto_luk_as02 as lab
    archivo = tmp_path / "libro.sqlite"
    base = Medidor(archivo)
    ancla = base.reservar(Decimal("0.115398964"), TOPE_USD)
    monkeypatch.setattr(lab,"ANCLA_ACEPTACION_SOL",ancla)
    tramo = MedidorPiloto(archivo,ancla,lab.TOPE_ACEPTACION_SOL)
    previo = tramo.reservar(Decimal("0.0636875"),lab.SALDO_INICIAL_SOL)
    tramo.conciliar(previo,Decimal("0.0098355"))
    with pytest.raises(PresupuestoLaboratorio):
        tramo.reservar(Decimal("0.065"),lab.SALDO_INICIAL_SOL)
    tramo.reservar(Decimal("0.063"),lab.SALDO_INICIAL_SOL)


def test_traza_de_ajuste_sin_texto_ni_identificadores(monkeypatch):
    eventos = []
    monkeypatch.setattr("app.comercial_v1.registrar_llm",lambda evento,**datos: eventos.append((evento, datos)))
    r = ComercialTools(None,"cliente-privado","despacho-privado","mensaje-privado",enabled=True)
    r.importes_confirmados = {150000}
    salida = r.respuesta_verificada("Mejor empezar por las reservas. El precio es $800 MXN.")
    assert "Mejor empezar por las reservas." in salida and "$800" not in salida
    evento, datos = eventos[-1]
    assert evento == "ajuste_comercial" and datos["importes"] == 1 and len(datos["turno_hash"]) == 64
    assert not any(valor in str(datos) for valor in ("privado","800","reservas"))
