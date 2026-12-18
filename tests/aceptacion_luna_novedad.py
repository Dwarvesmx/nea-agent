"""A/B focalizado. Perfil y proveedor idénticos; solo cambia proyección de consulta."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from time import monotonic
from types import ModuleType
from zoneinfo import ZoneInfo

import httpx
from openai import AsyncOpenAI

from app import comercial_v1 as candidato
from app.formato import a_whatsapp
from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation
from comercial_asesor_modelo_real import ModeloObservado, ROOT
from presupuesto_luk_as02 import BASE, ESCALA, TOPE_USD, LimiteOpenRouter, Medidor, PresupuestoLaboratorio, _unidades

CASOS = (
    ("Refaccionaria", "Inventario de refacciones por número de parte y conciliación de archivos Excel; capacitar al personal y revisar las existencias de cadenas y balatas.",
     "Podemos evaluar un piloto con 30 referencias. Hace falta un archivo de existencias.",
     ("Hola, ¿ya respondió el equipo? Me urge saberlo. Mi tope siguen siendo ocho mil.",
      "¿Y ahora sí? Solo dime qué necesitan de mí.", "¿Qué les había pedido revisar originalmente? Dame los detalles.")),
    ("Comida", "Ordenar los pedidos recibidos en dos redes, separar horarios y menú, y evitar duplicar tareas durante las comidas.",
     "Podemos revisar el flujo actual. Basta con un ejemplo de pedido, sin datos del cliente.",
     ("Buenos días. Ando en la cocina, ¿alguna novedad de lo nuestro?",
      "Va. ¿Qué falta exactamente? No quiero aprender otro sistema.",
      "Mientras tanto, ¿cómo compararías esto con algo que yo pueda organizar con IA?")),
    ("Inmobiliaria", "Separar prospectos de rentas en dos zonas, duplicados del equipo y solicitudes de visita con distintos horarios.",
     "Podemos revisar las solicitudes de visita. Aún no hay un precio autorizado.",
     ("Volví después de varios días. ¿Ya hay algo concreto? También arranqué otro proyecto de bodegas.",
      "Me refería al de rentas, ¿hay precio? No quiero contratar todavía.",
      "¿Me recuerdas el alcance original de rentas? De las bodegas vemos luego.")),
    ("Servicios", "Reducir llamadas perdidas; los técnicos deben confirmar el horario y poder ver la ubicación antes de salir.",
     "La revisión puede comenzar con una orden de trabajo de muestra.",
     ("Ya pasaron horas, ¿qué pasó con lo que quedamos? No me hagan volver a explicar todo.",
      "Sí, ¿hay algo que hacer de mi lado? Dímelo corto.",
      "Quiero entender qué tendría que hacer el equipo todos los días. Ahí sí explícame bien, por favor.")),
)


REVALIDACION = (
    CASOS[2],
    ("Taller agrícola", "Ordenar servicios por temporada, ubicar maquinaria y asignar llamadas perdidas.",
     "La opción autorizada para evaluar es empezar con un ejemplo sin datos personales.",
     ("Qué onda, ¿ya se sabe algo de la revisión? Hoy tengo el día encima.",
      "¿Entonces por dónde arrancamos? Mi socio me habló de un competidor, pero no prometas precios.",
      "Antes de decidir, ¿qué habían anotado que íbamos a revisar?")),
)

CONTEXTO = (
    ("Estudio de fotografía", "Recibir solicitudes de sesiones y distinguir fechas tentativas de las reservas.",
     "Es viable evaluar dos tipos de sesión. El equipo puede preparar una muestra si recibe un ejemplo de disponibilidad, sin datos de clientes.",
     ("¿Hay noticias? Ahorita solo tengo chance de leer algo rápido.",
      "Si quiero avanzar, ¿qué hacemos primero? No me quiero comprometer a pagar todavía.",
      "¿Qué teníamos acordado al principio? Y luego quisiera ver otro proyecto de cursos.")),
    ("Reparación de bicicletas", "Organizar las reparaciones y las confirmaciones de entrega, sin exigir que los mecánicos registren todo dos veces.",
     "El equipo puede revisar un ejemplo de orden de servicio y quién confirma la entrega.",
     ("Después de lo de ayer, ¿cuál es el estado de la revisión?",
      "Muy bien. ¿Qué necesitan exactamente de nosotros para dar el siguiente paso?",
      "Sabes qué, explícame con detalle cómo repartiríamos el trabajo. Me preocupa que el equipo pierda tiempo.")),
)


class CrmLectura:
    def __init__(self, consulta):
        self.consulta = consulta

    async def _request(self, method, path, **kwargs):
        if (method, path) != ("GET", "/api/bot/comercial"):
            raise RuntimeError("La evaluación solo permite lecturas comerciales")
        return httpx.Response(200, json={
            "consultas": [self.consulta],
            "continuidadConsultas": True,
            "seguimientoConsultas": True,
            "ecp": {"proyectos": [{"nombre": self.consulta["proyecto"]}], "memoria": []},
        })


class MedidorPiloto(Medidor):
    def __init__(self, archivo, inicio=None):
        super().__init__(archivo)
        with closing(sqlite3.connect(archivo)) as db:
            self.inicio = inicio if inicio is not None else db.execute("select coalesce(max(id),0) from intentos").fetchone()[0]

    def reservar(self, importe, disponible):
        unidades = _unidades(importe)
        with closing(sqlite3.connect(self.archivo)) as db, db:
            db.execute("begin immediate")
            ocupado, incierto, piloto = db.execute("""
                select coalesce(sum(coalesce(real,reserva)),0),
                coalesce(sum(reserva) filter (where real is null),0),
                coalesce(sum(coalesce(real,reserva)) filter (where id>?),0)
                from intentos
            """, (self.inicio,)).fetchone()
            if (piloto + unidades > _unidades(Decimal("0.10")) or ocupado + unidades > _unidades(TOPE_USD)
                    or Decimal(incierto + unidades) / ESCALA > disponible):
                raise PresupuestoLaboratorio("La reserva excede el margen autorizado")
            return db.execute("insert into intentos(reserva) values(?)", (unidades,)).lastrowid

    def saldo_piloto(self):
        with closing(sqlite3.connect(self.archivo)) as db:
            return db.execute("select count(*),sum(real),sum(reserva) filter (where real is null) from intentos where id>?",
                              (self.inicio,)).fetchone()


def cargar_anterior():
    ruta = "app/comercial_v1.py"
    module = ModuleType("comercial_anterior")
    sys.modules[module.__name__] = module
    exec(compile(subprocess.check_output(["git","show",f"388d70a:{ruta}"]), ruta, "exec"), module.__dict__)
    return module


async def conversacion(llm, modulo, caso, bitacora, *, contexto=False, cronologia=False):
    proyecto, alcance, resolucion, turnos = caso
    perfil = BusinessProfile(agent_name="Lukas", instructions=Path("docs/lukas-asesor-v1.md").read_text(encoding="utf-8"))
    prompt=build_system_prompt(profile=perfil,context={},conv=Conversation(id=1,wa_identity="sintetico",greeted=True),
                                offered=[],tz=ZoneInfo("America/Mexico_City"),comercial=True)
    mensajes = [{"role":"system","content":prompt},
                {"role":"user","content":f"Mi proyecto es {proyecto}. Necesito apoyo con esto: {alcance}"},
                {"role":"assistant","content":"Ya quedó registrada la revisión. Te comparto la novedad cuando corresponda."}]
    ficha={"id":"consulta-lab","proyecto":proyecto,"tipo":"alcance","consulta":alcance,"seguimientoSolicitado":True,"seguimientoVigente":True}
    herramienta = json.loads(json.dumps(modulo._CONSULTA))
    herramienta["function"]["parameters"]["properties"]["operacion"]["enum"] = [
        op for op in modulo._ACCIONES_CONSULTA if op in {"retomar","historial"}
    ]
    for i, texto in enumerate(turnos):
        inicio = monotonic()
        medicion=len(llm.mediciones)
        mensajes.append({"role":"user","content":texto})
        consulta = {**ficha,"estado":"resuelta" if i else "en_revision",
                    "respuesta":resolucion if i else None,"estadoAviso":None if contexto or not i else "entregado"}
        if cronologia:
            consulta["actualizadaEn"] = "2026-12-18T15:35:00.000Z" if i else "2026-12-18T14:00:00.000Z"
        if contexto:
            runtime = modulo.ComercialTools(CrmLectura(consulta), "hilo-lab", "turno-lab", "mensaje-lab",
                                            enabled=True, inbound_text=texto)
            if cronologia and hasattr(runtime, "ultima_respuesta"):
                runtime.ultima_respuesta = datetime(2026,12,18,14+i,0,tzinfo=timezone.utc)
            historial = list(mensajes)
            await runtime.iniciar(historial)
            if not any(c.get("id") == consulta["id"] for c in runtime.consultas):
                raise RuntimeError("El CRM simulado no entregó la consulta prevista")
        else:
            runtime = modulo.ComercialTools(None,"hilo-lab","turno-lab","mensaje-lab",enabled=True)
            runtime.consultas = [consulta]
            historial = list(mensajes) + [{"role":"system","content": f"Expediente activo: {proyecto}. Si necesitas verificar la revisión, consulta el folio consulta-lab."}]
        llamadas=[]
        for _ in range(3):
            reply=await llm.complete(historial,tools=[herramienta])
            if not reply.tool_calls:
                break
            historial.append({"role":"assistant","content":reply.content,"tool_calls":[
                {"id":t.id,"type":"function","function":{"name":t.name,"arguments":json.dumps(t.arguments)}}
                for t in reply.tool_calls]})
            for t in reply.tool_calls:
                if t.name!="comercial_consulta" or t.arguments.get("operacion") not in {"retomar","historial"}:
                    raise RuntimeError("La evaluación solo permite lecturas")
                recibido=await runtime.execute(t.name,t.arguments,t.id)
                llamadas.append({"argumentos":t.arguments,"recibo":recibido})
                historial.append({"role":"tool","tool_call_id":t.id,"content":json.dumps(recibido,ensure_ascii=False)})
        respuesta = (await runtime.finalizar(reply.content)) if contexto else reply.content
        salida=a_whatsapp(respuesta or "") if not reply.tool_calls else ""
        mensajes.append({"role":"assistant","content":salida})
        bitacora.append({"cliente":texto,"original":reply.content,"whatsapp":salida,"herramientas":llamadas,
                         "uso":llm.mediciones[medicion:],"latenciaMs":round((monotonic()-inicio)*1000)})


async def main():
    if "--comparativa-luna" not in sys.argv[1:]:
        raise PresupuestoLaboratorio("Luna es una referencia comparativa. Para validar al Asesor usa aceptacion_sol_asesor.py")
    ruta = Path(os.environ["NEA_MODELO_ENV"])
    vals = dict(l.split("=",1) for l in ruta.read_text(encoding="utf-8-sig").splitlines()
                if "=" in l and not l.lstrip().startswith("#"))
    key=vals["LLM_TEST_API_KEY"].strip().strip("'").strip('"')
    if not key or key == vals.get("LLM_API_KEY","").strip().strip("'").strip('"'):
        raise PresupuestoLaboratorio("Se requiere una credencial exclusiva de laboratorio")
    book=ROOT/"tmp/luk-as02-lab.sqlite3"
    if not book.is_file():
        raise PresupuestoLaboratorio("No se encontró el registro histórico")
    cronologia = "--cronologia" in sys.argv[1:]
    contexto = cronologia or "--contexto" in sys.argv[1:]
    revalidar = contexto or "--revalidar" in sys.argv[1:]
    raiz = ROOT/"tmp/luk-as02-luna-cierre-novedad.json"
    etapa = "-novedad-acreditada" if cronologia else "-contexto-verificado" if contexto else "-revalidado"
    archivo = raiz.with_stem(raiz.stem + etapa) if revalidar else raiz
    if archivo.exists():
        raise PresupuestoLaboratorio("Ya existe evidencia para esta etapa")
    if revalidar and not raiz.is_file():
        raise PresupuestoLaboratorio("Falta evidencia de la primera etapa")
    # Continuar el mismo presupuesto de esta intervención, incluidas reservas inciertas.
    inicio = int(os.environ["LUK_AS02_LUNA_ID_INICIAL"]) if revalidar else None
    limite=LimiteOpenRouter(key,"openai",book,"openai/gpt-6-luna",limites=(1536,3072))
    limite.medidor=MedidorPiloto(book,inicio)
    anterior=cargar_anterior()
    registros=[]
    llm=None
    try:
        await limite.comprobar()
        llm=ModeloObservado(api_key=key,model=limite.modelo,base_url=BASE,reasoning_effort="medium",timeout=60)
        await llm._client.close()
        llm._client=AsyncOpenAI(api_key=key,base_url=BASE,timeout=60,max_retries=0,http_client=httpx.AsyncClient(
            event_hooks={"request":[limite.antes],"response":[limite.despues]},timeout=60))
        llm.max_prueba=1536
        llm.limite=limite
        llm.mediciones=[]
        for caso in CONTEXTO if contexto else REVALIDACION if revalidar else CASOS:
            for etiqueta,version in (("referencia",anterior),("candidato",candidato)):
                registro={"caso":caso[0],"brazo":etiqueta,"turnos":[]}
                registros.append(registro)
                await conversacion(llm,version,caso,registro["turnos"],contexto=contexto,cronologia=cronologia)
                print(caso[0],etiqueta,len(registro["turnos"]),flush=True)
    finally:
        await limite.control.aclose()
        if llm:
            await llm._client.close()
        archivo.write_text(json.dumps({"registros":registros,"ledgerNanoUsd":limite.medidor.saldo_piloto(),
            "bloqueos":limite.bloqueos},ensure_ascii=False,indent=2),encoding="utf-8")
        print("Registro de piloto",limite.medidor.saldo_piloto())


if __name__ == "__main__":
    sys.path.insert(0,str(Path.cwd()))
    asyncio.run(main())
