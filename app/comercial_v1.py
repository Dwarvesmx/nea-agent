"""Registro comercial optativo de Nea, protegido por la bandera del turno.

Reutiliza CrmClient._request (httpx y BOT_API_KEY existentes). El integrador
inyecta conversación, despacho y mensaje entrante de confianza; nunca el LLM.
Conectado a ToolRuntime sin modificar el perfil ni las herramientas anteriores.
"""
from __future__ import annotations

from hashlib import sha256
import re
import unicodedata
from typing import Any
import json
import os
from decimal import Decimal
from datetime import datetime, timezone, tzinfo
from app.cotizaciones import buscar_cotizaciones
from app.formato import a_whatsapp
from app.llm import registrar_llm

_REF = {"cotizacionId": {"type": "string"}, "version": {"type": "integer", "minimum": 1}}
_LINE = {"type": "object", "properties": {"productoId": {"type": "string"}, "cantidad": {"type": "integer", "minimum": 1, "maximum": 1000}, "baseId": {"type": "string"}, "cobertura": {"type":"string","enum":["adicional","superior","renovacion"],"description":"Si se combina con web, catálogo o citas, identifica dominio adicional, hosting superior o renovación posterior; no cobrar la inclusión inicial."}, "inicioMes": {"type":"integer","minimum":1,"description":"Para renovación combinada con paquete, mes de inicio desde 13."}, "modalidad": {"type":"string","enum":["alta_estandar","renovacion","dominio_propio","dominio_especial","especial"],"description":"Identifica la modalidad solo si el alcance del cliente es claro. Ante duda, omite la modalidad y conserva la solicitud para revisión. El servidor decide si requiere aprobación."}}, "required": ["productoId", "cantidad"], "additionalProperties": False}


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": properties, "required": required, "additionalProperties": False}}}


_CAMPOS_ECP = ["negocio","giro","caracteristicas","canales","necesidad","problema","objetivo","recursos",
               "presupuesto","flexibilidad","objecion","preferencia","interes","compromiso_cliente","siguiente_paso"]
_CLASES_ECP = ["hecho_cliente","interpretacion","intencion","por_confirmar"]


TOOL_SCHEMAS = [
    _tool("comercial_memoria", "Guarda novedades duraderas del mensaje actual. Para un hecho del cliente, copia el fragmento literal en evidencia y omite valor. Para hipótesis o intenciones, incluye valor y su evidencia literal. Omite datos de turnos anteriores, datos sensibles y permisos o negativas de una operación puntual. El recibo de memoria no termina el turno.",
          {"datos":{"type":"array","minItems":1,"maxItems":8,"items":{"type":"object","additionalProperties":False,
           "properties":{"campo":{"type":"string","enum":_CAMPOS_ECP},"clase":{"type":"string","enum":_CLASES_ECP},
                         "valor":{"type":"string","maxLength":160,"description":"Solo necesario para datos que no son hechos literales."},"evidencia":{"type":"string","maxLength":160},
                         "proyecto":{"type":"string","maxLength":80}},"required":["campo","clase","evidencia"]}}},["datos"]),
    _tool("comercial_consultar_interna","Consulta interna de solo lectura. Usa su referencia si el contexto la acredita, o busca por título o asunto. Devuelve estado y novedades vigentes. Usa detalle=true cuando necesites el alcance original o la respuesta anterior. Aclara coincidencias múltiples. Una resolución informativa no autoriza precio ni aviso proactivo.",
          {"consultaId":{"type":"string"},"proyecto":{"type":"string","maxLength":120},"detalle":{"type":"boolean"},"tipo":{"type":"string","enum":["disponibilidad","precio","alcance","alternativas","descuento","facilidades","condiciones"]}},[]),
    _tool("comercial_consulta_seguimiento","Registra la petición explícita de seguimiento por WhatsApp sobre una consulta administrativa existente. Usa el ID de comercial_consultar_interna. Si comercial_consulta_interna ya confirmó seguimientoSolicitado en este turno, el permiso ya quedó guardado. El recibo acredita el registro de la solicitud. No está programado el envío ni se autoriza una cotización.",
          {"consultaId":{"type":"string"}},["consultaId"]),
    _tool("comercial_catalogo", "Consulta productos, extras compatibles y condiciones. Indica IDs o una búsqueda por servicio para ver detalles; sin filtro devuelve un índice. Consulta para decidir. Comunica solo condiciones relevantes para la decisión actual, diferenciando tarifa de catálogo y cotización aprobada.", {"ids":{"type":"array","items":{"type":"string"},"maxItems":8},"texto":{"type":"string","maxLength":120}}, []),
    _tool("comercial_buscar_cotizaciones", "Solo lectura. Busca cotizaciones de este hilo por palabras del proyecto, servicio o alcance, fecha comercial, importe, estado, folio antiguo o corto y versión vigente. Usa únicamente pistas confirmadas, sin exigir folio. Usa orden solo cuando el cliente indique un extremo. Con varias opciones relevantes, pide una aclaración breve. Para ver la ficha completa consulta por ID interno.", {
        "texto": {"type": "string"}, "folio": {"type": "string"}, "importeMXN": {"type": "number", "minimum": 0},
        "estado": {"type": "string"}, "version": _REF["version"],
        "desde": {"type": "string", "description": "Fecha YYYY-MM-DD inclusiva"}, "hasta": {"type": "string", "description": "Fecha YYYY-MM-DD inclusiva"},
        "orden": {"type": "string", "enum": ["primera", "ultima", "menor_importe", "mayor_importe"]},
    }, []),
    _tool("comercial_preparar", "Solo cuando pidan cotizar. Identifica el proyecto por la necesidad y los mensajes, sin exigir frases o folio. Para otro proyecto usa nuevaNegociacion sin cotizacionId. Para revisar el mismo, elige por búsqueda y usa actualizarAlcance con ID, versión y proyecto del resultado. Si hay duda, pregunta. Un servicio sin tarifa puede cotizarse con pendientes sin precio si así lo pidieron; para una consulta de disponibilidad o precio usa comercial_consulta con evaluar. Si parte de una consulta interna identificada añade su consultaId y el mismo proyecto. Solo un recibo de creación o revisión acredita escritura.", {"cotizacionId":{"type":"string"},"consultaId":{"type":"string"},"nuevaNegociacion":{"type":"boolean"},"actualizarAlcance":{"type":"boolean"},"proyecto":{"type":"string","maxLength":120},"version":{"type":"integer","minimum":1},"conceptos": {"type": "array", "items": _LINE, "minItems": 0, "maxItems": 40}, "especial": {"type": "string"}, "pendientes": {"type":"array","maxItems":40,"items":{"type":"object","properties":{"descripcion":{"type":"string"},"solicitud":{"type":"string"}},"required":["descripcion","solicitud"],"additionalProperties":False}}}, ["conceptos"]),
    _tool("comercial_consulta_interna", "Registra una consulta administrativa para el proyecto identificado, sin cotizar ni transferir. Si el prospecto pide una evaluación nueva o actualizada, regístrala aunque exista una resolución anterior. Si solo pide recuperar una respuesta anterior, consulta su estado. Para añadir datos a la misma evaluación activa, usa su consultaId verificado con el mismo proyecto y tipo. Para otro alcance independiente, registra otra consulta. Solo consulta_registrada acredita un registro nuevo y consulta_ampliada acredita una actualización. Confirma el permiso de WhatsApp solo cuando el recibo indique seguimientoSolicitado; eso no acredita envío.", {
        "proyecto":{"type":"string","maxLength":120},
        "tipo":{"type":"string","enum":["disponibilidad","precio","alcance","alternativas","descuento","facilidades","condiciones"]},
        "consulta":{"type":"string","maxLength":2400},
        "consultaId":{"type":"string"},
    }, ["proyecto","tipo","consulta"]),
    _tool("comercial_solicitar_aprobacion", "Registra la solicitud interna sin transferir. Si el mensaje actual pide cotizar y autoriza el aviso por este WhatsApp, prepara primero la cotización y luego usa avisar=true. Si acabas de preparar una versión en este turno, el sistema completa su referencia; para una propuesta anterior indica ID y versión. También usa avisar=true ante una afirmación natural a la pregunta vigente de aviso para esa cotización. Vocero verifica el mensaje y el contexto. Confirma el permiso solo si consentimiento.registrado es verdadero. Si falla, explica brevemente que no quedó confirmado. Si falta contexto, registra la solicitud sin avisar y pregunta una vez si quiere el aviso por este WhatsApp cuando aprueben su cotización.", {**_REF, "avisar": {"type": "boolean"}}, []),
    _tool("comercial_consultar_aprobacion", "Solo lectura. Recupera el estado vigente con el ID interno. Si el cliente solicita una versión anterior, identifica la cotización primero sin filtrar por versión y luego indica aquí la versión pedida. Una versión histórica es solo para consulta.", _REF, ["cotizacionId"]),
    _tool("comercial_continuidad_propuesta", "Pospón una propuesta si el cliente pide dejarla para después conservando el historial. Retómala solo si solicita volver a gestionarla ahora. Informar sobre ella o indicar una fecha futura no la retoma. Distingue retiro definitivo, modificación, aprobación y aceptación. Identifica la propuesta por el proyecto o conversación, sin exigir folio. Si hay duda, aclara. Cita las palabras actuales de la decisión. El recibo indica el estado y si requiere actualizar la versión antes de aprobar. Esta herramienta no crea propuestas, avisos ni contrataciones.",
          {**_REF,"operacion":{"type":"string","enum":["posponer","retomar"]},"evidencia":{"type":"string","maxLength":300}}, ["cotizacionId","version","operacion","evidencia"]),
    _tool("comercial_aceptar", "Registra aceptación explícita de la propuesta aprobada en el mensaje actual. Una afirmación breve solo vale como respuesta inmediata a la pregunta del aviso de aprobación enviado para esa misma versión. Permitir un aviso no es aceptar la propuesta. Si falta evidencia, pide una decisión clara sobre la propuesta aprobada, sin exigir una frase literal. Espera estado=aceptada con cotizacionId/version coincidentes antes de contratar. No implica pago.", _REF, ["cotizacionId", "version"]),
    _tool("comercial_contratar", "Ejecuta solo después de aceptación confirmada por comercial_aceptar o consulta de esa misma versión aceptada. Crea contratación única; éxito requiere pedido.id real, versión coincidente y pago pendiente. Un error no es contratación.", _REF, ["cotizacionId", "version"]),
    _tool("comercial_consultar_cobro", "Consulta el estado del pedido y confirma pago solo si Vocero lo verificó. Consulta envío, vencimiento e incidencias si están disponibles. Un comprobante de transferencia requiere conciliación administrativa y no confirma el abono por sí mismo.", {"cotizacionId": {"type": "string"}}, ["cotizacionId"]),
    _tool("comercial_enlace_cobro", "Si Clip está disponible, solicita a Vocero enviar el enlace al cliente solo cuando lo pide para un pedido contratado. Vocero reutiliza el enlace y evita enviarlo dos veces. No copies ni inventes URLs. Si Clip no está disponible, recupera el enlace manual autorizado como antes.", {"cotizacionId": {"type": "string"}}, ["cotizacionId"]),
]
_ACCIONES_CONSULTA = {
    "evaluar":"comercial_consulta_interna",
    "retomar":"comercial_consultar_interna",
    "historial":"comercial_consultar_interna",
    "autorizar_aviso":"comercial_consulta_seguimiento",
}
_CONSULTA = _tool(
    "comercial_consulta",
    "Gestiona una excepción comercial. Usa evaluar si el cliente pide revisar algo o una solución a medida necesita una decisión interna. Si una característica opcional es decisiva, ofrece revisarla antes de abrir la gestión. Usa retomar para comprobar el estado actual, cuándo cambió y qué sigue para esa gestión. Comunica lo que cambió desde el último contacto. Historial recupera el alcance original o la respuesta anterior cuando hagan falta. Usa autorizar aviso con permiso explícito sobre una consulta existente, o evaluar con evidencia para registrar ambos juntos. No cotiza ni transfiere.",
    {"operacion":{"type":"string","enum":list(_ACCIONES_CONSULTA)},
     "proyecto":{"type":"string","maxLength":120},"consultaId":{"type":"string"},
     "tipo":{"type":"string","enum":["disponibilidad","precio","alcance","alternativas","descuento","facilidades","condiciones"]},
     "consulta":{"type":"string","maxLength":2400}},
    ["operacion"],
)
_DECISION = _tool(
    "comercial_decision",
    "Ofrecer vincula una pregunta natural con un aviso, una posposición o una reanudación. Incluye la pregunta literalmente al final. Responder interpreta la respuesta a esa pregunta acreditada. Autorizar registra una petición espontánea que identifica el aviso por WhatsApp y su alcance. Usa la consulta existente o registra primero la evaluación independiente si fue solicitada. Revocar retira el aviso de la consulta correcta. Cita un fragmento literal del turno para responder, autorizar o revocar. Ante duda, aclara. Estas decisiones no crean propuestas ni autorizan compras.",
    {"operacion":{"type":"string","enum":["ofrecer","responder","autorizar","revocar"]},
     "consultaId":{"type":"string"},"decisionId":{"type":"string"},"pregunta":{"type":"string","maxLength":600},
     "gestion":{"type":"string","enum":["aviso_resolucion","aviso_aprobacion","posponer_propuesta","retomar_propuesta"]},**_REF,
     "decision":{"type":"string","enum":["confirmar","declinar"]},"evidencia":{"type":"string","maxLength":300}},
    ["operacion"],
)
NAMES = frozenset(t["function"]["name"] for t in TOOL_SCHEMAS) | {"comercial_consulta","comercial_decision"}


def presentacion_mxn(value: Any) -> Any:
    """Añade importes legibles sin alterar los enteros del contrato de Vocero."""
    if isinstance(value,list):return [presentacion_mxn(v) for v in value]
    if not isinstance(value,dict):return value
    result={k:presentacion_mxn(v) for k,v in value.items()}
    keys={'unico','mensual','subtotalUnico','subtotalMensual','conocidoDespuesDescuento','descuento','importeUnico','importeMensual','ajusteUnico','ajusteMensual'}
    money={}
    for k in keys & value.keys():
        n=value[k]
        if n is None:money[k]='Pendiente de cotizar'
        elif isinstance(n,int) and not isinstance(n,bool):
            absoluto=abs(n);money[k]=f"{'-' if n<0 else ''}${absoluto//100:,}.{absoluto%100:02d} MXN"
    if money:result['importesMXN']=money
    return result


class ComercialTools:
    def __init__(self, crm: Any, conversation_id: str, dispatch_id: str, inbound_message_id: str, *, enabled: bool = False,
                 inbound_text: str | None = None, comprobantes: tuple[str, ...] = (), zona: tzinfo = timezone.utc,
                 fragmentos: tuple[tuple[str,str], ...] = (), materiales: tuple[tuple[str,str], ...] = (),
                 ultima_respuesta: datetime | None = None) -> None:
        self.crm = crm
        self.conversation_id = conversation_id
        self.dispatch_id = dispatch_id
        self.inbound_message_id = inbound_message_id
        self.fragmentos = fragmentos
        self.materiales = dict(materiales)
        self.ultima_respuesta = ultima_respuesta
        self.enabled = enabled
        self.aceptaciones: set[tuple[str, int]] = set()
        self.aceptaciones_del_turno: set[tuple[str, int]] = set()
        self.pedido: dict[str, Any] | None = None
        self.clip_disponible = False
        self.cobros_generales = False
        self.referencia_por_aclarar = False
        self.pedidos_spei: set[str] = set()
        self.clip_resultado: dict[str, Any] | None = None
        self.respuesta_metodos: str | None = None
        self.oferta_externa = False
        self.comprobantes = comprobantes
        self.intento_cierre = False
        self.inbound_text = inbound_text
        self.iniciado = False
        self.actual: dict[str, Any] | None = None
        self.zona = zona
        self.cotizaciones: list[dict] | None = None
        self.busqueda: dict | None = None
        self.cotizacion_consultada: tuple[str, int] | None = None
        self.version_historica_consultada = False
        self.referencia_aviso: tuple[str, int] | None = None
        self.cotizacion_preparada: tuple[str, int] | None = None
        self.operacion: str | None = None
        self.error_operacion = False
        self.preparaciones_rechazadas: dict[str, str] = {}
        self.claves_preparacion: dict[str, str] = {}
        self.aviso_diagnostico = False
        self.importes_confirmados: set[int] = set()
        self.presupuestos_cliente: set[int] = set()
        self.modalidades_comerciales = False
        self.catalogo_actual: list[dict] | None = None
        self.consulta_interna: dict | None = None
        self.seguimiento_confirmado = False
        self.evidencia_aviso_resolucion = False
        self.aviso_aprobacion_contextual = False
        self.seguimiento_gestion = False
        self.seguimiento_gestion_contextual = False
        self.evidencia_comercial_contextual = False
        self.aceptacion_con_evidencia = False
        self.permisos_seguimiento: list[dict] = []
        self.comparar_alternativas = False
        self.continuidad_propuestas = False
        self.continuidad_consultas = False
        self.decisiones_contextuales = False
        self.decisiones: list[dict[str, Any]] = []
        self.decision_recibo: str | None = None
        self.pregunta_decision: str | None = None
        self.continuidad_confirmada: dict[str, Any] | None = None
        self.proyecto_mencionado: str | None = None
        self.seguimiento_consultas = False
        self.preparacion_confirmada: dict | None = None
        self.consultas: list[dict] = []
        self.ecp_disponible = False
        self.operaciones_confirmadas: dict[str, dict] = {}

    def _estado_consulta(self, consulta: dict) -> dict:
        # Una actualización posterior no prueba entrega ni autoriza un aviso.
        datos = {k: consulta[k] for k in ("proyecto", "estado", "tipo", "estadoAviso", "actualizadaEn")
                 if consulta.get(k) is not None}
        if self.ultima_respuesta and datos.get("actualizadaEn"):
            try:
                cambio = datetime.fromisoformat(datos["actualizadaEn"].replace("Z", "+00:00"))
                datos["actualizadaDespuesDeMiUltimaRespuesta"] = cambio > self.ultima_respuesta
            except (AttributeError, TypeError, ValueError):
                pass
        if consulta.get("informacionNueva") is True:
            datos["informacionNueva"] = True
        return datos

    async def iniciar(self, messages: list[dict[str, Any]]) -> str | None:
        if self.iniciado or (self.inbound_text is None and not self.comprobantes):
            return None
        self.iniciado = True
        result = await self.execute("comercial_catalogo", {}, "contexto")
        if not result.get("ok"):
            messages.append({"role":"system","content":"No se pudo comprobar el estado comercial. No afirmes operaciones ni crees una propuesta para resolver un error."})
            return None
        datos = result.get('data') or {}
        if isinstance(medios := datos.get("mediosPagoInformativos"), dict):
            messages.append({"role":"system","content":(
                "Medios de pago según configuración de Vocero para este chat: "
                + json.dumps(medios, ensure_ascii=False)
                + ". Si porPedido es true, su aplicación depende del pedido autorizado. "
                "Responde preguntas informativas con estos datos, incluso antes de aceptar. Una lista vacía significa "
                "que no hay medios verificados para ofrecer aquí. Una consulta de medios no requiere consulta interna, "
                "aceptación, pedido ni enlace. Una preferencia, o mencionar varias opciones, no acredita un pago."
            )})
        if self.continuidad_consultas and self.consultas:
            messages.append({"role":"system","content":(
                "Si el cliente aporta datos solicitados para una consulta identificada, incorpóralos con evaluar y el mismo consultaId, incluso si hubo una respuesta o aviso anterior. "
                "Usa esos datos para dar un paso concreto. Confirma solo lo acreditado por el recibo. Una nueva respuesta administrativa puede necesitar su propio permiso. "
                + ("Material del turno para vincular si corresponde: "+json.dumps(self.materiales,ensure_ascii=False) if self.materiales else ""))})
        if self.decisiones_contextuales:
            messages.append({"role":"system","content":(
                "Prepara con comercial_decision una pregunta que pida permiso de aviso o una decisión de posponer o retomar una propuesta. "
                "Para interpretar respuestas a una pregunta ya formulada, usa únicamente las decisiones acreditadas siguientes. "
                "No atribuyas una respuesta al proyecto por recencia, ni infieras permiso ante una decisión ambigua. "
                + json.dumps(self.decisiones, ensure_ascii=False))})
        adjunto = re.match(r'^\[Adjunto supera el límite de (\d{1,2}) MiB\](?:\n|$)', self.inbound_text or "")
        if adjunto:
            return f'El archivo supera el límite de {adjunto[1]} MiB. Envíame una copia más ligera o comparte las páginas que quieres revisar.'
        if (self.inbound_text or "").startswith("[Formato de adjunto no admitido]"):
            return "El formato de ese archivo no es compatible. Puedes enviarlo como JPG, PNG, PDF, DOCX, XLSX, CSV o TXT."
        if (self.inbound_text or "").startswith("[Adjunto no disponible]"):
            return 'No pude descargar el archivo. Puedes volver a adjuntarlo o compartir aquí la información que quieres revisar.'
        if self.comprobantes:
            pedidos = [p for p in datos.get('pedidos', []) if (p.get('opcionesPago') or {}).get('speiRegistrado')]
            if self.cobros_generales:
                return await self._registrar_comprobantes(pedidos, datos)
            if len(pedidos) != 1 or datos.get('nuevoProyectoPendiente'):
                return '¿Me compartes la referencia o el servicio del pedido al que corresponde el comprobante?'
            return await self._guardar_adjuntos(pedidos[0])
        messages.append({"role": "system", "content": (
            "Identifica propuestas con comercial_buscar_cotizaciones solo cuando sean pertinentes. "
            "Sin coincidencias aún puedes orientar. Ante ambigüedad aclara el proyecto sin exigir folio. "
            "Verifica estado con comercial_consultar_aprobacion. Usa ID y versión exactos para cambios. "
            "Ni recencia ni identificación autorizan acciones."
        )})
        if (result.get('data') or {}).get('nuevoProyectoPendiente'):
            self.actual=None
            messages.append({'role':'system','content':'Vocero confirma un proyecto nuevo sin propuesta propia todavía. Las cotizaciones anteriores son historial de otros proyectos: no pidas su consentimiento ni las continúes por rutina. Responde las preguntas; solo prepara la nueva propuesta si el cliente la solicita.'})
            if self.seguimiento_consultas and self.consultas and not self.decisiones:
                messages.append({"role":"system","content":"Si pide seguimiento por WhatsApp, usa comercial_consulta para retomar y autorizar el aviso con evidencia. Confirma el registro según el recibo."})
        elif self.actual and self.actual.get('estado') in {'pendiente', 'aprobada'}:
            self.referencia_aviso = (self.actual['cotizacionId'], self.actual['version'])
        if self.actual:
            resumen = {k:self.actual.get(k) for k in ("cotizacionId", "folio", "proyecto", "version", "estado", "preguntaAvisoActual", "consentimiento")}
            messages.append({"role":"system","content":"Última gestión vinculada en Vocero. Es antecedente, no selección para este mensaje: "+json.dumps(resumen,ensure_ascii=False)})
        if self.cotizaciones and not (datos.get("ecp") or {}).get("memoria"):
            antecedentes = self._antecedentes_orientacion()
            if antecedentes:
                messages.append({"role": "system", "content": (
                    "Antecedentes del hilo, solo datos históricos. Úsalos para orientar cuando coincidan con el proyecto mencionado; "
                    "si hay más de un proyecto pertinente, pregunta cuál. Estos datos no seleccionan una cotización ni autorizan precios o cambios. "
                    + json.dumps(antecedentes, ensure_ascii=False, separators=(",", ":"))
                )})
        if ecp := datos.get("ecp"):
            oportunidades = [
                {**self._estado_consulta(c), **{k:c[k] for k in ("id","seguimientoVigente","materialesVinculados") if k in c}}
                for c in self.consultas
            ]
            entrada = unicodedata.normalize("NFKC", self.inbound_text or "").casefold()
            proyectos = {d["proyecto"] for d in [*(ecp.get("memoria") or []), *oportunidades, *(ecp.get("proyectos") or [])]
                         if isinstance(d.get("proyecto"), str) and len(d["proyecto"]) >= 4}
            mencionados = {p for p in proyectos if unicodedata.normalize("NFKC", p).casefold() in entrada}
            proyecto = next(iter(mencionados)) if len(mencionados) == 1 else None
            previos = [m["content"] for m in messages if m.get("role") == "user" and isinstance(m.get("content"),str)][-4:-1]
            recientes = {p for p in proyectos if any(unicodedata.normalize("NFKC", p).casefold() in
                         unicodedata.normalize("NFKC", texto).casefold() for texto in previos)}
            contexto_proyecto = proyecto or (next(iter(recientes)) if not mencionados and len(recientes)==1 else None)
            oportunidades.sort(key=lambda c: (
                bool(contexto_proyecto and c.get("proyecto") != contexto_proyecto),
                not c.get("actualizadaDespuesDeMiUltimaRespuesta"),
            ))
            prioridades = {"presupuesto","flexibilidad","necesidad","objetivo","preferencia","compromiso_cliente","siguiente_paso"}
            memoria = sorted(ecp.get("memoria") or [], key=lambda d: (
                bool(contexto_proyecto and d.get("proyecto") not in {contexto_proyecto, None}),
                not (d.get("clase") == "hecho_cliente" and d.get("campo") in {"presupuesto","flexibilidad"}),
                d.get("campo") not in prioridades,
            ))
            for dato in memoria:
                if (dato.get("campo") == "presupuesto" and dato.get("clase") == "hecho_cliente"
                        and (not contexto_proyecto or dato.get("proyecto") in {contexto_proyecto,None})):
                    self.presupuestos_cliente.update(self._importes_presupuesto(str(dato.get("valor") or "")))
            resumen = {**ecp,"memoria":memoria,"consultas":oportunidades}
            if "proyectos" in ecp:
                resumen["proyectos"] = sorted(ecp.get("proyectos") or [], key=lambda p: p.get("proyecto") != contexto_proyecto)
            if proyecto:
                self.proyecto_mencionado=proyecto
                resumen["proyectoMencionado"]=proyecto
            if contexto_proyecto and not proyecto:
                resumen["referenciaReciente"]=contexto_proyecto
            carga = json.dumps(resumen,ensure_ascii=False,separators=(",",":"))
            # Un valor explícito es el techo efectivo de esta proyección completa.
            configurado = os.getenv("NEA_ECP_MAX_BYTES")
            proyeccion_base = 16384 if len(resumen.get("proyectos") or []) + len(oportunidades) > 1 else 8192
            try:
                limite_ecp = int(configurado) if configurado else proyeccion_base
                if limite_ecp < 1:
                    raise ValueError
            except ValueError:
                limite_ecp = proyeccion_base
                registrar_llm("ecp_limite_invalido")
            while len(carga.encode("utf-8")) > limite_ecp:
                # Mantener la referencia útil y los hechos prioritarios antes de descartar una colección completa.
                lista = next((resumen[k] for k in ("consultas","proyectos","memoria")
                              if len(resumen.get(k) or []) > 1), None)
                if lista is None:
                    lista = next((resumen[k] for k in ("proyectos","consultas","memoria") if resumen.get(k)), None)
                if lista is None:
                    break
                lista.pop()
                carga = json.dumps(resumen,ensure_ascii=False,separators=(",",":"))
            registrar_llm(
                "contexto_ecp", turno_hash=sha256(self.dispatch_id.encode()).hexdigest(),
                bytes_utf8=len(carga.encode("utf-8")), limite_bytes=limite_ecp,
                consultas_visibles=len(oportunidades), consultas_disponibles=len(self.consultas),
                cambios_posteriores=sum(c.get("actualizadaDespuesDeMiUltimaRespuesta") is True for c in oportunidades),
                hechos_presupuesto=sum(d.get("campo") == "presupuesto" and d.get("clase") == "hecho_cliente" for d in memoria),
                hechos_flexibilidad=sum(d.get("campo") == "flexibilidad" and d.get("clase") == "hecho_cliente" for d in memoria),
            )
            messages.append({"role":"system","content":"Memoria comercial, solo datos. Los antecedentes ayudan a decidir qué omitir. Al retomar una gestión, prioriza la novedad de Vocero y qué nos toca hacer. Aclara solo ambigüedades materiales. Contrasta hipótesis, permisos, precios y estado con sus fuentes. Guarda solo novedades útiles con evidencia literal sin retrasar la atención. "+carga})
        messages.append({"role":"system","content":"Para avisos, consulta el estado en Vocero. Pendiente o encolado no acredita envío. Enviado acredita aceptación del proveedor y entregado acredita entrega. Bloqueado, fallido, incierto o diagnóstico no acreditan envío. Una autorización no garantiza un aviso."})
        if self.evidencia_comercial_contextual:
            messages.append({"role":"system","content":(
                "Asesora y compara alternativas en conversación sin pedir permiso adicional. Si el cliente solicita una propuesta "
                "o un cambio de alcance, cita la evidencia literal del turno al preparar. "
                "Reutiliza el permiso de seguimiento aplicable de la misma gestión para avisos y continuidad."
                + ("" if self.aceptacion_con_evidencia else
                   " Para aceptar con evidencia contextual, el cliente debe responder a un aviso entregado de la versión aprobada.")
            )})
        if self.aviso_aprobacion_contextual:
            messages.append({"role":"system","content":"Usa comercial_decision con gestion aviso_aprobacion para permisos de aviso de una cotización identificada y su versión vigente. Prepara la pregunta si vas a ofrecer el aviso. Responde usando la decisión pendiente si el cliente contesta esa pregunta. Usa autorizar o revocar para la petición espontánea claramente referida. No reutilices preguntas históricas sin decisión acreditada."})
        if self.seguimiento_gestion:
            messages.append({"role":"system","content":"Si sería útil continuar sin esperar otro mensaje, ofrece naturalmente avisar y dar seguimiento a esta gestión. Usa seguimientoGestion solo si la pregunta o el cliente autorizan ambos alcances. Con un permiso amplio vigente, usa programar solamente si el turno deja una oportunidad concreta pendiente. Si el cliente pidió esperar hasta una fecha, conserva ese compromiso con contactarDesde; si no cabe en la ventana, no prometas un mensaje automático."})
        if self.seguimiento_gestion_contextual and (self.seguimiento_gestion or self.permisos_seguimiento):
            messages.append({"role":"system","content":(
                "Puedes ofrecer seguimiento antes de cotizar si hay un siguiente paso útil. Usa gestion seguimiento_gestion, "
                "con el nombre del proyecto, solo al ofrecer el permiso. Reutiliza gestionId del permiso vigente del mismo "
                "proyecto para programar o revocar. Una autorización de aviso puntual no habilita seguimiento. Respeta pausas "
                "y no pidas decisiones cuando la gestión depende de ModoNext. Si el recibo acredita programación, el seguimiento quedó "
                "programado y todavía no se ha enviado. Permisos vigentes: "+
                json.dumps(self.permisos_seguimiento,ensure_ascii=False))})
        if self.referencia_aviso and not self.cobros_generales and not self.aviso_aprobacion_contextual:
            messages.append({'role': 'system', 'content': 'Para autorizar el aviso de la propuesta vigente usa comercial_solicitar_aprobacion con avisar=true y esta referencia confirmada: ' + json.dumps(dict(zip(('cotizacionId', 'version'), self.referencia_aviso))) + '. Si el cliente se refiere a otra propuesta, aclara cuál sin registrar un permiso ni crear una cotización nueva.'})
        if self.clip_disponible:
            messages.append({"role": "system", "content": "Al confirmar una contratación elegible se intenta encolar un solo mensaje con las opciones disponibles. Comunica el estado devuelto. Pendiente o procesando indica que sigue en cola. Completado indica que el proveedor aceptó el envío. Para recuperar el enlace de un pedido anterior cuando te lo soliciten, usa comercial_enlace_cobro. Si ya se envió, indica que use ese mismo enlace. Para consultar el pago usa comercial_consultar_cobro. Si hay más de un pedido o propuesta y el mensaje no permite identificarlo, pregunta por el proyecto con nombres claros sin elegir el más reciente ni pedir IDs técnicos."})
        if self.cobros_generales:
            gestion="aceptar una propuesta" if self.aviso_aprobacion_contextual else "aceptar una propuesta o registrar permiso de aviso"
            messages.append({"role": "system", "content": f"Para {gestion}, identifica el proyecto, importe, folio o versión mencionados por el cliente. El estado de la propuesta más reciente no la vuelve el referente por defecto. La aceptación y el permiso de aviso son operaciones distintas. Si la herramienta devuelve seleccionar_pedido, seleccionar_negociacion o intencion_aceptacion_no_acreditada, pide aclarar el proyecto, sin afirmar que se registró la operación."})
            messages.append({"role": "system", "content": "Solo si el cliente pregunta cómo habilitar avisos de pago fuera de la ventana de WhatsApp, indica que puede escribir «Autorizo a ModoNext a enviarme avisos de pago por WhatsApp». Para revocarlos puede escribir «No quiero recibir avisos de pago por WhatsApp». El permiso de aviso de cotización no autoriza avisos de pago."})
        return None

    async def _registrar_comprobantes(self, pedidos: list[dict[str, Any]], datos: dict[str, Any]) -> str:
        def normalizar(texto: str) -> str:
            sin_acentos = ''.join(c for c in unicodedata.normalize('NFD', texto.lower()) if not unicodedata.combining(c))
            return ' ' + re.sub(r'[^\w]+|_', ' ', sin_acentos).strip() + ' '

        cotizaciones = {q['id']: q for q in datos.get('cotizaciones', [])}
        texto = normalizar(self.inbound_text or '')
        folio = re.search(r'\bfolio\s+([a-f0-9]{6}(?:[a-f0-9]{2})?)\b', texto)
        if folio and sum(cid.lower().startswith(folio.group(1)) for cid in cotizaciones) != 1:
            return '¿De qué proyecto se trata? Puedes indicarme el nombre del servicio.'
        por_folio = []
        candidatos = []
        for pedido in pedidos:
            proyecto = cotizaciones.get(pedido['cotizacion_id'], {}).get('snapshot') or {}
            referencia = (pedido.get('opcionesPago') or {}).get('referenciaSpei')
            if ((referencia and normalizar(referencia) in texto) or normalizar(pedido['cotizacion_id']) in texto
                    or (folio and pedido['cotizacion_id'].lower().startswith(folio.group(1)))):
                por_folio.append(pedido)
            referencias = [proyecto.get('especial')]
            referencias.extend((c.get('producto') or {}).get('nombre') for c in proyecto.get('conceptos', []))
            if any(ref and len(ref.strip()) >= 3 and normalizar(ref) in texto for ref in referencias):
                candidatos.append(pedido)
        if not candidatos and len(datos.get('pedidos', [])) == 1 and not datos.get('nuevoProyectoPendiente'):
            candidatos = pedidos
        if por_folio or folio:
            candidatos = por_folio
        if len(candidatos) != 1:
            return '¿Puedes reenviarme el comprobante con la referencia de la transferencia o el nombre del servicio en el mismo mensaje?'
        return await self._guardar_adjuntos(candidatos[0])

    async def _guardar_adjuntos(self, pedido: dict[str, Any]) -> str:
        registrados = []
        for mensaje in self.comprobantes:
            try:
                respuesta = await self.crm._request('POST', '/api/bot/comercial', json={
                    'action': 'spei_comprobante', 'conversationId': self.conversation_id, 'cotizacionId': pedido['cotizacion_id'],
                    'version': pedido['version'], 'mensajeId': mensaje, 'dispatchId': self.dispatch_id,
                    'requestKey': sha256(f'{self.dispatch_id}:comprobante:{mensaje}'.encode()).hexdigest(),
                })
                if respuesta.status_code == 200 and respuesta.json().get('comprobanteRegistrado') is True:
                    registrados.append(respuesta.json())
            except Exception:
                continue
        if not registrados:
            return ('No pude asociar el comprobante. Reenvíamelo como imagen legible o PDF con la referencia de la transferencia o el nombre del servicio.'
                    if self.cobros_generales else 'No pude registrar el comprobante. Envíamelo de nuevo como imagen legible o PDF.')
        if all(r.get('duplicado') for r in registrados):
            return 'Ese comprobante ya está registrado. Te avisaremos cuando haya una verificación del depósito.'
        if len(registrados) != len(self.comprobantes):
            return ('Recibí un comprobante para revisión. Reenvíame los otros archivos por separado, con su referencia o nombre del servicio.'
                    if self.cobros_generales else 'Recibí un comprobante para revisión. Algún archivo no se pudo registrar. Puedes reenviarlo como imagen o PDF.')
        return 'Recibí tu comprobante y quedó en revisión. Te avisaremos cuando se verifique el depósito.'

    async def finalizar(self, text: str | None) -> str | None:
        if self.busqueda is not None and self.busqueda["coincidencias"] != 1 and not (self.consulta_interna or self.seguimiento_confirmado):
            opciones = self.busqueda["cotizaciones"]
            if not opciones:
                if not text:
                    return "No encontré una cotización con esos datos. ¿Qué proyecto, servicio o importe recuerdas?"
                if self.importes_no_confirmados(text, exigir_fuente=True):
                    return "Puedo orientarte sobre el alcance. ¿Qué opción te interesa revisar para confirmar su precio?"
            opciones_mencionadas = sum(
                q["folio"] in (text or "").lower() or bool(q["proyecto"] and q["proyecto"].casefold() in (text or "").casefold())
                for q in opciones
            )
            if opciones and (not text or "?" not in text or opciones_mencionadas < min(2, len(opciones))):
                nombres = [f'{q["proyecto"] or ", ".join(q["servicios"]) or "Cotización"} (folio {q["folio"]}, versión {q["version"]})' for q in opciones[:3]]
                return "¿A cuál te refieres?\n" + "\n".join(f"• {nombre}" for nombre in nombres)
        respuesta = self.respuesta_metodos or self.respuesta_verificada(text)
        if self.referencia_por_aclarar and not (self.consulta_interna or self.seguimiento_confirmado) and (not respuesta or '?' not in respuesta):
            return '¿De qué proyecto se trata? Puedes indicarme el nombre del servicio.'
        if respuesta and re.search(r'\b(?:Vocero|Nea|Zernio|Coolify|APIs?|webhooks?)\b|comercial_[a-z_]+', respuesta, re.I):
            respuesta = re.sub(r'\b(?:Vocero|Nea)\b', 'ModoNext', respuesta, flags=re.I)
            if re.search(r'\b(?:Zernio|Coolify|APIs?|webhooks?)\b|comercial_[a-z_]+', respuesta, re.I):
                return self.respaldo_cuota() or "Puedo ayudarte a comparar las opciones disponibles."
        referencia = self.cotizacion_preparada
        if not referencia and not (self.consulta_interna or self.seguimiento_confirmado or self.decision_recibo):
            referencia = self.cotizacion_consultada
        if referencia and not self.respuesta_metodos:
            folio, version = referencia
            etiqueta = f'Folio {folio} · versión {version}'
            if not respuesta:
                return f'Tu cotización quedó registrada.\n\n{etiqueta}' if self.cotizacion_preparada else etiqueta
            respuesta = re.sub(r'\bfolio\s*[:#]?\s*[0-9a-f]{6}(?:[0-9a-f]{2})?\b(?:\s*[·,]\s*versi[oó]n\s+\d+)?',
                               etiqueta, respuesta, flags=re.I)
            if etiqueta not in respuesta:
                respuesta = f'{respuesta.rstrip()}\n\n{etiqueta}'
        if respuesta and self.pregunta_decision and self.pregunta_decision in respuesta:
            antes,despues=respuesta.rsplit(self.pregunta_decision,1)
            return "\n\n".join(p for p in ((antes+despues).strip(),self.pregunta_decision) if p)
        return respuesta

    def _problema_operacion(self, text: str) -> str | None:
        normal=unicodedata.normalize('NFKD',text).encode('ascii','ignore').decode().lower()
        if self.aviso_diagnostico and re.search(r'aviso|avisar|avise|notific|consentimiento|autorizacion|permiso', normal):
            return 'La prueba quedó registrada como diagnóstico. El aviso por WhatsApp sigue sin autorización confirmada.'
        aviso = ((self.actual or {}).get('aviso') or {}).get('estado')
        if re.search(r'\b(?:aviso|notificacion)\b', normal) and not normal.rstrip().endswith('?'):
            if aviso in {'bloqueado','fallido','incierto'} and re.search(r'encolad|enviad|entregad|bloquead|fallid', normal):
                return {'bloqueado':'El aviso está bloqueado.', 'fallido':'El envío del aviso falló.',
                        'incierto':'El proveedor todavía no confirma el resultado del aviso.'}[aviso]
            if re.search(r'encolad|en (?:la )?cola', normal) and aviso != 'encolado':
                return 'No tengo confirmación de que el aviso esté en cola.'
        if (re.search(r'\b(?:te (?:avisare|enviare|notificare)|te llegara|recibiras|te aviso)\b', normal)
                and re.search(r'\b(?:aviso|notificacion|aprueb\w*|aprobacion)\b', normal) and not normal.rstrip().endswith('?')):
            if ((self.actual or {}).get('consentimiento') or {}).get('registrado'):
                return 'Tu autorización para el aviso quedó registrada. Todavía no puedo garantizar el envío.'
            return 'El aviso todavía no quedó confirmado.'
        if (self.cotizacion_consultada or self.preparacion_confirmada) and self.actual and self.actual.get('estado') in {'aprobada','aceptada'} and re.search(r'precio.{0,55}(?:orientativ|no definitivo|no es final)',normal):
            importe=(self.actual.get('snapshot') or {}).get('importesMXN',{}).get('unico')
            if importe:return f'El importe autorizado para esta versión es {importe}.'
        if re.search(r'\b(?:no|sin)\b[^,;.!?]{0,25}(?:registr|confirm|pagad|cread|generad)|pago.{0,20}(?:pendiente|en verificacion)',normal) and not re.search(r'\b(?:pero ya|ya he|ya esta pagad)\b',normal):
            return None
        if re.search(r'\b(?:aviso|notificacion)\b',normal) and not normal.rstrip().endswith('?'):
            if re.search(r'\bentregad[oa]\b',normal) and aviso != 'entregado':
                return 'No tengo confirmación de entrega del aviso.'
            if re.search(r'\b(?:enviad[oa]|notificad[oa])\b',normal) and aviso not in {'enviado','entregado'}:
                return 'No tengo confirmación de envío del aviso.'
        if self.error_operacion and self.operacion=='solicitar_aprobacion' and self.actual and re.search(r'cotizacion|propuesta',normal) and not re.search(r'avis|permiso|notific|consent|pag|contrat|pedido|acept',normal):
            return None
        if self.error_operacion and re.search(r'\b(?:ya|he|quedo)\b.{0,30}(?:registr|anot|guard|hecho)',normal):
            if self.operacion == "solicitar_aprobacion":
                return "El aviso todavía no quedó confirmado."
            if self.operacion == "preparar":
                return "La propuesta todavía no quedó registrada."
            if self.operacion == "consulta_interna":
                return "No pude confirmar el registro de esa consulta."
        if self.intento_cierre and not self.pedido and re.search(r'\b(?:ya|he|quedo)\b.{0,30}(?:registr|anot|guard|hecho)',normal):
            return 'La contratación todavía no quedó confirmada.'
        if (not self.actual or not (self.actual.get('consentimiento') or {}).get('registrado')) and not normal.rstrip().endswith('?') and re.search(r'te (?:llegara|avisare|enviare).{0,50}(?:mensaje|aviso)|recibiras.{0,30}(?:mensaje|aviso)|te aviso',normal):
            return 'El aviso todavía no quedó confirmado.'
        if self.clip_disponible and not normal.rstrip().endswith('?'):
            if (re.search(r'\b(?:recibimos|recibi|se (?:confirmo|acredito|aprobo))\b.{0,30}\bpago\b|\b(?:se pago|quedo liquidad[oa]|se liquido)\b', normal)
                    and (self.pedido or {}).get('estado') != 'pagado'):
                return 'El pago todavía no está confirmado.'
            if re.search(r'(?:acepta|puedes pagar|disponible).{0,40}(?:efectivo|tarjeta|oxxo)', normal):
                return 'El enlace te mostrará los métodos de pago disponibles.'
            if re.search(r'(?:te (?:envie|mande|comparti|envio)|(?:envie|mande|comparti|enviado)).{0,35}(?:enlace|link)|(?:enlace|link).{0,25}enviad', normal) and (self.clip_resultado or {}).get('envio') != 'completado':
                return 'Todavía no tengo confirmación del envío del enlace.'
        afirmacion_operativa = r'\b(?:registr(?:ad[oa]s?|e|amos)|anot(?:ad[oa]s?|e|amos)|guard(?:ad[oa]s?|e|amos)|cread[oa]s?|gener(?:ad[oa]s?|e|amos)|confirm(?:ad[oa]s?|e|amos)|formaliz(?:ad[oa]s?|e|amos)|complet(?:ad[oa]s?|e|amos)|pagad[oa]s?)\b'
        afirmacion=bool(re.search(afirmacion_operativa,normal) or re.search(r'(?:pedido|contratacion).{0,25}(?:list[oa]|hech[oa])',normal))
        if not afirmacion or normal.rstrip().endswith('?'):
            return None
        if ('pagado' in normal or 'pagada' in normal or re.search(r'pago.{0,30}confirmad',normal)) and (not self.pedido or self.pedido.get('estado')!='pagado'):
            return 'El pago todavía no está confirmado.'
        if (self.clip_resultado or {}).get('incidencia') and re.search(r'pagad|pago.{0,30}confirmad', normal):
            return {
                'disputa': 'Clip informa que el pago está en disputa.',
                'reembolsado': 'Clip confirmó el reembolso de ese pago.',
                'reembolso_parcial': 'Clip confirmó un reembolso parcial.',
            }.get(str((self.clip_resultado or {}).get('incidencia')), 'Clip registró una incidencia sobre ese pago.')
        # Los pedidos del negocio son parte del asesoramiento. El control de
        # contratación se aplica al pedido comercial del interlocutor.
        contratacion = re.search(r'\b(?:contratacion|contrato|tu pedido|su pedido)\b',normal)
        pedido_en_curso = self.intento_cierre and re.search(r'\bpedido\b',normal)
        if (contratacion or pedido_en_curso) and not self.pedido:
            return 'La contratación todavía no quedó confirmada.'
        if 'aceptacion' in normal and 'aviso' not in normal and not self.aceptaciones:
            return 'La aceptación todavía no quedó registrada.'
        if re.search(r'(\bavis|consentimiento|autorizacion)',normal):
            permiso_consulta = self.seguimiento_confirmado or self._aviso_en_recibo(self.consulta_interna or {})
            if permiso_consulta and not re.search(r'cotizacion|propuesta|aprobacion', normal):
                return None
            if not self.actual or not (self.actual.get('consentimiento') or {}).get('registrado'):
                return 'El aviso todavía no quedó autorizado.'
        documento_comercial = r'\b(?:cotizaci[oó]n(?:es)?|propuestas?|presupuestos?)\b'
        if re.search(documento_comercial,normal) and not (self.actual or self.version_historica_consultada):
            # Ignora la mención de una operación excluida al verificar afirmaciones sobre ella.
            principal = re.sub(r'—\s*(?:todav[ií]a\s+)?(?:no|sin)\b(?:(?!\b(?:y|pero)\b)[^—.,;!?])*—', '', text, flags=re.I)
            principal = re.sub(r'\bsin\s+(?:(?:un|una|la|el)\s+)?' + documento_comercial, '', principal, flags=re.I)
            principal_normal = unicodedata.normalize("NFKD",principal).encode("ascii","ignore").decode().lower()
            # La negación directa afecta al predicado, no a las demás operaciones del mensaje.
            limpio = principal_normal.translate(str.maketrans("", "", "*_"))
            # Un inciso excluido no atribuye el registro de la consulta a otro documento.
            # Si contiene una acción afirmada o una coordinación, conservarlo para la guarda.
            if self.consulta_interna:
                segmentos = limpio.split(",")
                limpio = ",".join(
                    parte for i, parte in enumerate(segmentos)
                    if not (i and parte.lstrip().startswith("sin ")
                            and not re.search(afirmacion_operativa, parte)
                            and not re.search(r"\b(?:y|pero)\b", parte))
                )
            afirmada = any(
                limpio[:accion.start()].split()[-1:] != ["no"]
                for accion in re.finditer(afirmacion_operativa, limpio)
            )
            if re.search(documento_comercial,limpio) and afirmada:
                return 'La propuesta todavía no quedó registrada.'
        return None

    def _presupuestos_acreditados(self) -> set[int]:
        presupuestos=set(self.presupuestos_cliente)
        for dato in re.finditer(r"\b(?:presupuesto(?: de)?|puedo invertir|puedo gastar|tengo)\s*(?:de\s+)?\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",self.inbound_text or "",re.I):
            presupuestos.add(int(Decimal(dato[1].replace(",",""))*100))
        return presupuestos

    @staticmethod
    def _centavos(importe: str) -> int:
        return int(Decimal(importe.replace('$','').replace(',','').strip())*100)

    @classmethod
    def _importes_presupuesto(cls, texto: str) -> set[int]:
        return {cls._centavos(importe) for importe in re.findall(r"\$\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?",texto)}

    def _importes_sin_fuente(self, text: str, *, exigir_fuente: bool = False):
        if not self.importes_confirmados and not exigir_fuente:
            return []
        presupuestos=self._presupuestos_acreditados()

        patron_importe = r'-?\$\s*-?[0-9](?:[0-9,]*[0-9])?(?:\.[0-9]{1,2})?'

        def es_presupuesto(m, cantidad):
            if cantidad not in presupuestos:
                return False
            antes=text[max(0,m.start()-85):m.start()].replace("**","").replace("__","")
            despues=text[m.end():].replace("**","").replace("__","")
            referencia_cliente = re.search(
                r"(?:presupuesto(?:\s+de)?|tienes|puedes invertir|puedes gastar|(?:mas|más|dentro|cerca) de tus)\s*$",
                antes,re.I,
            )
            partida = (re.search(r"(?:^|[.!?\n])\s*con\s*$",antes,re.I)
                       and re.match(r"^\s*(?:MXN\s*)?para\s+[^,.;!?]+,",despues,re.I))
            es_precio = re.search(
                r"^\s*(?:MXN\s*)?(?:(?:de|para|por)\s+)?(?:(?:el|la|un|una)\s+)?"
                r"(?:precio|tarifa|mensual|pago|anticipo|contrat|cotiz|cuota|al\s+mes|instalaci[oó]n)",
                despues,re.I,
            )
            return bool((referencia_cliente or partida) and not es_precio)

        return [m for m in re.finditer(patron_importe,text)
                if (cantidad:=self._centavos(m.group(0))) not in self.importes_confirmados
                and not es_presupuesto(m,cantidad)]

    def importes_no_confirmados(self, text: str, *, exigir_fuente: bool = False) -> list[str]:
        return [m.group(0) for m in self._importes_sin_fuente(text, exigir_fuente=exigir_fuente)]

    def _atribuye_enlace_clip_a_tramite(self, text: str | None) -> bool:
        solicitud = self.inbound_text or ''
        return bool(
            re.search(r'\bclip\b', solicitud, re.I)
            and re.search(r'\b(?:enlace|link)\b', solicitud, re.I)
            and not (self.pedido or {}).get('enlace')
            and (self.clip_resultado or {}).get('envio') not in {'pendiente', 'procesando', 'completado'}
            and re.search(r'\b(?:proceso|tr[aá]mite|revisi[oó]n|gesti[oó]n) administrativ\w*\b', text or '', re.I)
        )

    def observaciones(self, text: str | None) -> list[str]:
        problemas=[]
        incorrectos=self.importes_no_confirmados(text or '')
        if incorrectos:
            presupuestos=self._presupuestos_acreditados()
            del_cliente=[i for i in dict.fromkeys(incorrectos) if self._centavos(i) in presupuestos]
            sin_fuente=[i for i in dict.fromkeys(incorrectos) if self._centavos(i) not in presupuestos]
            if del_cliente:
                montos=', '.join('tu presupuesto de '+i+' MXN' for i in del_cliente)
                problemas.append('Conserva el límite de inversión del cliente cuando cambie el alcance. En la mención que se está corrigiendo, '
                    'identifica la fuente antes del monto: '+montos+'. El presupuesto no acredita una tarifa, mensualidad ni anticipo.')
            if sin_fuente:
                problemas.append('Estos importes no aparecen en los datos autorizados: '+', '.join(sin_fuente)+
                    '. Comunica exactamente importesMXN del producto o snapshot consultado; no redondees ni inventes precios.')
        if (self.cotizacion_consultada or self.preparacion_confirmada) and self.actual and self.actual.get('estado') in {'aprobada','aceptada'} and re.search(r'(?:precio|importe).{0,50}(?:orientativ|no es final|pendiente de aproba)',text or '',re.I):
            problemas.append('Esta versión ya está aprobada: su total y alcance son autorizados para ella. No vuelvas a tratar su total como pendiente por la etiqueta orientativa del producto del catálogo. La aceptación del cliente sigue siendo un paso separado.')
        if re.search(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?:ID|referencia)\s*[`:#]*\s*[0-9a-f]{8}\b|comercial_[a-z_]+|evidencia_aceptacion_invalida|consentimiento_no_acreditado|\{\s*"',text or '',re.I):
            problemas.append('No muestres identificadores, JSON, herramientas ni códigos internos al cliente.')
        return problemas

    def respuesta_verificada(self, text: str | None) -> str | None:
        if not text:
            return self.respaldo_consulta()
        entrada = unicodedata.normalize("NFKD", self.inbound_text or "").encode("ascii", "ignore").decode().lower()
        # Última defensa: corrige solo afirmaciones operativas sin evidencia.
        # La reparación conversacional previa la hace el propio modelo.
        # Conserva exactamente los separadores originales (incluidos párrafos y
        # viñetas) mientras revisa cada frase por separado.
        partes=re.split(r'(\n+|(?<=[.!?])\s+|\s+pero\s+|;\s*)',text or '')
        avisos = self.recibos_consultas()
        avisos_separados = len(avisos) > 1 and not (self.cotizacion_preparada or self.intento_cierre)

        rectificaciones = 0
        for indice in range(0, len(partes), 2):
            if not partes[indice].strip():
                continue
            if avisos_separados and re.search(r"\b(?:aviso|permiso|autorizaci[oó]n|notificaci[oó]n)\b",partes[indice],re.I) and re.search(r"registr|confirm|autoriz|acredit|envi|solicit",partes[indice],re.I):
                # El resultado de cada aviso se presenta desde su recibo, fuera del relato.
                partes[indice] = ""
                continue
            if self._atribuye_enlace_clip_a_tramite(partes[indice]):
                partes[indice] = "Todavía no tengo confirmación del envío del enlace de Clip."
                # Una promesa anafórica inmediatamente posterior depende de
                # la misma gestión, salvo que empiece otro párrafo.
                if (indice + 2 < len(partes) and "\n" not in partes[indice + 1]
                        and re.match(r"(?:en cuanto|cuando) se gener\w+\s*,?\s*(?:te |se )", partes[indice + 2], re.I)):
                    partes[indice + 1:indice + 3] = ["", ""]
                continue
            correccion = self._problema_operacion(partes[indice])
            rectificaciones += int(bool(correccion))
            if correccion == "El pago todavía no está confirmado." and entrada and not self.pedido and not self.clip_resultado and not re.search(r"\b(?:pag\w*|cobr\w*|clip|spei)\b", entrada):
                partes[indice] = ""
            elif correccion:
                partes[indice] = correccion
        salida=''.join(partes)
        if avisos_separados:
            positivos = [a["proyecto"] for a in avisos if a.get("seguimientoSolicitado")]
            if positivos:
                salida = salida.rstrip()+"\n\nRegistré tu permiso para avisarte por WhatsApp sobre "+", ".join(dict.fromkeys(positivos))+"."

        if self.clip_disponible:
            salida = re.sub(r'https?://(?:(?:dev-)?pago\.payclip\.com|pago\.clip\.mx)/[^\s<>]+', 'el enlace de Clip', salida, flags=re.I)
        salida=re.sub(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}','esta propuesta',salida,flags=re.I)
        salida=re.sub(r'(?:ID|referencia)\s*[`:#]*\s*[0-9a-f]{8}\b','el registro',salida,flags=re.I)
        salida=re.sub(r'comercial_[a-z_]+|evidencia_aceptacion_invalida|consentimiento_no_acreditado','gestión pendiente',salida)
        sin_fuente = self._importes_sin_fuente(salida)
        if rectificaciones or sin_fuente:
            registrar_llm("ajuste_comercial", turno_hash=sha256((self.dispatch_id or "").encode()).hexdigest(),
                          operaciones=rectificaciones, importes=len(sin_fuente),
                          recibo_consulta=bool(self.consulta_interna), recibo_propuesta=bool(self.cotizacion_preparada))
        for importe in reversed(sin_fuente):
            moneda = re.match(r"[ \t]*MXN\b",salida[importe.end():],re.I)
            fin = importe.end() + (moneda.end() if moneda else 0)
            salida=salida[:importe.start()]+'importe por confirmar'+salida[fin:]
        if re.search(r'\{\s*"',salida):
            return 'Esa gestión todavía no quedó confirmada. Puedo seguir ayudándote con la información del servicio.'
        if self.error_operacion and not re.search(r'no.{0,25}(?:confirm|registr|autoriz)',salida,re.I):
            if self.operacion == "solicitar_aprobacion":
                salida += " El aviso aún no quedó confirmado."
            elif self.operacion == "preparar":
                salida += " El registro de la propuesta aún no quedó confirmado."
            else:
                salida += " Esa gestión aún no quedó confirmada."
        if self.seguimiento_confirmado and self.error_operacion:
            salida = " ".join(p for p in (salida, self.respaldo_consulta()) if p)
        return salida or None

    def schemas(self) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        disponibles = TOOL_SCHEMAS
        if not self.ecp_disponible:
            disponibles = [t for t in disponibles if t["function"]["name"] != "comercial_memoria"]
        if not self.continuidad_propuestas:
            disponibles = [t for t in disponibles if t["function"]["name"] != "comercial_continuidad_propuesta"]
        disponibles = [t for t in disponibles if t["function"]["name"] not in _ACCIONES_CONSULTA.values()]
        if not self.evidencia_comercial_contextual and self.modalidades_comerciales and self.cotizaciones == [] and not self.cotizacion_preparada:
            sin_referencia = {"comercial_catalogo","comercial_preparar","comercial_memoria"}
            disponibles = [t for t in disponibles if t["function"]["name"] in sin_referencia]
        if self.comparar_alternativas:
            disponibles = [self._catalogo_con_alternativas(t) if t["function"]["name"] == "comercial_catalogo" else t
                           for t in disponibles]
        disponibles = [self._con_evidencia_comercial(t) for t in disponibles]
        consulta = self._con_evidencia_aviso(_CONSULTA) if self.evidencia_aviso_resolucion and not self.decisiones_contextuales else _CONSULTA
        operaciones = ["evaluar"]
        if self.consultas:
            operaciones.extend(("retomar","historial"))
            if self.seguimiento_consultas and not self.decisiones_contextuales:
                operaciones.append("autorizar_aviso")
        funcion = consulta["function"]
        parametros = funcion["parameters"]
        props = {**parametros["properties"],"operacion":{"type":"string","enum":operaciones}}
        if self.continuidad_consultas and self.materiales:
            props["materiales"]={"type":"array","items":{"type":"string","enum":list(self.materiales)},"minItems":1,"maxItems":8,
                                 "description":"En evaluar, vincula solo archivos pertinentes a esa consulta existente."}
        consulta = {**consulta,"function":{**funcion,"parameters":{**parametros,"properties":props}}}
        if self.aviso_aprobacion_contextual:
            disponibles=[_tool("comercial_solicitar_aprobacion","Solicita revisión interna de la cotización. Usa la referencia verificada o la preparada en el turno. Para ofrecer o registrar un aviso usa comercial_decision.",_REF,[])
                         if t["function"]["name"]=="comercial_solicitar_aprobacion" else t for t in disponibles]
        decision = _DECISION
        if self.seguimiento_gestion:
            f=decision["function"]
            p=f["parameters"]
            decision={**decision,"function":{**f,"parameters":{**p,"properties":{
                **p["properties"],
                "operacion":{"type":"string","enum":["ofrecer","responder","autorizar","revocar","programar"]},
                "seguimientoGestion":{"type":"boolean","description":"Solo al ofrecer o autorizar avisos y seguimiento expresamente."},
                "contactarDesde":{"type":"string","description":"Fecha y hora ISO con zona, solo si el cliente pide esperar."}}}}}
        if not self.aviso_aprobacion_contextual:
            f=decision["function"]
            p=f["parameters"]
            decision={**decision,"function":{**f,"parameters":{**p,"properties":{
                **p["properties"],"gestion":{"type":"string","enum":["aviso_resolucion","posponer_propuesta","retomar_propuesta"]}}}}}
        general = self.seguimiento_gestion_contextual and (self.seguimiento_gestion or self.permisos_seguimiento)
        if general:
            f=decision["function"]
            p=f["parameters"]
            props=p["properties"]
            decision={**decision,"function":{**f,"parameters":{**p,"properties":{
                **props,
                "gestion":{**props["gestion"],"enum":[*props["gestion"]["enum"],"seguimiento_gestion"]},
                "operacion":{**props["operacion"],"enum":["ofrecer","responder","autorizar","revocar","programar"]},
                "proyecto":{"type":"string","description":"Nombre de la gestión al ofrecer seguimiento contextual."},
                "gestionId":{"type":"string","description":"Permiso vigente del mismo proyecto para programar o revocar."}}}}}
        return [*disponibles,consulta,*([decision] if self.decisiones_contextuales and
            (general or self.decisiones or self.consultas or self.cotizaciones or self.cotizacion_preparada) else [])]

    def _con_evidencia_comercial(self, herramienta: dict) -> dict:
        funcion = herramienta["function"]
        nombre = funcion["name"]
        if nombre == "comercial_aceptar" and self.aceptacion_con_evidencia:
            parametros = funcion["parameters"]
            return {**herramienta,"function":{**funcion,
                "description":(
                    "Registra una aceptación inequívoca e incondicional de la versión aprobada. Usa explicita cuando "
                    "el mensaje leído completo acepta las condiciones vigentes aunque también pregunte cómo pagar. "
                    "Usa respuesta solo para una afirmación breve que contesta al aviso entregado de esa misma versión. "
                    "Una condición nueva, falta de decisión, comparación, permiso, preferencia de pago, negativa "
                    "o revocación no aceptan. Si varias propuestas podrían corresponder, identifica primero el proyecto. "
                    "Solo contrata después de un recibo válido de aceptación."
                ),"parameters":{**parametros,
                    "properties":{**parametros["properties"],
                        "evidencia":{"type":"string","minLength":1,"maxLength":300,"description":"Cita literal que acredita la decisión del cliente en su mensaje."},
                        "tipoAceptacion":{"type":"string","enum":["explicita","respuesta"]},
                        "referenciaAceptacion":{"type":"string","maxLength":180,"description":"Nombre exacto del proyecto o folio, solo si aparecen literalmente en el mensaje y corresponden a la decisión."},
                        "importeAceptado":{"type":"integer","minimum":0,"description":"Importe único en centavos MXN, solo si el cliente lo expresa en cifras y declara aceptarlo."},
                        "versionAceptada":{"type":"integer","minimum":1,"description":"Número de versión solo si el cliente la menciona explícitamente."}},
                    "required":[*parametros["required"],"evidencia","tipoAceptacion"]}}}
        if not self.evidencia_comercial_contextual or nombre not in {"comercial_preparar","comercial_aceptar"}:
            return herramienta
        parametros = funcion["parameters"]
        evidencia = {"type":"string","minLength":1,"maxLength":300,"description":(
            "Fragmento literal del turno que solicita la propuesta o el cambio de alcance."
            if nombre=="comercial_preparar" else
            "Fragmento literal de aceptación inequívoca en respuesta al aviso entregado de esa versión aprobada."
        )}
        requeridos = [*parametros["required"],"evidencia"] if nombre=="comercial_preparar" else parametros["required"]
        return {**herramienta,"function":{**funcion,"parameters":{**parametros,
            "properties":{**parametros["properties"],"evidencia":evidencia},"required":requeridos}}}

    @staticmethod
    def _catalogo_con_alternativas(t: dict) -> dict:
        funcion = t["function"]
        parametros = funcion["parameters"]
        propiedad = {"type":"array","minItems":1,"maxItems":3,"items":{
            "type":"object","required":["conceptos"],"additionalProperties":False,
            "properties":{"conceptos":{"type":"array","minItems":1,"maxItems":12,"items":_LINE}},
        },"description":"Para comparar alcances concretos, proporciona hasta tres combinaciones de conceptos. Vocero comprueba compatibilidad e importes. Es orientativo y no genera cotización ni pide aprobación."}
        return {**t,"function":{**funcion,"parameters":{**parametros,
            "properties":{**parametros["properties"],"alternativas":propiedad}}}}

    @staticmethod
    def _con_evidencia_aviso(t: dict) -> dict:
        if t["function"]["name"] not in {"comercial_consulta", "comercial_consulta_interna", "comercial_consulta_seguimiento"}:
            return t
        funcion=t["function"]
        parametros=funcion["parameters"]
        evidencia={
            "type":"object","additionalProperties":False,"required":["canal","asunto","autorizacion"],
            "description":"Cuando el cliente autoriza en este mensaje un aviso por WhatsApp con la resolución de esta consulta. Si también estás registrando la consulta, inclúyelo en esa misma acción. Copia sin resumir: asunto es el fragmento literal que pide revisar el objeto y autorizacion es la frase completa que otorga el permiso, sin punto final.",
            "properties":{"canal":{"type":"string","enum":["whatsapp"]},"asunto":{"type":"string","maxLength":240},
                          "autorizacion":{"type":"string","maxLength":240}},
        }
        propiedades={**parametros["properties"],"avisoResolucion":evidencia}
        if funcion["name"] in {"comercial_consulta", "comercial_consulta_interna"}:
            propiedades["asuntoConsulta"]={
                "type":"string","maxLength":240,
                "description":"Si la persona pide evaluaciones independientes en un mensaje, cita el fragmento literal y exclusivo de esta consulta.",
            }
        return {**t,"function":{**funcion,"parameters":{**parametros,"properties":propiedades}}}

    async def _cobro_clip(self, name: str, cotizacion_id: str, tool_call_id: str, *, automatico: bool = False, metodo: str | None = None) -> dict[str, Any]:
        if not automatico:
            self.pedido = None
        self.clip_resultado = None
        if not self.dispatch_id or not tool_call_id:
            return {"ok": False, "error": "falta_identidad_operacion"}
        compartir = automatico or name == "comercial_enlace_cobro"
        accion = "clip_enlace_automatico" if automatico else "clip_enlace" if compartir else "clip_estado"
        body = {
            "action": accion,
            "conversationId": self.conversation_id,
            "cotizacionId": cotizacion_id,
            "requestKey": sha256((self.dispatch_id + ":" + tool_call_id).encode()).hexdigest(),
        }
        if compartir or self.cobros_generales:
            body.update({"mensajeId": self.inbound_message_id, "dispatchId": self.dispatch_id})
        if metodo:
            body['metodoPago'] = metodo
        response = await self.crm._request("POST", "/api/bot/comercial", json=body, **({"timeout": 30.0} if automatico else {}))
        result = response.json()
        if not automatico and response.status_code == 409 and (result.get("error") or {}).get("code") == "clip_pedido_con_otro_cobro":
            # Se conserva el enlace manual que pudo haberse autorizado antes de Clip.
            anterior = await self.crm._request("GET", "/api/bot/comercial",
                params={"conversationId": self.conversation_id, "cotizacionId": cotizacion_id})
            for pedido in anterior.json().get("pedidos", []) if anterior.status_code == 200 else []:
                if pedido.get("cotizacion_id") == cotizacion_id and pedido.get("enlace") and pedido.get("estado") in {"pendiente", "en_verificacion"}:
                    return {"ok": True, "enlace": pedido["enlace"], "estado": pedido["estado"]}
        estados = {"pendiente", "creando", "incierto", "creacion_rechazada", "generado", "en_verificacion", "pagado", "vencido", "cancelado"}
        if response.status_code != 200 or result.get("estado") not in estados:
            if (result.get("error") or {}).get("code") == "seleccionar_pedido":
                self.referencia_por_aclarar = True
                return {"ok": False, "error": "seleccionar_pedido"}
            return {"ok": False, "error": "cobro_no_verificado"}
        if automatico and self.pedido is not None:
            self.pedido["estado"] = result.get("estadoPedido")
        else:
            self.pedido = {"estado": result.get("estadoPedido"), "cotizacion_id": cotizacion_id}
        self.clip_resultado = {k: result.get(k) for k in ("estado", "estadoPedido", "incidencia", "envio")}
        if 'opcionesEnviadas' in result:
            self.clip_resultado['opcionesEnviadas'] = result['opcionesEnviadas']
        self.referencia_por_aclarar = False
        if result.get('metodoPago') in {'tarjeta', 'oxxo', 'spei'}:
            self.clip_resultado['metodoPago'] = result['metodoPago']
        return {"ok": True, **self.clip_resultado}

    def _antecedentes_orientacion(self) -> list[dict]:
        def normalizar(texto: str) -> str:
            plano = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
            return " ".join(re.findall(r"\w+", plano))

        entrada = f" {normalizar(self.inbound_text or '')} "
        # Priorizar una mención literal del proyecto antes de acotar el contexto.
        cotizaciones = sorted(
            self.cotizaciones or [],
            key=lambda q: bool(titulo := normalizar(q.get("proyecto") or (q.get("snapshot") or {}).get("especial") or ""))
            and f" {titulo} " in entrada,
            reverse=True,
        )
        return [
            {"proyecto": q["proyecto"], "servicios": q["servicios"][:3], "fecha": q["fecha"]}
            for q in buscar_cotizaciones(cotizaciones, {}, self.zona)["cotizaciones"][:6]
            if q["proyecto"] or q["servicios"]
        ]

    def _origen_literal(self, evidencia: str) -> str | None:
        texto = " ".join(unicodedata.normalize("NFC", evidencia).casefold().split())
        if not texto:
            return None
        return next((id for id,fragmento in reversed(self.fragmentos)
                     if texto in " ".join(unicodedata.normalize("NFC", fragmento).casefold().split())),None)

    def _actualizar_aviso_consulta(self, consulta_id: str, vigente: bool) -> None:
        # Solo la vista del turno. Los recibos de escritura siguen siendo históricos.
        for consulta in self.consultas:
            if consulta.get("id") == consulta_id:
                consulta.update(seguimientoSolicitado=True, seguimientoVigente=vigente)
        self.seguimiento_confirmado = vigente

    def _aviso_en_recibo(self, recibo: dict) -> bool:
        return recibo.get("seguimientoSolicitado") is True and not any(
            c.get("id") == recibo.get("consultaId") and c.get("seguimientoVigente") is False
            for c in self.consultas
        )

    async def _ejecutar_decision(self, args: dict[str, Any], tool_call_id: str) -> dict[str, Any]:
        if not self.decisiones_contextuales or not self.dispatch_id or not tool_call_id:
            return {"ok":False,"error":"no_disponible"}
        operacion=args.get("operacion")
        if not isinstance(operacion,str) or operacion not in {"ofrecer","responder","autorizar","revocar","programar"}:
            return {"ok":False,"error":"argumentos_invalidos"}
        campos = {
            "ofrecer":{"pregunta"},
            "responder":{"decisionId","decision","evidencia"},
            "autorizar":{"evidencia"},
            "revocar":{"evidencia"},
            "programar":{"evidencia"},
        }[operacion]
        opcionales={"gestion","consultaId","cotizacionId","version"}
        if self.seguimiento_gestion and operacion in {"ofrecer","autorizar","programar"}:
            opcionales |= {"contactarDesde"} if operacion=="programar" else {"seguimientoGestion"}
        general=self.seguimiento_gestion_contextual and args.get("gestion")=="seguimiento_gestion"
        if general:
            opcionales |= {"proyecto"} if operacion=="ofrecer" else {"gestionId","contactarDesde"} if operacion=="programar" else {"gestionId"}
        if not campos<=args.keys() or set(args)-(campos|opcionales|{"operacion"}) or any(not isinstance(args[k],str) for k in campos):
            return {"ok":False,"error":"argumentos_invalidos"}
        datos={k:args[k] for k in campos}
        if args.get("seguimientoGestion") is True:
            if args.get("gestion")!="aviso_aprobacion":
                return {"ok":False,"error":"decision_sin_objeto"}
            datos["seguimientoGestion"]=True
        if operacion=="ofrecer":
            gestion=args.get("gestion","aviso_resolucion")
            if not isinstance(gestion,str):
                return {"ok":False,"error":"argumentos_invalidos"}
            if general and self.seguimiento_gestion and isinstance(args.get("proyecto"),str):
                if any(k in args for k in ("cotizacionId","consultaId","version","seguimientoGestion")):
                    return {"ok":False,"error":"decision_sin_objeto"}
                datos["proyecto"]=args["proyecto"]
            elif gestion=="aviso_resolucion" and isinstance(args.get("consultaId"),str):
                datos["consultaId"]=args["consultaId"]
            elif gestion in {"aviso_aprobacion","posponer_propuesta","retomar_propuesta"} and isinstance(args.get("cotizacionId"),str) and type(args.get("version")) is int and (gestion!="aviso_aprobacion" or self.aviso_aprobacion_contextual):
                datos.update(cotizacionId=args["cotizacionId"],version=args["version"])
            else:
                return {"ok":False,"error":"decision_sin_objeto"}
            datos["operacion"]=gestion
            datos["pregunta"]=a_whatsapp(datos["pregunta"])
        else:
            origen=self._origen_evidencia_decision(args["evidencia"])
            if not origen:
                return {"ok":False,"error":"decision_sin_evidencia"}
            datos["mensajeOrigenId"]=origen
        vigente=None
        if operacion=="responder":
            vigente=next((d for d in self.decisiones if d.get("decisionId")==args["decisionId"]),None)
            if not vigente or any(campo in args and args[campo]!=vigente.get(campo)
                                  for campo in ("consultaId","cotizacionId","version")) or (
                                      "gestion" in args and args["gestion"]!=vigente.get("operacion")):
                return {"ok":False,"error":"decision_no_vigente"}
        if operacion in {"autorizar","revocar","programar"}:
            if general:
                if operacion not in {"revocar","programar"} or (operacion=="programar" and not self.seguimiento_gestion) or any(
                    k in args for k in ("cotizacionId","consultaId","version")
                ) or not any(r.get("gestionId")==args.get("gestionId") for r in self.permisos_seguimiento):
                    return {"ok":False,"error":"decision_sin_objeto"}
                datos["gestionId"]=args["gestionId"]
            elif operacion=="programar" and (not self.seguimiento_gestion or args.get("gestion")!="aviso_aprobacion"):
                return {"ok":False,"error":"decision_sin_objeto"}
            elif args.get("gestion","aviso_resolucion")=="aviso_resolucion" and isinstance(args.get("consultaId"),str):
                datos["consultaId"]=args["consultaId"]
            elif self.aviso_aprobacion_contextual and args.get("gestion")=="aviso_aprobacion" and isinstance(args.get("cotizacionId"),str) and type(args.get("version")) is int:
                datos.update(cotizacionId=args["cotizacionId"],version=args["version"])
            else:
                return {"ok":False,"error":"decision_sin_objeto"}
            if operacion=="programar" and isinstance(args.get("contactarDesde"),str):
                datos["contactarDesde"]=args["contactarDesde"]
        accion = {"ofrecer":"decision_ofrecer","responder":"decision_responder","autorizar":"decision_autorizar_aviso",
                  "revocar":"decision_revocar_aviso","programar":"decision_programar_seguimiento"}[operacion]
        body={"action":accion,"conversationId":self.conversation_id,"dispatchId":self.dispatch_id,
              "requestKey":sha256((self.dispatch_id+":"+tool_call_id).encode()).hexdigest(),**datos}
        try:
            response=await self.crm._request("POST","/api/bot/comercial",json=body)
            payload=response.json()
        except Exception:
            return {"ok":False,"error":"crm_error"}
        if not 200<=response.status_code<300:
            return {"ok":False,"error":(payload.get("error") or {}).get("code","decision_no_confirmada")}
        if operacion=="programar":
            return {"ok":payload.get("resultadoNegocio") in {"seguimiento_programado","sin_cambios"},"data":payload}
        resultados={"aviso_resolucion":"seguimiento_registrado","aviso_aprobacion":"aviso_aprobacion_autorizado","posponer_propuesta":"propuesta_pospuesta",
                    "retomar_propuesta":"propuesta_retomada","seguimiento_gestion":"gestion_seguimiento_autorizado"}
        confirmado=resultados.get((vigente or {}).get("operacion","aviso_resolucion"))
        cotizacion="cotizacionId" in datos
        esperado={"ofrecer":"pregunta_preparada","revocar":"gestion_seguimiento_revocado" if general else "aviso_aprobacion_revocado" if cotizacion else "seguimiento_revocado",
                  "autorizar":"aviso_aprobacion_autorizado" if cotizacion else "seguimiento_registrado",
                  "responder":confirmado if args.get("decision")=="confirmar" else "decision_declina_gestion"}[operacion]
        if payload.get("resultadoNegocio")!=esperado or (
            operacion=="responder" and (payload.get("decisionId")!=args["decisionId"] or not payload.get("mensajePreguntaId"))
        ) or (operacion=="revocar" and not cotizacion and not general and payload.get("consultaId")!=args["consultaId"]):
            return {"ok":False,"error":"registro_no_confirmado"}
        if esperado=="seguimiento_registrado":
            objetivo=vigente.get("consultaId") if vigente else args.get("consultaId")
            if payload.get("consultaId")!=objetivo:
                return {"ok":False,"error":"registro_no_confirmado"}
            self._actualizar_aviso_consulta(objetivo, True)
            self.decision_recibo="Quedó guardado tu permiso para avisarte por aquí cuando haya respuesta."
        elif esperado=="gestion_seguimiento_autorizado":
            if payload.get("gestionId")!=args["decisionId"]:
                return {"ok":False,"error":"registro_no_confirmado"}
            programados = payload.get("cantidad", 0)
            if type(programados) is int and programados > 0:
                payload = {**payload, "programacion":{"estado":"programada", "seguimientos":programados}}
            self.permisos_seguimiento.append({"gestionId":payload["gestionId"],"proyecto":(vigente or {}).get("proyecto")})
            self.decision_recibo="Quedó guardado tu permiso para dar seguimiento a esta gestión por aquí."
        elif esperado=="gestion_seguimiento_revocado":
            if payload.get("gestionId")!=args.get("gestionId"):
                return {"ok":False,"error":"registro_no_confirmado"}
            self.permisos_seguimiento=[p for p in self.permisos_seguimiento if p.get("gestionId")!=payload["gestionId"]]
            self.decision_recibo="De acuerdo, detuvimos el seguimiento de esta gestión."
        elif esperado=="seguimiento_revocado":
            self._actualizar_aviso_consulta(payload["consultaId"], False)
            self.decision_recibo="De acuerdo, cancelé el permiso para ese aviso."
        elif esperado in {"aviso_aprobacion_autorizado","aviso_aprobacion_revocado"}:
            objetivo=vigente or datos
            if payload.get("cotizacionId")!=objetivo.get("cotizacionId") or payload.get("version")!=objetivo.get("version"):
                return {"ok":False,"error":"registro_no_confirmado"}
            if self.actual and (self.actual.get("cotizacionId"),self.actual.get("version"))==(
                payload["cotizacionId"],payload["version"],
            ):
                self.actual={**self.actual,"consentimiento":{"registrado":esperado=="aviso_aprobacion_autorizado"}}
            if esperado=="aviso_aprobacion_revocado":
                self.decision_recibo="Quedó retirado tu permiso para ese aviso de aprobación."
            elif payload.get("alcance")=="gestion":
                self.decision_recibo="Quedó guardado tu permiso para avisarte sobre la aprobación y dar seguimiento a esta propuesta por aquí."
            else:
                self.decision_recibo="Quedó guardado tu permiso para avisarte por aquí si se aprueba la cotización."
        elif esperado=="pregunta_preparada":
            if not payload.get("decisionId"):
                return {"ok":False,"error":"registro_no_confirmado"}
            self.pregunta_decision=args["pregunta"].strip()
        elif esperado in {"propuesta_pospuesta","propuesta_retomada"}:
            if not vigente or payload.get("cotizacionId")!=vigente.get("cotizacionId") or payload.get("version")!=vigente.get("version"):
                return {"ok":False,"error":"registro_no_confirmado"}
            self.continuidad_confirmada=payload
        return {"ok":True,"data":payload}

    def _origen_evidencia_decision(self, evidencia: str) -> str | None:
        if origen:=self._origen_literal(evidencia):
            return origen
        objetivo=" ".join(unicodedata.normalize("NFC",evidencia).casefold().split())
        if not objetivo:
            return None
        partes=[]
        for id,fragmento in self.fragmentos:
            partes.append(" ".join(unicodedata.normalize("NFC",fragmento).casefold().split()))
            if objetivo in " ".join(partes):
                return id
        return None

    async def execute(self, name: str, args: dict[str, Any], tool_call_id: str, *, origen_id: str | None = None) -> dict[str, Any]:
        if not self.enabled or name not in NAMES:
            return {"ok": False, "error": "no_disponible"}
        if name == "comercial_decision":
            return await self._ejecutar_decision(args,tool_call_id)
        if name == "comercial_consulta":
            operacion = args.get("operacion")
            destino = _ACCIONES_CONSULTA.get(operacion) if isinstance(operacion,str) else None
            if destino is None:
                return {"ok":False,"error":"argumentos_invalidos"}
            entrada = {k:v for k,v in args.items() if k!="operacion"}
            if operacion in {"retomar","historial"}:
                # El alcance original nunca se incluye en un recibo de estado.
                entrada.pop("consulta",None)
                entrada["detalle"] = operacion=="historial"
            return await self.execute(destino,entrada,tool_call_id)
        herramienta = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == name)
        if self.evidencia_aviso_resolucion:
            herramienta = self._con_evidencia_aviso(herramienta)
        if name == "comercial_catalogo" and self.comparar_alternativas:
            herramienta = self._catalogo_con_alternativas(herramienta)
        herramienta = self._con_evidencia_comercial(herramienta)
        definition = herramienta["function"]["parameters"]
        campos=set(definition["properties"])
        if name=="comercial_consulta_interna" and self.continuidad_consultas:
            campos.add("materiales")
        if set(args) - campos or not set(definition["required"]) <= set(args):
            return {"ok": False, "error": "argumentos_invalidos"}
        if name == "comercial_memoria" and len(self.fragmentos)>1 and origen_id is None:
            grupos: dict[str,list] = {}
            omitidos=0
            for dato in args["datos"]:
                cita=dato.get("evidencia") if isinstance(dato,dict) else None
                origen=self._origen_literal(cita) if isinstance(cita,str) else None
                if origen:
                    grupos.setdefault(origen,[]).append(dato)
                else:
                    omitidos+=1
            if not grupos:
                return {"ok":False,"error":"memoria_sin_evidencia"}
            respuestas = []
            for i,(origen,datos) in enumerate(grupos.items()):
                respuestas.append(await self.execute(name,{"datos":datos},f"{tool_call_id}:{i}",origen_id=origen))
            guardados=sum(r.get("data",{}).get("datos",0) for r in respuestas if r.get("ok"))
            if not guardados and not any(r.get("ok") for r in respuestas):
                return respuestas[0]
            return {"ok":True,"data":{
                "resultadoNegocio":"memoria_actualizada" if guardados else "sin_cambios", "datos":guardados,
                "omitidos":omitidos+sum(not r.get("ok",False) for r in respuestas)}}
        if name == "comercial_solicitar_aprobacion" and not {"cotizacionId", "version"}.intersection(args):
            recibo = self.preparacion_confirmada or {}
            if recibo.get("cotizacionId") and recibo.get("version"):
                args = {**args, "cotizacionId": recibo["cotizacionId"], "version": recibo["version"]}
        if name == "comercial_solicitar_aprobacion" and not {"cotizacionId", "version"} <= args.keys():
            return {"ok": False, "error": "referencia_cotizacion_necesaria"}
        if name == "comercial_consulta_seguimiento":
            recibo = self.consulta_interna or {}
            if recibo.get("consultaId") == args["consultaId"] and self._aviso_en_recibo(recibo):
                return {"ok": True, "data": {
                    "consultaId": recibo["consultaId"],
                    "resultadoNegocio": "seguimiento_registrado",
                    "reutilizado": True,
                }}
        if name == "comercial_consulta_seguimiento" and (
            not self.seguimiento_consultas or not any(c.get("id")==args["consultaId"] for c in self.consultas)
        ):
            return {"ok":False,"error":"consulta_no_encontrada"}
        if name == "comercial_consultar_interna":
            referencia,proyecto=args.get("consultaId"),args.get("proyecto")
            if (referencia is not None and not isinstance(referencia,str)) or (
                referencia is None and not isinstance(proyecto,str)
            ):
                return {"ok":False,"error":"argumentos_invalidos"}
            def palabras(texto: str) -> set[str]:
                normal = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
                return {"integracion" if p.startswith("integra") else p for p in re.findall(r"\b[a-z0-9]+\b", normal)}

            candidatas = self.consultas
            if referencia is not None:
                resultados=[c for c in candidatas if c.get("id")==referencia]
            else:
                dato = palabras(proyecto)
                if not dato:
                    return {"ok":False,"error":"argumentos_invalidos"}
                resultados = [c for c in candidatas if dato <= palabras(str(c.get("proyecto","")))]
                if not resultados:
                    tema = {p for p in dato if len(p)>=4} - {"para","sobre","este","esta","consulta","proyecto"}
                    resultados = [c for c in candidatas if len(tema & set(c.get("objeto") or [])) >= 2]
                    if not resultados:
                        resultados = [c for c in candidatas if len(tema & palabras(str(c.get("proyecto","")))) >= 2]
            tipo_solicitado = args.get("tipo")
            if referencia is None and tipo_solicitado:
                del_tipo = [c for c in resultados if c.get("tipo")==tipo_solicitado]
                if del_tipo:
                    resultados = del_tipo
            if len(resultados) != 1:
                opciones = [{"proyecto":c.get("proyecto"),"tipo":c.get("tipo"),"estado":c.get("estado")} for c in resultados[:5]]
                return {"ok":False,"error":"seleccionar_consulta" if opciones else "consulta_no_encontrada","opciones":opciones}
            consulta = resultados[0]
            respuesta = consulta.get("respuesta")
            detalle = args.get("detalle") is True
            datos = self._estado_consulta(consulta)
            if tipo_solicitado and consulta.get("tipo")!=tipo_solicitado:
                datos["tipoSolicitadoSinCoincidencia"] = tipo_solicitado
            if detalle and isinstance(consulta.get("consulta"),str):
                datos["consulta"]=consulta["consulta"]
            if consulta.get("seguimientoSolicitado") is True:
                datos["seguimientoSolicitado"] = True
                if isinstance(consulta.get("seguimientoVigente"),bool):
                    datos["seguimientoVigente"] = consulta["seguimientoVigente"]
            if consulta.get("id"):
                datos["consultaId"] = consulta["id"]
            if respuesta and consulta.get("estado") in {"resuelta","requiere_informacion"}:
                datos["textoParaCliente"] = f"Sobre «{consulta['proyecto']}»: {respuesta}"
            if detalle and respuesta and consulta.get("estado") in {"comunicada","en_revision"}:
                datos["respuestaAnterior"] = respuesta
            if detalle and consulta.get("ampliaciones"):
                datos["ampliaciones"]=consulta["ampliaciones"]
            return {"ok":True,"data":datos,"resultadoNegocio":"consulta_recuperada"}
        if name == "comercial_memoria" and not self.ecp_disponible:
            return {"ok":False,"error":"memoria_no_disponible"}
        if name == "comercial_continuidad_propuesta" and not self.continuidad_propuestas:
            return {"ok":False,"error":"no_disponible"}
        if name == "comercial_buscar_cotizaciones":
            if self.cotizaciones is None:
                resultado = await self.execute("comercial_catalogo", {}, "contexto_busqueda")
                if not resultado.get("ok"):
                    return resultado
            try:
                cotizaciones = self.cotizaciones or []
                consulta = args.get("texto")
                if self.proyecto_mencionado and isinstance(consulta,str) and consulta.casefold()==self.proyecto_mencionado.casefold() and not args.get("folio"):
                    cotizaciones = [q for q in cotizaciones if str(q.get("proyecto") or "").casefold()==self.proyecto_mencionado.casefold()]
                self.busqueda = buscar_cotizaciones(cotizaciones, args, self.zona)
                self.cotizacion_consultada = None
                return {"ok": True, "data": presentacion_mxn(self.busqueda)}
            except (ValueError, TypeError, AttributeError):
                return {"ok": False, "error": "filtros_cotizacion_invalidos"}
        if name == "comercial_consultar_aprobacion" and self.proyecto_mencionado and not self.busqueda:
            actual = next((q for q in self.cotizaciones or [] if q.get("id")==args.get("cotizacionId")), None)
            if actual and str(actual.get("proyecto") or "").casefold()!=self.proyecto_mencionado.casefold():
                return {"ok":False,"error":"referencia_cotizacion_distinta",
                        "detalle":"La cotización no coincide con el proyecto mencionado. Para recuperar otro proyecto, busca su referencia."}
        referencia = (args.get("cotizacionId"), args.get("version"))
        referencia_contextual = (
            (self.evidencia_comercial_contextual or self.aceptacion_con_evidencia) and name == "comercial_aceptar" and isinstance(args.get("evidencia"), str)
        ) or (
            name == "comercial_contratar" and referencia in self.aceptaciones_del_turno
        )
        if not referencia_contextual and self.busqueda is not None and name not in {"comercial_catalogo", "comercial_consulta_interna", "comercial_consulta_seguimiento", "comercial_consultar_interna", "comercial_memoria"} and not (name == "comercial_preparar" and args.get("nuevaNegociacion")):
            if self.busqueda["coincidencias"] != 1:
                return {"ok": False, "error": "seleccionar_negociacion"}
            seleccion = self.busqueda["cotizaciones"][0]
            if args.get("cotizacionId") != seleccion["cotizacionId"] or (
                name != "comercial_consultar_aprobacion" and "version" in args and args["version"] != seleccion["version"]
            ):
                return {"ok": False, "error": "referencia_cotizacion_distinta"}
            if name == "comercial_preparar" and (args.get("nuevaNegociacion") or not args.get("actualizarAlcance") or "version" not in args):
                return {"ok": False, "error": "referencia_cotizacion_distinta"}
        if self.version_historica_consultada and name not in {
            "comercial_catalogo", "comercial_consultar_aprobacion",
            "comercial_memoria", "comercial_consulta_interna", "comercial_consultar_interna",
            "comercial_consulta_seguimiento",
        }:
            return {"ok": False, "error": "version_historica_solo_consulta"}
        if not referencia_contextual and self.busqueda is None and len(self.cotizaciones or []) > 1 and (
            name in {"comercial_aceptar", "comercial_contratar", "comercial_enlace_cobro"}
            or (name == "comercial_preparar" and args.get("actualizarAlcance"))
        ):
            self.referencia_por_aclarar = True
            return {"ok": False, "error": "seleccionar_negociacion"}
        if name == "comercial_preparar" and len(self.cotizaciones or []) > 1 and not (args.get("nuevaNegociacion") or args.get("cotizacionId")):
            return {"ok": False, "error": "seleccionar_negociacion"}
        if name == "comercial_catalogo" and "alternativas" in args:
            if set(args)!={"alternativas"} or not self.dispatch_id or not tool_call_id:
                return {"ok":False,"error":"argumentos_invalidos"}
            try:
                respuesta = await self.crm._request("POST","/api/bot/comercial",json={
                    "action":"comparar_alternativas","conversationId":self.conversation_id,
                    "requestKey":sha256((self.dispatch_id+":"+tool_call_id).encode()).hexdigest(),
                    "alternativas":args["alternativas"],
                })
                datos=respuesta.json() if respuesta.status_code == 200 else {}
            except Exception:
                return {"ok":False,"error":"alternativas_no_verificadas"}
            if datos.get("resultadoNegocio")!="alternativas_evaluadas":
                return {"ok":False,"error":"alternativas_no_verificadas"}
            for opcion in datos.get("alternativas",[]):
                self.importes_confirmados.update(opcion[k] for k in ("unico","mensual") if type(opcion.get(k)) is int)
            return {"ok":True,"data":presentacion_mxn(datos)}
        if name == "comercial_catalogo" and self.catalogo_actual is not None and tool_call_id not in {"contexto", "contexto_busqueda"}:
            return {"ok": True, "data": self.catalogo_para_modelo(args)}
        if name in {'comercial_preparar','comercial_solicitar_aprobacion','comercial_consulta_interna'}:
            if name == "comercial_solicitar_aprobacion" and self.error_operacion and self.operacion == "preparar":
                return {"ok": False, "error": "registro_no_confirmado"}
            self.operacion=name.removeprefix('comercial_')
            self.error_operacion=True
        if name == 'comercial_solicitar_aprobacion' and args.get('avisar') is True:
            if self.aviso_aprobacion_contextual:
                self.error_operacion=False
                return {"ok":False,"error":"usar_decision_contextual"}
            referencia = (args['cotizacionId'], args['version'])
            if not self.cobros_generales and self.referencia_aviso and referencia != self.referencia_aviso:
                cotizacion_id, version = self.referencia_aviso
                registrar_llm('comercial_aviso_referencia_distinta', herramienta=name,
                              cotizacion_id=cotizacion_id, version=version,
                              origen_hash=sha256((self.conversation_id + ':' + self.inbound_message_id).encode()).hexdigest(),
                              enviado_a_vocero=False)
                return {'ok': False, 'error': 'referencia_aviso_distinta',
                        'referenciaVigente': {'cotizacionId': cotizacion_id, 'version': version},
                        'instruccion': 'Usa esta referencia solo si el mensaje actual autoriza un aviso para la propuesta vigente. Si hay duda, aclara el alcance sin crear una propuesta.'}
        try:
            if ((self.clip_disponible or self.cobros_generales) and name in {"comercial_enlace_cobro", "comercial_consultar_cobro"}) or (
                name == "comercial_consultar_cobro" and args["cotizacionId"] in self.pedidos_spei
            ):
                return await self._cobro_clip(name, args["cotizacionId"], tool_call_id)
            if name in {"comercial_aceptar", "comercial_contratar"}:
                self.intento_cierre = True
                self.pedido = None
            if name == "comercial_contratar" and (args["cotizacionId"], args["version"]) not in self.aceptaciones:
                return {"ok": False, "error": "falta_aceptacion_confirmada"}
            if name in {"comercial_catalogo", "comercial_consultar_aprobacion", "comercial_consultar_cobro", "comercial_enlace_cobro"}:
                params = {"conversationId": self.conversation_id}
                if args.get("cotizacionId"):
                    params["cotizacionId"] = args["cotizacionId"]
                if name == "comercial_consultar_aprobacion" and "version" in args:
                    vigente = next((q["version"] for q in (self.cotizaciones or []) if q.get("id") == args["cotizacionId"]), None)
                    if vigente != args["version"]:
                        params["version"] = args["version"]
                if args.get('cotizacionId') and self.actual and args['cotizacionId']!=self.actual['cotizacionId']:
                    self.actual=None
                response = await self.crm._request("GET", "/api/bot/comercial", params=params)
            else:
                if not tool_call_id or not self.dispatch_id:
                    return {"ok": False, "error": "falta_identidad_operacion"}
                key = sha256((self.dispatch_id + ":" + tool_call_id).encode()).hexdigest()
                action = name.removeprefix("comercial_")
                body = {"action": action, "conversationId": self.conversation_id, "requestKey": key}
                if action == "preparar":
                    if not self.modalidades_comerciales and any(isinstance(linea, dict) and linea.get("modalidad") for linea in args["conceptos"]):
                        return {"ok": False, "error": "modalidad_no_disponible"}
                    body["propuesta"] = {k:v for k,v in args.items() if k not in {'cotizacionId','nuevaNegociacion','actualizarAlcance','version','proyecto','consultaId','evidencia'}}
                    body['mensajeOrigenId']=self.inbound_message_id
                    if "evidencia" in args:
                        evidencia = args["evidencia"]
                        origen = self._origen_evidencia_decision(evidencia) if isinstance(evidencia,str) else None
                        if not origen:
                            return {"ok":False,"error":"decision_sin_evidencia"}
                        body.update(mensajeOrigenId=origen,dispatchId=self.dispatch_id,evidencia=evidencia)
                    body.update({k:args[k] for k in ('cotizacionId','nuevaNegociacion','actualizarAlcance','version','proyecto','consultaId') if k in args})
                elif action in {"consulta_interna", "consulta_seguimiento"}:
                    evidencia=args.get("avisoResolucion")
                    cita=args.get("asuntoConsulta")
                    # La autorización y el asunto deben compartir la evidencia que
                    # comprueba Vocero. Fragmentos distintos no amplían ese permiso.
                    origen = self._origen_literal(evidencia.get("autorizacion","")) if isinstance(evidencia,dict) else (
                        self._origen_literal(cita) if isinstance(cita,str) else None
                    )
                    body.update(args, mensajeOrigenId=origen or self.inbound_message_id)
                    if adjuntos:=args.get("materiales"):
                        if not isinstance(adjuntos,list) or not all(isinstance(i,str) and i in self.materiales for i in adjuntos) or not args.get("consultaId"):
                            return {"ok":False,"error":"material_consulta_no_acreditado"}
                        if origen is None:
                            body["mensajeOrigenId"]=next((id for id,txt in reversed(self.fragmentos) if txt.strip()),self.inbound_message_id)
                        body["dispatchId"]=self.dispatch_id
                    if not self.evidencia_aviso_resolucion:
                        body.pop("avisoResolucion", None)
                    if action=="consulta_interna" and self.decisiones_contextuales:
                        body.pop("avisoResolucion",None)
                        body["alcanceContextual"]=True
                elif action == "memoria":
                    datos = {}
                    ambiguos = set()
                    for dato in args["datos"]:
                        valor = dato.get("valor")
                        if valor is None and dato.get("clase") == "hecho_cliente":
                            valor = dato.get("evidencia")
                        if not isinstance(valor, str) or not 2 <= len(valor.strip().encode("utf-16-le")) // 2 <= 160:
                            continue
                        proyecto = unicodedata.normalize("NFC", " ".join((dato.get("proyecto") or "").split())).lower()
                        clave_dato = (proyecto, dato.get("campo"), dato.get("clase"))
                        anterior=datos.get(clave_dato)
                        if anterior:
                            # Unimos hechos compatibles solo mediante su intervalo literal.
                            # Presupuesto y demás campos excluyentes siguen rechazando dos valores.
                            if dato.get("clase")=="hecho_cliente" and dato.get("campo") in {
                                "problema","necesidad","canales","caracteristicas","recursos",
                            }:
                                origen=dict(self.fragmentos).get(origen_id or "",self.inbound_text or "")
                                citas=[anterior.get("evidencia"),dato.get("evidencia")]
                                tramos=[re.search(re.escape(cita),origen,re.I) for cita in citas if isinstance(cita,str) and cita]
                                if len(tramos)==2 and all(tramos):
                                    unidos=origen[min(t.start() for t in tramos):max(t.end() for t in tramos)]
                                    if len(unidos.encode("utf-16-le"))//2<=160:
                                        datos[clave_dato]={**dato,"evidencia":unidos,"valor":unidos}
                                        continue
                            ambiguos.add(clave_dato)
                        datos[clave_dato] = {**dato, "valor": valor}
                    datos = [dato for clave_dato, dato in datos.items() if clave_dato not in ambiguos]
                    if not datos:
                        return {"ok": False, "error": "memoria_sin_datos_validos"}
                    body.update(datos=datos,mensajeOrigenId=origen_id or self.inbound_message_id)
                else:
                    body.update({k:v for k,v in args.items() if k != "avisar"})
                    if action == "solicitar_aprobacion" and args.get("avisar") is True:
                        body["mensajeAvisoId"] = self.inbound_message_id
                if action == "aceptar":
                    body["mensajeId"] = self.inbound_message_id
                    if "evidencia" in args:
                        evidencia = args["evidencia"]
                        origen = self._origen_evidencia_decision(evidencia) if isinstance(evidencia,str) else None
                        if not origen:
                            return {"ok":False,"error":"decision_sin_evidencia"}
                        body.update(mensajeId=origen,dispatchId=self.dispatch_id)
                    elif self.cobros_generales:
                        body["dispatchId"] = self.dispatch_id
                if action == "continuidad_propuesta":
                    origen = self._origen_literal(args["evidencia"]) if isinstance(args["evidencia"],str) else None
                    if not origen:
                        return {"ok":False,"error":"decision_sin_evidencia"}
                    body["mensajeOrigenId"] = origen
                if action == "preparar":
                    clave = json.dumps({k: v for k, v in body.items() if k != "requestKey"}, sort_keys=True)
                    if clave in self.preparaciones_rechazadas:
                        return {"ok": False, "error": self.preparaciones_rechazadas[clave],
                                "instruccion": "La misma preparación ya fue rechazada. Corrige los datos o explica que no quedó registrada."}
                    body["requestKey"] = self.claves_preparacion.setdefault(clave, key)
                clave_operacion = json.dumps({k:v for k,v in body.items() if k != "requestKey"}, sort_keys=True)
                if clave_operacion in self.operaciones_confirmadas:
                    anterior = self.operaciones_confirmadas[clave_operacion]
                    if name in {"comercial_preparar", "comercial_solicitar_aprobacion", "comercial_consulta_interna"}:
                        self.error_operacion = not anterior["ok"]
                    return anterior
                response = await self.crm._request("POST", "/api/bot/comercial", json=body)
            payload = presentacion_mxn(response.json())
            codigo = (payload.get('error') or {}).get('code') if isinstance(payload.get('error'), dict) else None
            conocidos = {'consentimiento_no_acreditado', 'consentimiento_de_otra_negociacion',
                         'version_desactualizada', 'mensaje_origen_invalido', 'mensaje_origen_reutilizado',
                         'nueva_intencion_no_acreditada', 'seleccionar_negociacion',
                         'evidencia_aceptacion_invalida', 'intencion_aceptacion_no_acreditada', 'cotizacion_no_solicitada'}
            if name == "comercial_preparar" and response.status_code == 422:
                self.preparaciones_rechazadas[clave] = codigo or "crm_error"
                conocidos.update({"invalid_body", "falta_mensaje_origen", "falta_solicitud_comercial",
                                  "mensaje_anterior_a_version", "cambio_alcance_no_acreditado",
                                  "producto_no_disponible", "extra_incompatible", "alcance_o_periodo_no_acreditado",
                                  "prestacion_ya_incluida"})
            referencia = payload.get('cotizacionId') or args.get('cotizacionId')
            version = payload.get('version', args.get('version'))
            permiso = payload.get('consentimiento')
            permiso_confirmado = None
            if name == 'comercial_solicitar_aprobacion':
                permiso_confirmado = (200 <= response.status_code < 300 and isinstance(permiso, dict)
                    and permiso.get('registrado') is True and payload.get('diagnosticoInc01') is not True
                    and payload.get('cotizacionId') == args.get('cotizacionId')
                    and payload.get('version') == args.get('version'))
            traza_crm = response.headers.get("X-Comercial-Trace-Id", "")
            registrar_llm('comercial_resultado', herramienta=name, http=response.status_code,
                          codigo=codigo if codigo in conocidos else None,
                          traza_crm=traza_crm if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", traza_crm) else None,
                          cotizacion_id=referencia if isinstance(referencia, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', referencia) else None,
                          version=version if type(version) is int else None,
                          permiso_solicitado=args.get('avisar') is True if name == 'comercial_solicitar_aprobacion' else None,
                          permiso_confirmado=permiso_confirmado,
                          origen_hash=sha256((self.conversation_id + ':' + (self.inbound_message_id or '')).encode()).hexdigest(),
                          turno_hash=sha256((self.dispatch_id or '').encode()).hexdigest())
            def importes(v):
                if isinstance(v,list):
                    for x in v:importes(x)
                elif isinstance(v,dict):
                    for k,x in v.items():
                        if k in {'unico','mensual','subtotalUnico','subtotalMensual','conocidoDespuesDescuento','descuento','importeUnico','importeMensual','ajusteUnico','ajusteMensual'} and isinstance(x,int) and not isinstance(x,bool):
                            self.importes_confirmados.add(x)
                            if k=='descuento':self.importes_confirmados.add(-x)
                        else:importes(x)
            if 200 <= response.status_code < 300:
                # El historial no autoriza precios para otra intención.
                importes(payload.get("productos", []) if name == "comercial_catalogo" else payload)
            if not 200 <= response.status_code < 300:
                if self.cobros_generales and codigo in {'seleccionar_negociacion', 'intencion_aceptacion_no_acreditada', 'version_desactualizada'}:
                    self.referencia_por_aclarar = True
                resultado = {"ok": False, "error": codigo or "crm_error"}
                if response.status_code == 422 and name in {"comercial_preparar", "comercial_solicitar_aprobacion", "comercial_consulta_interna"}:
                    self.operaciones_confirmadas[clave_operacion] = resultado
                return resultado
            if name == "comercial_consulta_seguimiento":
                if payload.get("consultaId") != args["consultaId"] or payload.get("resultadoNegocio") != "seguimiento_registrado":
                    return {"ok":False,"error":"registro_no_confirmado"}
                self._actualizar_aviso_consulta(payload["consultaId"], True)
                return {"ok":True,"data":payload}
            if name == "comercial_memoria" and payload.get("resultadoNegocio") == "memoria_actualizada":
                # La fuente es el lote persistido. Un éxito parcial no identifica qué evidencias se aceptaron.
                if payload.get("datos") == len(body["datos"]) and not payload.get("descartados"):
                    montos = [
                        d for d in body["datos"]
                        if d["campo"] == "presupuesto" and d["clase"] == "hecho_cliente"
                    ]
                    if len(montos) == 1 and (not self.proyecto_mencionado or
                            (montos[0].get("proyecto") or "").casefold() == self.proyecto_mencionado.casefold()):
                        self.presupuestos_cliente = self._importes_presupuesto(montos[0]["valor"])
            if name == "comercial_consulta_interna":
                if (not payload.get("consultaId") or payload.get("proyecto") != args["proyecto"].strip()
                        or (args.get("consultaId") and args["consultaId"] != payload["consultaId"])
                        or payload.get("resultadoNegocio") not in {"consulta_registrada", "consulta_ampliada", "sin_cambios"}):
                    return {"ok": False, "error": "registro_no_confirmado"}
                self.consulta_interna = payload
                self.error_operacion = False
                consulta = next((c for c in self.consultas if c.get("id")==payload["consultaId"]), None)
                if consulta is None:
                    consulta={"id":payload["consultaId"],"proyecto":args["proyecto"],"tipo":args["tipo"]}
                    self.consultas.append(consulta)
                consulta["estado"] = payload["estado"]
                if payload.get("seguimientoSolicitado") is True:
                    consulta["seguimientoSolicitado"] = True
                    consulta["seguimientoVigente"] = True
                resultado = {"ok": True, "data": payload}
                self.operaciones_confirmadas[clave_operacion] = resultado
                return resultado
            if name == "comercial_continuidad_propuesta":
                operacion = args["operacion"]
                esperado = "propuesta_pospuesta" if operacion == "posponer" else "propuesta_retomada"
                if (payload.get("cotizacionId") != args["cotizacionId"] or payload.get("version") != args["version"]
                    or payload.get("resultadoNegocio") not in {esperado,"sin_cambios"}):
                    return {"ok":False,"error":"registro_no_confirmado"}
                if payload["resultadoNegocio"] == esperado:
                    self.continuidad_confirmada = payload
                for q in self.cotizaciones or []:
                    if q.get("id") == payload["cotizacionId"]:
                        q["estado"] = payload["estado"]
                self.actual = {**(self.actual or {}), **payload} if self.actual and self.actual.get("cotizacionId")==args["cotizacionId"] else None
                return {"ok":True,"data":payload}
            if name == "comercial_preparar":
                revision = args.get("actualizarAlcance") is True
                esperado = "revision_creada" if revision else "cotizacion_creada"
                confirmada = self.preparacion_confirmada or {}
                if (payload.get("resultadoNegocio") == "sin_cambios" and confirmada.get("cotizacionId")
                        and payload.get("cotizacionId") == confirmada.get("cotizacionId")
                        and payload.get("version") == confirmada.get("version")):
                    self.error_operacion = False
                    return {"ok": True, "data": payload}
                if (payload.get("resultadoNegocio") != esperado or
                    (revision and (payload.get("cotizacionId") != args.get("cotizacionId") or
                                   payload.get("version") != (args.get("version") or 0) + 1)) or
                    (not revision and payload.get("version") != 1)):
                    return {"ok": False, "error": "registro_no_confirmado", "resultadoNegocio": payload.get("resultadoNegocio")}
            if name in {'comercial_preparar','comercial_solicitar_aprobacion'}:
                if not payload.get('cotizacionId') or not isinstance(payload.get('version'),int) or not payload.get('estado') or not isinstance(payload.get('consentimiento'),dict):
                    return {'ok':False,'error':'registro_no_confirmado'}
                if name=='comercial_solicitar_aprobacion' and payload.get('diagnosticoInc01') is True and args.get('avisar') is True and payload['cotizacionId']==args['cotizacionId'] and payload['version']==args['version']:
                    self.aviso_diagnostico=True
                    return {'ok':False,'error':'registro_exclusivamente_diagnostico'}
                if name=='comercial_solicitar_aprobacion' and (payload['cotizacionId']!=args['cotizacionId'] or payload['version']!=args['version'] or (args.get('avisar') is True and payload['consentimiento'].get('registrado') is not True)):
                    return {'ok':False,'error':'consentimiento_no_confirmado'}
                self.actual=payload
                if name == 'comercial_solicitar_aprobacion' and permiso_confirmado:
                    self.aviso_diagnostico=False
                if name == 'comercial_preparar':
                    self.preparacion_confirmada = payload
                    self.referencia_aviso = (payload['cotizacionId'], payload['version'])
                    cotizacion_id = payload['cotizacionId']
                    if isinstance(cotizacion_id, str) and re.fullmatch(
                        r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', cotizacion_id, re.I
                    ):
                        folio = payload.get('folio')
                        if not isinstance(folio, str) or len(folio) not in {6, 8} or not cotizacion_id.lower().startswith(folio):
                            folio = cotizacion_id[:8].lower()
                        self.cotizacion_preparada = (folio, payload['version'])
                self.error_operacion=False
            if name in {'comercial_catalogo','comercial_consultar_aprobacion'}:
                if name == "comercial_consultar_aprobacion" and (historica := payload.get("versionHistorica")):
                    self.actual = None
                    self.version_historica_consultada = True
                    self.cotizacion_consultada = (historica["folio"], historica["version"])
                    return {"ok": True, "data": payload}
                if name == "comercial_catalogo":
                    self.cotizaciones = payload.get("cotizaciones") or []
                    self.catalogo_actual = payload.get("productos") or []
                    self.ecp_disponible = isinstance(payload.get("ecp"),dict)
                    self.consultas = payload.get("consultas") or []
                    self.seguimiento_consultas = payload.get("seguimientoConsultas") is True
                    self.evidencia_aviso_resolucion = payload.get("evidenciaAvisoResolucion") is True
                    self.comparar_alternativas = payload.get("compararAlternativas") is True
                    self.continuidad_propuestas = payload.get("continuidadPropuestas") is True
                    self.continuidad_consultas = payload.get("continuidadConsultas") is True
                    self.decisiones_contextuales = payload.get("decisionesContextuales") is True
                    self.aviso_aprobacion_contextual = payload.get("avisoAprobacionContextual") is True
                    self.seguimiento_gestion = payload.get("seguimientoGestion") is True
                    self.seguimiento_gestion_contextual = payload.get("seguimientoGestionContextual") is True
                    self.evidencia_comercial_contextual = payload.get("evidenciaComercialContextual") is True
                    self.permisos_seguimiento = [p for p in (payload.get("permisosSeguimiento") or []) if isinstance(p,dict)]
                    self.decisiones = payload.get("decisiones") or []
                    self.modalidades_comerciales = payload.get("modalidadesComerciales") is True
                self.clip_disponible = payload.get('clipDisponible') is True
                self.aceptacion_con_evidencia = payload.get("aceptacionConEvidencia") is True
                self.cobros_generales = payload.get('cobrosGenerales') is True
                self.pedidos_spei.update(p['cotizacion_id'] for p in payload.get('pedidos', [])
                                         if (p.get('opcionesPago') or {}).get('actual') == 'spei' and p.get('cotizacion_id'))
                target=args.get('cotizacionId') or payload.get('negociacionActiva')
                actual=next((q for q in payload.get('cotizaciones',[]) if q.get('id')==target),None)
                if actual:
                    self.actual={k:actual.get(k) for k in ('version','estado','consentimiento','preguntaAvisoActual','snapshot','aviso','folio','proyecto')}
                    self.actual['cotizacionId']=actual['id']
                    if name == "comercial_consultar_aprobacion" and actual.get("folio") and isinstance(actual.get("version"), int):
                        self.cotizacion_consultada = (actual["folio"], actual["version"])
            if name == "comercial_aceptar":
                if (payload.get("estado") != "aceptada" or payload.get("cotizacionId") != args["cotizacionId"] or payload.get("version") != args["version"]):
                    return {"ok": False, "error": "aceptacion_no_confirmada"}
                ref = (args["cotizacionId"], args["version"])
                self.aceptaciones.add(ref)
                self.aceptaciones_del_turno.add(ref)
                self.referencia_por_aclarar = False
            if name in {"comercial_catalogo", "comercial_consultar_aprobacion"}:
                for q in payload.get("cotizaciones", []):
                    if q.get("estado") == "aceptada" and q.get("accepted_message_id") and q.get("version") == q.get("aprobada_version"):
                        self.aceptaciones.add((q["id"], q["version"]))
            if name in {"comercial_consultar_aprobacion", "comercial_consultar_cobro", "comercial_enlace_cobro"}:
                for pedido in payload.get("pedidos", []):
                    if (pedido.get("cotizacion_id") == args.get("cotizacionId") and isinstance(pedido.get("id"), str) and pedido["id"].strip()
                            and pedido.get("estado") in {"pendiente", "en_verificacion", "pagado", "cancelado"}):
                        self.pedido = pedido
            if name == "comercial_contratar":
                pedido = payload.get("pedido") or {}
                if (not isinstance(pedido.get("id"), str) or not pedido["id"].strip() or pedido.get("cotizacion_id") != args["cotizacionId"] or pedido.get("version") != args["version"] or pedido.get("estado") != "pendiente"):
                    return {"ok": False, "error": "pedido_no_confirmado"}
                self.pedido = pedido
                opciones = payload.get('opcionesPago')
                if isinstance(opciones, dict):
                    if (args['cotizacionId'], args['version']) in self.aceptaciones_del_turno:
                        try:
                            payload['cobro'] = await self._cobro_clip(name, args['cotizacionId'], tool_call_id, automatico=True)
                        except Exception:
                            payload['cobro'] = {'ok': False}
                    if payload.get('cobro', {}).get('envio') in {'pendiente', 'procesando', 'completado'}:
                        self.oferta_externa = True
                    else:
                        self.respuesta_metodos = 'Tu contratación con ModoNext quedó registrada. Todavía no tengo confirmación de las instrucciones de pago.'
                elif payload.get("clipAutomatico") is True and (args["cotizacionId"], args["version"]) in self.aceptaciones_del_turno:
                    self.clip_disponible = True
                    try:
                        payload["clip"] = await self._cobro_clip(
                            name, args["cotizacionId"], tool_call_id, automatico=True,
                        )
                    except Exception:
                        payload["clip"] = {"ok": False, "error": "cobro_no_verificado"}
            if name == "comercial_enlace_cobro":
                pedidos = payload.get("pedidos", [])
                pedido = pedidos[0] if pedidos else {}
                return {"ok": True, "enlace": pedido.get("enlace") if pedido.get("estado") not in {"cancelado", "pagado"} else None, "estado": pedido.get("estado", "sin_contratacion")}
            if name == "comercial_catalogo" and tool_call_id not in {"contexto", "contexto_busqueda"}:
                return {"ok": True, "data": self.catalogo_para_modelo(args)}
            if name == "comercial_consultar_aprobacion":
                payload = {k:v for k,v in payload.items() if k in {"cotizaciones", "pedidos", "versionHistorica", "resultadoNegocio"}}
            resultado = {"ok": True, "data": payload}
            if name in {"comercial_preparar", "comercial_solicitar_aprobacion"}:
                self.operaciones_confirmadas[clave_operacion] = resultado
            return resultado
        except Exception:
            # No propagar URL con token, evidencia ni detalles de transporte al modelo.
            return {"ok": False, "error": "crm_no_disponible"}

    def catalogo_para_modelo(self, args: dict) -> dict:
        def palabras(texto: str) -> set[str]:
            normal = unicodedata.normalize("NFKD", texto)
            return set(re.findall(r"[a-z0-9]+", normal.encode("ascii", "ignore").decode().lower()))

        productos = self.catalogo_actual or []
        if ids := args.get("ids"):
            productos = [p for p in productos if p.get("id") in ids][:8]
        elif texto := args.get("texto"):
            buscar = palabras(texto) - {"moto","01","catalogo","para","con","las","los","una","que","por","del"}
            def relevancia(producto: dict) -> int:
                campos = [producto.get(k) or "" for k in ("id", "nombre", "tipo", "familia", "descripcion")]
                campos.extend(producto.get("caracteristicas") or [])
                coincidencias = buscar & palabras(" ".join(campos))
                return len(coincidencias) if len(coincidencias) >= min(2,len(buscar)) else 0
            if buscar:
                ranking = sorted(((relevancia(p), p) for p in productos), key=lambda par: -par[0])
                productos = [p for puntuacion,p in ranking if puntuacion][:5]
            else:
                productos = [{k:v for k,v in p.items() if k in {"id", "nombre", "tipo", "precioEstado"}} for p in productos]
        else:
            productos = [{k:v for k,v in p.items() if k in {"id", "nombre", "tipo", "precioEstado"}} for p in productos]
        return {"productos": productos, "modalidadesComerciales": self.modalidades_comerciales}

    def recibos_consultas(self) -> list[dict]:
        por_consulta = {}
        for operacion in self.operaciones_confirmadas.values():
            recibo = operacion.get("data") or {}
            if recibo.get("consultaId") and recibo.get("resultadoNegocio") in {"consulta_registrada", "consulta_ampliada"}:
                resumen = por_consulta.setdefault(recibo["consultaId"], {
                    "proyecto": recibo["proyecto"], "resultado": recibo["resultadoNegocio"],
                })
                if self._aviso_en_recibo(recibo):
                    resumen["seguimientoSolicitado"] = True
        return list(por_consulta.values())

    def respaldo_consulta(self) -> str | None:
        recibos = self.recibos_consultas()
        if len(recibos) > 1:
            lineas=[]
            for recibo in recibos:
                accion = "Registré la consulta" if recibo["resultado"] == "consulta_registrada" else "Amplié la consulta"
                aviso = " También quedó registrado tu permiso de aviso por WhatsApp." if recibo.get("seguimientoSolicitado") else ""
                lineas.append(f'{accion} de {recibo["proyecto"]}.' + aviso)
            return "\n".join(lineas)
        if self.seguimiento_confirmado and not self.decision_recibo:
            return "Registré tu solicitud de seguimiento sobre esa consulta."
        if self.consulta_interna and self.consulta_interna.get("resultadoNegocio") == "consulta_ampliada":
            permiso = " También quedó registrado tu permiso de aviso por WhatsApp." if self._aviso_en_recibo(self.consulta_interna) else ""
            return "Añadí los detalles a la consulta que ya está en revisión." + permiso
        if self.consulta_interna and self.consulta_interna.get("resultadoNegocio") == "consulta_registrada":
            if self._aviso_en_recibo(self.consulta_interna):
                return "Registré la consulta para revisión interna y tu permiso para comunicar la resolución por WhatsApp."
            return "Tu consulta quedó registrada para revisión interna. Podemos retomar el tema por aquí."
        if self.consulta_interna and self._aviso_en_recibo(self.consulta_interna):
            return "Recuperé tu consulta y registré tu permiso para comunicar la resolución por WhatsApp."
        if self.consulta_interna and self.consulta_interna.get("resultadoNegocio") == "sin_cambios":
            estados = {"pendiente": "está pendiente", "en_revision": "sigue en revisión",
                       "requiere_informacion": "requiere más información", "resuelta": "ya tiene respuesta"}
            estado = estados.get(self.consulta_interna.get("estado"))
            if estado:
                return f"Tu consulta sobre {self.consulta_interna['proyecto']} {estado}."
        return None

    def respaldo_cuota(self) -> str | None:
        consulta = self.respaldo_consulta()
        if self.decision_recibo:
            return " ".join(p for p in (consulta,self.decision_recibo) if p)
        if continuidad := self.continuidad_confirmada:
            mensaje = ("Dejamos tu propuesta en pausa y conservamos su historial." if continuidad["estado"] == "pospuesta"
                       else "Retomamos tu propuesta. Vamos a revisar sus condiciones antes de continuar.")
            return " ".join(p for p in (consulta,mensaje) if p)
        if consulta:
            return consulta
        if self.aceptaciones_del_turno:
            if self.pedido and self.pedido.get("estado") == "pendiente":
                return "Tu contratación quedó registrada. El pago sigue pendiente."
            return "Tu aceptación quedó registrada. La contratación aún no está confirmada."
        if self.cotizacion_preparada and self.preparacion_confirmada:
            folio, version = self.cotizacion_preparada
            estado = "está aprobada" if self.preparacion_confirmada.get("estado") == "aprobada" else "queda pendiente de revisión"
            aviso = " El permiso para enviarte un aviso quedó sin confirmar." if self.error_operacion and self.operacion == "solicitar_aprobacion" else ""
            return f"Tu propuesta {folio} v{version} quedó registrada y {estado}.{aviso}"
        if self.error_operacion and self.operacion == "solicitar_aprobacion":
            return "El permiso para enviarte un aviso quedó sin confirmar. Podemos retomar la revisión de tu solicitud por aquí."
        if self.error_operacion:
            return "No pude confirmar el registro de esta solicitud. Podemos retomarla por aquí."
        if self.cotizacion_consultada and self.actual:
            folio, version = self.cotizacion_consultada
            estado = {
                "aprobada": "aprobada",
                "pendiente": "pendiente de revisión",
                "aceptada": "aceptada",
                "rechazada": "rechazada",
                "pospuesta": "pospuesta",
            }.get(self.actual.get("estado"))
            if estado:
                return f"Tu propuesta {folio} v{version} está {estado}."
        return None
