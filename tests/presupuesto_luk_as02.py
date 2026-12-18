"""Tope acumulado del arnés. Este módulo queda fuera de la imagen operativa."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

import httpx

BASE = "https://openrouter.ai/api/v1"
MODELO = "z-ai/glm-5.3-flash"
MAX_SALIDA = 8192
MAX_SALIDA_COMPLEJA = 16384
ESCALA = 1_000_000_000
TOPE_USD = Decimal("4")
# Tramo de consolidación. No se suman los remanentes del tramo 1058–1072.
ANCLA_ACEPTACION_SOL = 1072
ACUMULADO_SOL = Decimal("4.50")

SALDO_INICIAL_SOL = Decimal("0.189511065")
# Saldo al ancla 1072 más ajuste de la clave, descontando las tres reservas históricas.
TOPE_ACEPTACION_SOL = SALDO_INICIAL_SOL + (ACUMULADO_SOL - TOPE_USD) - Decimal("0.115398964")
RUTAS_TEXTO_ACOTADO = {
    ("openai/gpt-6.2-sol", "openai"),
    ("openai/gpt-6-luna", "openai"),
    ("anthropic/claude-sonnet-5.5", "anthropic"),
    ("deepseek/deepseek-v4.1-flash-1017", "deepseek"),
    ("deepseek/deepseek-v4.1-flash-1017", "digitalocean"),
}


class PresupuestoLaboratorio(RuntimeError):
    pass


def _usd(valor) -> Decimal:
    numero = Decimal(str(valor))
    if not numero.is_finite() or numero < 0:
        raise PresupuestoLaboratorio("Falta un importe válido del proveedor")
    return numero


def _unidades(importe: Decimal) -> int:
    return int((importe * ESCALA).to_integral_value(rounding=ROUND_CEILING))


class Medidor:
    def __init__(self, archivo: Path):
        self.archivo = archivo
        archivo.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(archivo)) as db, db:
            db.execute("create table if not exists intentos(id integer primary key, reserva integer not null, real integer)")

    def reservar(self, importe: Decimal, disponible: Decimal) -> int:
        unidades = _unidades(importe)
        with closing(sqlite3.connect(self.archivo)) as db, db:
            db.execute("begin immediate")
            ocupado, incierto = db.execute("select coalesce(sum(coalesce(real,reserva)),0),coalesce(sum(case when real is null then reserva else 0 end),0) from intentos").fetchone()
            if ocupado + unidades > _unidades(TOPE_USD) or Decimal(incierto+unidades)/ESCALA > disponible:
                raise PresupuestoLaboratorio("El saldo no admite otra llamada")
            return db.execute("insert into intentos(reserva) values(?)",(unidades,)).lastrowid

    def conciliar(self, intento: int, importe: Decimal) -> None:
        with closing(sqlite3.connect(self.archivo)) as db, db:
            db.execute("update intentos set real=? where id=? and real is null",(_unidades(importe),intento))


class MedidorPiloto(Medidor):
    def __init__(self, archivo, inicio=None, tope=Decimal("0.10")):
        super().__init__(archivo)
        self.tope = tope
        self.limite_clave = TOPE_USD
        self.acumulado = ACUMULADO_SOL if (inicio, tope) == (ANCLA_ACEPTACION_SOL, TOPE_ACEPTACION_SOL) else TOPE_USD
        with closing(sqlite3.connect(archivo)) as db:
            ultimo = db.execute("select coalesce(max(id),0) from intentos").fetchone()[0]
        if inicio is not None and not 0 <= inicio <= ultimo:
            raise PresupuestoLaboratorio("El libro no contiene el ancla del tramo autorizado")
        self.inicio = ultimo if inicio is None else inicio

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
            if self.acumulado == ACUMULADO_SOL:
                # GET /key puede reflejar las solicitudes con retraso.
                saldo_base = SALDO_INICIAL_SOL + (self.limite_clave - TOPE_USD)
                disponible = min(disponible, saldo_base - Decimal(piloto) / ESCALA)
            if (piloto + unidades > _unidades(self.tope) or ocupado + unidades > _unidades(self.acumulado)
                    or Decimal(incierto + unidades) / ESCALA > disponible):
                raise PresupuestoLaboratorio("La reserva excede el margen autorizado")
            return db.execute("insert into intentos(reserva) values(?)", (unidades,)).lastrowid

    def saldo_piloto(self):
        with closing(sqlite3.connect(self.archivo)) as db:
            return db.execute("select count(*),sum(real),sum(reserva) filter (where real is null) from intentos where id>?",
                              (self.inicio,)).fetchone()


class LimiteOpenRouter:
    def __init__(self, api_key: str, proveedor: str, archivo: Path, modelo: str = MODELO, *,
                 limites=(MAX_SALIDA, MAX_SALIDA_COMPLEJA), esfuerzo: str | None = None):
        self.proveedor = proveedor
        self.modelo = modelo
        self.esfuerzo = esfuerzo
        self.limites = limites
        self.imagen_prueba = None
        self.bloqueos = []
        self.control = httpx.AsyncClient(base_url=BASE,headers={"Authorization":f"Bearer {api_key}"},timeout=12)
        self.medidor = Medidor(archivo)

    async def comprobar(self) -> None:
        await self.saldo()
        doc = await self.control.get(f"/models/{self.modelo}/endpoints")
        doc.raise_for_status()
        endpoints = [e for e in doc.json()["data"]["endpoints"] if e.get("tag") == self.proveedor]
        if len(endpoints) != 1:
            raise PresupuestoLaboratorio("No se acreditó un endpoint único de laboratorio")
        endpoint = endpoints[0]
        p = endpoint["pricing"]
        campos = {"prompt","completion","request","input_cache_read","input_cache_write","input_cache_write_1h","discount","overrides","web_search"}
        if any(_usd(valor)>0 for campo,valor in p.items() if campo not in campos):
            raise PresupuestoLaboratorio("El endpoint tiene cargos que el arnés no puede acotar")
        tarifas = [p, *p.get("overrides", [])]
        if any(_usd(t.get("request",0)) != 0 for t in tarifas):
            raise PresupuestoLaboratorio("El endpoint cobra por solicitud")
        filtros = {"min_prompt_tokens"}
        if (self.modelo, self.proveedor) == ("deepseek/deepseek-v4.1-flash-1017", "deepseek"):
            filtros |= {"utc_days", "utc_start", "utc_end"}
        if any(set(t) - campos - filtros for t in tarifas[1:]):
            raise PresupuestoLaboratorio("Tramo tarifario no acotado")
        campos_entrada = ("prompt", "input_cache_read", "input_cache_write", "input_cache_write_1h")
        self.texto_acotado = self.limites != (MAX_SALIDA, MAX_SALIDA_COMPLEJA) and (
            self.modelo, self.proveedor
        ) in RUTAS_TEXTO_ACOTADO
        if not self.texto_acotado and self.modelo.startswith("anthropic/") and self.proveedor == "anthropic":
            campos_entrada = ("prompt", "input_cache_read")
        self.umbral_tarifa = None
        if self.texto_acotado and tarifas[1:] and all(set(t) - campos == {"min_prompt_tokens"} for t in tarifas[1:]):
            if any(not isinstance(t.get("min_prompt_tokens"), int) or t["min_prompt_tokens"] <= 0 for t in tarifas[1:]):
                raise PresupuestoLaboratorio("Umbral de tarifa no verificable")
            self.umbral_tarifa = min(t["min_prompt_tokens"] for t in tarifas[1:])
            tarifas = [p]
        entrada = max(_usd(t[k]) for t in tarifas for k in campos_entrada if k in t)
        salida = max(_usd(t["completion"]) for t in tarifas if "completion" in t)
        contexto = int(endpoint["context_length"])
        if not 0 < contexto <= 2_000_000 or int(endpoint.get("max_completion_tokens",0)) < max(self.limites):
            raise PresupuestoLaboratorio("El endpoint no acredita límites compatibles")
        self.tarifa_entrada = entrada
        self.tarifa_salida = salida
        self.contexto = contexto
        self.ruta = {"only":[self.proveedor],"allow_fallbacks":False,"require_parameters":True,
                     "max_price":{"prompt":float(entrada*1_000_000),"completion":float(salida*1_000_000),"request":0,"image":0}}

    async def saldo(self) -> Decimal:
        doc = await self.control.get("/key")
        doc.raise_for_status()
        dato = doc.json()["data"]
        if (dato.get("limit") is None or _usd(dato["limit"]) > getattr(self.medidor, "acumulado", TOPE_USD) or dato.get("limit_reset") is not None
                or dato.get("is_management_key") or _usd(dato.get("byok_usage",0))):
            raise PresupuestoLaboratorio("La credencial no acredita un límite independiente, acumulado y sin BYOK")
        if isinstance(self.medidor, MedidorPiloto):
            self.medidor.limite_clave = _usd(dato["limit"])
        return _usd(dato.get("limit_remaining"))

    async def antes(self, request: httpx.Request) -> None:
        if request.method != "POST" or str(request.url) != f"{BASE}/chat/completions":
            raise PresupuestoLaboratorio("Ruta de inferencia no prevista")
        cuerpo = json.loads(request.content)
        if self.esfuerzo is not None and cuerpo.get("reasoning") != {"effort": self.esfuerzo}:
            raise PresupuestoLaboratorio("El esfuerzo de razonamiento no corresponde al ensayo autorizado")
        for mensaje in cuerpo["messages"]:
            partes = mensaje.get("content")
            if isinstance(partes,list) and (
                not self.imagen_prueba or partes != self.imagen_prueba
            ):
                raise PresupuestoLaboratorio("Contenido multimedia fuera de la prueba autorizada")
        if (cuerpo.get("model") != self.modelo or cuerpo.get("max_tokens") not in self.limites
                or cuerpo.get("provider") != self.ruta or cuerpo.get("stream") or cuerpo.get("plugins")
                or cuerpo.get("transforms") or cuerpo.get("models")
                or cuerpo.get("web_search_options")
                or cuerpo.get("preset")
                or b'"cache_control"' in request.content
                or b'"prompt_cache_breakpoint"' in request.content
                or b'"prompt_cache_options"' in request.content
                or any(t.get("type") != "function" for t in cuerpo.get("tools", []))
                or len(request.content) + cuerpo["max_tokens"] + 4096 > self.contexto):
            raise PresupuestoLaboratorio("La solicitud excede el contrato de costo comprobado")
        # Un byte por token más margen de serialización del proveedor. Solo para
        # las rutas textuales enumeradas. Las imágenes conservan la cota completa.
        entrada = self.contexto
        if self.texto_acotado:
            if any(not isinstance(m.get("content"), (str, type(None))) for m in cuerpo["messages"]):
                raise PresupuestoLaboratorio("El ensayo ampliado admite exclusivamente texto")
            entrada = len(request.content) + 4096
            if self.umbral_tarifa is not None and entrada + cuerpo["max_tokens"] >= self.umbral_tarifa:
                raise PresupuestoLaboratorio("La petición puede alcanzar otro tramo de precio")
        techo = self.tarifa_entrada * entrada + self.tarifa_salida * cuerpo["max_tokens"]
        request.extensions["luk_as02_techo"] = techo
        disponible = await self.saldo()
        try:
            request.extensions["luk_as02_reserva"] = self.medidor.reservar(techo, disponible)
        except PresupuestoLaboratorio:
            diagnostico={"reservaUSD":str(techo),"saldoClaveUSD":str(disponible)}
            if diagnostico not in self.bloqueos:
                self.bloqueos.append(diagnostico)
            raise

    async def despues(self, response: httpx.Response) -> None:
        if response.is_success:
            await response.aread()
            costo = (response.json().get("usage") or {}).get("cost")
            if costo is not None:
                importe = _usd(costo)
                self.medidor.conciliar(response.request.extensions["luk_as02_reserva"],importe)
                if importe > response.request.extensions["luk_as02_techo"]:
                    raise PresupuestoLaboratorio("El proveedor superó el techo acreditado")
