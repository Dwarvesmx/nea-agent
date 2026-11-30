"""Prueba de la imagen final de Nea. Sin red, base ni credenciales."""
import asyncio
import argparse
from io import BytesIO
import json
import os
from pathlib import Path
from subprocess import run
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, EncodedStreamObject, NameObject, NumberObject

from app.media import MAX_MEDIA_BYTES, convertir_nota_zernio, describe_item
from app.state import InboundMessage


def comando(*args, data=None):
    return run(args, input=data, capture_output=True, check=True, timeout=15).stdout


def pdf(jpg=None):
    n = NameObject
    w = PdfWriter()
    page = w.add_blank_page(300, 150)
    content = DecodedStreamObject()
    if jpg is None:
        font = DictionaryObject({n("/Type"): n("/Font"), n("/Subtype"): n("/Type1"), n("/BaseFont"): n("/Helvetica")})
        page[n("/Resources")] = DictionaryObject({n("/Font"): DictionaryObject({n("/F1"): font})})
        content.set_data(b"BT /F1 18 Tf 20 90 Td (Catalogo sintetico 1200 MXN) Tj ET")
    else:
        image = EncodedStreamObject()
        image._data = jpg  # JPEG ya codificado por Poppler.
        image.update({n("/Type"): n("/XObject"), n("/Subtype"): n("/Image"),
                      n("/Width"): NumberObject(300), n("/Height"): NumberObject(150),
                      n("/ColorSpace"): n("/DeviceRGB"), n("/BitsPerComponent"): NumberObject(8),
                      n("/Filter"): n("/DCTDecode")})
        page[n("/Resources")] = DictionaryObject({n("/XObject"): DictionaryObject({n("/Im"): w._add_object(image)})})
        content.set_data(b"q 300 0 0 150 0 0 cm /Im Do Q")
    page[n("/Contents")] = w._add_object(content)
    if jpg is not None:
        w.add_blank_page(300, 150)
        w.add_blank_page(300, 150)
    out = BytesIO()
    w.write(out)
    return out.getvalue()


async def probar():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ensayo-host", action="store_true")
    parser.add_argument("--voz", type=Path, help="Nota Ogg/Opus sintética para validar el circuito")
    args = parser.parse_args()
    if not args.ensayo_host:
        assert sys.platform == "linux" and os.getuid() == 10001
    version = {
        "ffmpeg": comando("ffmpeg", "-version").decode().splitlines()[0],
        "ffprobe": comando("ffprobe", "-version").decode().splitlines()[0],
        "poppler": run(["pdftoppm", "-v"], capture_output=True, check=True, timeout=5).stderr.decode().splitlines()[0],
    }
    audio = args.voz if args.voz else Path("/qa/voz.ogg")
    if args.voz and not audio.is_file():
        parser.error("No se encuentra la nota indicada")
    ogg = audio.read_bytes() if audio.is_file() else comando("ffmpeg", "-loglevel", "error", "-f", "lavfi",
        "-i", "sine=frequency=440:duration=1", "-c:a", "libopus", "-f", "ogg", "pipe:1")
    assert b"codec_name=opus" in comando("ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-i", "pipe:0", data=ogg)
    obtener = AsyncMock(return_value=(ogg, "audio/ogg"))
    stt = AsyncMock(return_value="Catálogo sintético para el piloto")
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=obtener), llm=SimpleNamespace(transcribe=stt))
    msg = InboundMessage(wa_message_id="sintetico", identity="fixture", type="audio",
                         media_id="zernio.cv_fixture.msg_fixture", media_voice=True)
    assert "Catálogo sintético" in (await describe_item(ctx, msg)).text
    wav, mime = stt.await_args.args
    assert mime == "audio/wav"
    with wave.open(BytesIO(wav)) as w:
        assert (w.getnchannels(), w.getframerate()) == (1, 16000)
    obtener.return_value = (bytes(MAX_MEDIA_BYTES + 1), "audio/ogg")
    await describe_item(ctx, msg)
    assert stt.await_count == 1
    largo = comando("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                    "-t", "46", "-c:a", "libopus", "-f", "ogg", "pipe:1")
    try:
        await convertir_nota_zernio(largo)
    except ValueError:
        pass
    else:
        raise AssertionError("Se procesó una nota mayor a 45 segundos")
    msg.type, msg.media_filename = "document", "sintetico.pdf"
    texto = pdf()
    obtener.return_value = (texto, "application/pdf")
    assert "1200 MXN" in (await describe_item(ctx, msg)).text
    jpg = comando("pdftoppm", "-r", "72", "-jpeg", "-singlefile", data=texto)
    obtener.return_value = (pdf(jpg), "application/pdf")
    os.environ["ZERNIO_DEV_PDF_VISION"] = "true"
    base = Path(tempfile.gettempdir())
    anteriores = set(base.glob("lukas-pdf-*"))
    scan = await asyncio.wait_for(describe_item(ctx, msg), timeout=16)
    assert len(scan.scan_pages) == 2 and all(p.startswith("data:image/png;base64,") for p in scan.scan_pages)
    assert anteriores == set(base.glob("lukas-pdf-*"))
    print(json.dumps({"modo": "ensayo-host" if args.ensayo_host else "linux",
                      "binarios": version, "oggWav": True, "sttSimulado": True, "vozHablada": audio.is_file(),
                      "pdfTexto": True, "pdfEscaneado": True, "limites": True, "temporalesLimpios": True}))


asyncio.run(probar())
