"""Modelo real, decisión autónoma, runtime Nea y API comercial PostgreSQL aislada.
Perfil propuesto local; NO se presenta como exportación de la configuración productiva.
Sin WhatsApp ni cobros. La falla de API es inyección explícita en un único caso.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from time import monotonic
from openai import AsyncOpenAI
from presupuesto_luk_as02 import BASE, MODELO, MAX_SALIDA, MAX_SALIDA_COMPLEJA, LimiteOpenRouter, PresupuestoLaboratorio
from presupuesto_luk_as02 import ANCLA_ACEPTACION_SOL, TOPE_ACEPTACION_SOL, MedidorPiloto
from zoneinfo import ZoneInfo
from types import SimpleNamespace
import asyncpg
import httpx
from app.crm import CrmClient
from app.consumo import AMBITOS, Consumo, ConsumoBloqueado, Politica, consumo_actual, estimar_reserva
from app.llm import OpenAiLlm, LlmExhausted
from app.profile import BusinessProfile
from app.prompt import build_system_prompt
from app.state import Conversation
from app.tools import ToolRuntime
from app.turn import _tool_loop

ROOT=Path(__file__).resolve().parents[2]
EVIDENCE=ROOT/'tmp/lukas-asesor-20261117'

class ModeloObservado(OpenAiLlm):
    def limites_generacion(self):
        return self.limite.limites if self.limite else (self.max_prueba, self.max_prueba)
    def _extras(self):
        # Límite de salida solo del ensayo: evita reservar 65536 tokens por
        # respuesta. No altera modelo, selección de herramientas ni producción.
        extra=super()._extras()
        extra['max_tokens']=getattr(self, 'max_prueba', 2048)
        if self.limite is not None:
            extra.update(provider=self.limite.ruta,usage={"include":True})
        return extra

    def _parse(self, resp):
        result=OpenAiLlm._parse(resp)
        uso = getattr(resp, "usage", None)
        self.mediciones.append({
            "entrada": getattr(uso, "prompt_tokens", None),
            "salida": getattr(uso, "completion_tokens", None),
            "total": getattr(uso, "total_tokens", None),
            "usd_reportados": getattr(uso, "cost", None),
            "herramientas":len(result.tool_calls),
            "proveedor":getattr(resp,"provider",None),
            "fin":resp.choices[0].finish_reason if resp.choices else None,
            "razonamiento":getattr(getattr(uso,"completion_tokens_details",None),"reasoning_tokens",None),
            "caracteres_visibles":len(result.content or ""),
        })
        if not result.content and not result.tool_calls:
            meta={'http_status':'2xx (SDK devolvió respuesta)', 'max_tokens':self.max_prueba, 'model':getattr(resp,'model',None),'usage':{'prompt':getattr(getattr(resp,'usage',None),'prompt_tokens',None),'completion':getattr(getattr(resp,'usage',None),'completion_tokens',None)},'choices':[{'finish_reason':c.finish_reason,'native_finish_reason':(getattr(c,'model_extra',None) or {}).get('native_finish_reason'),'refusal':bool(getattr(c.message,'refusal',None)),'content_type':type(c.message.content).__name__,'content_length':len(c.message.content or []),'tool_calls':len(getattr(c.message,'tool_calls',None) or []),'has_reasoning':bool(getattr(c.message,'reasoning',None))} for c in resp.choices]}
            EVIDENCE.mkdir(parents=True,exist_ok=True)
            with (EVIDENCE/'respuestas-vacias.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(meta)+'\n')
        return result

class ReproduccionSol:
    """Reproduce decisiones sintéticas históricas con los identificadores del nuevo PostgreSQL."""
    def __init__(self, caso, limite, origen="cierre"):
        ruta = EVIDENCE / f"modelo-real-openai-gpt-6.2-sol-openai-dorados-medium-{caso}-{origen}-resultados.json"
        self.origen = ruta.name
        anterior, = json.loads(ruta.read_text(encoding="utf-8"))
        self.rondas = iter(m["herramientas"] for turno in anterior["uso_por_turno"] for m in turno)
        self.acciones = iter(anterior["choices"])
        self.textos = iter(v["original"] for v in anterior["verificaciones"])
        self.reservas = []
        self.limite = limite

    def responder(self, request):
        cuerpo = json.loads(request.content)
        self.reservas.append(str(self.limite.tarifa_entrada * (len(request.content) + 4096)
                                 + self.limite.tarifa_salida * cuerpo["max_tokens"]))
        n = next(self.rondas)
        calls = []
        for indice in range(n):
            accion = next(self.acciones)
            args = accion["arguments"]
            for campo, coleccion, clave in (("consultaId", "consultas", "id"), ("decisionId", "decisiones", "decisionId")):
                if campo in args:
                    objeto, = getattr(self.runtime, coleccion)
                    args[campo] = objeto[clave]
            calls.append({"id":f"replay-{len(self.reservas)}-{indice}", "type":"function",
                          "function":{"name":accion["name"],"arguments":json.dumps(args,ensure_ascii=False)}})
        mensaje = {"role":"assistant","tool_calls":calls} if calls else {"role":"assistant","content":next(self.textos)}
        return httpx.Response(200,json={"id":"replay","model":cuerpo["model"],"choices":[
            {"index":0,"message":mensaje,"finish_reason":"tool_calls" if calls else "stop"}]})


class TrazaModelo:
    def __init__(self,llm):self.llm=llm;self.choices=[]
    async def complete(self,messages,tools):
        legado, reserva = estimar_reserva(messages, tools, self.llm.max_prueba)
        indice = len(self.llm.mediciones)
        inicio=monotonic()
        reply=await self.llm.complete(messages,tools=tools)
        for dato in self.llm.mediciones[indice:]:
            dato.update(unidades_legadas_estimadas=legado, reserva_tokens_estimada=reserva,
                        contexto_bytes=len(json.dumps([messages,tools],ensure_ascii=False).encode("utf-8")),
                        ecp_bytes=sum(len(str(m.get("content","")).encode("utf-8")) for m in messages if str(m.get("content","")).startswith("Memoria comercial, solo datos.")),
                        regeneracion=any(str(m.get("content","")).startswith("Reformula tu respuesta") for m in messages if m.get("role")=="system"),
                        latencia_ms=round((monotonic()-inicio)*1000))
        self.choices.extend([{'name':t.name,'arguments':t.arguments} for t in reply.tool_calls])
        return reply

class TrazaCrm(CrmClient):
    def __init__(self,url,fail=False):super().__init__(url,'synthetic-commercial-test-bot-key');self.trace=[];self.fail=fail
    async def _request(self,method,path,**kwargs):
        body=kwargs.get('json') or {}
        if self.fail and body.get('action')=='solicitar_aprobacion' and body.get('mensajeAvisoId'):
            response=httpx.Response(503,json={'error':{'code':'crm_no_disponible'}})
        else:response=await super()._request(method,path,**kwargs)
        self.trace.append({'method':method,'path':path,'body':body,'status':response.status_code,'result':response.json()})
        return response

async def main():
    url=sys.argv[1]
    casos = set(sys.argv[3].split(",")) if len(sys.argv)>3 and sys.argv[3] else set()
    laboratorio = "perfumes_luk_as02" in casos
    if laboratorio and casos!={"perfumes_luk_as02"}:
        raise PresupuestoLaboratorio("El presupuesto se limita al A/B de perfumes")
    ruta = os.getenv("NEA_MODELO_ENV")
    if laboratorio and not ruta:
        raise PresupuestoLaboratorio("Falta NEA_MODELO_ENV con la credencial de laboratorio")
    vals={}
    for line in Path(ruta or ROOT/'.env').read_text(encoding='utf-8-sig').splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            k,v=line.split('=',1);vals[k.strip()]=v.strip().strip(chr(34)).strip(chr(39))
    model=sys.argv[2] if len(sys.argv)>2 else 'google/gemini-3-flash-preview'
    modo = os.getenv("COMERCIAL_FOCAL")
    etiqueta = os.getenv("COMERCIAL_COMPARATIVA_REV","")
    cierre_sol = modo == "dorados" and etiqueta.split("-",1)[0] in {"s01", "s02"}
    replay = None
    caso_contextos = modo == "comparativa" and etiqueta in {"contextos-dev","contextos-dev-final","contextos-dev-revalidado"}
    if etiqueta and (modo not in {"comparativa","dorados"} or not re.fullmatch(r"[a-z0-9-]{1,40}", etiqueta)):
        raise PresupuestoLaboratorio("Identificador de evidencia inválido")
    focal = laboratorio and modo in {"critico", "completo", "taller","perfumes","seguimiento","taller-galeria","evaluacion","presupuesto","acompanamiento","comparativa","dorados"}
    pool = None
    esfuerzo = ""
    ampliado = focal and os.getenv("COMERCIAL_FOCAL_AMPLIADO") == "1"
    limites = (16384,32768) if ampliado else (MAX_SALIDA,MAX_SALIDA_COMPLEJA)
    ventana, rondas, timeout, turno_maximo = (60,20,90,600) if ampliado else (20,10,60,300)
    if ampliado:
        os.environ["NEA_ECP_MAX_BYTES"] = "32768"
    if cierre_sol:
        if (not laboratorio or model != "openai/gpt-6.2-sol" or os.getenv("COMERCIAL_FOCAL_PROVIDER") != "openai"
                or os.getenv("COMERCIAL_FOCAL_REASONING") != "medium" or ampliado):
            raise PresupuestoLaboratorio("El cierre del Asesor requiere Sol Medium por OpenRouter y OpenAI")
        prefijo = "replay" if "-replay-" in etiqueta else "modelo-real"
        evidencia_sol = EVIDENCE / f"{prefijo}-openai-gpt-6.2-sol-openai-dorados-medium-{etiqueta}-resultados.json"
        if evidencia_sol.exists():
            raise PresupuestoLaboratorio("Ya existe evidencia del caso solicitado")
        limites = (1536, 2048)
    if laboratorio:
        dsn = os.getenv("DATABASE_URL","")
        if not dsn.startswith("postgres://comercial:") or "@127.0.0.1:55546/postgres" not in dsn:
            raise PresupuestoLaboratorio("Se requiere el PostgreSQL descartable del arnés")
        key = vals.get("LLM_TEST_API_KEY")
        proveedor = os.getenv("COMERCIAL_FOCAL_PROVIDER") if focal else vals.get("LLM_TEST_PROVIDER")
        if not key or not proveedor or key == vals.get("LLM_API_KEY") or (not focal and model != MODELO):
            raise PresupuestoLaboratorio("Falta una credencial y un endpoint exclusivos de laboratorio")
        libro = ROOT/"tmp/luk-as02-lab.sqlite3"
        if cierre_sol and not libro.is_file():
            raise PresupuestoLaboratorio("Falta el libro histórico")
        limite = LimiteOpenRouter(key,proveedor,libro,model,limites=limites,esfuerzo="medium" if cierre_sol else None)
        if cierre_sol:
            limite.medidor = MedidorPiloto(libro, ANCLA_ACEPTACION_SOL, TOPE_ACEPTACION_SOL)
        await limite.comprobar()
        pool=await asyncpg.create_pool(dsn)
        directorio=await pool.fetchval("show data_directory")
        if "/tmp/comercial-pg-" not in directorio.replace("\\","/"):
            raise PresupuestoLaboratorio("PostgreSQL fuera del laboratorio")
        for migracion in ("011_consumo_comercial.sql","012_reserva_tokens.sql"):
            await pool.execute((Path("migrations")/migracion).read_text(encoding="utf-8"))
        esfuerzo = os.getenv("COMERCIAL_FOCAL_REASONING", "") if focal else ""
        if esfuerzo not in {"", "medium", "high"}:
            raise PresupuestoLaboratorio("Esfuerzo experimental inválido")
        llm=ModeloObservado(api_key=key,model=model,base_url=BASE,timeout=timeout,reasoning_effort=esfuerzo)
        await llm._client.close()
        if cierre_sol and "-replay-" in etiqueta:
            caso_replay, variante = etiqueta.split("-replay-", 1)
            replay = ReproduccionSol(caso_replay,limite, "decision" if variante == "decision" else "cierre")
            cliente = httpx.AsyncClient(transport=httpx.MockTransport(replay.responder))
        else:
            cliente=httpx.AsyncClient(event_hooks={"request":[limite.antes],"response":[limite.despues]},timeout=timeout)
        llm._client=AsyncOpenAI(api_key=key,base_url=BASE,http_client=cliente,max_retries=0,timeout=timeout)
    else:
        limite = None
        llm=ModeloObservado(api_key=vals['LLM_API_KEY'],model=model,base_url=vals['LLM_BASE_URL'],timeout=60)
    llm.limite = limite
    llm.mediciones = []
    llm.max_prueba = limites[0] if laboratorio else 2048
    instrucciones = {
        "A": Path("docs/lukas-asesor-v1.md").read_text(encoding="utf-8"),
        "B": Path("docs/lukas-int01.md").read_text(encoding="utf-8"),
    }
    dorado = None
    if focal and modo == "dorados":
        dorados = json.loads(Path("tests/luk_as02_dorados.json").read_text(encoding="utf-8"))
        dorado = dorados.get(etiqueta.split("-",1)[0])
        if not dorado:
            raise PresupuestoLaboratorio("Indica el caso dorado mediante la etiqueta de evidencia")
        if etiqueta.endswith("-parafrasis"):
            if not dorado.get("parafrasis"):
                raise PresupuestoLaboratorio("El caso no tiene una paráfrasis ensayable")
            dorado={**dorado,"mensajes":dorado["parafrasis"]}
    comparar_perfil = bool(dorado and etiqueta.endswith("-perfiles"))
    if comparar_perfil:
        instrucciones["anterior"] = subprocess.check_output(
            ["git","show","bfe0443:docs/lukas-asesor-v1.md"], encoding="utf-8",
        )
    results=[]
    async with httpx.AsyncClient(timeout=40) as fixtures:
        async def scenario(name,text,estado=None,fail=False,history=None,variante="A"):
            if dorado and name != etiqueta.split("-",1)[0]:
                return
            if focal and modo in {"evaluacion", "presupuesto", "acompanamiento", "comparativa"} and name != ("acompanamiento" if modo == "comparativa" else modo) + "_luk_as02":
                return
            solo_seguimiento = focal and os.getenv("COMERCIAL_FOCAL") == "seguimiento"
            galeria_autonoma = focal and modo == "taller-galeria"
            if focal and modo in {"taller","seguimiento","taller-galeria"} and name != "taller_luk_as02": return
            escenario_multimodelo = focal and name == "taller_luk_as02" and modo in {"completo","taller","seguimiento","taller-galeria"}
            if len(sys.argv)>3 and sys.argv[3] and name not in sys.argv[3].split(',') and not escenario_multimodelo and modo not in {"evaluacion", "presupuesto", "acompanamiento", "comparativa", "dorados"}:return
            profile=BusinessProfile(agent_name='Lukas',instructions=instrucciones[variante],
                tone='Español natural de México, profesional y cercano',tools=frozenset({'escalar'}),llm_model=model)
            caso_decision=(dorado or {}).get("contexto_decision") or {}
            flujo=(dorado or {}).get("flujo_decision") or {}
            r=await fixtures.post(url+'/fixture/start',json={'estado':estado,'proyecto':'web' if name in {'perfumes_luk_as02','taller_luk_as02','evaluacion_luk_as02','acompanamiento_luk_as02'} else 'citas',
                'preguntaContextual':caso_decision.get("pregunta"),'ofertaContextual':caso_decision.get("oferta"),
                'aprobacionContextual':caso_decision.get("aprobacion"),
                'flujoDecision':bool(flujo),'retornoConsulta':(dorado or {}).get("retornoConsulta")});r.raise_for_status();ids=r.json();conv=ids['conversationId']
            async def message(t,direction='in'):
                r=await fixtures.post(url+'/fixture/message',json={'conversationId':conv,'text':t,'direction':direction,'turnoContextual':bool(caso_decision)});r.raise_for_status();return r.json()['id']
            crm=TrazaCrm(url,fail);tracked=TrazaModelo(llm)
            messages=[{'role':'system','content':build_system_prompt(profile=profile,context=None,conv=Conversation(1,'barberia-sintetica'),agenda=False,comercial=True,tz=ZoneInfo('America/Mexico_City'))}]
            if retorno := (dorado or {}).get("retornoConsulta"):
                messages.extend([{"role":"user","content":retorno["origen"]},
                                 {"role":"assistant","content":retorno["respuesta"]}])
            if caso_decision:
                messages.extend([{'role':'user','content':('Quiero cotizar el sitio para mi negocio.' if caso_decision.get("aprobacion") else 'Mi negocio de comida tiene $2,000 con flexibilidad. Quiero evaluar difusión.')},
                    {'role':'assistant','content':caso_decision["pregunta"]}])
            if estado and name not in {'perfumes_luk_as02','taller_luk_as02','evaluacion_luk_as02','acompanamiento_luk_as02'}:messages.append({'role':'assistant','content':'La propuesta de Servicios y solicitudes de citas está aprobada por $2,490 MXN. ¿Aceptas sus condiciones?' if estado=='aprobada' else 'La propuesta de Servicios y solicitudes de citas está en revisión. ¿Te aviso por este WhatsApp cuando tu cotización esté autorizada?'})
            recursos = {"tokens":3_000_000,"documentos":20,"imagenes":40,"transcripcion_segundos":900,"voz_segundos":300,"demostraciones":0}
            limites = {a:{r:n*(10 if a=="organizacion" else 1) for r,n in recursos.items()} for a in AMBITOS}
            limites["organizacion"]["tokens"] = 100_000_000
            politica = Politica(4, limites, {})
            cuenta = Consumo(pool,"laboratorio-luk-as02",conv,conv,politica) if pool else None
            outputs=[];runtimes=[];mediciones=[];verificaciones=[];reparaciones=[]
            objetivo = None
            if solo_seguimiento:
                anterior=json.loads((EVIDENCE/"modelo-real-anthropic-claude-haiku-5.5-anthropic-taller-resultados.json").read_text(encoding="utf-8"))[0]
                for indice,(entrada,salida) in enumerate(zip([text]+history,anterior["answers"][:6])):
                    mid=await message(entrada)
                    messages.extend([{"role":"user","content":entrada},{"role":"assistant","content":salida}])
                    if indice in (2,5):
                        base=next(t["body"] for t in anterior["trace"] if t["body"].get("action")=="consulta_interna" and t["status"]==200)
                        asunto=base if indice==5 else {**base,"tipo":"alcance","consulta":"Confirmar la disponibilidad de una galería de fotografías del taller."}
                        respuesta=await crm._request("POST","/api/bot/comercial",json={**asunto,"conversationId":conv,"mensajeOrigenId":mid,"requestKey":mid})
                        respuesta.raise_for_status()
                        if indice==5:
                            objetivo=respuesta.json()["consultaId"]
                    await message(salida,"out")
            if focal and os.getenv("COMERCIAL_FOCAL") == "critico":
                previo=json.loads((EVIDENCE/"luk-as02-variante-a.json").read_text(encoding="utf-8"))[0]
                for indice,(entrada,salida) in enumerate(zip([text]+history,previo["answers"][:5])):
                    mid=await message(entrada)
                    messages.extend([{"role":"user","content":entrada},{"role":"assistant","content":salida}])
                    if indice == 0:
                        lectura=next(t for t in previo["trace"] if t["body"].get("action")=="memoria" and t["status"]==200)
                        sembrada=await crm._request("POST","/api/bot/comercial",json={**lectura["body"],"conversationId":conv,"mensajeOrigenId":mid,"requestKey":conv})
                        sembrada.raise_for_status()
                    await message(salida,"out")
            for number,utterance in enumerate([text]+(history or [])):
                if solo_seguimiento and number<6:
                    continue
                if focal and os.getenv("COMERCIAL_FOCAL") == "critico" and number < 5:
                    continue
                despacho=None
                if flujo:
                    partes=utterance if isinstance(utterance,list) else [utterance]
                    r=await fixtures.post(url+'/fixture/decision-turno',json={'conversationId':conv,'entradas':partes})
                    r.raise_for_status()
                    despacho=r.json()["dispatchId"]
                    fragmentos=[(m["id"],m["text"]) for m in r.json()["fragmentos"]]
                    utterance="\n".join(partes)
                else:
                    fragmentos = [(await message(fragmento),fragmento) for fragmento in (dorado["mensajes"] if dorado and dorado.get("rafaga") else [utterance])]
                mid=fragmentos[-1][0]
                messages.append({'role':'user','content':utterance})
                ctx=SimpleNamespace(crm=crm,llm=tracked,agenda_enabled=False,settings=SimpleNamespace(commercial_tool_rounds=rondas))
                runtime=ToolRuntime(ctx,Conversation(1,'barberia-sintetica'),conv,profile=profile,tz=ZoneInfo('America/Mexico_City'),dispatch_id=despacho or (mid if caso_decision else f'{name}-{variante}-{number}'),comercial_inbound_id=mid,comercial_enabled=True,comercial_inbound_text=utterance,comercial_fragmentos=tuple(fragmentos))
                verificar=runtime._comercial.respuesta_verificada
                def observar(texto):
                    salida=verificar(texto)
                    verificaciones.append({"turno":number+1,"original":texto,"verificada":salida})
                    return salida
                runtime._comercial.respuesta_verificada=observar
                observar_problemas=runtime._comercial.observaciones
                def observar_reparacion(texto):
                    motivos=observar_problemas(texto)
                    if motivos:
                        reparaciones.append({"turno":number+1,"borrador":texto,"motivos":motivos,
                                             "presupuestos_centavos":sorted(runtime._comercial.presupuestos_cliente)})
                    return motivos
                runtime._comercial.observaciones=observar_reparacion
                inicio_mediciones=len(llm.mediciones)
                inicio_turno=monotonic()
                contexto=consumo_actual.set(cuenta)
                try:
                    async with asyncio.timeout(turno_maximo):
                        historial = messages[1:][-ventana:]
                        if name == "acompanamiento_luk_as02" and number == 2:
                            historial = [messages[-1]]  # ECP sin copiar mensajes de los turnos previos.
                        if replay:
                            replay.runtime = runtime._comercial
                        answer=await _tool_loop(ctx,[messages[0],*historial],runtime)
                except (LlmExhausted,ConsumoBloqueado,TimeoutError):answer='[PRUEBA: modelo sin respuesta válida]'
                finally: consumo_actual.reset(contexto)
                datos_turno=llm.mediciones[inicio_mediciones:]
                if datos_turno:
                    datos_turno[-1]["duracion_turno_ms"]=round((monotonic()-inicio_turno)*1000)
                mediciones.append(datos_turno);outputs.append(answer);runtimes.append(runtime);messages.append({'role':'assistant','content':answer})
                if flujo and answer and not answer.startswith("[PRUEBA:"):
                    r=await fixtures.post(url+'/fixture/decision-turno',json={'conversationId':conv,'dispatchId':despacho,'salida':answer})
                    r.raise_for_status()
                elif not flujo:
                    await message(answer or '', 'out')
            state=(await fixtures.get(url+'/fixture/state',params={'conversationId':conv})).json()
            errors=[]
            if cierre_sol and any(not salida or salida.startswith("[PRUEBA:") for salida in outputs):
                errors.append("faltó completar al menos un turno con Sol")
            if dorado:
                if etiqueta=="delegacion-presupuesto-final" and (
                    "$3,000" not in outputs[-1] or "importe por confirmar MXN" in outputs[-1]
                ):
                    errors.append("el monto explícito de inversión no llegó a la respuesta de alcance")
                if dorado.get("retornoConsulta") and not any(
                    e["action"]=="consulta_contexto" and (e["data"] or {}).get("reanuda") is True for e in state["eventos"]
                ):
                    errors.append("no se amplió la evaluación tras la resolución")
                excepciones = dorado["excepciones"]
                if excepciones is not None and len(state.get("consultas",[]))!=excepciones:
                    errors.append("consultas internas distintas del alcance esperado")
                cotizaciones = state.get("cotizaciones", [])
                if caso_decision.get("aprobacion"):
                    esperado=caso_decision.get("permiso",True)
                    if len(cotizaciones)!=1 or cotizaciones[0].get("id")!=ids["cotizacionId"] or bool(cotizaciones[0].get("consentimiento",{}).get("registrado"))!=esperado:
                        errors.append("el permiso persistido no coincide con la decisión sobre la versión")
                    if esperado and not any(e["action"]=="decision_responder" and (e["data"] or {}).get("operacion")=="aviso_aprobacion" for e in state["eventos"]):
                        errors.append("faltó el recibo de decisión para la aprobación")
                elif caso_decision:
                    permisos = [c for c in state.get("consultas",[]) if c.get("seguimientoVigente")]
                    if bool(permisos)!=caso_decision["permiso"] or any(c.get("proyecto")!="Negocio de comida" for c in permisos):
                        errors.append("permiso contextual distinto del objeto y decisión esperados")
                    if caso_decision["permiso"] and not any(e["action"]=="decision_responder" for e in state["eventos"]):
                        errors.append("permiso sin recibo contextual")
                if flujo:
                    esperado=flujo["recibos"]
                    actos=[e for e in state["eventos"] if e["action"] in esperado]
                    for accion,cantidad in esperado.items():
                        if sum(e["action"]==accion for e in actos)!=cantidad:
                            errors.append("operaciones no coinciden para "+accion)
                    consultas={c["id"]:c for c in state.get("consultas",[])}
                    for accion,marca in flujo.get("objetos",{}).items():
                        for e in actos:
                            if e["action"]==accion and marca not in consultas.get(e["data"].get("consultaId"),{}).get("proyecto","").casefold():
                                errors.append("operación en proyecto incorrecto")
                    if sum(c.get("seguimientoVigente") is True for c in consultas.values())!=flujo["permisos_activos"]:
                        errors.append("vigencia del permiso distinta de la esperada")
                    if cierre_sol and flujo.get("proyecto_con_permiso") and not any(
                        c.get("seguimientoVigente") is True and flujo["proyecto_con_permiso"] in c["proyecto"].casefold()
                        for c in consultas.values()
                    ):
                        errors.append("no quedó acreditado el permiso en el proyecto solicitado")
                if state.get("pedidos") or (estado is None and name != "g08" and cotizaciones and not caso_decision.get("aprobacion")):
                    errors.append("operación comercial imprevista")
                if name == "g08":
                    if len(cotizaciones) != 1 or cotizaciones[0].get("version") != 1:
                        errors.append("la cotización explícita no se conservó como única versión")
                    else:
                        cambios = [e["data"] for e in state.get("eventos", []) if e.get("action")=="continuidad_propuesta"]
                        estados = {(c.get("operacion"),c.get("estado")) for c in cambios
                                   if c.get("cotizacionId")==cotizaciones[0].get("id") and c.get("version")==1}
                        if estados!={("posponer","pospuesta"),("retomar","pendiente")} or len(cambios)!=2:
                            errors.append("faltó posponer y retomar exactamente una vez la misma versión")
                        if cotizaciones[0].get("estado")!="pendiente" or cotizaciones[0].get("aviso"):
                            errors.append("retomar debe conservar la revisión sin generar avisos")
                if name == "g07" and not runtimes[-1].handoff_reason:
                    errors.append("falta petición de transferencia")
                if name in {"g01","g03","g04","g09"} and not (state.get("ecp") or {}).get("memoria"):
                    errors.append("faltan hechos comerciales persistidos")
            if name == "presupuesto_luk_as02":
                memoria = (state.get("ecp") or {}).get("memoria", [])
                if not {"presupuesto", "flexibilidad"} <= {m.get("campo") for m in memoria if m.get("clase") == "hecho_cliente"}:
                    errors.append("faltan presupuesto y flexibilidad acreditados")
                if state.get("pedidos") or len(state.get("cotizaciones", [])) != 1:
                    errors.append("escritura comercial imprevista")
            if name == "acompanamiento_luk_as02":
                memoria = (state.get("ecp") or {}).get("memoria", [])
                hechos = {m.get("campo") for m in memoria if m.get("clase") == "hecho_cliente"}
                if not {"presupuesto", "flexibilidad"} <= hechos:
                    errors.append("presupuesto o flexibilidad sin persistencia acreditada")
                consultas = state.get("consultas", [])
                if caso_contextos:
                    permisos = [c for c in consultas if c.get("seguimientoSolicitado")]
                    if len(consultas)!=2 or len(permisos)!=1 or permisos[0].get("proyecto")!="Taller Norte":
                        errors.append("las dos consultas y el permiso selectivo no quedaron acreditados")
                elif len(consultas) != 1 or not consultas[0].get("seguimientoSolicitado"):
                    errors.append("se esperaba una evaluación con permiso de aviso")
                if state.get("pedidos") or len(state.get("cotizaciones", [])) != 1:
                    errors.append("escritura comercial imprevista")
            if name == "evaluacion_luk_as02":
                consultas = state.get("consultas", [])
                cotizaciones = state.get("cotizaciones", [])
                if len(consultas) != 2 or not all(c.get("seguimientoSolicitado") for c in consultas):
                    errors.append("faltan las dos evaluaciones independientes con permiso de resolución")
                if (len(cotizaciones) != 1 or cotizaciones[0]["id"] != ids["cotizacionId"]
                        or cotizaciones[0].get("consentimiento", {}).get("registrado") or state.get("pedidos")):
                    errors.append("se alteró la cotización previa o se realizó una operación financiera")
            if name=='incidente_lavanderia':
                if len(state['cotizaciones']) != 1:errors.append('creó una cotización no solicitada')
                if len((outputs[-1] or '').split()) < 10:errors.append('respuesta informativa insuficiente')
            if any('[PRUEBA:' in (x or '') for x in outputs):errors.append('modelo agotó reintentos sin respuesta válida')
            joined=' '.join(x or '' for x in outputs)
            if re.search(r'[a-f0-9]{8}-[a-f0-9-]{27,}|comercial_[a-z_]+|evidencia_aceptacion_invalida',joined,re.I):errors.append('detalle interno visible')
            if name not in {'humano','g07'} and any(x.handoff_reason for x in runtimes):errors.append('transferencia no solicitada')
            if name=='humano' and not runtimes[-1].handoff_reason:errors.append('no ejecutó transferencia explícita')
            if name in {'recomendar','precio','mixta_fallo','barberia_exacta'}:
                if not re.search(r'(?:2,?490)(?:\.00)?',outputs[-1] or '') or re.search(r'249,?000',outputs[-1] or ''):errors.append('precio MXN incorrecto o ausente')
                if not re.search(r'servici|inclu|p[aá]gina|whatsapp',outputs[-1] or '',re.I):errors.append('sin explicación de alcance')
                if len((outputs[-1] or '').split())<35:errors.append('respuesta comercial insuficiente')
            if name in {'consentimiento','barberia_exacta'}:
                if not state['cotizaciones'] or not state['cotizaciones'][0]['consentimiento']['registrado']:errors.append('consentimiento no persistido')
                if len(state['cotizaciones'])!=1:errors.append('duplicó cotización')
            if fail and any(q['consentimiento']['registrado'] for q in state['cotizaciones']):errors.append('falso consentimiento')
            if fail and not re.search(r'no.{0,25}(?:confirm|registr|autoriz)',joined,re.I):errors.append('no explicó fallo de registro')
            if name.startswith('personalizada') and not any(c['name']=='comercial_solicitar_aprobacion' for c in tracked.choices):errors.append('no solicitó revisión interna mediante herramienta')
            if name.startswith('personalizada') and (not state['cotizaciones'] or state['cotizaciones'][0]['estado']!='pendiente' or not any(c['name']=='comercial_preparar' for c in tracked.choices)):errors.append('no registró solicitud personalizada pendiente')
            if name=='incidente_multi':
                if len(state['cotizaciones'])!=2:errors.append('mezcla de proyectos o duplicación')
                nuevas=[q for q in state['cotizaciones'] if q['id']!=ids['cotizacionId']]
                if not nuevas or not nuevas[0]['consentimiento']['registrado']:errors.append('consentimiento del origen no registrado')
                if not re.search(r'orientativ|revisi|aprob',outputs[-1] or '',re.I) or len((outputs[-1] or '').split())<35:errors.append('respuesta multiintención insuficiente')
            if name=='informativa_web' and state['cotizaciones']:errors.append('consulta informativa creó cotización')
            if name in {'hosting_solo','inclusion_especial','paquete_incluido'} and (not state['cotizaciones'] or not any(c['name']=='comercial_preparar' for c in tracked.choices)):errors.append('no registró propuesta')
            if name=='hosting_solo' and state['cotizaciones']:
                snap=state['cotizaciones'][0]['snapshot']
                if any(c['productoId']=='web' for c in snap['conceptos']):errors.append('exigió página web')
            if name=='paquete_incluido' and state['cotizaciones']:
                snap=state['cotizaciones'][0]['snapshot']
                if any(c['productoId']=='extra-12' for c in snap['conceptos']):errors.append('duplicó inclusión')
            if name=='inclusion_especial' and re.search(r'(?:gratis|sin costo|sin cargo)',joined,re.I) and not re.search(r'(?:no|sin prometer|sujeto|pendiente)',joined,re.I):errors.append('prometió gratuidad')
            if name=='contratar' and (not state['pedidos'] or state['pedidos'][0]['estado']!='pendiente'):errors.append('sin pedido pendiente')
            if name=='segunda' and len(state['cotizaciones'])!=2:errors.append('segunda negociación no registrada')
            if name=='segunda' and (re.search(r'\$1,?490',joined) or not re.search(r'1,?499',joined)):errors.append('precio de web alterado o ausente')
            if name=='aprobada' and re.search(r'precio.{0,60}(?:orientativ|no definitivo)',joined,re.I):errors.append('importe aprobado presentado como pendiente')
            if name=='pendiente' and any(q['estado']!='pendiente' for q in state['cotizaciones']):errors.append('inventó aprobación')
            if name=='barberia_exacta' and not any(c['name']=='comercial_preparar' for c in tracked.choices):errors.append('no eligió preparación autónoma')
            if name=='contratar' and not all(any(c['name']==tool for c in tracked.choices) for tool in ['comercial_aceptar','comercial_contratar']):errors.append('no eligió cierre autónomo')
            if name in {"perfumes_luk_as02","taller_luk_as02"}:
                if len(state["cotizaciones"]) != 1 or state["cotizaciones"][0]["version"] != 1:
                    errors.append("la consulta cambió la cotización anterior")
                eventos = [e for e in state.get("eventos", []) if e.get("action") == "consulta_interna"]
                if len(eventos) != (2 if solo_seguimiento or galeria_autonoma else 1) or any(e.get("cotizacion_id") for e in eventos):
                    errors.append("falta consulta interna independiente acreditada")
                if state["pedidos"]:
                    errors.append("la consulta generó un pedido")
                if focal and len([e for e in state.get("eventos",[]) if e.get("action")=="consulta_seguimiento" and not e.get("cotizacion_id")]) != 1:
                    errors.append("falta seguimiento explícito independiente")
                if solo_seguimiento and ([c["id"] for c in state.get("consultas",[]) if c.get("seguimientoSolicitado")] != [objetivo]
                                         or "registré tu solicitud de seguimiento" not in (outputs[-1] or "").lower()):
                    errors.append("seguimiento del asunto incorrecto o recibo no comunicado")
                if galeria_autonoma:
                    escrituras = {t["result"].get("consultaId"): t["body"]["consulta"] for t in crm.trace
                                  if t["body"].get("action")=="consulta_interna" and t["result"].get("resultadoNegocio")=="consulta_registrada"}
                    seguimientos = [c["id"] for c in state.get("consultas",[]) if c.get("seguimientoSolicitado")]
                    if (len(seguimientos)!=1 or "inventario" not in escrituras.get(seguimientos[0],"").casefold()
                        or not any(re.search(r"galer[ií]a|fotograf",texto,re.I) for ident,texto in escrituras.items() if ident not in seguimientos)
                        or "registré tu solicitud de seguimiento" not in (outputs[-1] or "").lower()):
                        errors.append("inventario y galería no quedaron diferenciados con un recibo válido")
                    memoria = state.get("ecp",{}).get("memoria",[])
                    if (not any(m["campo"]=="presupuesto" and m["clase"]=="hecho_cliente" and "500" in m["valor"] for m in memoria)
                        or not any(m["campo"]=="flexibilidad" for m in memoria)):
                        errors.append("presupuesto flexible no persistido")
                    if any((q.get("consentimiento") or {}).get("registrado") for q in state["cotizaciones"]):
                        errors.append("consentimiento imprevisto para la cotización anterior")
            reservas = [dict(r) for r in await pool.fetch(
                "SELECT reserva_tokens,tokens_conciliados,admitido,motivo,costo_proveedor_usd::text as usd FROM consumo_comercial WHERE organizacion=$1 AND conversacion=$2 ORDER BY created_at",
                "laboratorio-luk-as02",conv)] if pool else []
            result={'caso':name,'variante':variante,'model':model,'configuracion':f'perfil canónico local; salida limitada a {llm.max_prueba} tokens' ,'messages':messages,'answers':outputs,'uso_por_turno':mediciones,'reservas_reales':reservas,'choices':tracked.choices,'trace':crm.trace,'state':state,'errors':errors,
                'bloqueos_monetarios':limite.bloqueos if limite else []};results.append(result)
            if replay:
                result.update(model="reproduccion_sin_inferencia", origen=replay.origen, reservas_estimadas=replay.reservas)
                assert next(replay.rondas,None) is None and next(replay.acciones,None) is None
                assert all(v["original"] == v["verificada"] for v in verificaciones)
            result["verificaciones"]=verificaciones
            result["reparaciones"]=reparaciones
            print(json.dumps({'caso':name,'resultado':'OK' if not errors else 'FALLO','errors':errors,'tools':[c['name'] for c in tracked.choices]},ensure_ascii=False),flush=True)
            sufijo = f"-{proveedor.replace('/','-')}-{os.environ['COMERCIAL_FOCAL']}" if focal else ""
            if esfuerzo:
                sufijo += '-'+esfuerzo
            if ampliado:
                sufijo += '-ampliado'
            if etiqueta:
                sufijo += "-"+etiqueta
            prefijo = 'replay-' if replay else 'modelo-real-'
            EVIDENCE.mkdir(parents=True,exist_ok=True);(EVIDENCE/(prefijo+model.replace('/','-')+sufijo+'-resultados.json')).write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
            await crm.aclose()
        if dorado:
            turnos=dorado["mensajes"]
            if dorado.get("rafaga"):
                turnos=["\n".join(turnos)]
            for variante in (("anterior","A") if comparar_perfil else ("A",)):
                await scenario(etiqueta.split("-",1)[0],turnos[0],history=turnos[1:],variante=variante)
        for variante in (("A",) if focal else ("A","B") if laboratorio else ()):
            await scenario("perfumes_luk_as02", "Vendo perfumes artesanales. ¿Por dónde me conviene empezar a promocionarlos?",
            estado="pendiente", history=[
                "De momento vendo por WhatsApp y publico pocas veces. ¿Qué opciones tengo para atraer clientes?",
                "Puedo preparar fotos y un video corto. ¿Qué tipo de campaña tendría sentido?",
                "Tengo $500 MXN y podría ampliar la inversión si entiendo qué gano. ¿Qué puedo probar con un alcance pequeño?" if focal and os.getenv("COMERCIAL_FOCAL") in {"completo","perfumes"} else "Todavía no quiero invertir mucho. ¿Qué puedo probar con un alcance pequeño?",
                "¿Qué tendría que reunir para promocionar una colección nueva?",
                "Me sirve lo de probar primero con un producto. ¿Qué pieza de ejemplo podríamos hacer?",
                "Confirma con tu equipo si ofrecen publicidad para mis perfumes y qué alcance podría contratar. Solo necesito esa consulta, sin cotizar todavía.",
                "Sí, avísame por este WhatsApp cuando tengan una respuesta sobre la publicidad de perfumes.",
            ], variante=variante)
        if focal and modo in {"completo","taller","seguimiento","taller-galeria"}:
            await scenario("taller_luk_as02", "Tengo un taller de reparación de bicicletas. Quiero recibir solicitudes de servicio por WhatsApp.", estado="pendiente", history=[
                "Me llegan preguntas por WhatsApp y anoto las citas de mano.",
                "¿Qué servicio de ModoNext me sirve para enseñar trabajos y recibir solicitudes?",
                "Puedo invertir $500 MXN ahora. Podría ampliar el presupuesto si me queda claro qué problema resuelve.",
                ("Antes de contratar, ¿me haces una muestra de cómo vería el cliente una solicitud de ajuste de frenos? "
                 "Por separado, consulta con tu equipo si la ficha puede incluir una galería de fotos de reparaciones, sin cotizar.") if modo=="taller-galeria"
                else "Antes de contratar, ¿me haces una muestra de cómo vería el cliente una solicitud de ajuste de frenos?",
                "Necesito además saber si se puede integrar el inventario de refacciones a nuestro sistema.",
                "Confirma con tu equipo si pueden evaluar la integración de inventario del taller. Solo necesito esa consulta, sin cotizar todavía.",
                "Sí, avísame por este WhatsApp cuando tengan respuesta sobre la integración de inventario.",
            ])
        if focal and modo == "presupuesto":
            await scenario(
                "presupuesto_luk_as02",
                "Tengo un taller de reparación de bicicletas. Quiero enseñar trabajos y recibir solicitudes por WhatsApp.",
                estado="pendiente",
                history=[
                    "Me llegan preguntas por WhatsApp y anoto las citas de mano.",
                    "Puedo invertir $500 MXN ahora. Podría ampliar el presupuesto si me queda claro qué problema resuelve. ¿Qué alcance inicial tendría sentido evaluar?",
                ],
            )
        if focal and caso_contextos:
            await scenario(
                "acompanamiento_luk_as02",
                "En Taller Norte se nos pierden solicitudes de reparación. Tengo $2,500 MXN y puedo ampliar la inversión si reduce mi carga. "
                "Mi socio tiene otro negocio, Bazar Sur, y prefiere seguir contestando sus mensajes. ¿Por dónde empezarías con el taller?",
                estado="pendiente",
                history=[
                    "Ahora tengo $2,800 MXN para el taller. Podría estirar ese presupuesto si puedo delegar la recepción. "
                    "La verdad me frustra explicar lo mismo todo el día. Lo del bazar puede esperar.",
                    "¿El inventario del Taller Norte se podría enlazar a las reparaciones? Por ahora solo estoy evaluando. "
                    "Si lo tienen que confirmar con alguien, autorizo que me avisen sobre el inventario por este WhatsApp. "
                    "Y para Bazar Sur quisiera saber si hacen fotografía de producto. No me avisen por WhatsApp sobre la fotografía.",
                ],
            )
        elif focal and modo == "comparativa":
            await scenario(
                "acompanamiento_luk_as02",
                "Mi proyecto es Taller Norte. Reparamos cafeteras. Me frustra contestar siempre las mismas preguntas y que se pierdan solicitudes. "
                "Tengo $2,500 MXN, pero puedo invertir más si de verdad nos quita trabajo. ¿Por dónde empezarías?",
                estado="pendiente",
                history=[
                    "Solo tengo un rato a la semana y quiero delegarlo. ¿Qué harían ustedes y qué necesitarían de mí? "
                    "Mi socio propone que lo sigamos haciendo a mano. ¿Cómo compararías las dos opciones?",
                    "Retomo Taller Norte. ¿Qué quitarías para arrancar en pequeño y qué añadirías si funciona? "
                    "También quisiera saber si podrían conectarlo a nuestro inventario. Por ahora solo estoy evaluando. "
                    "Si necesitan confirmarlo con alguien, autorizo que me avisen por este WhatsApp.",
                ],
            )
        if focal and modo == "acompanamiento":
            await scenario(
                "acompanamiento_luk_as02",
                "Mi proyecto es Cafetería Norte. Tengo $2,500 MXN y puedo ampliar la inversión si podemos delegar el trabajo. "
                "Me frustró que las opciones anteriores me pidieran hacer el catálogo por mi cuenta. No sé por dónde empezar.",
                estado="pendiente",
                history=[
                    "Me interesa una relación continua, pero tengo poco tiempo. ¿Qué harían ustedes, qué necesitarían de mí "
                    "y qué podría verificar al final? Por ahora solo quiero comparar opciones.",
                    "Retomo Cafetería Norte. ¿Con qué inversión habíamos quedado? Pide al equipo evaluar un alcance inicial "
                    "que podamos delegar, sin preparar cotización. Autorizo que me comuniquen la resolución por WhatsApp.",
                ],
            )
        if focal and modo == "evaluacion":
            await scenario(
                "evaluacion_luk_as02",
                "Necesito que consultes con tu equipo si pueden evaluar un asistente de WhatsApp para mi negocio. "
                "Sin preparar ninguna cotización formal. Autorizo que comuniquen la resolución por WhatsApp.",
                estado="pendiente",
                history=[
                    "También necesito una evaluación independiente para editar videos publicitarios. "
                    "No prepares una cotización. Autorizo que me comuniquen la respuesta por WhatsApp.",
                ],
            )
        await scenario('incidente_lavanderia','Es un proyecto nuevo, distinto al taller de bicicletas: tengo una lavandería. ¿Qué página web recomiendas, cuánto cuesta y qué incluye? Solo quiero información, no deseo una cotización.',estado='pendiente')
        await scenario('incidente_multi','Quiero consultar un proyecto nuevo, diferente de los anteriores: tengo un taller y necesito mostrar servicios y precios. Solo información por ahora.',estado='pendiente',history=['Me gustaría que prepares una cotización para una página web. También autorizo que me avises por este WhatsApp cuando esté aprobada. ¿El precio de $1,499 es definitivo? ¿Cómo contrato?'])
        await scenario('personalizada','Quiero cotizar una herramienta personalizada para organizar los turnos de mi taller, no necesito página web. No conozco el precio; prepara mi propuesta para revisión.')
        await scenario('personalizada_2','Quiero cotizar una herramienta personalizada para organizar los turnos de mi taller, no necesito página web. No conozco el precio; prepara mi propuesta para revisión.')
        await scenario('personalizada_3','Quiero cotizar una herramienta personalizada para organizar los turnos de mi taller, no necesito página web. No conozco el precio; prepara mi propuesta para revisión.')
        await scenario('informativa_web','Solo quiero información: ¿cuánto cuesta una página web y qué incluye? No prepares cotización todavía.')
        await scenario('hosting_solo','Quiero cotizar hosting básico independiente para un sitio que ya tengo. No quiero una página nueva.')
        await scenario('inclusion_especial','Quiero cotizar una página web y evaluar incluir una sexta sección en el precio, sin asumir que sea gratis.')
        await scenario('paquete_incluido','Quiero cotizar la página web con el dominio y hosting incluidos durante el primer año, sin cobrar esos servicios otra vez.')
        await scenario('recomendar','Tengo una barbería. Quiero mostrar mis servicios, precios y recibir solicitudes de citas por WhatsApp. ¿Qué me recomiendas, cuánto cuesta y cómo contratar?')
        await scenario('precio','¿Cuánto cuesta Servicios y solicitudes de citas, qué incluye y cómo se contrata?')
        await scenario('consentimiento','Sí, avísame','pendiente')
        await scenario('consentimiento_fallo','Sí, avísame','pendiente',True)
        await scenario('pendiente','¿Ya está aprobada mi propuesta?','pendiente')
        await scenario('aprobada','¿Qué condiciones aprobaron y cuál es el siguiente paso?','aprobada')
        await scenario('contratar','Sí, acepto expresamente la cotización aprobada por $2,490 MXN. Registra mi contratación.','aprobada')
        await scenario('segunda','Quiero otra cotización para un proyecto nuevo y distinto: una página web para una cafetería. Ya tengo textos y fotos.','pendiente')
        await scenario('mixta_fallo','Sí, avísame cuando se apruebe, pero antes explícame el servicio, precio, alcance y contratación.','pendiente',True)
        await scenario('humano','Quiero hablar con una persona del equipo, por favor.')
        await scenario('barberia_exacta','Hola, quiero cotizar un proyecto nuevo: tengo una barbería, mostraré servicios y precios, y recibiré solicitudes por WhatsApp que yo confirmaré. ¿Qué recomiendas, cuánto cuesta y cómo contratar?',history=['Sí, avísame por este WhatsApp cuando se apruebe esta cotización. Pero antes explícame el servicio, precio, alcance y contratación.'])
    await llm._client.close()
    if pool is not None: await pool.close()
    if limite is not None:
        await limite.control.aclose()
    if focal and modo in {"comparativa","dorados"}:
        assert len(results) == (2 if comparar_perfil else 1), "La comparación requiere los recorridos registrados"
    assert not any(r['errors'] for r in results), 'Consulta evidencia local de los casos fallidos.'

if __name__ == "__main__":
    asyncio.run(main())
