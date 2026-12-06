from zoneinfo import ZoneInfo

from app.comercial_v1 import ComercialTools
from app.cotizaciones import buscar_cotizaciones
from app.crm import CrmClient


INVENTARIO = "a1b2c3d4-1198-4321-9876-f0182f843657"
IDENTIDAD = "c3b2a190-1198-4321-9876-f0182f843657"


def propuesta(id_cotizacion, folio, proyecto, servicio, fecha, version=1):
    return {"id": id_cotizacion, "folio": folio, "estado": "aprobada", "version": version, "created_at": fecha,
            "snapshot": {"unico": 195000, "mensual": 0, "especial": proyecto, "conceptos": [
                {"producto": {"nombre": servicio, "descripcion": "Alcance comercial"}}
            ]}}


INVENTARIO_Q = propuesta(INVENTARIO, "a1b2c3", "Almacén Norte", "Integración de inventario", "2026-11-29T03:30:00Z", 2)
IDENTIDAD_Q = propuesta(IDENTIDAD, "c3b2a1", "Estudio Azul", "Identidad visual", "2026-11-30T15:00:00Z")


def test_busqueda_por_proyecto_servicio_fecha_estado_folio_y_version():
    zona = ZoneInfo("America/Mexico_City")
    universo = [IDENTIDAD_Q, INVENTARIO_Q]
    for filtros in [
        {"texto": "almacen integración"}, {"folio": "a1b2c3"}, {"folio": "A1B2C3D4"},
        {"desde": "2026-11-28", "hasta": "2026-11-28"}, {"orden": "primera"},
        {"estado": "aprobada", "version": 2},
    ]:
        resultado = buscar_cotizaciones(universo, filtros, zona)
        assert resultado["coincidencias"] == 1
        assert resultado["cotizaciones"][0]["cotizacionId"] == INVENTARIO
    assert buscar_cotizaciones(universo, {"importeMXN": 1950, "orden": "menor_importe"}, zona)["coincidencias"] == 2
    assert buscar_cotizaciones(universo, {"texto": "reservas"}, zona)["coincidencias"] == 0


def test_colision_de_prefijo_no_se_resuelve_por_orden():
    otra = propuesta("a1b2c3e5-1198-4321-9876-f0182f843657", "a1b2c3e5", "Sucursal Sur", "CRM", "2026-11-30")
    una = {**INVENTARIO_Q, "folio": "a1b2c3d4"}
    zona = ZoneInfo("UTC")
    assert buscar_cotizaciones([otra, una], {"folio": "a1b2c3", "orden": "ultima"}, zona)["coincidencias"] == 2
    assert buscar_cotizaciones([otra, una], {"folio": "a1b2c3d4"}, zona)["coincidencias"] == 1
    assert buscar_cotizaciones([otra, una], {"folio": "a1b2c3", "texto": "sucursal sur"}, zona)["coincidencias"] == 1


async def test_consulta_ambigua_y_aclaracion_sin_escritura(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-key")
    try:
        detalle = respx_mock.get("http://crm.test/api/bot/comercial", params={
            "conversationId": "hilo", "cotizacionId": INVENTARIO,
        }).respond(200, json={"cotizaciones": [INVENTARIO_Q]})
        lista = respx_mock.get("http://crm.test/api/bot/comercial", params={"conversationId": "hilo"}).respond(
            200, json={"cotizaciones": [IDENTIDAD_Q, INVENTARIO_Q], "negociacionActiva": IDENTIDAD})
        guardar = respx_mock.post("http://crm.test/api/bot/comercial")
        runtime = ComercialTools(crm, "hilo", "despacho", "mensaje", enabled=True)
        buscar = "comercial_buscar_cotizaciones"
        assert (await runtime.execute(buscar, {"importeMXN": 1950}, "1"))["data"]["coincidencias"] == 2
        for nombre in ("comercial_aceptar", "comercial_contratar", "comercial_solicitar_aprobacion"):
            assert (await runtime.execute(nombre, {"cotizacionId": IDENTIDAD, "version": 1}, "2"))["error"] == "seleccionar_negociacion"
        assert "Estudio Azul" in await runtime.finalizar(None)
        assert (await runtime.execute(buscar, {"texto": "almacén norte"}, "3"))["data"]["coincidencias"] == 1
        assert (await runtime.execute("comercial_consultar_aprobacion", {"cotizacionId": INVENTARIO}, "4"))["ok"]
        assert "Folio a1b2c3 · versión 2" in await runtime.finalizar("La propuesta de Almacén Norte está aprobada.")
        assert lista.call_count == detalle.call_count == 1
        assert not guardar.called
    finally:
        await crm.aclose()


async def test_version_historica_es_solo_lectura(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-key")
    try:
        lectura = respx_mock.get("http://crm.test/api/bot/comercial", params={
            "conversationId": "hilo", "cotizacionId": INVENTARIO, "version": 1,
        }).respond(200, json={"versionHistorica": {"folio": "a1b2c3", "version": 1, "snapshot": {"unico": 100000}}})
        escrituras = respx_mock.post("http://crm.test/api/bot/comercial")
        runtime = ComercialTools(crm, "hilo", "despacho", "mensaje", enabled=True, inbound_text="Quiero consultar mi cotización anterior")
        args = {"cotizacionId": INVENTARIO, "version": 1}
        assert (await runtime.execute("comercial_consultar_aprobacion", args, "1"))["ok"]
        assert (await runtime.execute("comercial_aceptar", args, "2"))["error"] == "version_historica_solo_consulta"
        respuesta = await runtime.finalizar("La cotización anterior quedó registrada por $1,000.00 MXN.")
        assert "$1,000.00 MXN" in respuesta and "Folio a1b2c3 · versión 1" in respuesta
        assert lectura.called and not escrituras.called
    finally:
        await crm.aclose()
async def test_busqueda_vacia_no_sustituye_la_orientacion_ni_habilita_escrituras():
    tools = ComercialTools(None, "conv", "despacho", "mensaje", enabled=True)
    tools.cotizaciones = []
    orientacion = "Para la segunda cafetería, podemos revisar una página informativa."
    buscar = "comercial_buscar_cotizaciones"
    for consulta in (
        "¿Qué recuerdas de mi negocio? Solo quiero información, sin cotizar.",
        "Me refiero al segundo local. ¿Qué opción de página web me recomendarías? Solo quiero comparar opciones.",
    ):
        tools.inbound_text = consulta
        assert (await tools.execute(buscar, {"texto": "segundo local"}, "buscar"))["ok"]
        assert await tools.finalizar(orientacion) == orientacion
        assert (await tools.execute("comercial_aceptar", {"cotizacionId": "q", "version": 1}, "aceptar"))["error"] == "seleccionar_negociacion"
        assert "No encontré una cotización" in await tools.finalizar(None)
        assert "$99999" not in await tools.finalizar(orientacion + " Cuesta $99999.")

    tools.inbound_text = "¿Qué recuerdas de la cotización de la segunda cafetería?"
    assert "No encontré una cotización" in await tools.finalizar(orientacion)


async def test_orientacion_recupera_antecedentes_sin_identificadores_ni_precios(respx_mock):
    crm = CrmClient("http://crm.test", "synthetic-commercial-key")
    ruta = respx_mock.get("http://crm.test/api/bot/comercial").respond(
        200, json={"cotizaciones": [
            IDENTIDAD_Q,
            *[propuesta(f"reciente-{i}", f"rec-{i}", f"Proyecto {i}", "Catálogo", "2026-12-01") for i in range(8)],
            INVENTARIO_Q,
        ], "ecp": {"memoria": []}},
    )
    tools = ComercialTools(crm, "conv", "despacho", "mensaje", enabled=True,
                           inbound_text="¿Qué recuerdas de Almacén Norte? Solo quiero comparar opciones.")
    mensajes = []
    await tools.iniciar(mensajes)
    antecedente, = [m["content"] for m in mensajes if m["content"].startswith("Antecedentes del hilo")]
    assert "Almacén Norte" in antecedente and "Integración de inventario" in antecedente
    assert "Estudio Azul" in antecedente and INVENTARIO not in antecedente and "195000" not in antecedente
    assert tools.busqueda is None and tools.cotizacion_consultada is None
    assert ruta.call_count == 1
    await crm.aclose()
