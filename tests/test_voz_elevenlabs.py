import json
from shutil import which
from subprocess import run
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.consumo import ConsumoBloqueado, consumo_actual
from app.turn import _metadatos_salida
from app.voz import _segmentos, sintetizar


@pytest.mark.parametrize("formato", ["texto", "voz", "mixta"])
def test_el_modelo_elige_formato_sin_reinterpretar_el_texto(formato):
    runtime = SimpleNamespace()
    texto = "El pago único es de $1,799 MXN. Esta es la cotización."
    assert _metadatos_salida(f"AGENDA: conversar\nENTREGA: {formato}\n{texto}", runtime) == texto
    assert runtime.formato_salida == formato
    assert runtime.decision_agenda == "conversar"


def test_segmentos_conservan_todo_el_contenido():
    texto = "Valor: 19 pesos. " * 350
    partes = list(_segmentos(texto, 5000))
    assert len(partes) == 2 and "".join(partes) == texto


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="Requiere herramientas de audio")
async def test_elevenlabs_mock_reserva_convierte_y_no_duplica(monkeypatch, respx_mock):
    for key, value in {
        "NEA_VOZ_SALIENTE_ENABLED": "true", "NEA_VOZ_PROVEEDOR": "elevenlabs",
        "ELEVENLABS_API_KEY": "fixture-only", "NEA_VOZ_ID": "voz_fixture",
        "NEA_VOZ_MAX_CARACTERES_PERIODO": "1000",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NEA_VOZ_ALLOWED_WA_IDS", "")
    monkeypatch.setenv("NEA_VOZ_MAX_SEGUNDOS", "45")
    mp3 = run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=55",
               "-f", "mp3", "pipe:1"], capture_output=True, check=True, timeout=7).stdout
    proveedor = respx_mock.post("https://api.elevenlabs.io/v1/text-to-speech/voz_fixture").respond(
        200, content=mp3, headers={"character-cost": "4"}
    )
    operaciones = set()

    async def reservar(recurso, unidades, *, operacion=None, **kwargs):
        if operacion in operaciones:
            raise ConsumoBloqueado("sintesis:ya_reservada")
        if operacion:
            operaciones.add(operacion)

    cuenta = SimpleNamespace(organizacion="org_fixture", reservar=AsyncMock(side_effect=reservar), medir_sintesis=AsyncMock())
    token = consumo_actual.set(cuenta)
    try:
        texto = "Te explico la propuesta de $1,799 MXN sin mensualidad. " * 10
        data = await sintetizar(texto, "despacho-fixture")
        assert data and data.startswith(b"OggS") and b"OpusHead" in data[:64]
        assert await sintetizar(texto, "despacho-fixture") is None
        assert proveedor.call_count == 1
        assert json.loads(proveedor.calls[0].request.content)["model_id"] == "eleven_flash_v2_5"
        cuenta.medir_sintesis.assert_any_await("sintesis_creditos_proveedor", 4)
        segundos = cuenta.medir_sintesis.await_args.args[1]
        assert segundos > 45
        cuenta.reservar.assert_any_await("voz_segundos", segundos)
        assert json.loads(proveedor.calls[0].request.content)["text"] == texto
        proveedor.respond(503)
        assert await sintetizar(texto, "despacho-proveedor-caido") is None
    finally:
        consumo_actual.reset(token)
