import hashlib
import hmac
import json
from time import time
from uuid import uuid4

import pytest

SECRET = "laboratorio-admin-separado-000000000000"
PATH = "/vocero/admin/interpretar"


def solicitud(**cambios):
    datos = {"turno": str(uuid4()), "emitido": int(time()), "consulta": "¿Qué revisar?",
             "contexto": '{"pendientes": 2}'}
    datos.update(cambios)
    cuerpo = json.dumps(datos).encode()
    firma = hmac.new(SECRET.encode(), cuerpo, hashlib.sha256).hexdigest()
    return cuerpo, {"X-Admin-Signature": f"sha256={firma}"}


@pytest.mark.asyncio
async def test_interpretacion_administrativa_aisla_credenciales_y_duplicados(client, ctx, monkeypatch):
    llamadas = []

    async def interpretar(turno, proveedor, modelo, clave):
        llamadas.append((turno.consulta, proveedor, modelo, clave))
        return {"texto": "Revisa las dos gestiones", "entrada": 100, "salida": 20}

    monkeypatch.setattr("app.admin_ejecutivo.interpretar", interpretar)
    cuerpo, cabecera = solicitud()
    assert (await client.post(PATH, content=cuerpo, headers=cabecera)).status_code == 503
    for nombre, valor in {
        "LUKAS_ADMIN_AI_SECRET": SECRET, "LUKAS_ADMIN_AI_KEY": "clave-sintetica",
        "LUKAS_ADMIN_PROVEEDOR": "openrouter", "LUKAS_ADMIN_MODELO": "modelo-administrativo",
    }.items():
        monkeypatch.setenv(nombre, valor)
    firma_asesor = hmac.new(b"test-key", cuerpo, hashlib.sha256).hexdigest()
    assert (await client.post(PATH, content=cuerpo, headers={"X-Admin-Signature": firma_asesor})).status_code == 401
    cuerpo_viejo, firma_vieja = solicitud(emitido=int(time()) - 61)
    assert (await client.post(PATH, content=cuerpo_viejo, headers=firma_vieja)).status_code == 409
    assert (await client.post(PATH, content=cuerpo, headers=cabecera)).json()["texto"] == "Revisa las dos gestiones"
    assert (await client.post(PATH, content=cuerpo, headers=cabecera)).status_code == 409
    assert llamadas == [("¿Qué revisar?", "openrouter", "modelo-administrativo", "clave-sintetica")]
    assert ctx.llm.calls == []
