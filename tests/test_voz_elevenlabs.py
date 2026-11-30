import json
from shutil import which
from subprocess import run
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.consumo import ConsumoBloqueado, consumo_actual
from app.config import Settings, canonical_identity
from app.voz import prefiere_voz, sintetizar, texto_apto


def test_lista_de_voz_independiente_de_atencion_general():
    assert not Settings(_env_file=None).voz_identities
    config = Settings(_env_file=None, nea_voz_allowed_wa_ids="+52 1 5512345678")
    assert canonical_identity("5215512345678") in config.voz_identities
    assert "525512345679" not in config.voz_identities
    assert not config.allowed_identities


def test_modalidad_explicita_y_datos_comerciales_por_escrito(monkeypatch):
    monkeypatch.setenv("NEA_VOZ_PREFERENCIA", "entrada_audio")
    assert prefiere_voz("Respóndeme con una nota de voz", False)
    assert prefiere_voz("¿Puedes orientarme?", True)
    assert not prefiere_voz("Prefiero por escrito", True)
    assert not texto_apto("La propuesta cuesta mil pesos.")
    assert not texto_apto("Folio ABCDEF pendiente.")
    assert texto_apto("Con gusto te explico cómo organizar tu menú.")


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="Requiere herramientas de audio")
async def test_elevenlabs_mock_reserva_convierte_y_no_duplica(monkeypatch, respx_mock):
    for key, value in {
        "NEA_VOZ_SALIENTE_ENABLED": "true", "NEA_VOZ_PROVEEDOR": "elevenlabs",
        "ELEVENLABS_API_KEY": "fixture-only", "NEA_VOZ_ID": "voz_fixture",
        "NEA_VOZ_MAX_CARACTERES_PERIODO": "1000",
    }.items():
        monkeypatch.setenv(key, value)
    mp3 = run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.25",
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
        texto = "Con gusto te explico el alcance general."
        data = await sintetizar(texto, "despacho-fixture")
        assert data and data.startswith(b"OggS") and b"OpusHead" in data[:64]
        assert await sintetizar(texto, "despacho-fixture") is None
        assert proveedor.call_count == 1
        assert json.loads(proveedor.calls[0].request.content)["model_id"] == "eleven_flash_v2_5"
        cuenta.medir_sintesis.assert_any_await("sintesis_creditos_proveedor", 4)
        cuenta.medir_sintesis.assert_any_await("voz_segundos_generados", 1)
    finally:
        consumo_actual.reset(token)
