"""Puente local: endpoint y consumidor reales, PgStore y cliente OpenAI reales.

No carga .env. El proveedor OpenRouter se simula en el ejecutor de Vocero.
El único endpoint auxiliar permite avanzar el worker sin esperas temporales.
"""
import os
import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from subprocess import run
from typing import Literal
from zipfile import ZipFile

import uvicorn
from fastapi import FastAPI, HTTPException, Response
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from app.config import Settings
from app.consumo import Consumo, ConsumoBloqueado, Politica, RECURSOS, AMBITOS
from app.crm import CrmClient
from app.db import PgStore
from app.dispatch import router
from app.dispatch_worker import drain_one
from app.llm import OpenAiLlm
from app.profile import ProfileProvider
from app.state import AppContext


@asynccontextmanager
async def lifespan(app):
    dsn = os.environ['DATABASE_URL']
    if not dsn.startswith('postgres://comercial:') or '@127.0.0.1:55546/' not in dsn:
        raise RuntimeError('Solo PostgreSQL descartable comercial')
    settings = Settings(_env_file=None, crm_base_url='http://127.0.0.1:55548',
                        crm_bot_api_key=os.environ['BOT_API_KEY'],
                        crm_organization=os.environ['COMERCIAL_BOT_ORG_ID'])
    store = PgStore(dsn, 'nea_circuito')
    await store.connect()
    await store.migrate(Path('migrations'))
    crm = CrmClient(settings.crm_base_url, settings.crm_bot_api_key)
    llm = OpenAiLlm(settings.crm_bot_api_key, 'z-ai/glm-5.3-flash',
                    base_url='http://127.0.0.1:55548/api/bot/llm', transcribe_model='fixture-es-mx')
    app.state.ctx = AppContext(settings=settings, store=store, crm=crm, llm=llm,
                               profile=ProfileProvider(crm), agenda_enabled=False)
    try:
        yield
    finally:
        await crm.aclose()
        await llm._client.close()
        await store.aclose()


app = FastAPI(lifespan=lifespan)
app.include_router(router)


@app.get('/fixture/ready')
async def ready():
    return {'ready': True}


@app.post('/fixture/drain')
async def drain():
    return {'processed': await drain_one(app.state.ctx)}


@app.post('/fixture/consumo')
async def probar_consumo():
    limites = {ambito: dict.fromkeys(RECURSOS, 8) for ambito in AMBITOS}
    politica = Politica.parse(json.dumps({"horas": 1, "limites": limites, "costo_por_unidad_usd": {"tokens": "0.001"}}))
    pool = app.state.ctx.store.pool
    async def intentar(cuenta: Consumo, cantidad: int):
        try:
            await cuenta.reservar("tokens", cantidad)
            return True
        except ConsumoBloqueado:
            return False
    # Tres hilos del mismo negocio compiten por el mismo presupuesto.
    admitidos = await asyncio.gather(*(intentar(Consumo(pool, "sintetico", f"contacto-{i}", f"hilo-{i}", politica), 4) for i in range(3)))
    aislado = await intentar(Consumo(pool, "otra-sintetica", "contacto-0", "hilo-0", politica), 8)
    return {"admitidos": sum(admitidos), "aislado": aislado}


@app.post('/fixture/politica/{modo}')
async def politica_de_prueba(modo: Literal["alto", "agotado"]):
    unidades = 3_000_000 if modo == "alto" else 0
    os.environ["NEA_CONSUMO_LIMITES"] = json.dumps({
        "horas": 24, "limites": {ambito: dict.fromkeys(RECURSOS, unidades) for ambito in AMBITOS},
        "costo_por_unidad_usd": {"tokens": "0.000001"},
    })
    return {"ok": True}


def generar_pdf(incluir_texto: bool) -> bytes:
    nombre = NameObject
    pdf = PdfWriter()
    page = pdf.add_blank_page(width=300, height=150)
    if incluir_texto:
        fuente = DictionaryObject({nombre("/Type"): nombre("/Font"), nombre("/Subtype"): nombre("/Type1"),
                                    nombre("/BaseFont"): nombre("/Helvetica")})
        page[nombre("/Resources")] = DictionaryObject({nombre("/Font"): DictionaryObject({nombre("/F1"): fuente})})
        contenido = DecodedStreamObject()
        contenido.set_data(b"BT /F1 18 Tf 20 90 Td (Tartaleta Cascabel) Tj ET")
        page[nombre("/Contents")] = pdf._add_object(contenido)
    data = BytesIO()
    pdf.write(data)
    return data.getvalue()


def archivo(nombre: str) -> tuple[bytes, str]:
    if nombre == "lista.csv":
        return b"producto,cantidad\nGalleta Verderon,7", "text/csv"
    if nombre == "aviso.txt":
        return b"Pedido Mirasol: siete cajas", "text/plain"
    if nombre in {"menu.jpg", "productos.jpg"}:
        imagen = run(["pdftoppm", "-scale-to", "400", "-jpeg", "-singlefile"], input=generar_pdf(True),
                     capture_output=True, check=True, timeout=8)
        return imagen.stdout, "image/jpeg"
    if nombre == "voz.ogg":
        ruta = Path(__file__).resolve().parents[2] / "tmp/luk-as01-muestra-voz.ogg"
        if ruta.is_file():
            return ruta.read_bytes(), "audio/ogg"
        audio = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                     "-t", "1", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
                    capture_output=True, check=True, timeout=8)
        return audio.stdout, "audio/ogg"
    if nombre in {"pedido.pdf", "escaneo.pdf"}:
        return generar_pdf(nombre == "pedido.pdf"), "application/pdf"
    data = BytesIO()
    with ZipFile(data, "w") as zipfile:
        if nombre == "pedido.docx":
            zipfile.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Bizcocho Centella</w:t></w:r></w:p></w:body></w:document>')
            tipo = "wordprocessingml.document"
        elif nombre == "pedido.xlsx":
            zipfile.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c r="A1" t="inlineStr"><is><t>Macaron Lucero</t></is></c></row></sheetData></worksheet>')
            tipo = "spreadsheetml.sheet"
        else:
            raise HTTPException(404)
    return data.getvalue(), "application/vnd.openxmlformats-officedocument." + tipo


@app.get('/fixture/media/{nombre}')
async def fixture_media(nombre: str):
    data, mime = await asyncio.to_thread(archivo, nombre)
    return Response(data, media_type=mime)


if __name__ == '__main__':
    os.environ['NEA_COMERCIAL_V1_ENABLED'] = 'true'
    os.environ['NEA_DURABLE_RESPONSE_IDS'] = 'true'
    os.environ['ZERNIO_DEV_PDF_VISION'] = 'true'
    uvicorn.run(app, host='127.0.0.1', port=55549, access_log=False)
