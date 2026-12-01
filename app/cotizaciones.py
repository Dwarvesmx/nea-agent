"""Proyección de búsqueda sobre las cotizaciones autorizadas del hilo."""
from datetime import date, datetime, timezone, tzinfo
from decimal import Decimal, InvalidOperation
import re
import unicodedata
from typing import Any


def _normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFD", texto.casefold())
    return " ".join(re.findall(r"\w+", "".join(c for c in texto if not unicodedata.combining(c))))


def buscar_cotizaciones(cotizaciones: list[dict], filtros: dict, zona: tzinfo) -> dict[str, Any]:
    texto = filtros.get("texto", "")
    folio = filtros.get("folio", "").strip().lower()
    if folio and not re.fullmatch(r"[0-9a-f]{6}(?:[0-9a-f]{2})?", folio):
        raise ValueError("folio")
    desde = date.fromisoformat(filtros["desde"]) if filtros.get("desde") else None
    hasta = date.fromisoformat(filtros["hasta"]) if filtros.get("hasta") else None
    if desde and hasta and desde > hasta:
        raise ValueError("fechas")
    importe = None
    if "importeMXN" in filtros:
        try:
            importe = Decimal(str(filtros["importeMXN"])) * 100
            if not importe.is_finite() or importe < 0 or importe != importe.to_integral_value():
                raise ValueError("importe")
        except InvalidOperation as e:
            raise ValueError("importe") from e
    estado = filtros.get("estado")
    version = filtros.get("version")
    orden = filtros.get("orden")
    if orden not in (None, "primera", "ultima", "menor_importe", "mayor_importe"):
        raise ValueError("orden")
    palabras = _normalizar(texto).split()
    encontrados = []
    for q in cotizaciones:
        id_cotizacion = q.get("id")
        if not isinstance(id_cotizacion, str) or (folio and not id_cotizacion.lower().startswith(folio)):
            continue
        if (estado and q.get("estado") != estado) or (version is not None and q.get("version") != version):
            continue
        snapshot = q.get("snapshot") or {}
        unico = snapshot.get("unico")
        if importe is not None and unico != importe:
            continue
        fecha_ingreso = q.get("created_at")
        fecha = None
        creacion = None
        if isinstance(fecha_ingreso, str):
            try:
                marca = datetime.fromisoformat(fecha_ingreso.replace("Z", "+00:00"))
                marca = marca if marca.tzinfo else marca.replace(tzinfo=timezone.utc)
                fecha = marca.astimezone(zona).date()
                creacion = marca.timestamp()
            except ValueError:
                pass
        if (desde and (not fecha or fecha < desde)) or (hasta and (not fecha or fecha > hasta)):
            continue
        proyecto = q.get("proyecto") or snapshot.get("especial") or ""
        productos = [c.get("producto") or {} for c in snapshot.get("conceptos") or []]
        servicios = [str(p["nombre"]) for p in productos if p.get("nombre")]
        detalles = [str(p.get("descripcion") or "") for p in productos]
        detalles.extend(str(c) for p in productos for c in p.get("caracteristicas") or [])
        pendientes = [str(p.get("descripcion") or "") for p in snapshot.get("pendientes") or []]
        indice = _normalizar(" ".join([proyecto, *servicios, *detalles, *pendientes]))
        if not all(p in indice for p in palabras):
            continue
        encontrados.append({
            "cotizacionId": id_cotizacion, "folio": q.get("folio") or id_cotizacion[:8],
            "version": q.get("version"), "estado": q.get("estado"),
            "proyecto": proyecto[:160], "servicios": [s[:100] for s in (servicios + pendientes)[:5]],
            "fecha": fecha.isoformat() if fecha else None,
            "unico": unico, "mensual": snapshot.get("mensual"),
            "_creacion": creacion,
        })
    if orden and encontrados and not (folio and len(encontrados) > 1):
        campo = "_creacion" if orden in {"primera", "ultima"} else "unico"
        candidatos = [q[campo] for q in encontrados if q[campo] is not None and q[campo] != ""]
        if candidatos:
            elegido = (min if orden in {"primera", "menor_importe"} else max)(candidatos)
            encontrados = [q for q in encontrados if q[campo] == elegido]
    return _resultado(encontrados)


def _resultado(encontrados: list[dict]) -> dict[str, Any]:
    return {
        "coincidencias": len(encontrados),
        "cotizaciones": [{k: v for k, v in q.items() if k != "_creacion"} for q in encontrados[:8]],
    }
