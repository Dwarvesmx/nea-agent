# Nea · Candidato LUK-AS01

Etiqueta propuesta `2.0.2-lukas01-rc.1-<sha7>` para Linux amd64. El build usa `SOURCE_COMMIT` y `NEA_VERSION=2.0.2-lukas01-rc.1`. La migración aditiva `011_consumo_comercial.sql` se aplica al inicio; conservarla al revertir el binario. `ffmpeg` (incluye ffprobe) y `poppler-utils` se instalan durante el build Debian. El runtime sigue con UID/GID 10001.

Para comprobar el runtime final, montar `scripts/check-luk-as01-linux.py` como `/qa/check.py` y la nota sintética en `/qa/voz.ogg`, ambos de solo lectura. Ejecutar con `--network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --env PYTHONPATH=/app --entrypoint python` y argumento `/qa/check.py`. No usar el entrypoint normal. El script registra versiones, cuota de tamaño/duración, conversión y procesamiento PDF utilizando las funciones de Nea, y comprueba la limpieza de temporales. STT se simula. El arnés coordinado de builds y piloto se documenta en el repositorio de Vocero, `docs/modonext/LUK_AS01_RELEASE.md`.

Para el piloto usar el modelo de chat vigente y un STT compatible en `LLM_TRANSCRIBE_MODEL`, con `ZERNIO_DEV_PDF_VISION` y `NEA_CONSUMO_LIMITES` revisados en el entorno autorizado. La lista de permitidos solo protege al piloto si se acredita que el despacho no pasa por la excepción de atención comercial general y que no hay trabajos de seguimiento ajenos. Voz saliente, búsqueda abierta y proveedores automáticos permanecen deshabilitados.

La traza de rechazo comercial agrega `traza_crm`, un UUID generado por Vocero. No se registran argumentos, credenciales ni texto privado. La causa exacta de los 422 históricos requiere evidencia que no está disponible.
