from io import BytesIO
from shutil import which
from subprocess import run
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile
import wave

import pytest

from app.media import _xlsx_text, describe_item
from app.state import InboundMessage


def test_xlsx_extrae_celdas_y_no_evalua_formula():
    libro = BytesIO()
    hoja = """<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
    <sheetData><row><c r="A1" t="inlineStr"><is><t>Producto</t></is></c>
    <c r="B1"><f>3*10</f><v>30</v></c></row></sheetData></worksheet>"""
    with ZipFile(libro, "w") as zipfile:
        zipfile.writestr("xl/worksheets/sheet1.xml", hoja)
    assert _xlsx_text(libro.getvalue()) == "Hoja 1\nA1: Producto | B1: 30"


@pytest.mark.skipif(not which("ffmpeg"), reason="El circuito de audio requiere FFmpeg")
async def test_nota_zernio_convierte_ogg_y_conserva_transcripcion():
    ogg = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
               "-t", "0.2", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
              capture_output=True, check=True, timeout=8).stdout
    transcribir = AsyncMock(return_value="Prepara un menú con doce productos.")
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=AsyncMock(return_value=(ogg, "audio/ogg"))),
                          llm=SimpleNamespace(transcribe=transcribir))
    mensaje = InboundMessage(wa_message_id="fixture", identity="fixture", type="audio", media_id="zernio.cv_fixture.msg_fixture",
                             media_voice=True)
    resultado = await describe_item(ctx, mensaje)
    assert resultado.text == "[Nota de voz del lead, transcrita]: Prepara un menú con doce productos."
    data, mime = transcribir.await_args.args
    assert mime == "audio/wav"
    with wave.open(BytesIO(data), "rb") as wav:
        assert wav.getframerate() == 16000 and wav.getnchannels() == 1


@pytest.mark.skipif(not which("ffmpeg"), reason="El circuito de audio requiere FFmpeg")
@pytest.mark.parametrize("duracion,admitida", [(180, True), (181, False)])
async def test_limite_independiente_de_nota_entrante(duracion, admitida):
    from app.media import AudioDemasiadoLargo, convertir_nota_zernio
    ogg = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
               "-t", str(duracion), "-c:a", "libopus", "-f", "ogg", "pipe:1"],
              capture_output=True, check=True, timeout=8).stdout
    if admitida:
        with wave.open(BytesIO(await convertir_nota_zernio(ogg)), "rb") as audio:
            assert audio.getnframes() == duracion * 16000
    else:
        with pytest.raises(AudioDemasiadoLargo):
            await convertir_nota_zernio(ogg)


@pytest.mark.skipif(not which("pdftoppm"), reason="El circuito de PDF escaneado requiere Poppler")
async def test_pdf_sin_texto_aporta_paginas_a_vision_en_dev(monkeypatch):
    from pypdf import PdfWriter
    monkeypatch.setenv("ZERNIO_DEV_PDF_VISION", "true")
    pdf = PdfWriter()
    for _ in range(3):
        pdf.add_blank_page(width=300, height=300)
    datos = BytesIO()
    pdf.write(datos)
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=AsyncMock(
        return_value=(datos.getvalue(), "application/pdf")
    )))
    mensaje = InboundMessage(wa_message_id="fixture", identity="fixture", type="document", media_id="zernio.cv_fixture.msg_fixture",
                             media_filename="escaneado.pdf")
    resultado = await describe_item(ctx, mensaje)
    assert len(resultado.scan_pages) == 2
    assert all(page.startswith("data:image/png;base64,") for page in resultado.scan_pages)
