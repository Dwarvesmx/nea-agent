from io import BytesIO
from shutil import which
from subprocess import run
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile
import wave

import pytest

from app.media import _xlsx_pagina, describe_item
from app.state import InboundMessage


def test_xlsx_extrae_celdas_y_no_evalua_formula():
    libro = BytesIO()
    hoja = """<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
    <sheetData><row><c r="A1" t="inlineStr"><is><t>Producto</t></is></c>
    <c r="B1"><f>3*10</f><v>30</v></c></row></sheetData></worksheet>"""
    with ZipFile(libro, "w") as zipfile:
        zipfile.writestr("xl/worksheets/sheet1.xml", hoja)
    assert _xlsx_pagina(libro.getvalue(), 1)["texto"] == "Hoja 1\nA1: Producto | B1: 30"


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
@pytest.mark.parametrize("duracion,segmentos", [(181, 1), (600, 2)])
async def test_nota_extensa_conserva_muestras_y_orden(duracion, segmentos):
    from app.media import segmentos_audio
    ogg = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
               "-t", str(duracion), "-c:a", "libopus", "-f", "ogg", "pipe:1"],
              capture_output=True, check=True, timeout=20).stdout
    frames = []
    async for segmento in segmentos_audio(ogg):
        with wave.open(BytesIO(segmento), "rb") as audio:
            frames.append(audio.getnframes())
    assert len(frames) == segmentos
    assert sum(frames) == duracion * 16000


@pytest.mark.skipif(not which("pdftoppm"), reason="El circuito de PDF escaneado requiere Poppler")
async def test_pdf_sin_texto_recupera_pagina_posterior_por_vision():
    from pypdf import PdfWriter
    pdf = PdfWriter()
    for _ in range(5):
        pdf.add_blank_page(width=300, height=300)
    datos = BytesIO()
    pdf.write(datos)
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=AsyncMock(
        return_value=(datos.getvalue(), "application/pdf")
    )))
    mensaje = InboundMessage(wa_message_id="fixture", identity="fixture", type="document", media_id="zernio.cv_fixture.msg_fixture",
                             media_filename="escaneado.pdf")
    resultado = await describe_item(ctx, mensaje)
    assert len(resultado.scan_pages) == 1 and "parcial" in resultado.text
    pagina, visuales = await resultado.documento.leer(5, 0, 8192)
    assert pagina["pagina"] == pagina["paginas"] == 5
    assert visuales[0].startswith("data:image/png;base64,")
    fuera, imagenes = await resultado.documento.leer(6, 0, 8192)
    assert fuera["error"] == "pagina_fuera_de_rango" and not imagenes


async def test_pdf_mayor_a_20_mib_recupera_texto_mayor_a_8000_y_pagina_final(monkeypatch):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    from app.media import Documento
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "16384")
    pdf = PdfWriter()
    for i in range(12):
        pg = pdf.add_blank_page(width=300, height=300)
        pg[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
        })})
        stream = DecodedStreamObject()
        texto = "A" * 12000 if i == 0 else f"FIN-REAL-{i+1}"
        stream.set_data(f"BT /F1 10 Tf 1 1 Td ({texto}) Tj ET".encode())
        pg[NameObject("/Contents")] = pdf._add_object(stream)
    # Adjunto PDF de 21 MiB real. El objeto de relleno no forma parte de la página.
    pdf.add_attachment("relleno.bin", bytes(21 * 1024 * 1024))
    archivado = BytesIO()
    pdf.write(archivado)
    assert archivado.tell() > 20 * 1024 * 1024
    doc = Documento("muestra.pdf", archivado.getvalue(), "pdf")
    primero, _ = await doc.leer(1, 0, 8192)
    assert len(primero["texto"]) == 8192
    resto, _ = await doc.leer(1, primero["siguiente_inicio"], 8192)
    assert primero["texto"] + resto["texto"] == "A" * 12000
    final, _ = await doc.leer(12, 0, 8192)
    assert final["texto"] == "FIN-REAL-12"


@pytest.mark.skipif(not which("ffmpeg"), reason="El circuito de imagen requiere FFmpeg")
async def test_imagen_documental_se_redimensiona_a_formato_visual():
    from app.media import _redimensionar
    png = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:size=5120x128",
               "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-threads", "1", "pipe:1"],
              capture_output=True, check=True, timeout=8).stdout
    jpeg = await _redimensionar(png, "image/png")
    assert jpeg.startswith(bytes([255, 216, 255]))


async def test_interrupcion_audio_conserva_tramo_acreditado(monkeypatch):
    from app.llm import LlmExhausted
    async def sintetico(_, mime):
        yield b"primero"
        yield b"segundo"
    monkeypatch.setattr("app.media.segmentos_audio", sintetico)
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=AsyncMock(return_value=(b"OggSOpusHead", "audio/ogg"))),
                          llm=SimpleNamespace(transcribe=AsyncMock(side_effect=["La solicitud inicial", LlmExhausted("interrumpida")])))
    mensaje = InboundMessage(wa_message_id="fixture", identity="fixture", type="audio", media_id="zernio.cv_fixture.msg_fixture")
    resultado = await describe_item(ctx, mensaje)
    assert "La solicitud inicial" in resultado.text and "parcial" in resultado.text
    assert not resultado.audio_transcrito


async def test_xlsx_mayor_a_10_mib_recupera_ultima_hoja_y_celda():
    from app.media import Documento
    libro = BytesIO()
    plantilla = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c r="Z105" t="inlineStr"><is><t>{}</t></is></c></row></sheetData></worksheet>'
    with ZipFile(libro, "w") as zipfile:
        zipfile.writestr("xl/media/relleno.bin", bytes(11 * 1024 * 1024))
        for i in range(1, 12):
            zipfile.writestr(f"xl/worksheets/sheet{i}.xml", plantilla.format("x" * 10000 + str(i)))
    hoja, _ = await Documento("inventario.xlsx", libro.getvalue(), "xlsx").leer(11, 8192, 8192)
    assert hoja["pagina"] == hoja["paginas"] == 11
    assert hoja["texto"].endswith("x11")


@pytest.mark.skipif(not which("ffmpeg"), reason="El circuito de audio requiere FFmpeg")
@pytest.mark.parametrize("media_id", ["zernio.cv_fixture.msg_fixture", "graph_fixture"])
async def test_mp3_documentado_por_whatsapp_utiliza_el_mismo_procesamiento(media_id):
    mp3 = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=0.2",
               "-f", "mp3", "pipe:1"], capture_output=True, check=True, timeout=8).stdout
    transcribir = AsyncMock(return_value="Consulta recibida por audio.")
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=AsyncMock(return_value=(mp3, "audio/mpeg"))),
                          llm=SimpleNamespace(transcribe=transcribir))
    msg = InboundMessage(wa_message_id="fixture", identity="fixture", type="audio", media_id=media_id)
    result = await describe_item(ctx, msg)
    assert result.audio_transcrito
    assert transcribir.await_args.args[1] == "audio/wav"


@pytest.mark.skipif(not which("ffmpeg"), reason="El circuito de concurrencia requiere FFmpeg")
async def test_dos_transcripciones_en_espera_no_bloquean_el_parser_pdf():
    import asyncio
    from pypdf import PdfWriter
    from app.media import Documento

    ogg = run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc",
               "-t", "0.2", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
              capture_output=True, check=True, timeout=8).stdout
    entraron = asyncio.Queue()
    continuar = asyncio.Event()
    async def transcribir(*args, **kwargs):
        await entraron.put(True)
        await continuar.wait()
        return "Listo"
    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=AsyncMock(return_value=(ogg, "audio/ogg"))),
                          llm=SimpleNamespace(transcribe=transcribir))
    msg = InboundMessage(wa_message_id="fixture", identity="fixture", type="audio", media_id="zernio.cv_fixture.msg_fixture")
    tareas = [asyncio.create_task(describe_item(ctx, msg)) for _ in range(2)]
    datos = BytesIO()
    pdf = PdfWriter()
    pdf.add_blank_page(width=300, height=300)
    pdf.write(datos)
    try:
        for _ in tareas:
            await asyncio.wait_for(entraron.get(), timeout=5)
        pagina, _ = await asyncio.wait_for(Documento("prueba.pdf", datos.getvalue(), "pdf").leer(1, 1, 8192), timeout=5)
        assert pagina["pagina"] == 1
    finally:
        continuar.set()
        resultados = await asyncio.gather(*tareas)
    assert all(r.audio_transcrito for r in resultados)
