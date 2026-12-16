"""Síntesis de la respuesta acreditada, con recuperación por texto."""
import asyncio
import json
import logging
import math
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

import httpx

from app.consumo import ConsumoBloqueado, consumo_actual

logger = logging.getLogger("nea.voz")
MAX_NOTA_BYTES = 16 * 1024 * 1024  # Capacidad de audio WhatsApp, también aplicada en Vocero.
# La fuente MP3 usa 64 kbit/s y la nota Opus usa 32 kbit/s.
MAX_FUENTE_BYTES = MAX_NOTA_BYTES * 2
LIMITES_MODELO = {
    "eleven_flash_v2_5": 40_000, "eleven_turbo_v2_5": 40_000,
    "eleven_flash_v2": 30_000, "eleven_turbo_v2": 30_000,
    "eleven_multilingual_v2": 10_000, "eleven_multilingual_v1": 10_000,
    "eleven_v3": 5_000,
}


def disponible() -> bool:
    return bool(
        os.getenv("NEA_VOZ_SALIENTE_ENABLED") == "true"
        and os.getenv("NEA_VOZ_PROVEEDOR") == "elevenlabs"
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", os.getenv("NEA_VOZ_ID", ""))
        and os.getenv("ELEVENLABS_API_KEY")
    )


def _segmentos(texto: str, limite: int):
    while len(texto) > limite:
        corte = max(texto.rfind(" ", 0, limite), texto.rfind("\n", 0, limite))
        corte = corte + 1 if corte > 0 else limite
        yield texto[:corte]
        texto = texto[corte:]
    if texto:
        yield texto


async def _convertir(partes: list[bytes]) -> tuple[bytes, int]:
    async def ejecutar(*args: str) -> bytes:
        p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            salida, _ = await p.communicate()
            if p.returncode:
                raise ValueError("conversion")
            return salida
        finally:
            if p.returncode is None:
                p.kill()
                await p.wait()

    with TemporaryDirectory(prefix="nea-voz-") as carpeta:
        tmp = Path(carpeta)
        lista = tmp / "lista.txt"
        archivos = []
        for indice, data in enumerate(partes):
            fuente = tmp / f"parte-{indice}.mp3"
            fuente.write_bytes(data)
            archivos.append(f"file '{fuente.name}'")
        lista.write_text("\n".join(archivos), encoding="ascii")
        ogg = tmp / "nota.ogg"
        await ejecutar("ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-f", "concat",
                       "-safe", "1", "-i", str(lista), "-map", "0:a:0", "-ac", "1", "-c:a", "libopus",
                       "-b:a", "32k", "-vbr", "off", str(ogg))
        info = json.loads(await ejecutar(
            "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
            "stream=codec_name,channels:format=duration,format_name", "-of", "json", str(ogg)
        ))
        audio, formato = info["streams"][0], info["format"]
        segundos = float(formato["duration"])
        if (audio["codec_name"] != "opus" or audio["channels"] != 1 or formato["format_name"] != "ogg"
                or not math.isfinite(segundos) or segundos <= 0 or ogg.stat().st_size > MAX_NOTA_BYTES):
            raise ValueError("formato_o_tamano")
        return ogg.read_bytes(), math.ceil(segundos)


async def sintetizar(texto: str, despacho: str, *, timeout: float = 45.0) -> bytes | None:
    cuenta = consumo_actual.get()
    if not despacho or cuenta is None or not disponible() or not texto.strip():
        return None
    try:
        caracteres = int(os.getenv("NEA_VOZ_MAX_CARACTERES_PERIODO", "0"))
        if caracteres < len(texto):
            return None
        operacion = uuid5(NAMESPACE_URL, f"nea-voz:{cuenta.organizacion}:{despacho}")
        await cuenta.reservar("sintesis_caracteres", len(texto), operacion=operacion, limite_organizacion=caracteres)
        modelo = os.getenv("NEA_VOZ_MODELO", "eleven_flash_v2_5")
        voz = os.environ["NEA_VOZ_ID"]
        credencial = os.environ["ELEVENLABS_API_KEY"]
        partes = []
        restante = MAX_FUENTE_BYTES
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as cliente:
                for segmento in _segmentos(texto, LIMITES_MODELO.get(modelo, len(texto))):
                    async with cliente.stream(
                        "POST", f"https://api.elevenlabs.io/v1/text-to-speech/{voz}",
                        params={"output_format": "mp3_44100_64"},
                        headers={"xi-api-key": credencial, "accept": "audio/mpeg"},
                        json={"text": segmento, "language_code": "es", "model_id": modelo},
                    ) as respuesta:
                        if respuesta.status_code != 200:
                            logger.info("voz_fallback proveedor_http=%s", respuesta.status_code)
                            return None
                        creditos = respuesta.headers.get("character-cost", "")
                        if creditos.isascii() and creditos.isdecimal() and int(creditos) > 0:
                            await cuenta.medir_sintesis("sintesis_creditos_proveedor", int(creditos))
                        datos = bytearray()
                        async for bloque in respuesta.aiter_bytes():
                            restante -= len(bloque)
                            if restante < 0:
                                raise ValueError("respuesta_grande")
                            datos.extend(bloque)
                        partes.append(bytes(datos))
            ogg, segundos = await _convertir(partes)
        await cuenta.medir_sintesis("voz_segundos_generados", segundos)
        await cuenta.reservar("voz_segundos", segundos)
        return ogg
    except (OSError, ValueError, KeyError, IndexError, ConsumoBloqueado, httpx.HTTPError, TimeoutError) as exc:
        logger.info("voz_fallback etapa=%s", type(exc).__name__)
        return None
    except Exception as exc:
        logger.warning("voz_fallback interno=%s", type(exc).__name__)
        return None
