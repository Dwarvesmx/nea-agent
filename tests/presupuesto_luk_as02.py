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
            if ocupado + unidades > ESCALA or Decimal(incierto+unidades)/ESCALA > disponible:
                raise PresupuestoLaboratorio("El saldo no admite otra llamada")
            return db.execute("insert into intentos(reserva) values(?)",(unidades,)).lastrowid

    def conciliar(self, intento: int, importe: Decimal) -> None:
        with closing(sqlite3.connect(self.archivo)) as db, db:
            db.execute("update intentos set real=? where id=? and real is null",(_unidades(importe),intento))


class LimiteOpenRouter:
    def __init__(self, api_key: str, proveedor: str, archivo: Path, modelo: str = MODELO):
        self.proveedor = proveedor
        self.modelo = modelo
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
        campos = {"prompt","completion","request","input_cache_read","input_cache_write","discount"}
        if any(_usd(valor)>0 for campo,valor in p.items() if campo not in campos):
            raise PresupuestoLaboratorio("El endpoint tiene cargos que el arnés no puede acotar")
        if _usd(p.get("request",0)) != 0:
            raise PresupuestoLaboratorio("El endpoint cobra por solicitud")
        entrada = max(_usd(p[k]) for k in ("prompt","input_cache_read","input_cache_write") if k in p)
        salida = _usd(p["completion"])
        contexto = int(endpoint["context_length"])
        if not 0 < contexto <= 2_000_000 or int(endpoint.get("max_completion_tokens",0)) < MAX_SALIDA_COMPLEJA:
            raise PresupuestoLaboratorio("El endpoint no acredita límites compatibles")
        self.techo = entrada * contexto + salida * MAX_SALIDA_COMPLEJA
        self.ruta = {"only":[self.proveedor],"allow_fallbacks":False,"require_parameters":True,
                     "max_price":{"prompt":float(entrada*1_000_000),"completion":float(salida*1_000_000),"request":0,"image":0}}

    async def saldo(self) -> Decimal:
        doc = await self.control.get("/key")
        doc.raise_for_status()
        dato = doc.json()["data"]
        if (dato.get("limit") is None or _usd(dato["limit"]) > 1 or dato.get("limit_reset") is not None
                or dato.get("is_management_key") or _usd(dato.get("byok_usage",0))):
            raise PresupuestoLaboratorio("La credencial no acredita un límite independiente, acumulado y sin BYOK")
        return _usd(dato.get("limit_remaining"))

    async def antes(self, request: httpx.Request) -> None:
        if request.method != "POST" or str(request.url) != f"{BASE}/chat/completions":
            raise PresupuestoLaboratorio("Ruta de inferencia no prevista")
        cuerpo = json.loads(request.content)
        if (cuerpo.get("model") != self.modelo or cuerpo.get("max_tokens") not in {MAX_SALIDA, MAX_SALIDA_COMPLEJA}
                or cuerpo.get("provider") != self.ruta or cuerpo.get("stream") or cuerpo.get("plugins")
                or cuerpo.get("transforms") or cuerpo.get("models")
                or any(isinstance(m.get("content"),list) for m in cuerpo["messages"])):
            raise PresupuestoLaboratorio("La solicitud excede el contrato de costo comprobado")
        request.extensions["luk_as02_reserva"] = self.medidor.reservar(self.techo,await self.saldo())

    async def despues(self, response: httpx.Response) -> None:
        if response.is_success:
            await response.aread()
            costo = (response.json().get("usage") or {}).get("cost")
            if costo is not None:
                importe = _usd(costo)
                self.medidor.conciliar(response.request.extensions["luk_as02_reserva"],importe)
                if importe > self.techo:
                    raise PresupuestoLaboratorio("El proveedor superó el techo acreditado")
