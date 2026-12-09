# 📊 Monitor de Tokens y Costes - Google AI Pro

Herramienta diseñada para calcular tu consumo real de tokens en Google Antigravity y comparar la equivalencia económica con respecto a las tarifas de API comerciales frente a tu cuota fija mensual de **Google AI Pro / Google One AI Premium (21,99 €/mes)**.

---

## 🚀 Cómo ejecutarlo

### Opción 1: Con doble clic (Modo Fácil)
Haz doble clic en:
```text
ejecutar_monitor.bat
```
Esto mostrará el reporte en la consola (~0.1 s gracias a la caché incremental) y abrirá automáticamente un **panel visual interactivo en tu navegador**.

### Opción 2: Desde PowerShell / Terminal
Abre PowerShell en esta carpeta y ejecuta:

```powershell
# Ver todo el histórico en consola (por defecto):
python monitor.py

# Filtrar únicamente el mes en curso en consola:
python monitor.py --month

# Ver el reporte y abrir el panel HTML en el navegador:
python monitor.py --html

# Forzar auditoría completa desde cero ignorando la caché:
python monitor.py --no-cache

# Salida en JSON estructurado (para automatizaciones):
python monitor.py --json
```

---

## ⚡ Rendimiento, Caché e Integridad

- **Caché incremental (`monitor_ai_tokens_py_v2.json`):** Guarda las métricas base por sesión con firma `(mtime_ns, tamaño)` de cada `.db` y `transcript.jsonl`, reescaneando únicamente las conversaciones nuevas o modificadas en paralelo (~0,08–0,25 s por ejecución habitual).
- **Auditoría completa automática cada 20 usos:** Cada 20 ejecuciones consecutivas (o al usar `--no-cache` o cambiar mapeos en `pricing.json`), realiza una pasada completa de verificación sobre todo `~/.gemini/antigravity/` para garantizar que no falte ningún dato.
- **Detección de enums desconocidos:** Si Antigravity introduce un modelo nuevo sin mapear todavía, el monitor muestra una alerta tanto en consola como en el HTML indicando el `enum` detectado y una sesión de ejemplo.

---

## ⚙️ Añadir futuros modelos sin tocar código (`pricing.json`)

Toda la definición de modelos, colores, badges, palabras clave de settings, programación de tarifas por fechas (`rate_schedule`), tarifas diferenciadas por versión (`enum_rates`) y `protobuf_enums` vive exclusivamente en `pricing.json`. Para añadir o ajustar un modelo en el futuro, basta con editar `pricing.json`: `monitor.py` invalidará la caché automáticamente al detectar cambios en el mapeo y actualizará CLI, gráficas Chart.js y tarjetas HTML al instante.
