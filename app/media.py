"""Procesamiento de multimedia entrante (spec 002, US1).

Cada tipo se convierte en contenido para el turno: texto (transcripción,
contenido del PDF, marcadores) y, para imágenes, una parte visual que va al
modelo. Regla dura: cualquier fallo de descarga/transcripción produce un
marcador HONESTO — jamás rompe el turno ni finge haber entendido.

Los marcadores van entre corchetes; el system prompt le explica a Nea cómo
usarlos sin exponer nada técnico al lead.
"""
from __future__ import annotations

import base64
import asyncio
import logging
import os
import sys
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED
from xml.etree import ElementTree
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

from dataclasses import dataclass

from app.state import AppContext, InboundMessage
from app.consumo import ConsumoBloqueado, reservar

logger = logging.getLogger("nea.media")

MAX_MEDIA_BYTES = 16 * 1024 * 1024  # límite de adjuntos de la Cloud API
MAX_IMAGE_BYTES = 6 * 1024 * 1024  # tope razonable para visión
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_OFFICE_BYTES = 10 * 1024 * 1024
MAX_ZERNIO_AUDIO_SECONDS = 180
PDF_MAX_PAGES = 10
PDF_MAX_CHARS = 8000
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_AUDIO_EXT = {
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/amr": "amr",
    "audio/wav": "wav",
}


@dataclass
class MediaPart:
    """Render de un ítem multimedia para el turno."""

    text: str | None = None
    image_data_uri: str | None = None
    scan_pages: tuple[str, ...] = ()
    contenido_extraido: bool = False
    audio_transcrito: bool = False


def _caption_line(msg: InboundMessage, junto_a: str) -> str:
    if msg.media_caption:
        return f' Nota del lead junto a {junto_a}: "{msg.media_caption}".'
    return ""


def _honest_failure(msg: InboundMessage) -> MediaPart:
    nombres = {
        "audio": "una nota de voz",
        "image": "una imagen",
        "document": "un documento",
        "video": "un video",
        "sticker": "un sticker",
    }
    que = nombres.get(msg.type, "contenido")
    return MediaPart(
        text=(
            f"[El lead mandó {que} que NO pudiste abrir/procesar."
            f"{_caption_line(msg, 'ese contenido')} Sé honesta: dile que no lo"
            " pudiste abrir y pídele el contenido en texto o nota de voz.]"
        )
    )


async def _audio(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    if not msg.media_id:
        return _honest_failure(msg)
    data, mime = await ctx.crm.get_media(msg.media_id)
    if len(data) > MAX_MEDIA_BYTES:
        return _honest_failure(msg)
    mime_clean = (mime or msg.media_mime or "audio/ogg").split(";")[0].strip()
    if msg.media_id.startswith("zernio."):
        if mime_clean != "audio/ogg" or not data.startswith(b"OggS") or b"OpusHead" not in data[:64]:
            return _honest_failure(msg)
        try:
            data = await convertir_nota_zernio(data)
        except AudioDemasiadoLargo:
            return MediaPart(text="[La nota rebasa el límite de 180 segundos. Pide que la divida en notas más cortas o comparta lo esencial por texto.]")
        mime_clean = "audio/wav"
    ext = _AUDIO_EXT.get(mime_clean, "ogg")
    transcript = await ctx.llm.transcribe(
        data, mime_clean, filename=f"nota-de-voz.{ext}"
    )
    kind = "Nota de voz" if msg.media_voice else "Audio"
    return MediaPart(text=f"[{kind} del lead, transcrita]: {transcript[:PDF_MAX_CHARS]}",
                     audio_transcrito=bool(transcript.strip()))


class AudioDemasiadoLargo(ValueError):
    pass


async def convertir_nota_zernio(data: bytes) -> bytes:
    """Normaliza Opus a WAV con un límite independiente de la cuota acumulada."""
    tasa = 16000
    async with asyncio.timeout(8):
        async with _pdf_slots:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe",
                "-f", "ogg", "-i", "pipe:0", "-map", "0:a:0", "-t", str(MAX_ZERNIO_AUDIO_SECONDS + 1),
                "-ac", "1", "-ar", str(tasa), "-f", "s16le", "pipe:1",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                pcm, _ = await process.communicate(data)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
    if process.returncode != 0 or not pcm:
        raise ValueError("Audio vacío o inválido")
    if len(pcm) > MAX_ZERNIO_AUDIO_SECONDS * tasa * 2:
        raise AudioDemasiadoLargo("Audio mayor a 180 segundos")
    salida = BytesIO()
    with wave.open(salida, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(tasa)
        audio.writeframes(pcm)
    return salida.getvalue()


async def _image(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    if not msg.media_id:
        return _honest_failure(msg)
    data, mime = await ctx.crm.get_media(msg.media_id)
    caption = _caption_line(msg, "la imagen")
    if len(data) > MAX_IMAGE_BYTES:
        return MediaPart(
            text=(
                "[El lead mandó una imagen demasiado pesada para verla."
                f"{caption} Sé honesta si hace falta.]"
            )
        )
    mime_clean = (mime or msg.media_mime or "image/jpeg").split(";")[0].strip()
    uri = f"data:{mime_clean};base64,{base64.b64encode(data).decode()}"
    return MediaPart(
        text=f"[El lead mandó una imagen — la tienes adjunta, puedes verla.{caption}]",
        image_data_uri=uri,
    )


_pdf_slots = asyncio.Semaphore(2)


async def _pdf_scan(data: bytes) -> tuple[str, ...]:
    if os.getenv("ZERNIO_DEV_PDF_VISION") != "true":
        return ()
    async with asyncio.timeout(8):
        async with _pdf_slots:
            with TemporaryDirectory(prefix="lukas-pdf-") as folder:
                source = Path(folder) / "source.pdf"
                source.write_bytes(data)
                process = await asyncio.create_subprocess_exec(
                    "pdftoppm", "-f", "1", "-l", "2", "-scale-to", "1200", "-png",
                    str(source), str(Path(folder) / "page"),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    if await process.wait() != 0:
                        return ()
                    return tuple(
                        "data:image/png;base64," + base64.b64encode(page.read_bytes()).decode()
                        for page in sorted(Path(folder).glob("page-*.png"))
                        if page.stat().st_size <= 2 * 1024 * 1024
                    )
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()


async def _pdf_text(data: bytes) -> str | None:
    if len(data) > MAX_PDF_BYTES:
        return None
    # The timeout includes queueing: excess load cannot accumulate parser jobs.
    async with asyncio.timeout(6):
        async with _pdf_slots:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", str(Path(__file__).with_name("pdf_extract.py")),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ},
            )
            try:
                stdout, _ = await process.communicate(data)
                if process.returncode != 0:
                    return None
                return stdout[:32000].decode("utf-8", errors="replace")[:PDF_MAX_CHARS]
            finally:
                if process.returncode is None:
                    process.kill()
                await process.wait()


async def _document(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    filename = msg.media_filename or "documento"
    if not msg.media_id:
        return _honest_failure(msg)
    data, mime = await ctx.crm.get_media(msg.media_id)
    mime_clean = (mime or msg.media_mime or "").split(";")[0].strip()
    es_pdf = mime_clean == "application/pdf" or filename.lower().endswith(".pdf")
    limite = MAX_PDF_BYTES if es_pdf else MAX_OFFICE_BYTES
    if len(data) > limite:
        return MediaPart(text=f"[El documento rebasa {limite // 1048576} MiB. Pide una copia más ligera o las páginas necesarias.]")
    text: str | None = None
    if es_pdf:
        text = await _pdf_text(data)
        if not (text or "").strip() and msg.media_id.startswith("zernio."):
            paginas = await _pdf_scan(data)
            if paginas:
                await reservar("imagenes", len(paginas))
                return MediaPart(
                    text=f"[PDF escaneado del cliente. Se adjuntan hasta dos páginas. Verifica datos ilegibles.{_caption_line(msg, 'el documento')}]",
                    scan_pages=paginas,
                )
    elif mime_clean == XLSX_MIME:
        text = await asyncio.to_thread(_xlsx_text, data)
    elif mime_clean.startswith("text/"):
        text = data.decode("utf-8", errors="replace")
    if not text or not text.strip():
        return MediaPart(
            text=(
                f"[El lead mandó el documento '{filename}' pero no pudiste leer"
                f" su contenido.{_caption_line(msg, 'el documento')} Sé honesta"
                " y pídele lo importante en texto.]"
            )
        )
    cobertura = (
        f" La extracción se limita a las primeras {PDF_MAX_PAGES} páginas y {PDF_MAX_CHARS:,} caracteres."
        " Si faltan datos, solicita solo las páginas pertinentes."
        if es_pdf else ""
    )
    return MediaPart(
        text=(
            f"[Documento '{filename}' del lead — contenido extraído.{cobertura}]:"
            f"{_caption_line(msg, 'el documento')}\n{text.strip()[:PDF_MAX_CHARS]}"
        ),
        contenido_extraido=True,
    )


def _xlsx_text(data: bytes) -> str:
    """Lee celdas y caché de fórmulas, sin ejecutar fórmulas ni seguir enlaces."""
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(BytesIO(data)) as book:
        members = book.infolist()
        if (len(members) > 300 or len({m.filename for m in members}) != len(members)
                or sum(m.file_size for m in members) > 8 * 1024 * 1024
                or any(m.flag_bits & 1 or m.compress_type not in {ZIP_STORED, ZIP_DEFLATED} for m in members)):
            raise ValueError("XLSX excede límites o usa un ZIP no admitido")

        def read_xml(name: str) -> ElementTree.Element:
            with book.open(name) as entry:
                raw = entry.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024 or b"\x00" in raw or b"<!" in raw:
                raise ValueError("XML de hoja no admitido")
            return ElementTree.fromstring(raw)

        shared = []
        if "xl/sharedStrings.xml" in book.namelist():
            shared = ["".join(t.text or "" for t in si.findall(".//s:t", ns))
                      for si in read_xml("xl/sharedStrings.xml").findall("s:si", ns)]
        hojas = sorted(n for n in book.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        salida = []
        for i, hoja in enumerate(hojas[:4], 1):
            salida.append(f"Hoja {i}")
            for row in read_xml(hoja).findall("s:sheetData/s:row", ns)[:100]:
                celdas = []
                for cell in row.findall("s:c", ns)[:30]:
                    value = cell.findtext("s:v", default="", namespaces=ns)
                    if cell.get("t") == "s":
                        value = shared[int(value)] if value.isascii() and value.isdecimal() and len(value) < 7 and int(value) < len(shared) else ""
                    elif cell.get("t") == "inlineStr":
                        value = "".join(t.text or "" for t in cell.findall(".//s:t", ns))
                    if value:
                        celdas.append(f"{cell.get('r', '')}: {value[:300]}")
                if celdas:
                    salida.append(" | ".join(celdas))
                if sum(map(len, salida)) >= PDF_MAX_CHARS:
                    return "\n".join(salida)[:PDF_MAX_CHARS]
        return "\n".join(salida) if any(":" in linea for linea in salida) else ""


async def _sticker(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    return MediaPart(
        text=(
            "[El lead mandó un sticker — tómalo como gesto/emoción y sigue la"
            " conversación natural; no expliques nada técnico.]"
        )
    )


async def _location(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    loc = msg.location or {}
    detalles = ", ".join(
        str(loc[k]) for k in ("name", "address") if loc.get(k)
    )
    coords = f"lat {loc.get('latitude')}, long {loc.get('longitude')}"
    prefix = f"{detalles} — " if detalles else ""
    return MediaPart(
        text=(
            f"[El lead compartió su ubicación: {prefix}{coords}. Si te dice de"
            " dónde es o ya lo sabes, guarda la zona en la ficha (geo).]"
        )
    )


async def _contacts(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    nombres = ", ".join(msg.contact_names) or "alguien"
    return MediaPart(
        text=(
            f"[El lead compartió una tarjeta de contacto de: {nombres}."
            " Agradécelo y pregunta qué relación tiene con su negocio si aporta.]"
        )
    )


async def _video(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    return MediaPart(
        text=(
            "[El lead mandó un video — NO puedes ver videos todavía."
            f"{_caption_line(msg, 'el video')} Sé honesta y ofrécele que te lo"
            " cuente en texto o con una nota de voz (esas sí las entiendes).]"
        )
    )


async def _fallback(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    return MediaPart(
        text=(
            f"[El lead mandó contenido que no puedes ver (tipo: {msg.type})."
            " Sé honesta: pídele que te lo mande como texto o nota de voz.]"
        )
    )


_HANDLERS = {
    "audio": _audio,
    "image": _image,
    "document": _document,
    "sticker": _sticker,
    "location": _location,
    "contacts": _contacts,
    "video": _video,
    "unsupported": _fallback,
}


async def describe_item(ctx: AppContext, msg: InboundMessage) -> MediaPart:
    """Convierte un ítem no-texto en contenido del turno. Nunca lanza."""
    handler = _HANDLERS.get(msg.type, _fallback)
    try:
        if msg.media_id and msg.type in {"image", "document"}:
            await reservar("imagenes" if msg.type == "image" else "documentos")
        return await handler(ctx, msg)
    except ConsumoBloqueado:
        return MediaPart(text="[Alcanzaste el límite de procesamiento de archivos del periodo. Ofrece revisar los datos esenciales por texto o con una persona.]")
    except Exception as exc:
        logger.warning("media no procesada: tipo=%s clase=%s", msg.type, type(exc).__name__)
        return _honest_failure(msg)
