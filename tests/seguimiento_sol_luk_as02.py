"""Validación manual de contenido. Solo laboratorio conciliado y CRM simulado."""
from __future__ import annotations

import argparse
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
from time import monotonic

import httpx
from openai import AsyncOpenAI

from app.followup import procesar_seguimiento
from app.profile import BusinessProfile
from app.state import utcnow
from comercial_asesor_modelo_real import EVIDENCE, ROOT, ModeloObservado
from presupuesto_luk_as02 import BASE, LimiteOpenRouter, PresupuestoLaboratorio
from tests.conftest import CRM_CONV_ID, IDENTITY, crm_context, make_ctx


CASOS = {
    "prospecto": ("Óptica móvil", "asesoramiento", "Instalo una óptica móvil los fines de semana. "
                 "Me gustaría ordenar los pedidos sin tener que quedarme pendiente del teléfono."),
    "aviso": ("Recepción de instrumentos", "propuesta", "El encargado recibe equipos mientras da clases y "
              "necesita saber quién llegará incluso si tiene alumnos."),
    "propuesta": ("Agenda de un estudio de cerámica", "propuesta", "Ya vi la propuesta. "
                 "Me preocupa tener que aprender todo antes de atender los talleres de enero."),
}


class CrmSimulado:
    def __init__(self, plan, cotizaciones):
        self.plan = plan
        self.cotizaciones = cotizaciones
        self.resultados = []

    async def get_context(self, identidad):
        assert identidad == IDENTITY
        return crm_context()

    async def _request(self, method, path, **kwargs):
        assert path == "/api/bot/comercial"
        if method == "GET":
            if kwargs["params"].get("seguimientoId"):
                return httpx.Response(200, json=self.plan)
            return httpx.Response(200, json={"cotizaciones": self.cotizaciones})
        entrada = kwargs["json"]
        if entrada["action"] == "seguimiento_reservar":
            return httpx.Response(200, json={"resultadoNegocio": "generacion_reservada", "intento": 1})
        assert entrada["action"] == "seguimiento_resultado"
        self.resultados.append({k: entrada[k] for k in ("texto", "omision") if k in entrada})
        return httpx.Response(200, json={"resultadoNegocio": "seguimiento_encolado"})


async def main(caso, franjas):
    configuracion = os.getenv("NEA_MODELO_ENV")
    if not configuracion:
        raise SystemExit("Falta NEA_MODELO_ENV con el archivo protegido de ModoNext-Laboratorio.")
    valores = {}
    for linea in Path(configuracion).read_text(encoding="utf-8-sig").splitlines():
        clave, separador, valor = linea.partition("=")
        if separador and not clave.lstrip().startswith("#"):
            valores[clave.strip()] = valor.strip().strip(chr(34)).strip(chr(39))
    key = valores.get("LLM_TEST_API_KEY")
    if not key or key == valores.get("LLM_API_KEY"):
        raise SystemExit("Falta la credencial exclusiva de laboratorio.")
    libro = ROOT / "tmp/luk-as02-lab.sqlite3"
    if not libro.is_file():
        raise SystemExit("No existe el registro conciliado del laboratorio.")
    limite = LimiteOpenRouter(key, "openai", libro, "openai/gpt-6.2-sol", limites=(16384, 32768))
    llm = None
    ctx = make_ctx()
    crm_anterior = ctx.crm
    evidencias = []
    try:
        await limite.comprobar()
        llm = ModeloObservado(api_key=key, model=limite.modelo, base_url=BASE, timeout=90, reasoning_effort="medium")
        await llm._client.close()
        http = httpx.AsyncClient(event_hooks={"request":[limite.antes], "response":[limite.despues]}, timeout=90)
        llm._client = AsyncOpenAI(api_key=key, base_url=BASE, http_client=http, max_retries=0, timeout=90)
        llm.max_prueba = 16384
        llm.limite = limite
        llm.mediciones = []
        ctx.llm = llm
        perfil = BusinessProfile(agent_name="Lukas", instructions=(Path(__file__).resolve().parents[1] /
            "docs/lukas-asesor-v1.md").read_text(encoding="utf-8"))
        class Perfil:
            async def get(self):
                return perfil
        ctx.profile = Perfil()
        os.environ["NEA_COMERCIAL_V1_ENABLED"] = "true"
        proyecto, etapa, mensaje = CASOS[caso]
        objetivo = {"gestionId":"gestion-sintetica","proyecto":proyecto,"etapa":etapa}
        cotizaciones = []
        if etapa == "propuesta":
            objetivo["cotizacionId"] = "propuesta-sintetica"
            cotizaciones.append({"id":"propuesta-sintetica","estado":"aprobada","proyecto":proyecto})
        plan = {"activo":True, **objetivo, "historial":[{"direccion":"in","texto":mensaje}]}
        if caso=="aviso":
            objetivo["aviso"]=True
            plan["aviso"]={"tipo":"aprobacion","proyecto":proyecto,
                "hechos":"Aprobada agenda para recibir instrumentos, dos franjas por día, confirmación por WhatsApp. "
                        "Pago único $1,799 MXN y sin mensualidad. Podemos aclarar dudas del alcance."}
        crm = CrmSimulado(plan, cotizaciones)
        ctx.crm = crm
        for franja in range(1, franjas+1):
            indice = len(llm.mediciones)
            inicio = monotonic()
            await procesar_seguimiento(ctx, {
                "conversation":{"id":CRM_CONV_ID},"dispatchId":f"seg-sol-{franja}","contact":{"identity":IDENTITY},
                "seguimiento":{**objetivo,"franja":franja,"vence":(utcnow()+timedelta(hours=1)).isoformat()},
            })
            salida = crm.resultados[-1]
            evidencias.append({"franja":franja,"resultado":salida,"latencia_ms":round((monotonic()-inicio)*1000),
                               "uso":llm.mediciones[indice:]})
            if "texto" in salida:
                plan["anterior"] = {"estado":"completado","entrega":"delivered",**salida}
                plan["historial"].append({"direccion":"out",**salida})
            else:
                plan["anterior"] = {"estado":salida["omision"]}
    finally:
        await crm_anterior.aclose()
        await limite.control.aclose()
        if llm is not None:
            await llm._client.close()
        if evidencias or limite.bloqueos:
            EVIDENCE.mkdir(parents=True,exist_ok=True)
            destino = EVIDENCE / f"seguimiento-sol-{caso}-{utcnow():%Y%m%dT%H%M%S%f}.json"
            destino.write_text(json.dumps({"caso":caso,"resultados":evidencias,"bloqueos":limite.bloqueos},
                                          ensure_ascii=False,indent=2),encoding="utf-8")
            print(destino)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("caso",choices=CASOS)
    parser.add_argument("--franjas",type=int,choices=(1,2),default=1)
    args=parser.parse_args()
    try:
        asyncio.run(main(args.caso,args.franjas))
    except PresupuestoLaboratorio as exc:
        raise SystemExit(str(exc)) from None
