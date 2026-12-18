"""Sonda focalizada de LUK-AS02. Solo Sol Medium, OpenRouter → OpenAI."""
import argparse
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from openai import AsyncOpenAI

from app.comercial_v1 import ComercialTools
from app.formato import a_whatsapp
from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation
from aceptacion_luna_novedad import CrmLectura
from comercial_asesor_modelo_real import ModeloObservado, ROOT
from presupuesto_luk_as02 import (ANCLA_ACEPTACION_SOL, BASE, TOPE_ACEPTACION_SOL,
                                  LimiteOpenRouter, MedidorPiloto, PresupuestoLaboratorio)

MODELO = "openai/gpt-6.2-sol"
ESFUERZO = "medium"
PROVEEDOR = "openai"
MAX_SALIDA = 1536
CASOS = {
    "restauracion": (
        "Restauración de muebles", "Se nos traspapelan las fotos y luego nadie sabe qué trabajo aprobó cada cliente.",
        "El equipo puede preparar una muestra con un ejemplo inventado. El enlace al sistema contable sigue sin validarse.",
        "Me agarraste saliendo a recoger un sillón. ¿Ya me pueden quitar eso de encima o tengo que armar algo? Lo de las clases va aparte.",
    ),
    "avance": (
        "Taller agrícola", "Ordenar servicios por temporada, ubicar maquinaria y asignar llamadas perdidas.",
        "El equipo puede evaluar una muestra de una llamada perdida, sin datos personales.",
        "¿Qué sigue con lo del taller? Traigo el día encima; mi socio también vio un competidor.",
    ),
    "orientacion": (
        "Reparación de bicicletas", "Organizar reparaciones y confirmaciones de entrega sin registrar dos veces.",
        "ModoNext puede revisar un ejemplo de orden de servicio y quién confirma la entrega.",
        "Me urge no duplicar trabajo. Explícame cómo repartiríamos las tareas; todavía no quiero contratar.",
    ),
    "continuidad": (
        "Encuadernación Río", "Las solicitudes de reparación de libros se pierden entre mensajes.",
        "Podemos revisar una solicitud ficticia y sugerir el reparto de trabajo. Falta confirmar si el canal puede automatizarse.",
        "Qué bueno que ya lo vieron. ¿Qué hago primero? Ando entre pedidos. Lo de las clases de encuadernación es otro proyecto.",
    ),
    "delegacion": (
        "Tintorería Brisa", "Quedan prendas listas varios días porque se pierde el aviso de recogida.",
        "ModoNext puede preparar una muestra de aviso de recogida con un ejemplo sin datos personales. La automatización y el precio siguen por evaluar.",
        "La otra agencia acabó dejándome todo a mí. ¿Qué me tocaría hacer hoy y de qué se encargan ustedes? Dime en corto, porfa. Lo de la sucursal norte es aparte.",
    ),
}


CASOS["rio"] = CASOS["continuidad"]


async def preparar(caso):
    proyecto, alcance, resolucion, pregunta = CASOS[caso]
    perfil = BusinessProfile(agent_name="Lukas", instructions=Path("docs/lukas-asesor-v1.md").read_text(encoding="utf-8"))
    sistema = build_system_prompt(profile=perfil, context={}, conv=Conversation(id=1, wa_identity="sintetico", greeted=True),
                                  offered=[], tz=ZoneInfo("America/Mexico_City"), comercial=True)
    mensajes = [{"role": "system", "content": sistema}, {"role": "user", "content": alcance},
                {"role": "assistant", "content": "La revisión quedó registrada y sigue en curso."},
                {"role": "user", "content": pregunta}]
    memoria = []
    if caso in {"continuidad","rio"}:
        presupuesto = "Tengo $1,750 MXN para iniciar; solo subiría si disminuye el tiempo que paso contestando."
        mensajes.insert(2, {"role": "user", "content": presupuesto})
        memoria = [{"campo": "presupuesto", "clase": "hecho_cliente", "valor": presupuesto, "proyecto": proyecto}]
    consulta = {"id": "consulta-lab", "proyecto": proyecto, "tipo": "alcance", "consulta": alcance, "estado": "resuelta",
                "respuesta": resolucion, "actualizadaEn": "2026-12-18T15:35:00.000Z"}
    runtime = ComercialTools(CrmLectura(consulta, memoria), "hilo-lab", "turno-lab", "mensaje-lab", enabled=True,
                             inbound_text=pregunta, ultima_respuesta=datetime(2026, 12, 18, 14, tzinfo=timezone.utc))
    await runtime.iniciar(mensajes)
    recibo = await runtime.execute("comercial_consulta", {"operacion": "retomar", "consultaId": consulta["id"]}, "estado")
    if not recibo["ok"] or not recibo["data"].get("actualizadaDespuesDeMiUltimaRespuesta"):
        raise RuntimeError("La sonda requiere un recibo real de lectura sobre el fixture")
    mensajes.append({"role": "system", "content": "Estado verificado para responder al turno actual: "
                     + json.dumps(recibo, ensure_ascii=False)})
    return mensajes, recibo, runtime


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("caso", choices=CASOS)
    parser.add_argument("--ejecutar", action="store_true", help="Sin esta opción se estima sin inferir.")
    args = parser.parse_args()
    evidencia = ROOT / f"tmp/luk-as02-sol-asesor-{args.caso}.json"
    libro = ROOT / "tmp/luk-as02-lab.sqlite3"
    if not libro.is_file() or (args.ejecutar and evidencia.exists()):
        raise PresupuestoLaboratorio("Falta el libro histórico o ya existe evidencia para este caso")
    config = dict(l.split("=", 1) for l in Path(os.environ["NEA_MODELO_ENV"]).read_text(encoding="utf-8-sig").splitlines()
                  if "=" in l and not l.lstrip().startswith("#"))
    clave = config["LLM_TEST_API_KEY"].strip().strip("'").strip('"')
    if not clave or clave == config.get("LLM_API_KEY", "").strip().strip("'").strip('"'):
        raise PresupuestoLaboratorio("Se requiere la credencial exclusiva del laboratorio")
    limite = LimiteOpenRouter(clave, PROVEEDOR, libro, MODELO, limites=(MAX_SALIDA, MAX_SALIDA), esfuerzo=ESFUERZO)
    limite.medidor = MedidorPiloto(libro, ANCLA_ACEPTACION_SOL, TOPE_ACEPTACION_SOL)
    llm = None
    cota = None

    async def validar(request):
        nonlocal cota
        cuerpo = json.loads(request.content)
        if (cuerpo.get("reasoning") != {"effort": ESFUERZO} or cuerpo.get("model") != MODELO
                or cuerpo.get("provider") != limite.ruta):
            raise PresupuestoLaboratorio("La solicitud no corresponde a Lukas Asesor")
        cota = limite.tarifa_entrada * (len(request.content) + 4096) + limite.tarifa_salida * MAX_SALIDA
        print(f"Reserva previa para {args.caso}: USD {cota:.9f}", flush=True)
        if args.ejecutar:
            await limite.antes(request)

    def simulador(request):
        return httpx.Response(200, json={"id": "estimacion", "model": MODELO, "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "Estimación sin inferencia"}, "finish_reason": "stop"}]})

    try:
        await limite.comprobar()
        mensajes, recibo, runtime = await preparar(args.caso)
        llm = ModeloObservado(api_key=clave, model=MODELO, base_url=BASE, reasoning_effort=ESFUERZO, timeout=60)
        await llm._client.close()
        transporte = None if args.ejecutar else httpx.MockTransport(simulador)
        hooks = {"request": [validar], "response": [limite.despues] if args.ejecutar else []}
        llm._client = AsyncOpenAI(api_key=clave, base_url=BASE, timeout=60, max_retries=0,
                                 http_client=httpx.AsyncClient(event_hooks=hooks, transport=transporte, timeout=60))
        llm.limite, llm.max_prueba, llm.mediciones = limite, MAX_SALIDA, []
        inicio = monotonic()
        respuesta = await llm.complete(mensajes, tools=None)
        if args.ejecutar:
            resultado = {"caso": args.caso, "modelo": MODELO, "esfuerzoSolicitado": ESFUERZO,
                         "proveedorRequerido": PROVEEDOR, "reservaUsd": str(cota), "recibo": recibo,
                         "original": respuesta.content, "whatsapp": a_whatsapp(await runtime.finalizar(respuesta.content) or ""),
                         "latenciaMs": round((monotonic() - inicio) * 1000), "uso": llm.mediciones}
            evidencia.write_text(json.dumps(resultado, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Uso registrado: {llm.mediciones}", flush=True)
    finally:
        await limite.control.aclose()
        if llm:
            await llm._client.close()


if __name__ == "__main__":
    asyncio.run(main())
