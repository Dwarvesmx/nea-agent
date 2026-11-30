"""Síntesis opcional para la respuesta comercial ya validada."""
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
MAX_BYTES = 400_000
MAX_CARACTERES = 420


def prefiere_voz(texto: str, entrada_audio: bool) -> bool:
    mensaje = texto.casefold()
    if re.search(r"\b(?:por escrito|en texto|por texto|sin audio|no\b.{0,35}(?:audio|voz))\b", mensaje):
        return False
    preferencia = os.getenv("NEA_VOZ_PREFERENCIA", "solicitud")
    solicita = re.search(r"\b(?:(?:resp[oó]ndeme|cont[eé]stame|d[ií]melo|dime|responde|contesta)\s+(?:con |por |en )?(?:una )?(?:audio|nota de voz)|(?:manda|env[ií]a)(?:me)? (?:un audio|una nota de voz)|por audio|en audio)\b", mensaje)
    return bool(preferencia in {"solicitud", "entrada_audio"} and (solicita or (preferencia == "entrada_audio" and entrada_audio)))


def texto_apto(texto: str) -> bool:
    return bool(0 < len(texto) <= MAX_CARACTERES and not re.search(
        r"\d|[$€]|https?://|www\.|@|\b(?:cotiz\w*|folio\w*|pag\w*|precio\w*|tarifa\w*|"
        r"importe\w*|costo\w*|contrat\w*|confirma\w*|spei|clip|clabe|transferencia|"
        r"anticipo|factura\w*|mensualidad\w*|dep[oó]sito|vigencia|aprob\w*|autoriz\w*|"
        r"cuesta|gratis|gratuito|condicion\w*|aviso\w*|pesos|d[oó]lares)\b", texto, re.I
    ))


async def _convertir(data: bytes, max_segundos: int) -> tuple[bytes, int]:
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

    with TemporaryDirectory(prefix="nea-voz-") as tmp:
        fuente = Path(tmp) / "entrada.mp3"
        ogg = Path(tmp) / "nota.ogg"
        fuente.write_bytes(data)
        async with asyncio.timeout(10):
            duracion = float(await ejecutar("ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mp3",
                                            "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(fuente)))
            if not math.isfinite(duracion) or not 0 < duracion <= max_segundos:
                raise ValueError("duracion")
            await ejecutar("ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-f", "mp3",
                           "-i", str(fuente), "-map", "0:a:0", "-ac", "1", "-c:a", "libopus", "-b:a", "32k", str(ogg))
            info = json.loads(await ejecutar(
                "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,channels:format=duration,format_name", "-of", "json", str(ogg)
            ))
        audio, formato = info["streams"][0], info["format"]
        segundos = float(formato["duration"])
        if audio["codec_name"] != "opus" or audio["channels"] != 1 or formato["format_name"] != "ogg" or not 0 < segundos <= max_segundos:
            raise ValueError("formato")
        if ogg.stat().st_size > MAX_BYTES:
            raise ValueError("tamano")
        return ogg.read_bytes(), math.ceil(segundos)


async def sintetizar(texto: str, despacho: str) -> bytes | None:
    if os.getenv("NEA_VOZ_SALIENTE_ENABLED") != "true" or os.getenv("NEA_VOZ_PROVEEDOR") != "elevenlabs":
        return None
    cuenta = consumo_actual.get()
    voz = os.getenv("NEA_VOZ_ID", "")
    credencial = os.getenv("ELEVENLABS_API_KEY", "")
    if not despacho or not cuenta or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", voz) or not credencial or not texto_apto(texto):
        return None
    try:
        tope = int(os.getenv("NEA_VOZ_MAX_SEGUNDOS", "45"))
        caracteres = int(os.getenv("NEA_VOZ_MAX_CARACTERES_PERIODO", "0"))
        if not 1 <= tope <= 45 or not 0 < caracteres <= 1_000_000 or len(texto) > caracteres:
            return None
        operacion = uuid5(NAMESPACE_URL, f"nea-voz:{cuenta.organizacion}:{despacho}")
        await cuenta.reservar("sintesis_caracteres", len(texto), operacion=operacion, limite_organizacion=caracteres)
        await cuenta.reservar("voz_segundos", tope)
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as cliente:
            async with cliente.stream(
                "POST", f"https://api.elevenlabs.io/v1/text-to-speech/{voz}",
                params={"output_format": "mp3_44100_64"},
                headers={"xi-api-key": credencial, "accept": "audio/mpeg"},
                json={"text": texto, "language_code": "es", "model_id": os.getenv("NEA_VOZ_MODELO", "eleven_flash_v2_5")},
            ) as respuesta:
                if respuesta.status_code != 200:
                    logger.info("voz_fallback proveedor_http=%s", respuesta.status_code)
                    return None
                creditos = respuesta.headers.get("character-cost", "")
                if re.fullmatch(r"[0-9]{1,8}", creditos) and int(creditos) > 0:
                    await cuenta.medir_sintesis("sintesis_creditos_proveedor", int(creditos))
                datos = bytearray()
                async for bloque in respuesta.aiter_bytes():
                    if len(datos) + len(bloque) > 1_000_000:
                        raise ValueError("respuesta_grande")
                    datos.extend(bloque)
        ogg, segundos = await _convertir(bytes(datos), tope)
        await cuenta.medir_sintesis("voz_segundos_generados", segundos)
        return ogg
    except (OSError, ValueError, KeyError, IndexError, ConsumoBloqueado, httpx.HTTPError, TimeoutError) as exc:
        logger.info("voz_fallback etapa=%s", type(exc).__name__)
        return None
    except Exception as exc:
        logger.warning("voz_fallback interno=%s", type(exc).__name__)
        return None
