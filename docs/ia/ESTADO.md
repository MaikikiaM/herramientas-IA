# ESTADO DEL PROYECTO: Herramientas-IA

**Última actualización:** 09/12/2026
**Responsable:** MaikikiaM / Antigravity AI

## 1. Misión y Alcance
Repositorio central de herramientas, habilidades globales, scripts de seguridad, automatización de autoguardado y plantillas base de Antigravity. Proporciona la infraestructura operativa que comparten todos los demás proyectos.

## 2. Arquitectura y Componentes
- `global/`: Protocolo maestro `AGENTS.md`, configuración `hooks.json`, scripts de seguridad (`guardia-rutas.ps1`, `autosave.ps1`) y catálogo de 8 habilidades (`skills/`).
- `tools/`:
  - `Monitor-AI-Tokens/`: Monitor de consumo de tokens y costes (`monitor.py` + `pricing.json` v2 100% dinámico sin editar código para futuros modelos). Soporta todos los modelos configurados, detección automática de enums desconocidos, `rate_schedule` temporal, `enum_rates`, caché incremental `(mtime_ns, tamaño)` en ~0,08 s y auditoría completa automática cada 20 ejecuciones (~4,2 s).
  - `md-a-pdf/`: Motor de compilación headless Markdown a PDF.
  - `visor-3d-html/`: Generador de visores 3D Three.js táctiles para Android.
  - `precios-ia/`: Calculadoras de precios de modelos Gemini y consumo.
- `plantillas/`: Plantillas base (`AGENTS.md`, `ESTADO.md`, `registro.txt`, `.gitignore`).

## 3. Estado de Compilación y Automatización
- Hooks `PreToolUse` y `Stop` validados y activos.
- Accesos directos de escritorio apuntando a `Herramientas-IA\tools\Monitor-AI-Tokens` (usando `python.exe` firmado, compatible con Windows Smart App Control `On`).
- Scripts de sincronización Git con verificación estricta de secretos y binarios pesados.

## 4. Tareas Prioritarias Inmediatas
- [x] Configuración inicial e instalación en `~/.gemini/config/`.
- [x] Enlace remoto con repositorio de GitHub (`Herramientas-IA`).
- [x] Migración de `Monitor-AI-Tokens` a `pricing.json` v2 dinámico + caché incremental + reescaneo completo 20/20.
