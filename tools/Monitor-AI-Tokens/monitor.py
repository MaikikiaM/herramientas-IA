#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google AI Pro - Monitor de Tokens y Costes (Hub de Rendimiento Analítico)
Motor dinámico dirigido 100% por pricing.json v2, con caché incremental
(mtime + tamaño), detección automática de enums protobuf desconocidos y
reescaneo completo de verificación automático cada 20 ejecuciones.
"""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import glob
import hashlib
import html as html_lib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import webbrowser


class Colors:
    CYAN = '\033[96m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    BLUE = '\033[94m'
    MAGENTA = '\033[95m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    RESET = '\033[0m'

    @classmethod
    def disable(cls):
        cls.CYAN = ''
        cls.GREEN = ''
        cls.YELLOW = ''
        cls.RED = ''
        cls.BLUE = ''
        cls.MAGENTA = ''
        cls.BOLD = ''
        cls.DIM = ''
        cls.RESET = ''


if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        pass


FULL_RESCAN_INTERVAL = 20
_LOCAL_TZ = datetime.now().astimezone().tzinfo
_MONTH_NAMES_ES = {
    "01": "Ene", "02": "Feb", "03": "Mar", "04": "Abr",
    "05": "May", "06": "Jun", "07": "Jul", "08": "Ago",
    "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dic",
}
_FORBIDDEN_DIRS = (
    os.path.normpath(os.path.expanduser(r"~\Marta")).lower(),
    os.path.normpath(os.path.expanduser(r"~\Zomboid")).lower(),
    os.path.normpath(os.path.expanduser(r"~\Copia de seguridad antiguo ordenador")).lower(),
)

_RE_MODEL_CHANGE = re.compile(
    r'changed setting `model selection` from .*? to (.*?)\.\s*(?:no need|$)'
)
_RE_USER_REQ = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
_RE_FASE = re.compile(
    r'\[?FASE\s+(\d+):?\s*([^\|\]\n]+)[^\]\n]*\]?\s*\r?\n+Hitos?:?\s*([^\r\n]+)',
    re.IGNORECASE,
)
_RE_DATE_DMY = re.compile(r'(\d{2})/(\d{2})/(\d{4})')


def _is_forbidden_path(path_str):
    norm = os.path.normpath(path_str).lower()
    return any(norm == bad or norm.startswith(bad + os.sep) for bad in _FORBIDDEN_DIRS)


def format_tokens(n):
    if n >= 1_000_000_000:
        return f"{n / 1_000_000:.0f} millones"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f} M"
    if n >= 1_000:
        return f"{n / 1_000:.1f} k"
    return str(n)


def _hex_with_alpha(color_str, alpha):
    s = (color_str or '').strip()
    if s.startswith('#') and len(s) == 7:
        try:
            r = int(s[1:3], 16)
            g = int(s[3:5], 16)
            b = int(s[5:7], 16)
            return f"rgba({r},{g},{b},{alpha:.2f})"
        except ValueError:
            pass
    return s or f"rgba(56,189,248,{alpha:.2f})"


def parse_iso_date(date_str):
    """Parse ISO-8601 UTC/offset timestamps cleanly into local datetime (~3-5x faster than regex+strptime)."""
    if not date_str or len(date_str) < 19:
        return None
    try:
        s = date_str
        if s[-1] == 'Z':
            s = s[:-1] + '+00:00'
        dot = s.find('.')
        if dot != -1:
            plus = s.find('+', dot)
            minus = s.find('-', dot)
            tz_pos = plus if plus != -1 else minus
            frac = s[dot + 1:tz_pos] if tz_pos != -1 else s[dot + 1:]
            tz_suf = s[tz_pos:] if tz_pos != -1 else ''
            s = f"{s[:dot]}.{frac[:6].ljust(6, '0')}{tz_suf}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(_LOCAL_TZ)
        return dt
    except Exception:
        return None


def _default_pricing():
    return {
        "schema_version": 2,
        "currency": "EUR",
        "usd_to_eur_rate": 0.92,
        "subscription": {"name": "Google AI Pro (Google One AI Premium)", "monthly_cost_eur": 21.99},
        "primary_model": "gemini_flash",
        "default_chat_model": "gemini_flash",
        "default_subagent_model": "flash_sub",
        "models": {
            "gemini_flash": {
                "key": "flash",
                "display_name": "Gemini 3.8 Flash",
                "short_label": "3.x Flash",
                "chart_label": "3.x Flash (Chat)",
                "icon": "⚡",
                "family": "gemini3",
                "order": 10,
                "color": "#38bdf8",
                "split_cache_new_in_bars": True,
                "always_visible": True,
                "show_comparative": True,
                "show_in_pricing_cards": True,
                "cost_per_million_input_usd": 0.75,
                "cost_per_million_output_usd": 3.75,
                "cost_per_million_cached_usd": 0.075,
                "protobuf_enums": [1050, 1071, 1072, 1298, 1318, 1319],
                "settings_keywords": ["flash"],
                "pricing_notes": "Tarifa estándar Flash",
            }
        },
    }


def load_pricing(pricing_path=None):
    if not pricing_path:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        pricing_path = os.path.join(base_dir, 'pricing.json')
    if os.path.exists(pricing_path):
        try:
            with open(pricing_path, 'r', encoding='utf-8') as f:
                return json.load(f), pricing_path
        except Exception as e:
            print(f"Aviso: No se pudo leer {pricing_path}: {e}")
    return _default_pricing(), pricing_path


class ModelRegistry:
    def __init__(self, pricing):
        self.pricing = pricing
        self.rate_eur = float(pricing.get("usd_to_eur_rate", 0.92))
        sub = pricing.get("subscription", {})
        self.sub_name = sub.get("name", "Google AI Pro")
        self.monthly_sub_eur = float(sub.get("monthly_cost_eur", 21.99))

        raw_models = pricing.get("models", {})
        ordered = []
        fp_hash = hashlib.sha256()

        for cfg_id, cfg in raw_models.items():
            if not isinstance(cfg, dict):
                continue
            c = dict(cfg)
            key = c.get("key") or cfg_id
            c["key"] = key
            c.setdefault("display_name", cfg_id)
            c.setdefault("short_label", c["display_name"])
            c.setdefault("chart_label", c["display_name"])
            c.setdefault("icon", "🔹")
            c.setdefault("family", "")
            c.setdefault("order", 100)
            c.setdefault("color", "#38bdf8")
            c.setdefault("cache_color", _hex_with_alpha(c["color"], 0.55))
            c.setdefault("new_color", _hex_with_alpha(c["color"], 0.90))
            c.setdefault("new_border_color", c["color"])
            c.setdefault("cost_color", c["color"])
            c.setdefault("badge_bg", _hex_with_alpha(c["color"], 0.15))
            c.setdefault("badge_color", c["color"])
            c.setdefault("badge_border", _hex_with_alpha(c["color"], 0.35))
            c.setdefault("pricing_badge", "Tarifa API")
            c.setdefault("split_cache_new_in_bars", False)
            c.setdefault("always_visible", False)
            c.setdefault("show_comparative", False)
            c.setdefault("show_in_pricing_cards", True)
            c.setdefault("cost_per_million_input_usd", 0.0)
            c.setdefault("cost_per_million_output_usd", 0.0)
            c.setdefault("cost_per_million_cached_usd", 0.0)
            c.setdefault("rate_schedule", [])
            c.setdefault("enum_rates", {})
            c.setdefault("protobuf_enums", [])
            c.setdefault("agent_names", [])
            c.setdefault("settings_keywords", [])
            c.setdefault("pricing_notes", "")
            ordered.append((cfg_id, key, c))

            fp_hash.update(f"{cfg_id}|{key}|{c['protobuf_enums']}|{c['agent_names']}|{c['settings_keywords']}".encode('utf-8'))

        ordered.sort(key=lambda item: (int(item[2]["order"]), item[1]))

        self.ordered_models = ordered
        self.by_key = {k: c for _, k, c in ordered}
        self.by_cfg_id = {cid: c for cid, _, c in ordered}

        def resolve_key(ref_id):
            if ref_id in self.by_cfg_id:
                return self.by_cfg_id[ref_id]["key"]
            if ref_id in self.by_key:
                return ref_id
            return ordered[0][1] if ordered else "flash"

        self.primary_key = resolve_key(pricing.get("primary_model", "gemini_flash"))
        self.default_chat_key = resolve_key(pricing.get("default_chat_model", self.primary_key))
        self.default_subagent_key = resolve_key(pricing.get("default_subagent_model", "flash_sub"))

        self.enum_to_key = {}
        self.agent_to_key = {}
        keyword_rules = []
        for _, key, c in ordered:
            for eid in c["protobuf_enums"]:
                self.enum_to_key[int(eid)] = key
            for ag in c["agent_names"]:
                self.agent_to_key[str(ag).strip().lower()] = key
            for kw in c["settings_keywords"]:
                kl = str(kw).strip().lower()
                if kl:
                    keyword_rules.append((kl, key))

        # Match specific/longer keywords before default fallback
        keyword_rules.sort(key=lambda item: (item[1] == self.default_chat_key, -len(item[0])))
        self.keyword_rules = keyword_rules
        self.schema_fingerprint = fp_hash.hexdigest()[:16]

    def effective_rates(self, model_key, day_str=None, enum_id=0):
        cfg = self.by_key.get(model_key) or self.by_key.get(self.default_chat_key)
        if not cfg:
            return (0.75, 3.75, 0.075)
        if enum_id:
            er = cfg["enum_rates"].get(str(enum_id))
            if isinstance(er, dict):
                return (
                    float(er.get("input_usd", cfg["cost_per_million_input_usd"])),
                    float(er.get("output_usd", cfg["cost_per_million_output_usd"])),
                    float(er.get("cached_usd", cfg["cost_per_million_cached_usd"])),
                )
        sched = cfg["rate_schedule"]
        if sched and day_str and len(day_str) >= 10 and day_str[4] == '-':
            d = day_str[:10]
            for rp in sched:
                f_ok = not rp.get("effective_from") or d >= rp["effective_from"]
                t_ok = not rp.get("effective_to") or d <= rp["effective_to"]
                if f_ok and t_ok:
                    return (
                        float(rp.get("input_usd", cfg["cost_per_million_input_usd"])),
                        float(rp.get("output_usd", cfg["cost_per_million_output_usd"])),
                        float(rp.get("cached_usd", cfg["cost_per_million_cached_usd"])),
                    )
        return (
            float(cfg["cost_per_million_input_usd"]),
            float(cfg["cost_per_million_output_usd"]),
            float(cfg["cost_per_million_cached_usd"]),
        )


def eval_hypothetical_cost(in_tok, out_tok, cache_tok, r_in, r_out, r_cac, rate_eur):
    usd = (
        (in_tok * r_in / 1_000_000.0)
        + (out_tok * r_out / 1_000_000.0)
        + (cache_tok * r_cac / 1_000_000.0)
    )
    no_cac_usd = (
        ((in_tok + cache_tok) * r_in / 1_000_000.0)
        + (out_tok * r_out / 1_000_000.0)
    )
    return usd, usd * rate_eur, (no_cac_usd - usd) * rate_eur


# --- Protobuf wire-format fast helpers (zero list-of-tuples allocation) ---

def _read_pb_varint(buf, pos, n):
    b = buf[pos]
    pos += 1
    if b < 0x80:
        return b, pos
    val = b & 0x7F
    shift = 7
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if b < 0x80:
            return val, pos
        shift += 7
    return val, pos


def _skip_pb_field(buf, pos, n, wt):
    if wt == 0:
        _, pos = _read_pb_varint(buf, pos, n)
        return pos
    if wt == 2:
        ln, pos = _read_pb_varint(buf, pos, n)
        return pos + ln
    if wt == 1:
        return pos + 8
    if wt == 5:
        return pos + 4
    return n


def _extract_exec_step_model(buf):
    end_step = None
    model_id = None
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_pb_varint(buf, pos, n)
        fno = tag >> 3
        wt = tag & 0x07
        if fno == 3 and wt == 0:
            end_step, pos = _read_pb_varint(buf, pos, n)
        elif fno == 10 and wt == 2:
            ln2, pos = _read_pb_varint(buf, pos, n)
            end2 = min(n, pos + ln2)
            p2 = pos
            pos = end2
            while p2 < end2:
                tag2, p2 = _read_pb_varint(buf, p2, end2)
                f2 = tag2 >> 3
                wt2 = tag2 & 0x07
                if f2 == 1 and wt2 == 0:
                    model_id, p2 = _read_pb_varint(buf, p2, end2)
                elif f2 == 1 and wt2 == 2:
                    ln3, p2 = _read_pb_varint(buf, p2, end2)
                    end3 = min(end2, p2 + ln3)
                    p3 = p2
                    p2 = end3
                    while p3 < end3:
                        tag3, p3 = _read_pb_varint(buf, p3, end3)
                        if (tag3 >> 3) == 1 and (tag3 & 0x07) == 0:
                            model_id, p3 = _read_pb_varint(buf, p3, end3)
                        else:
                            p3 = _skip_pb_field(buf, p3, end3, tag3 & 0x07)
                else:
                    p2 = _skip_pb_field(buf, p2, end2, wt2)
        else:
            pos = _skip_pb_field(buf, pos, n, wt)
    return end_step, model_id


def _extract_step_metadata(buf):
    model_11 = None
    usage_mid = None
    in_t = 0
    out_t = 0
    cac_t = 0
    has_usage = False
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_pb_varint(buf, pos, n)
        fno = tag >> 3
        wt = tag & 0x07
        if fno == 11 and wt == 0:
            model_11, pos = _read_pb_varint(buf, pos, n)
        elif fno == 9 and wt == 2:
            has_usage = True
            ln2, pos = _read_pb_varint(buf, pos, n)
            end2 = min(n, pos + ln2)
            p2 = pos
            pos = end2
            while p2 < end2:
                tag2, p2 = _read_pb_varint(buf, p2, end2)
                wt2 = tag2 & 0x07
                if wt2 == 0:
                    v2, p2 = _read_pb_varint(buf, p2, end2)
                    f2 = tag2 >> 3
                    if f2 == 1:
                        usage_mid = v2
                    elif f2 == 2:
                        in_t = v2
                    elif f2 == 3:
                        out_t = v2
                    elif f2 == 5:
                        cac_t = v2
                else:
                    p2 = _skip_pb_field(buf, p2, end2, wt2)
        else:
            pos = _skip_pb_field(buf, pos, n, wt)
    return model_11, usage_mid, in_t, out_t, cac_t, has_usage


def _open_sqlite_ro(db_path):
    uri = 'file:' + urllib.parse.quote(db_path.replace('\\', '/'), safe='/:') + '?mode=ro'
    try:
        return sqlite3.connect(uri, uri=True, timeout=2.0)
    except Exception:
        return sqlite3.connect(db_path, timeout=2.0)


def load_known_projects():
    projects = {}
    cfg_dir = os.path.expanduser('~/.gemini/config/projects')
    if not os.path.exists(cfg_dir):
        return projects
    for p in glob.glob(os.path.join(cfg_dir, '*.json')):
        try:
            with open(p, 'r', encoding='utf-8') as f:
                data = json.load(f)
            name = data.get('name', '')
            if not name:
                continue
            pid = os.path.splitext(os.path.basename(p))[0]
            projects[pid] = name
            for res in data.get('projectResources', {}).get('resources', []):
                uri = res.get('folderUri') or res.get('gitFolder', {}).get('folderUri', '')
                if uri:
                    parsed = urllib.parse.unquote(uri.replace('file:///', '').replace('file://', ''))
                    projects[os.path.normpath(parsed).lower()] = name
        except Exception:
            pass
    return projects


def find_workspace_folders():
    ws_folders = defaultdict(list)
    cfg_dir = os.path.expanduser('~/.gemini/config/projects')
    if not os.path.exists(cfg_dir):
        return ws_folders
    for p in glob.glob(os.path.join(cfg_dir, '*.json')):
        try:
            with open(p, 'r', encoding='utf-8') as f:
                data = json.load(f)
            name = data.get('name', '')
            if not name:
                continue
            for res in data.get('projectResources', {}).get('resources', []):
                uri = res.get('folderUri') or res.get('gitFolder', {}).get('folderUri', '')
                if uri:
                    parsed = os.path.normpath(
                        urllib.parse.unquote(uri.replace('file:///', '').replace('file://', ''))
                    )
                    if os.path.exists(parsed) and not _is_forbidden_path(parsed):
                        ws_folders[name].append(parsed)
        except Exception:
            pass
    return ws_folders


def load_db_metadata(proj_map):
    db_path = os.path.expanduser('~/.gemini/antigravity/conversation_summaries.db')
    conv_meta = {}
    if not os.path.exists(db_path):
        return conv_meta
    conn = None
    try:
        conn = _open_sqlite_ro(db_path)
        cur = conn.cursor()
        cur.execute(
            'SELECT conversation_id, title, workspace_uris, project_id, parent_conversation_id, agent_name '
            'FROM conversation_summaries'
        )
        for cid, title, uris, pid, parent_cid, agent_name in cur.fetchall():
            ws_name = proj_map.get(pid)
            if not ws_name and uris:
                try:
                    for u in json.loads(uris):
                        parsed = urllib.parse.unquote(u.replace('file:///', '').replace('file://', ''))
                        norm = os.path.normpath(parsed).lower()
                        if norm in proj_map:
                            ws_name = proj_map[norm]
                            break
                except Exception:
                    pass
            conv_meta[cid] = {
                'title': (title or '').strip(),
                'workspace': ws_name,
                'parent_conversation_id': (parent_cid or '').strip(),
                'agent_name': (agent_name or '').strip(),
            }
        try:
            cur.execute('SELECT conversation_id, parent_id FROM conversation_parents')
            for cid, par in cur.fetchall():
                par = (par or '').strip()
                if not cid or not par:
                    continue
                if cid not in conv_meta:
                    conv_meta[cid] = {
                        'title': '',
                        'workspace': None,
                        'parent_conversation_id': par,
                        'agent_name': '',
                    }
                elif not conv_meta[cid].get('parent_conversation_id'):
                    conv_meta[cid]['parent_conversation_id'] = par
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return conv_meta


def determine_task_category(title, text_corpus):
    t = (title or '').strip()
    tl = t.lower()
    full_text = ' '.join(text_corpus[:40]).lower()

    if 'calculo' in tl: return 'Cálculo I (Matemáticas)'
    if 'casas en booking' in tl or 'booking' in tl: return 'Análisis de Casas en Booking'
    if 'fufi' in tl: return 'Fufi (Tabla Periódica OLED)'
    if 'lcc' in tl: return 'LCC (Laboratorio Química)'
    if 'quimica' in tl or 'química' in tl: return 'Química General y Estudio'
    if 'catan' in tl: return 'Custom 3D Catan Design'
    if 'estuche' in tl or 'xiaomi' in tl: return 'Diseño Estuche Lápiz Xiaomi'
    if 'stl phase ii' in tl or 'fase ii' in tl or 'modelo stl' in tl: return 'Modelo STL Phase II'
    if 'server 2' in tl: return 'Servidor Minecraft (Plugins y Folia)'
    if 'spotilocal' in tl or 'parchear bug' in tl: return 'Parchear Bug de Estadísticas'
    if 'continuando con el trabajo' in tl: return 'Desarrollo Plugin y Servidor'
    if 'prompt inicial para todo proyecti' in tl: return 'Prompt Inicial y Configuración'
    if 'análisis integral de proyecto' in tl: return 'Análisis Integral de Proyecto'
    if 'blank chat input' in tl: return 'Universidad y Apuntes (Física/Mates)'
    if 'installing antigravity' in tl: return 'Herramientas CLI y Monitor'
    if 'átomo' in tl or 'atomo' in tl: return 'Plan Diseño de Átomo 3D'
    if 'entrenamientos' in tl: return 'Plan App de Entrenamientos'
    if 'fichas didácticas' in tl: return 'Creación de Fichas Didácticas'
    if 'vectores' in tl: return 'Geometría y Vectores'
    if 'formulación química' in tl: return 'Guion Formulación Química'
    if 'radio atómico' in tl: return 'Química y Formulación'
    if 'password protect' in tl or 'clave api' in tl: return 'Herramientas CLI y Monitor'

    if any(k in full_text for k in (
        'ejercicios_derivadas', '4º eso', 'tiro parabolico',
        'grado en ciencias fisicas', 'apuntes contigo', 'carpeta de ucm'
    )):
        return 'Universidad y Apuntes (Física/Mates)'

    if 'minecraft' in tl or 'spigot' in tl:
        return 'Servidor Minecraft (Plugins y Folia)'
    if sum(full_text.count(k) for k in (
        'minecraft', 'spigot', 'paper.jar', 'bukkit', 'folia',
        'stellar forge', 'plugins para un servidor', '5x5 grid', 'crafteos'
    )) >= 3:
        return 'Servidor Minecraft (Plugins y Folia)'

    if ('spotilocal' in full_text or 'escuchar musica previamente descargada' in full_text
            or ('apk' in full_text and 'musica' in full_text)):
        return 'App Móvil Música (SpotiLocal APK)'
    if 'catan' in full_text: return 'Custom 3D Catan Design'
    if 'estuche' in full_text: return 'Diseño Estuche Lápiz Xiaomi'
    if 'fondo de pantalla' in full_text: return 'Recreación Fondo de Pantalla'

    if any(k in full_text for k in ('tabla periodica', 'tablaperiodica', 'chemde')):
        return 'Fufi (Tabla Periódica OLED)'
    if any(k in full_text for k in ('reacciones quimicas', 'disoluciones', 'formulacion quimica')):
        return 'Química y Formulación'
    if 'this is a side question' in full_text:
        return 'Consultas Rápidas (Side Questions)'

    if t and t != 'Conversación sin título':
        return t[:35]
    return 'Consultas y Tareas Varias'


def _load_conversation_telemetry(conv_id, conv_dir, registry):
    db_path = os.path.join(conv_dir, f'{conv_id}.db')
    if not os.path.exists(db_path):
        return [], {}, {}
    ranges = []
    step_usage = {}
    unknown_enums = {}
    conn = None
    try:
        conn = _open_sqlite_ro(db_path)
        for data_bytes, in conn.execute('SELECT data FROM executor_metadata ORDER BY idx'):
            if not data_bytes:
                continue
            end_step, m_id = _extract_exec_step_model(data_bytes)
            if end_step is not None and m_id is not None:
                mkey = registry.enum_to_key.get(m_id)
                if mkey:
                    ranges.append((end_step, mkey, m_id))
                else:
                    ue = unknown_enums.get(m_id)
                    unknown_enums[m_id] = [ue[0] + 1, ue[1]] if ue else [1, 0]

        ranges.sort(key=lambda x: x[0])
        max_exec_end = ranges[-1][0] if ranges else -1

        for s_idx, md_bytes in conn.execute(
            'SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx'
        ):
            m11, umid, in_t, out_t, cac_t, has_usage = _extract_step_metadata(md_bytes)
            eff_mid = umid if umid is not None else m11
            mkey = registry.enum_to_key.get(eff_mid) if eff_mid is not None else None
            if eff_mid is not None and mkey is None:
                tok = in_t + out_t + cac_t
                if tok > 0:
                    ue = unknown_enums.get(eff_mid)
                    if ue:
                        ue[0] += 1
                        ue[1] += tok
                    else:
                        unknown_enums[eff_mid] = [1, tok]
            if s_idx > max_exec_end and mkey and eff_mid is not None:
                ranges.append((s_idx, mkey, eff_mid))
            if has_usage and (in_t or out_t or cac_t):
                step_usage[s_idx] = (mkey, eff_mid or 0, in_t, out_t, cac_t)

        ranges.sort(key=lambda x: x[0])
    except Exception:
        return [], {}, {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return ranges, step_usage, unknown_enums


def _parse_single_session(target, conv_dir, registry, db_metadata, sorted_known):
    conv_id, filepath, db_sig, tr_sig = target
    exec_ranges, db_step_usage, unknown_enums = _load_conversation_telemetry(conv_id, conv_dir, registry)
    has_exec_models = bool(exec_ranges)
    meta = db_metadata.get(conv_id, {})
    conv_agent = meta.get("agent_name", "").lower()
    agent_model = registry.agent_to_key.get(conv_agent)
    default_model = agent_model or registry.default_chat_key

    def resolve_step_model(s_idx, fallback, last_settings_step):
        if exec_ranges and s_idx is not None:
            # Binary search / linear walk on small list
            for end_s, mkey, eid in exec_ranges:
                if s_idx <= end_s:
                    return mkey, eid
            last_end, last_tier, last_eid = exec_ranges[-1]
            if last_settings_step > last_end:
                return fallback, 0
            return last_tier, last_eid
        if exec_ranges:
            _, last_tier, last_eid = exec_ranges[-1]
            return last_tier, last_eid
        if agent_model:
            return agent_model, 0
        return fallback, 0

    first_ts = None
    last_ts = None
    topic = "Conversación sin título"
    steps_count = 0
    is_plan = False
    has_model_hints = False
    used_subagent_flag = bool(agent_model)
    text_corpus = []
    model_timeline = []
    monthly_steps = defaultdict(int)
    current_model = default_model
    last_settings_step = -1
    used_db_steps = set()
    bucket_agg = {}  # (day_key, model_key, enum_id, is_estimated) -> [in, out, cache]
    dt_cache = {}

    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            for line_idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue

                s_idx_entry = entry.get('step_index')
                raw_ca = entry.get('created_at')
                if raw_ca:
                    cached = dt_cache.get(raw_ca)
                    if cached is None and raw_ca not in dt_cache:
                        dt = parse_iso_date(raw_ca)
                        if dt is not None:
                            cached = (
                                dt.timestamp(),
                                dt.strftime('%Y-%m-%d'),
                                dt.strftime('%Y-%m'),
                            )
                        dt_cache[raw_ca] = cached
                else:
                    cached = None

                ts_ep = None
                day_str = None
                if cached is not None:
                    ts_ep, day_str, m_str = cached
                    if first_ts is None or ts_ep < first_ts:
                        first_ts = ts_ep
                    if last_ts is None or ts_ep > last_ts:
                        last_ts = ts_ep
                    monthly_steps[m_str] += 1

                content = entry.get('content', '')
                if isinstance(content, str):
                    cl = content.lower()
                    source = entry.get('source', '')
                    if source in ('USER_EXPLICIT', 'SYSTEM') and '<user_settings_change>' in cl:
                        for raw_mod in _RE_MODEL_CHANGE.findall(cl):
                            target_mod = raw_mod.strip()
                            has_model_hints = True
                            if s_idx_entry is not None:
                                last_settings_step = s_idx_entry
                            matched_key = registry.default_chat_key
                            for kw, mk in registry.keyword_rules:
                                if kw in target_mod:
                                    matched_key = mk
                                    break
                            current_model = matched_key
                            model_timeline.append([ts_ep, matched_key])

                    if 'implementation_plan.md' in cl or '/plan' in cl:
                        is_plan = True
                    if len(text_corpus) < 30:
                        text_corpus.append(cl[:1000])
                    if line_idx <= 2 and source == 'USER_EXPLICIT' and topic == "Conversación sin título":
                        m_req = _RE_USER_REQ.search(content)
                        snip = (m_req.group(1) if m_req else content).strip().replace('\n', ' ')
                        if snip:
                            topic = (snip[:57] + '...') if len(snip) > 60 else snip

                if len(text_corpus) < 40:
                    for tc in entry.get('tool_calls') or ():
                        if len(text_corpus) >= 40:
                            break
                        text_corpus.append(str(tc.get('args', ''))[:500].lower())

                step_model, step_enum = resolve_step_model(s_idx_entry, current_model, last_settings_step)
                in_tok = entry.get('input_tokens') or 0
                out_tok = entry.get('output_tokens') or 0
                cache_tok = entry.get('cache_read_tokens') or 0
                is_estimated = False

                if not (in_tok or out_tok or cache_tok):
                    if s_idx_entry in db_step_usage and s_idx_entry not in used_db_steps:
                        db_tier, db_enum, in_tok, out_tok, cache_tok = db_step_usage[s_idx_entry]
                        used_db_steps.add(s_idx_entry)
                        if db_tier:
                            step_model = db_tier
                        if db_enum:
                            step_enum = db_enum
                    elif not db_step_usage and entry.get('type') == 'PLANNER_RESPONSE':
                        si = s_idx_entry if isinstance(s_idx_entry, int) else 0
                        tot_est = min(10000 + max(0, si) * 750, 140000)
                        cache_tok = int(tot_est * 0.935)
                        out_tok = int(tot_est * 0.012)
                        in_tok = tot_est - cache_tok - out_tok
                        is_estimated = True

                if in_tok or out_tok or cache_tok:
                    if step_model == registry.default_subagent_key:
                        used_subagent_flag = True
                    d_key = day_str or (
                        datetime.fromtimestamp(last_ts, _LOCAL_TZ).strftime('%Y-%m-%d')
                        if last_ts is not None
                        else 'Desconocido'
                    )
                    bk = (d_key, step_model, step_enum, is_estimated)
                    cur_b = bucket_agg.get(bk)
                    if cur_b is None:
                        bucket_agg[bk] = [in_tok, out_tok, cache_tok]
                    else:
                        cur_b[0] += in_tok
                        cur_b[1] += out_tok
                        cur_b[2] += cache_tok

                steps_count += 1
    except Exception:
        return None

    if steps_count == 0:
        return None

    if meta.get("title"):
        topic = meta["title"]

    raw_ws = meta.get("workspace")
    if not raw_ws:
        combined = " ".join(text_corpus).replace('\\\\', '\\').replace('/', '\\')
        comb_l = combined.lower()
        unquoted = urllib.parse.unquote(comb_l)
        for path_key, proj_name in sorted_known:
            if path_key in comb_l or path_key in unquoted:
                raw_ws = proj_name
                break

    workspace = raw_ws or "General / CLI"
    task_category = determine_task_category(topic, text_corpus)

    buckets = [
        [k[0], k[1], k[2], v[0], v[1], v[2], k[3]]
        for k, v in bucket_agg.items()
    ]
    unk_list = [[eid, ct[0], ct[1]] for eid, ct in sorted(unknown_enums.items())]

    return {
        "cid": conv_id,
        "dm": db_sig[0],
        "ds": db_sig[1],
        "tm": tr_sig[0],
        "ts": tr_sig[1],
        "fts": first_ts,
        "lts": last_ts,
        "ws": workspace,
        "tp": topic,
        "tc": task_category,
        "sc": steps_count,
        "pl": is_plan,
        "he": has_exec_models,
        "hm": has_model_hints,
        "us": used_subagent_flag,
        "an": conv_agent,
        "pc": meta.get("parent_conversation_id", ""),
        "tl": model_timeline,
        "ms": dict(monthly_steps),
        "bk": buckets,
        "ue": unk_list,
    }


def _file_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def scan_antigravity_usage(registry, use_cache=True, persist_cache=True):
    """Escanea Antigravity con caché incremental y reescaneo completo cada 20 usos."""
    base_dir = os.path.expanduser('~/.gemini/antigravity')
    brain_dir = os.path.join(base_dir, 'brain')
    conv_dir = os.path.join(base_dir, 'conversations')
    cache_dir = os.path.join(base_dir, 'cache')
    cache_path = os.path.join(cache_dir, 'monitor_ai_tokens_py_v2.json')

    scan_info = {
        "cache_hits": 0,
        "cache_misses": 0,
        "full_rescan_triggered": not use_cache,
        "full_rescan_reason": "manual (--no-cache)" if not use_cache else "",
        "runs_since_full_scan": 0,
        "full_rescan_interval": FULL_RESCAN_INTERVAL,
    }

    if not os.path.exists(brain_dir):
        print(f"{Colors.RED}No se encontró la carpeta de Antigravity en: {brain_dir}{Colors.RESET}")
        return [], scan_info

    proj_map = load_known_projects()
    db_metadata = load_db_metadata(proj_map)
    sorted_known = sorted(proj_map.items(), key=lambda x: len(x[0]), reverse=True)

    conv_to_file = {}
    for fpath in glob.glob(os.path.join(brain_dir, '*', '.system_generated', 'logs', 'transcript.jsonl')):
        cid = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(fpath))))
        conv_to_file[cid] = fpath
    for fpath in glob.glob(os.path.join(brain_dir, '*', '.system_generated', 'logs', 'transcript_full.jsonl')):
        cid = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(fpath))))
        if cid not in conv_to_file:
            conv_to_file[cid] = fpath

    targets = []
    for cid, tr_path in conv_to_file.items():
        db_path = os.path.join(conv_dir, f'{cid}.db')
        targets.append((cid, tr_path, _file_sig(db_path), _file_sig(tr_path)))

    prev_sessions = {}
    runs_since_full = 0
    schema_changed = False

    if use_cache and os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                cf = json.load(f)
            if cf.get("version") == 2:
                runs_since_full = int(cf.get("runs_since_full_scan", 0))
                if cf.get("schema_fingerprint") != registry.schema_fingerprint:
                    schema_changed = True
                elif (runs_since_full + 1) < FULL_RESCAN_INTERVAL:
                    for sd in cf.get("sessions", []):
                        cid = sd.get("cid")
                        if cid:
                            prev_sessions[cid] = sd
        except Exception:
            prev_sessions = {}

    periodic_trigger = use_cache and not schema_changed and (runs_since_full + 1) >= FULL_RESCAN_INTERVAL
    if schema_changed:
        scan_info["full_rescan_triggered"] = True
        scan_info["full_rescan_reason"] = "cambio en pricing.json"
        prev_sessions = {}
    elif periodic_trigger:
        scan_info["full_rescan_triggered"] = True
        scan_info["full_rescan_reason"] = f"pasada periódica {FULL_RESCAN_INTERVAL}/{FULL_RESCAN_INTERVAL}"
        prev_sessions = {}

    cached_sessions = []
    to_parse = []
    for t in targets:
        cid, _, db_sig, tr_sig = t
        cs = prev_sessions.get(cid)
        if cs and cs.get("dm") == db_sig[0] and cs.get("ds") == db_sig[1] and cs.get("tm") == tr_sig[0] and cs.get("ts") == tr_sig[1]:
            cached_sessions.append(cs)
        else:
            to_parse.append(t)

    scan_info["cache_hits"] = len(cached_sessions)
    scan_info["cache_misses"] = len(to_parse)

    parsed_sessions = []
    if to_parse:
        max_workers = min(8, os.cpu_count() or 4, len(to_parse))
        if max_workers <= 1 or len(to_parse) < 4:
            for t in to_parse:
                sd = _parse_single_session(t, conv_dir, registry, db_metadata, sorted_known)
                if sd:
                    parsed_sessions.append(sd)
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for sd in pool.map(
                    lambda tgt: _parse_single_session(tgt, conv_dir, registry, db_metadata, sorted_known),
                    to_parse,
                ):
                    if sd:
                        parsed_sessions.append(sd)

    sessions = cached_sessions + parsed_sessions

    if scan_info["full_rescan_triggered"]:
        next_runs_counter = 0
    else:
        next_runs_counter = runs_since_full + 1 if use_cache else 0
    scan_info["runs_since_full_scan"] = next_runs_counter

    if persist_cache and (use_cache or not os.path.exists(cache_path) or scan_info["full_rescan_triggered"]):
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_path, 'w', encoding='utf-8') as f:
                json.dump(
                    {
                        "version": 2,
                        "schema_fingerprint": registry.schema_fingerprint,
                        "runs_since_full_scan": next_runs_counter,
                        "last_full_scan": datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                        if scan_info["full_rescan_triggered"]
                        else None,
                        "sessions": sessions,
                    },
                    f,
                    separators=(',', ':'),
                )
        except Exception:
            pass

    # Segundo pase: herencia de modelo para subhilos sin hints/exec
    by_id = {s["cid"]: s for s in sessions}

    def resolve_inherited(cid, target_ts):
        visited = set()
        cur = cid
        while cur and cur not in visited:
            visited.add(cur)
            meta = db_metadata.get(cur, {})
            if meta.get("agent_name", "").lower() in registry.agent_to_key:
                return None
            parent_id = meta.get("parent_conversation_id") or by_id.get(cur, {}).get("pc")
            if not parent_id:
                return None
            parent = by_id.get(parent_id)
            if parent and parent.get("tl"):
                chosen = None
                for ev_ts, ev_mod in parent["tl"]:
                    if ev_ts is None or target_ts is None or ev_ts <= target_ts:
                        chosen = ev_mod
                if chosen:
                    return chosen
            cur = parent_id
        return None

    for s in sessions:
        if not s.get("he") and not s.get("hm") and not s.get("us") and s.get("fts") is not None:
            inherited = resolve_inherited(s["cid"], s["fts"])
            if inherited and inherited != registry.default_chat_key:
                for b in s["bk"]:
                    if b[1] == registry.default_chat_key:
                        b[1] = inherited

        per_mod = defaultdict(int)
        for b in s["bk"]:
            tot = b[3] + b[4] + b[5]
            if tot > 0:
                per_mod[b[1]] += tot

        used = [rm_key for _, rm_key, _ in registry.ordered_models if per_mod.get(rm_key, 0) > 0]
        if not used:
            used = [registry.default_chat_key]
        s["used_models"] = used
        s["inferred_tier"] = max(used, key=lambda k: per_mod.get(k, 0))

    return sessions, scan_info


def find_project_registry_file(ws_name, ws_folders):
    folders = list(ws_folders.get(ws_name, []))
    home = os.path.expanduser('~')
    folders.extend([
        os.path.join(home, 'Proyectos IA varios', ws_name),
        os.path.join(home, 'Antigravity', ws_name),
    ])
    seen = set()
    for f in folders:
        if not os.path.exists(f) or _is_forbidden_path(f):
            continue
        fl_key = os.path.normpath(f).lower()
        if fl_key in seen:
            continue
        seen.add(fl_key)
        try:
            for root, dirs, files in os.walk(f):
                dirs[:] = [d for d in dirs if not _is_forbidden_path(os.path.join(root, d))]
                depth = os.path.relpath(root, f).count(os.sep) if root != f else 0
                if depth > 2:
                    dirs[:] = []
                    continue
                for fname in files:
                    fnl = fname.lower()
                    if fnl.startswith('registro') and (fnl.endswith('.text') or fnl.endswith('.txt')):
                        return os.path.join(root, fname)
        except Exception:
            pass
    return None


def parse_any_project_registry(reg_path, sessions, ws_name):
    if not reg_path or not os.path.exists(reg_path):
        return None
    try:
        with open(reg_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        daily_tokens = defaultdict(int)
        total_tokens = 0
        for s in sessions:
            if s["ws"] == ws_name:
                for b in s["bk"]:
                    if b[0] != "Desconocido":
                        t = b[3] + b[4] + b[5]
                        daily_tokens[b[0]] += t
                        total_tokens += t
        if total_tokens == 0:
            return None

        phases = []
        for m in _RE_FASE.finditer(content):
            _, date_str, hito = m.groups()
            date_matches = _RE_DATE_DMY.findall(date_str)
            if not date_matches:
                continue
            d_objs = []
            for d_val, m_val, y_val in date_matches:
                try:
                    d_objs.append(datetime(int(y_val), int(m_val), int(d_val)).date())
                except ValueError:
                    pass
            if not d_objs:
                continue
            clean_hito = hito.strip()
            if "Suite de Recorte" in clean_hito:
                clean_hito = "Suite de Recortes de Canciones (Audio Trimmer)"
            elif "Continuidad Total de Pausa" in clean_hito:
                clean_hito = "Control de Versiones y Auditoría Continua"
            elif "Bucle Infinito" in clean_hito:
                clean_hito = "Estadísticas e Historial (Anual vs Total)"
            elif "Modo Offline" in clean_hito:
                clean_hito = "Estabilidad, Arranque y Caché Offline"
            elif "ExoPlayer" in clean_hito:
                clean_hito = "Cola de Reproducción y Motor ExoPlayer"
            elif "Rama Experimental" in clean_hito:
                clean_hito = "Letras LRC y Compatibilidad"
            elif "Origen de SpotiLocal" in clean_hito:
                clean_hito = "Prototipo Inicial PWA y Motor Nativo"
            elif len(clean_hito) > 55:
                clean_hito = clean_hito.split(',')[0].strip()
            phases.append({"start": min(d_objs), "end": max(d_objs), "name": clean_hito})

        if not phases:
            return None

        phase_tokens = defaultdict(int)
        others_tok = 0
        for d_str, toks in daily_tokens.items():
            try:
                dt = datetime.strptime(d_str, "%Y-%m-%d").date()
            except ValueError:
                continue
            matched = False
            for p in phases:
                if p["start"] <= dt <= p["end"]:
                    phase_tokens[p["name"]] += toks
                    matched = True
                    break
            if not matched:
                others_tok += toks

        cats = []
        for p in phases:
            tok = phase_tokens[p["name"]]
            pct = (tok / total_tokens) * 100.0 if total_tokens else 0.0
            if pct > 7.0:
                cats.append({"name": p["name"], "tokens": tok, "tokens_fmt": format_tokens(tok), "pct": pct})
            else:
                others_tok += tok
        if others_tok > 0:
            cats.append({
                "name": "Otros (<7% c/u)",
                "tokens": others_tok,
                "tokens_fmt": format_tokens(others_tok),
                "pct": (others_tok / total_tokens) * 100.0,
            })
        cats.sort(key=lambda x: x["tokens"], reverse=True)
        return cats
    except Exception:
        return None


def _make_period_bucket():
    return {
        "tot_in": 0,
        "tot_out": 0,
        "tot_cache": 0,
        "steps": 0,
        "sessions": set(),
        "workspaces": defaultdict(int),
        "by_model": {},  # key -> {in, out, cache, cost_usd, cost_eur, no_cache_eur}
        "real_eur": 0.0,
    }


def _add_step_to_bucket(bucket, cid, ws, model_key, in_t, out_t, cac_t, c_usd, c_eur, no_cac_eur):
    bucket["tot_in"] += in_t
    bucket["tot_out"] += out_t
    bucket["tot_cache"] += cac_t
    bucket["sessions"].add(cid)
    bucket["workspaces"][ws] += in_t + out_t + cac_t
    ms = bucket["by_model"].get(model_key)
    if ms is None:
        ms = {"in": 0, "out": 0, "cache": 0, "cost_usd": 0.0, "cost_eur": 0.0, "no_cache_eur": 0.0}
        bucket["by_model"][model_key] = ms
    ms["in"] += in_t
    ms["out"] += out_t
    ms["cache"] += cac_t
    ms["cost_usd"] += c_usd
    ms["cost_eur"] += c_eur
    ms["no_cache_eur"] += no_cac_eur
    bucket["real_eur"] += c_eur


def eval_bucket_hypothetical(bucket, model_key, registry):
    r_in, r_out, r_cac = registry.effective_rates(model_key, None, 0)
    return eval_hypothetical_cost(
        bucket["tot_in"], bucket["tot_out"], bucket["tot_cache"],
        r_in, r_out, r_cac, registry.rate_eur,
    )


def compute_analytics(sessions, registry):
    now = datetime.now().astimezone()
    iy, iw, _ = now.isocalendar()
    cur_week_key = f"{iy}-W{iw:02d}"

    daily = {}
    weekly = {}
    monthly = {}
    workspaces = {}
    active_dates = set()

    tot_in_all = 0
    tot_out_all = 0
    tot_cache_all = 0
    global_real_eur = 0.0
    global_by_model = {}
    model_sessions = {}  # key -> [set(cids), min_date, list(plans)]
    unknown_agg = {}

    date_cache = {}
    primary_key = registry.primary_key
    rate_eur = registry.rate_eur

    for s in sessions:
        cid = s["cid"]
        ws = s["ws"]

        for eid, calls, tok in s.get("ue", []):
            cur_u = unknown_agg.get(eid)
            if cur_u is None:
                unknown_agg[eid] = {
                    "enum_id": eid,
                    "calls": calls,
                    "tokens": tok,
                    "sample_cid": cid,
                    "sample_topic": s["tp"],
                }
            else:
                cur_u["calls"] += calls
                cur_u["tokens"] += tok

        ws_stat = workspaces.get(ws)
        if ws_stat is None:
            ws_stat = {
                "tot_in": 0, "tot_out": 0, "tot_cache": 0, "tot_tokens": 0,
                "real_eur": 0.0, "flash_eur": 0.0,
                "sessions": set(), "last_ts": None, "topics": defaultdict(int), "categories": [],
            }
            workspaces[ws] = ws_stat
        ws_stat["sessions"].add(cid)
        if s.get("lts") is not None and (ws_stat["last_ts"] is None or s["lts"] > ws_stat["last_ts"]):
            ws_stat["last_ts"] = s["lts"]

        for m_key, st_cnt in s.get("ms", {}).items():
            mb = monthly.setdefault(m_key, _make_period_bucket())
            mb["sessions"].add(cid)
            mb["steps"] += st_cnt

        sess_model_totals = {}
        for day_key, mkey, eid, in_t, out_t, cac_t, _is_est in s["bk"]:
            tot_b = in_t + out_t + cac_t
            if tot_b == 0:
                continue

            tot_in_all += in_t
            tot_out_all += out_t
            tot_cache_all += cac_t

            ws_stat["tot_in"] += in_t
            ws_stat["tot_out"] += out_t
            ws_stat["tot_cache"] += cac_t
            ws_stat["tot_tokens"] += tot_b
            ws_stat["topics"][s["tc"]] += tot_b

            r_in, r_out, r_cac = registry.effective_rates(mkey, day_key, eid)
            cost_usd, cost_eur, _ = eval_hypothetical_cost(in_t, out_t, cac_t, r_in, r_out, r_cac, rate_eur)
            no_cac_usd = ((in_t + cac_t) * r_in / 1_000_000.0) + (out_t * r_out / 1_000_000.0)
            no_cac_eur = no_cac_usd * rate_eur
            ws_stat["real_eur"] += cost_eur

            pr_in, pr_out, pr_cac = registry.effective_rates(primary_key, day_key, 0)
            _, f_eur, _ = eval_hypothetical_cost(in_t, out_t, cac_t, pr_in, pr_out, pr_cac, rate_eur)
            ws_stat["flash_eur"] += f_eur

            gm = global_by_model.get(mkey)
            if gm is None:
                gm = {"in": 0, "out": 0, "cache": 0, "cost_usd": 0.0, "cost_eur": 0.0, "no_cache_eur": 0.0}
                global_by_model[mkey] = gm
            gm["in"] += in_t
            gm["out"] += out_t
            gm["cache"] += cac_t
            gm["cost_usd"] += cost_usd
            gm["cost_eur"] += cost_eur
            gm["no_cache_eur"] += no_cac_eur
            global_real_eur += cost_eur

            if day_key == "Desconocido":
                continue
            d_meta = date_cache.get(day_key)
            if d_meta is None:
                try:
                    dt_obj = datetime.strptime(day_key, "%Y-%m-%d").date()
                except ValueError:
                    continue
                di_y, di_w, _ = dt_obj.isocalendar()
                d_meta = (dt_obj, f"{di_y}-W{di_w:02d}", day_key[:7])
                date_cache[day_key] = d_meta

            dt_obj, w_key, m_key = d_meta
            active_dates.add(dt_obj)

            d_bkt = daily.setdefault(day_key, _make_period_bucket())
            w_bkt = weekly.setdefault(w_key, _make_period_bucket())
            m_bkt = monthly.setdefault(m_key, _make_period_bucket())
            _add_step_to_bucket(d_bkt, cid, ws, mkey, in_t, out_t, cac_t, cost_usd, cost_eur, no_cac_eur)
            _add_step_to_bucket(w_bkt, cid, ws, mkey, in_t, out_t, cac_t, cost_usd, cost_eur, no_cac_eur)
            _add_step_to_bucket(m_bkt, cid, ws, mkey, in_t, out_t, cac_t, cost_usd, cost_eur, no_cac_eur)

            smt = sess_model_totals.get(mkey)
            if smt is None:
                sess_model_totals[mkey] = [tot_b, dt_obj]
            else:
                smt[0] += tot_b
                if dt_obj < smt[1]:
                    smt[1] = dt_obj

        for mkey, (mtot, first_day) in sess_model_totals.items():
            if mtot == 0:
                continue
            ms = model_sessions.get(mkey)
            if ms is None:
                ms = [set(), None, []]
                model_sessions[mkey] = ms
            ms[0].add(cid)
            if ms[1] is None or first_day < ms[1]:
                ms[1] = first_day
            ms[2].append({
                "cid": cid,
                "topic": s["tp"],
                "workspace": ws,
                "tokens": mtot,
                "tokens_fmt": format_tokens(mtot),
                "date": first_day.strftime("%d/%m/%Y"),
            })

    record_day = {"date": "N/D", "workspace": "General", "tokens": 0, "flash_eur": 0.0, "real_cost_eur": 0.0}
    for d_key, d_data in daily.items():
        tot = d_data["tot_in"] + d_data["tot_out"] + d_data["tot_cache"]
        if tot > record_day["tokens"]:
            _, flash_eur, _ = eval_bucket_hypothetical(d_data, primary_key, registry)
            top_ws = max(d_data["workspaces"].items(), key=lambda x: x[1])[0] if d_data["workspaces"] else "General"
            record_day = {
                "date": d_key,
                "workspace": top_ws,
                "tokens": tot,
                "flash_eur": flash_eur,
                "real_cost_eur": d_data["real_eur"],
            }

    sorted_dates = sorted(active_dates)
    max_streak = 0
    cur_streak = 0
    if sorted_dates:
        cur_streak = 1
        max_streak = 1
        for i in range(1, len(sorted_dates)):
            if sorted_dates[i] == sorted_dates[i - 1] + timedelta(days=1):
                cur_streak += 1
                if cur_streak > max_streak:
                    max_streak = cur_streak
            else:
                cur_streak = 1

    tot_tokens_all = tot_in_all + tot_out_all + tot_cache_all
    active_days = len(sorted_dates)
    if sorted_dates:
        last_d = max(sorted_dates[-1], now.date())
        calendar_days = max(0, (last_d - sorted_dates[0]).days) + 1
    else:
        calendar_days = 0
    avg_active_daily_tokens = (tot_tokens_all // active_days) if active_days > 0 else 0
    avg_daily_tokens = (tot_tokens_all // calendar_days) if calendar_days > 0 else 0

    ws_folders = find_workspace_folders()
    for ws_name, st in workspaces.items():
        reg_p = find_project_registry_file(ws_name, ws_folders)
        dyn_cats = parse_any_project_registry(reg_p, sessions, ws_name) if reg_p else None
        if dyn_cats:
            st["categories"] = dyn_cats
        elif st["topics"] and st["tot_tokens"] > 0:
            cats = []
            others_tok = 0
            ws_tot = st["tot_tokens"]
            for cname, ctok in st["topics"].items():
                pct = (ctok / ws_tot) * 100.0
                if pct >= 7.0:
                    cats.append({"name": cname, "tokens": ctok, "tokens_fmt": format_tokens(ctok), "pct": pct})
                else:
                    others_tok += ctok
            if others_tok > 0:
                cats.append({
                    "name": "Otros (<7% c/u)",
                    "tokens": others_tok,
                    "tokens_fmt": format_tokens(others_tok),
                    "pct": (others_tok / ws_tot) * 100.0,
                })
            cats.sort(key=lambda x: x["tokens"], reverse=True)
            st["categories"] = cats
        else:
            ws_tot = st["tot_tokens"]
            st["categories"] = [{
                "name": "Tareas Varias del Proyecto",
                "tokens": ws_tot,
                "tokens_fmt": format_tokens(ws_tot),
                "pct": 100.0,
            }]

    cur_week_bucket = weekly.get(cur_week_key)
    model_stats = []
    for _, key, cfg in registry.ordered_models:
        sl = global_by_model.get(key) or {"in": 0, "out": 0, "cache": 0, "cost_usd": 0.0, "cost_eur": 0.0, "no_cache_eur": 0.0}
        ms_entry = model_sessions.get(key)
        sess_cnt = len(ms_entry[0]) if ms_entry else 0
        first_dt = ms_entry[1] if ms_entry else None
        first_date = first_dt.strftime("%d/%m/%Y") if first_dt else "Sin uso"
        first_week_lbl = f"W{first_dt.isocalendar()[1]:02d}" if first_dt else ""
        wk_slice = cur_week_bucket["by_model"].get(key) if cur_week_bucket else None
        week_tokens = (wk_slice["in"] + wk_slice["out"] + wk_slice["cache"]) if wk_slice else 0
        plans = sorted(ms_entry[2], key=lambda x: x["tokens"], reverse=True) if ms_entry else []

        model_stats.append({
            "key": key,
            "display_name": cfg["display_name"],
            "icon": cfg["icon"],
            "color": cfg["color"],
            "split_cache_new_in_bars": bool(cfg["split_cache_new_in_bars"]),
            "always_visible": bool(cfg["always_visible"]),
            "tot_in": sl["in"],
            "tot_out": sl["out"],
            "tot_cache": sl["cache"],
            "tot_tokens": sl["in"] + sl["out"] + sl["cache"],
            "cost_usd": sl["cost_usd"],
            "cost_eur": sl["cost_eur"],
            "cache_savings_eur": sl["no_cache_eur"] - sl["cost_eur"],
            "sessions_count": sess_cnt,
            "first_date": first_date,
            "first_week_label": first_week_lbl,
            "week_tokens": week_tokens,
            "cur_week_key": cur_week_key,
            "plans": plans,
        })

    active_months = sum(
        1 for b in monthly.values()
        if (b["tot_in"] + b["tot_out"] + b["tot_cache"]) > 0 or len(b["sessions"]) > 0
    )
    num_months = max(1, active_months if active_months > 0 else len(monthly))
    monthly_sub_eur = registry.monthly_sub_eur
    total_sub_eur = round(monthly_sub_eur * num_months, 2)
    real_savings_eur = global_real_eur - total_sub_eur
    real_roi_pct = (global_real_eur / total_sub_eur) * 100.0 if total_sub_eur > 0 else 0.0
    real_mult = (global_real_eur / total_sub_eur) if total_sub_eur > 0 else 0.0

    unknown_enums = sorted(unknown_agg.values(), key=lambda x: (-x["tokens"], x["enum_id"]))

    return {
        "daily": dict(sorted(daily.items())),
        "weekly": dict(sorted(weekly.items())),
        "monthly": dict(sorted(monthly.items())),
        "workspaces": dict(sorted(workspaces.items())),
        "record_day": record_day,
        "max_streak": max_streak,
        "cur_streak": cur_streak,
        "active_days": active_days,
        "calendar_days": calendar_days,
        "avg_daily_tokens": avg_daily_tokens,
        "avg_active_daily_tokens": avg_active_daily_tokens,
        "tot_in_all": tot_in_all,
        "tot_out_all": tot_out_all,
        "tot_cache_all": tot_cache_all,
        "tot_tokens_all": tot_tokens_all,
        "global_real_eur": global_real_eur,
        "global_by_model": global_by_model,
        "model_stats": model_stats,
        "num_months": num_months,
        "monthly_sub_eur": monthly_sub_eur,
        "total_sub_eur": total_sub_eur,
        "real_savings_eur": real_savings_eur,
        "real_roi_pct": real_roi_pct,
        "real_mult": real_mult,
        "cur_week_key": cur_week_key,
        "unknown_enums": unknown_enums,
    }


def print_cli_report(sessions, analytics, registry, scan_info, filter_month=False, elapsed_ms=0):
    now = datetime.now().astimezone()
    rate_eur = registry.rate_eur
    sub_eur = analytics["monthly_sub_eur"]

    if filter_month:
        cur_m = now.strftime("%Y-%m")
        period_title = f"Mes en curso ({_MONTH_NAMES_ES.get(now.strftime('%m'), '')} {now.year})"
        num_months = 1
        m_st = analytics["monthly"].get(cur_m)
        if m_st:
            tot_in = m_st["tot_in"]
            tot_out = m_st["tot_out"]
            tot_cache = m_st["tot_cache"]
            sessions_count = len(m_st["sessions"])
            period_real_eur = m_st["real_eur"]
            period_by_model = m_st["by_model"]
        else:
            tot_in = tot_out = tot_cache = sessions_count = 0
            period_real_eur = 0.0
            period_by_model = {}
    else:
        tot_in = analytics["tot_in_all"]
        tot_out = analytics["tot_out_all"]
        tot_cache = analytics["tot_cache_all"]
        sessions_count = len(sessions)
        period_real_eur = analytics["global_real_eur"]
        period_by_model = analytics["global_by_model"]
        period_title = "Histórico Total Acumulado"
        num_months = max(1, analytics["num_months"])

    total_tokens = tot_in + tot_out + tot_cache
    period_sub_eur = sub_eur * num_months
    real_roi_pct = (period_real_eur / period_sub_eur * 100.0) if period_sub_eur > 0 else 0.0

    c = Colors
    print()
    print(f"{c.BOLD}{c.CYAN}═════════════════════════════════════════════════════════════════════════════════════════{c.RESET}")
    print(f"{c.BOLD}{c.CYAN}  📊 HUB DE RENDIMIENTO ANALÍTICO - {registry.sub_name.upper()} ({period_title}){c.RESET}")
    print(f"{c.BOLD}{c.CYAN}═════════════════════════════════════════════════════════════════════════════════════════{c.RESET}")

    rec = analytics["record_day"]
    print(f"\n{c.BOLD}⚡ MÉTRICAS DE RENDIMIENTO ESTILO FITNESS / SMARTWATCH:{c.RESET}")
    print(f"  • 🏆 {c.BOLD}Récord Diario Personal{c.RESET}   : {c.YELLOW}{format_tokens(rec['tokens'])}{c.RESET} tokens el {rec['date']} (~{rec['real_cost_eur']:.2f} € en API comercial mix real)")
    print(f"  • 🔥 {c.BOLD}Racha Máxima Activa{c.RESET}      : {c.GREEN}{analytics['max_streak']} días consecutivos{c.RESET} programando con IA")
    print(f"  • 📅 {c.BOLD}Días Totales Activos{c.RESET}     : {c.CYAN}{analytics['active_days']} días de programación{c.RESET} (de {analytics['calendar_days']} días naturales)")
    print(f"  • ⏱️  {c.BOLD}Media Diaria (Todos los días){c.RESET}: {c.MAGENTA}{format_tokens(analytics['avg_daily_tokens'])}{c.RESET} tokens / día ({format_tokens(analytics['avg_active_daily_tokens'])} en días activos)")

    if scan_info["full_rescan_triggered"]:
        scan_badge = f"VERIFICACIÓN COMPLETA ({scan_info['full_rescan_reason']}) · {elapsed_ms} ms"
    else:
        scan_badge = (
            f"caché: {scan_info['cache_hits']}/{len(sessions)} · "
            f"auditoría completa en {scan_info['runs_since_full_scan']}/{scan_info['full_rescan_interval']} · "
            f"{elapsed_ms} ms"
        )

    print(f"\n{c.BOLD}🔢 BALANCE DE TOKENS REGISTRADOS:{c.RESET}")
    print(f"  • Sesiones analizadas : {c.BOLD}{sessions_count}{c.RESET} conversaciones {c.DIM}({scan_badge}){c.RESET}")
    print(f"  • Tokens de Entrada   : {c.CYAN}{tot_in:>14,}{c.RESET} ({format_tokens(tot_in)})")
    print(f"  • Tokens de Salida    : {c.GREEN}{tot_out:>14,}{c.RESET} ({format_tokens(tot_out)})")
    print(f"  • Tokens en Caché     : {c.BLUE}{tot_cache:>14,}{c.RESET} ({format_tokens(tot_cache)})")
    print("  -------------------------------------------------------------")
    print(f"  • {c.BOLD}TOTAL CONSUMIDO     : {c.MAGENTA}{total_tokens:>14,}{c.RESET} ({c.BOLD}{format_tokens(total_tokens)}{c.RESET})")

    print(f"\n{c.BOLD}💰 EQUIVALENCIA EN API COMERCIAL (Tarifas y fechas de pricing.json):{c.RESET}")
    for _, key, cfg in registry.ordered_models:
        if not cfg["show_comparative"]:
            continue
        r_in, r_out, r_cac = registry.effective_rates(key, None, 0)
        usd, eur, _ = eval_hypothetical_cost(tot_in, tot_out, tot_cache, r_in, r_out, r_cac, rate_eur)
        label = f"Comparativa con {cfg['display_name']}"
        print(
            f"  • {label:<37} : {usd:8.2f} $  (~ {c.BOLD}{c.GREEN}{eur:.2f} €{c.RESET})  "
            f"{c.DIM}[Tarifa actual ${r_in:.2f} / ${r_out:.2f} / ${r_cac:.3f}]{c.RESET}"
        )

    mix_parts = []
    for _, key, cfg in registry.ordered_models:
        sl = period_by_model.get(key)
        eur = sl["cost_eur"] if sl else 0.0
        if eur > 0 or cfg["always_visible"]:
            mix_parts.append(f"{cfg['short_label']}: {eur:.2f}€")
    print(
        f"  • {c.BOLD}Valor API Real Mix (Según modelo usado){c.RESET}: ~ {c.GREEN}{c.BOLD}{period_real_eur:.2f} €{c.RESET}  "
        f"{c.DIM}[{' + '.join(mix_parts)}]{c.RESET}"
    )

    cache_pct = (tot_cache / total_tokens * 100.0) if total_tokens > 0 else 0.0
    _, _, save_flash = eval_hypothetical_cost(tot_in, tot_out, tot_cache, 0.75, 3.75, 0.075, rate_eur)
    _, _, save_hyd = eval_hypothetical_cost(tot_in, tot_out, tot_cache, 1.50, 7.50, 0.075, rate_eur)
    _, _, save_pro = eval_hypothetical_cost(tot_in, tot_out, tot_cache, 1.25, 5.00, 0.3125, rate_eur)
    print(f"\n{c.BOLD}⚡ IMPACTO DEL CONTEXT CACHING DE GOOGLE (Abaratamiento de contexto):{c.RESET}")
    print(f"  • Contexto servido desde Caché: {c.CYAN}{tot_cache:>14,}{c.RESET} ({c.BOLD}{cache_pct:.1f}%{c.RESET} de todo tu tráfico)")
    print(f"  • Descuento oficial de Google : {c.BOLD}-90% Flash / -95% Gemini 4 / -75% Pro{c.RESET} en contexto reciclado")
    print(f"  • Ahorro directo por el Caché : {c.GREEN}~{save_flash:.2f} € (Flash) / ~{save_hyd:.2f} € (Hydrogen) / ~{save_pro:.2f} € (Pro){c.RESET}")

    for idx, (_, key, cfg) in enumerate(registry.ordered_models):
        if key == registry.default_chat_key:
            continue
        st = analytics["model_stats"][idx]
        if st["sessions_count"] == 0 and st["tot_tokens"] == 0:
            continue
        cac_pct = (st["tot_cache"] / st["tot_tokens"] * 100.0) if st["tot_tokens"] > 0 else 0.0
        print(f"\n{c.BOLD}{cfg['icon']} {cfg['display_name'].upper()} ({cfg['pricing_badge']}):{c.RESET}")
        print(f"  • 📅 {c.BOLD}Primer uso detectado{c.RESET}       : {c.CYAN}{st['first_date']}{c.RESET} ({st['first_week_label']}) · {st['sessions_count']} conversaciones")
        print(f"  • 📊 {c.BOLD}Consumo acumulado total{c.RESET}    : {c.YELLOW}{format_tokens(st['tot_tokens'])}{c.RESET} tokens ({format_tokens(st['week_tokens'])} en {st['cur_week_key']})")
        print(
            f"  • 🧩 {c.BOLD}Contexto vs Nuevos{c.RESET}         : Caché {c.CYAN}{format_tokens(st['tot_cache'])}{c.RESET} ({cac_pct:.1f}%) | "
            f"Nuevos {format_tokens(st['tot_in'] + st['tot_out'])} ({format_tokens(st['tot_in'])} in + {format_tokens(st['tot_out'])} out)"
        )
        print(f"  • 💰 {c.BOLD}Valor API comercial{c.RESET}        : {c.MAGENTA}{st['cost_eur']:.2f} €{c.RESET} {c.DIM}[{cfg['pricing_notes']}]{c.RESET}")

    if analytics["unknown_enums"]:
        print(f"\n{c.BOLD}{c.RED}⚠️  ENUMS PROTOBUF DESCONOCIDOS DETECTADOS (añádelos a pricing.json):{c.RESET}")
        for u in analytics["unknown_enums"]:
            print(
                f"  • {c.YELLOW}enum {u['enum_id']}{c.RESET} → {u['calls']} llamadas · "
                f"{format_tokens(u['tokens'])} tokens (ej. sesión {u['sample_cid'][:8]} · \"{u['sample_topic']}\")"
            )

    meses_txt = "1 mes" if num_months == 1 else f"{num_months} meses"
    cuota_desc = f"{period_sub_eur:.2f} € ({meses_txt} × {sub_eur:.2f} €/mes)" if num_months > 1 else f"{sub_eur:.2f} € / mes"
    print(f"\n{c.BOLD}🏆 AMORTIZACIÓN REAL DE SUSCRIPCIÓN (vs cuota de {cuota_desc}):{c.RESET}")
    real_savings = period_real_eur - period_sub_eur
    if real_savings >= 0:
        print(f"  • {c.BOLD}Estado (Mix Real){c.RESET}  : {c.GREEN}¡Amortizado! +{real_savings:.2f} € a tu favor ({real_roi_pct:.1f}%){c.RESET} 🎉")
        print(f"  • {c.BOLD}Multiplicador{c.RESET}      : Has obtenido {real_roi_pct / 100.0:.1f}x veces el valor de tu suscripción ({period_sub_eur:.2f} € pagados)")
    else:
        print(f"  • {c.BOLD}Consumo vs Cuota{c.RESET}   : {c.CYAN}{period_real_eur:.2f} €{c.RESET} de {period_sub_eur:.2f} € ({c.BOLD}{real_roi_pct:.1f}%{c.RESET} amortizado)")

    recent_days = list(reversed(list(analytics["daily"].items())))[:7]
    if recent_days:
        print(f"\n{c.BOLD}📅 ACTIVIDAD DIARIA RECIENTE (Últimos días):{c.RESET}")
        print(f"  {'Fecha':<12} | {'Sesiones':<8} | {'Tokens Total':<13} | {'Valor Real Mix':<15} | {'Top Proyecto':<20}")
        print("  -------------+----------+---------------+-----------------+---------------------")
        for d_key, st in recent_days:
            d_tot = st["tot_in"] + st["tot_out"] + st["tot_cache"]
            top_ws = max(st["workspaces"].items(), key=lambda x: x[1])[0] if st["workspaces"] else "General"
            print(f"  {d_key:<12} | {len(st['sessions']):<8} | {format_tokens(d_tot):<13} | {st['real_eur']:12.2f} € | {top_ws:<20}")

    if len(analytics["monthly"]) > 1:
        print(f"\n{c.BOLD}📊 HISTÓRICO MES A MES:{c.RESET}")
        print(f"  {'Mes':<12} | {'Sesiones':<8} | {'Tokens Total':<13} | {'Valor Real Mix':<15} | {'Amortización':<12}")
        print("  -------------+----------+---------------+-----------------+-------------")
        for m_key, st in analytics["monthly"].items():
            parts = m_key.split('-')
            m_lbl = f"{_MONTH_NAMES_ES.get(parts[1], parts[1])} {parts[0]}" if len(parts) == 2 else m_key
            m_tot = st["tot_in"] + st["tot_out"] + st["tot_cache"]
            if m_tot > 0:
                m_roi = (st["real_eur"] / sub_eur * 100.0) if sub_eur > 0 else 0.0
                print(f"  {m_lbl:<12} | {len(st['sessions']):<8} | {format_tokens(m_tot):<13} | {st['real_eur']:12.2f} € | {m_roi:9.1f}%")
            else:
                print(f"  {m_lbl:<12} | {len(st['sessions']):<8} | {'(Pre-telemetría)':<13} | {'(Sin métricas)':<15} | {st['steps']:,} pasos")
        print("  -------------+----------+---------------+-----------------+-------------")
        tot_lbl = f"TOTAL ({analytics['num_months']}m)"
        print(
            f"  {tot_lbl:<12} | {len(sessions):<8} | {format_tokens(analytics['tot_tokens_all']):<13} | "
            f"{analytics['global_real_eur']:12.2f} € | {analytics['real_roi_pct']:9.1f}% ({analytics['total_sub_eur']:.2f} €)"
        )

    ws_sorted = sorted(analytics["workspaces"].items(), key=lambda x: x[1]["tot_tokens"], reverse=True)
    print(f"\n{c.BOLD}📁 DESGLOSE POR PROYECTO / WORKSPACE (Estructura Oficial Google):{c.RESET}")
    print(f"  {'Proyecto':<26} | {'Sesiones':<8} | {'Tokens Total':<13} | {'Tarifa Flash':<12} | {'Tarifa Hydrogen':<15} | {'Tarifa Pro':<12}")
    print("  ---------------------------+----------+---------------+--------------+-----------------+-------------")
    for ws_name, st in ws_sorted:
        _, f_eur, _ = eval_hypothetical_cost(st["tot_in"], st["tot_out"], st["tot_cache"], 0.75, 3.75, 0.075, rate_eur)
        _, h_eur, _ = eval_hypothetical_cost(st["tot_in"], st["tot_out"], st["tot_cache"], 1.50, 7.50, 0.075, rate_eur)
        _, p_eur, _ = eval_hypothetical_cost(st["tot_in"], st["tot_out"], st["tot_cache"], 1.25, 5.00, 0.3125, rate_eur)
        disp = (ws_name[:23] + '...') if len(ws_name) > 26 else ws_name
        print(f"  {disp:<26} | {len(st['sessions']):<8} | {format_tokens(st['tot_tokens']):<13} | {f_eur:9.2f} € | {h_eur:12.2f} € | {p_eur:9.2f} €")
        for cat in st["categories"]:
            print(f"    {c.DIM}↳ {cat['name']:<36} : {cat['tokens_fmt']:>9} ({cat['pct']:5.1f}%){c.RESET}")
    print(f"{c.BOLD}{c.CYAN}═════════════════════════════════════════════════════════════════════════════════════════{c.RESET}\n")


def _model_badge_html(key, label, registry):
    cfg = registry.by_key.get(key)
    if cfg:
        bg = cfg["badge_bg"]
        col = cfg["badge_color"]
        border = cfg["badge_border"]
    else:
        bg, col, border = "rgba(148,163,184,0.15)", "#cbd5e1", "rgba(148,163,184,0.35)"
    return (
        f"<span class='badge' style='background:{bg}; color:{col}; border:1px solid {border};'>"
        f"{html_lib.escape(label)}</span>"
    )


def _format_date_es(iso_day):
    try:
        d = datetime.strptime(iso_day, "%Y-%m-%d")
        return f"{d.day:02d} {_MONTH_NAMES_ES.get(f'{d.month:02d}', '')}"
    except Exception:
        return iso_day


def _build_period_series(keys, labels, source, registry):
    per_model = {
        key: {"tokens": [], "cache": [], "new": [], "costs": []}
        for _, key, _ in registry.ordered_models
    }
    for k in keys:
        b = source.get(k)
        for _, key, _ in registry.ordered_models:
            pm = per_model[key]
            sl = b["by_model"].get(key) if b else None
            if sl:
                tot = sl["in"] + sl["out"] + sl["cache"]
                nw = sl["in"] + sl["out"]
                pm["tokens"].append(round(tot / 1_000_000.0, 2))
                pm["cache"].append(round(sl["cache"] / 1_000_000.0, 2))
                pm["new"].append(round(nw / 1_000_000.0, 2))
                pm["costs"].append(round(sl["cost_eur"], 2))
            else:
                pm["tokens"].append(0.0)
                pm["cache"].append(0.0)
                pm["new"].append(0.0)
                pm["costs"].append(0.0)
    return {"labels": labels, "per_model": per_model}


def generate_html_report(sessions, analytics, registry, scan_info, output_path):
    comp_pairs = [
        (key, cfg["short_label"])
        for _, key, cfg in registry.ordered_models
        if cfg["show_comparative"]
    ]
    primary_key = registry.primary_key
    primary_short = registry.by_key.get(primary_key, {}).get("short_label", "Flash")
    e = html_lib.escape

    def render_period_rows(keys_with_labels, source):
        rows = []
        for k, lbl in keys_with_labels:
            b = source[k]
            _, flash_eur, _ = eval_bucket_hypothetical(b, primary_key, registry)
            top_ws = max(b["workspaces"].items(), key=lambda x: x[1])[0] if b["workspaces"] else "General"
            tot_b = b["tot_in"] + b["tot_out"] + b["tot_cache"]
            comp_parts = []
            for mk, short_lbl in comp_pairs:
                sl = b["by_model"].get(mk)
                if sl and (sl["in"] + sl["out"] + sl["cache"]) > 0:
                    comp_parts.append(f"{_model_badge_html(mk, short_lbl, registry)} {sl['cost_eur']:.2f}€")
            comp_html = (
                f"<br><span style='font-size:11px; color:var(--text-muted);'>{' · '.join(comp_parts)}</span>"
                if comp_parts
                else ""
            )
            rows.append(
                f"<tr>"
                f"<td><strong>{e(lbl)}</strong></td>"
                f"<td><span class=\"badge badge-ws\">{e(top_ws)}</span></td>"
                f"<td>{len(b['sessions'])}</td>"
                f"<td>{format_tokens(b['tot_in'])}</td>"
                f"<td>{format_tokens(b['tot_out'])}</td>"
                f"<td style=\"color: var(--primary); font-weight: 600;\">{format_tokens(b['tot_cache'])}</td>"
                f"<td><strong>{format_tokens(tot_b)}</strong></td>"
                f"<td>{flash_eur:.2f} €</td>"
                f"<td><strong style=\"color: #f472b6;\">{b['real_eur']:.2f} €</strong>{comp_html}</td>"
                f"</tr>"
            )
        return "".join(rows)

    daily_keys_desc = [(d, d) for d in reversed(list(analytics["daily"].keys()))]
    weekly_keys_desc = [(w, w) for w in reversed(list(analytics["weekly"].keys()))]
    month_asc = []
    for m in analytics["monthly"].keys():
        parts = m.split('-')
        lbl = f"{_MONTH_NAMES_ES.get(parts[1], parts[1])} {parts[0]}" if len(parts) == 2 else m
        month_asc.append((m, lbl))

    daily_rows_html = render_period_rows(daily_keys_desc, analytics["daily"]) or "<tr><td colspan='9'>No hay registros diarios.</td></tr>"
    weekly_rows_html = render_period_rows(weekly_keys_desc, analytics["weekly"]) or "<tr><td colspan='9'>No hay registros semanales.</td></tr>"
    monthly_rows_html = render_period_rows(list(reversed(month_asc)), analytics["monthly"]) or "<tr><td colspan='9'>No hay registros mensuales.</td></tr>"

    sorted_ws = sorted(analytics["workspaces"].items(), key=lambda x: x[1]["tot_tokens"], reverse=True)
    ws_rows = []
    chart_ws_labels, chart_ws_tokens, chart_ws_meta = [], [], []
    tot_all = analytics["tot_tokens_all"]
    for ws, st in sorted_ws:
        pct_tot = (st["tot_tokens"] / tot_all * 100.0) if tot_all > 0 else 0.0
        cat_list = sorted(st["topics"].items(), key=lambda x: x[1], reverse=True)
        sig_cats = []
        pills = []
        otros_tok = 0
        for cname, ctok in cat_list:
            pct_cat = (ctok / st["tot_tokens"] * 100.0) if st["tot_tokens"] > 0 else 0.0
            if pct_cat > 7.0 and cname != "Otras tareas / Consultas generales":
                sig_cats.append({"name": cname, "tokens": ctok, "tokens_fmt": format_tokens(ctok), "pct": round(pct_cat, 1)})
                pills.append(f'<span class="cat-pill">{e(cname)} <strong>{pct_cat:.0f}%</strong></span>')
            else:
                otros_tok += ctok
        if otros_tok > 0:
            pct_otros = (otros_tok / st["tot_tokens"] * 100.0) if st["tot_tokens"] > 0 else 0.0
            if sig_cats:
                sig_cats.append({"name": "Otras tareas", "tokens": otros_tok, "tokens_fmt": format_tokens(otros_tok), "pct": round(pct_otros, 1)})
                pills.append(f'<span class="cat-pill">Otras <strong>{pct_otros:.0f}%</strong></span>')
            else:
                sig_cats.append({"name": "Consultas y desarrollo general", "tokens": otros_tok, "tokens_fmt": format_tokens(otros_tok), "pct": 100.0})
                pills.append('<span class="cat-pill">General <strong>100%</strong></span>')
        pills_block = f'<div class="cat-pill-container">{"".join(pills)}</div>' if pills else ""
        ws_rows.append(
            f"<tr>"
            f"<td><strong>{e(ws)}</strong>{pills_block}</td>"
            f"<td>{len(st['sessions'])}</td>"
            f"<td>{format_tokens(st['tot_in'])}</td>"
            f"<td>{format_tokens(st['tot_out'])}</td>"
            f"<td>{format_tokens(st['tot_cache'])}</td>"
            f"<td><strong>{format_tokens(st['tot_tokens'])}</strong></td>"
            f"<td>{pct_tot:.1f}%</td>"
            f"<td><strong style=\"color: #f472b6;\">{st['real_eur']:.2f} €</strong> <small style=\"color: var(--text-muted);\">({e(primary_short)}: {st['flash_eur']:.2f} €)</small></td>"
            f"</tr>"
        )
        if st["tot_tokens"] > 0:
            chart_ws_labels.append(ws)
            chart_ws_tokens.append(round(st["tot_tokens"] / 1_000_000.0, 2))
            chart_ws_meta.append({"name": ws, "total_fmt": format_tokens(st["tot_tokens"]), "pct_global": f"{pct_tot:.1f}", "categories": sig_cats})

    recent_list = sorted(sessions, key=lambda x: x.get("lts") or -1, reverse=True)[:30]
    recent_rows = []
    for s in recent_list:
        dt_str = datetime.fromtimestamp(s["lts"], _LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if s.get("lts") else "Sin fecha"
        s_in = s_out = s_cac = 0
        s_real = s_flash = 0.0
        for day_key, mkey, eid, in_t, out_t, cac_t, _is_est in s["bk"]:
            s_in += in_t
            s_out += out_t
            s_cac += cac_t
            r_in, r_out, r_cac = registry.effective_rates(mkey, day_key, eid)
            _, eur, _ = eval_hypothetical_cost(in_t, out_t, cac_t, r_in, r_out, r_cac, registry.rate_eur)
            s_real += eur
            pr_in, pr_out, pr_cac = registry.effective_rates(primary_key, day_key, 0)
            _, feur, _ = eval_hypothetical_cost(in_t, out_t, cac_t, pr_in, pr_out, pr_cac, registry.rate_eur)
            s_flash += feur
        badges = " ".join(
            _model_badge_html(mk, registry.by_key.get(mk, {}).get("short_label", mk), registry)
            for mk in s.get("used_models", [])
        ) or _model_badge_html(primary_key, primary_short, registry)
        tp_clean = (s["tp"] or "").strip() or "Sin título"
        recent_rows.append(
            f"<tr>"
            f"<td style=\"white-space: nowrap;\">{e(dt_str)}</td>"
            f"<td><span class=\"badge badge-ws\">{e(s['ws'])}</span></td>"
            f"<td title=\"{e(tp_clean)}\" style=\"max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;\">{e(tp_clean)}</td>"
            f"<td><strong>{format_tokens(s_in + s_out + s_cac)}</strong></td>"
            f"<td>{badges}</td>"
            f"<td><strong style=\"color: #f472b6;\">{s_real:.2f} €</strong> <small style=\"color: var(--text-muted);\">({e(primary_short)}: {s_flash:.2f} €)</small></td>"
            f"</tr>"
        )

    model_inspector_rows = []
    model_split_items = []
    for st in analytics["model_stats"]:
        if st["tot_tokens"] == 0 and not st["always_visible"]:
            continue
        pct_m = (st["tot_tokens"] / tot_all * 100.0) if tot_all > 0 else 0.0
        extra = ""
        if st["split_cache_new_in_bars"] and st["tot_tokens"] > 0:
            cpct = (st["tot_cache"] / st["tot_tokens"] * 100.0)
            extra = f' <small style="color:var(--text-muted);">({cpct:.0f}% caché · Nuevos: {format_tokens(st["tot_in"] + st["tot_out"])})</small>'
        model_inspector_rows.append(
            f"<div class=\"inspector-cat-row\">"
            f"<span style=\"color: {st['color']}; font-weight: 600;\">{e(st['icon'])} {e(st['display_name'])}{extra}</span>"
            f"<span style=\"font-size: 11px; color: var(--text-muted);\"><strong>{format_tokens(st['tot_tokens'])}</strong> ({pct_m:.1f}%) · <strong style=\"color:{st['color']};\">{st['cost_eur']:.2f} €</strong></span>"
            f"</div>"
        )
        if st["tot_tokens"] > 0:
            model_split_items.append({
                "name": st["display_name"],
                "tokens_m": round(st["tot_tokens"] / 1_000_000.0, 2),
                "tokens_fmt": format_tokens(st["tot_tokens"]),
                "eur": round(st["cost_eur"], 2),
                "color": st["color"],
            })

    all_daily_asc = list(analytics["daily"].keys())
    d14_keys = all_daily_asc[-14:]
    d30_keys = all_daily_asc[-30:]
    d14_series = _build_period_series(d14_keys, [_format_date_es(d) for d in d14_keys], analytics["daily"], registry)
    d30_series = _build_period_series(d30_keys, [_format_date_es(d) for d in d30_keys], analytics["daily"], registry)

    all_weeks_keys = list(analytics["weekly"].keys())
    all_weeks_data = []
    for wk in all_weeks_keys:
        b = analytics["weekly"][wk]
        pm = {}
        for _, key, _ in registry.ordered_models:
            sl = b["by_model"].get(key)
            if sl:
                tot = sl["in"] + sl["out"] + sl["cache"]
                nw = sl["in"] + sl["out"]
                pm[key] = {
                    "tokens": round(tot / 1_000_000.0, 2),
                    "cache": round(sl["cache"] / 1_000_000.0, 2),
                    "new": round(nw / 1_000_000.0, 2),
                    "cost": round(sl["cost_eur"], 2),
                }
        all_weeks_data.append({"key": wk, "label": wk.split('-')[1] if '-' in wk else wk, "per_model": pm})

    initial_week_start = max(0, len(all_weeks_keys) - 30)
    w30_keys = all_weeks_keys[initial_week_start:]
    weekly_series = _build_period_series(w30_keys, [w.split('-')[1] if '-' in w else w for w in w30_keys], analytics["weekly"], registry)
    monthly_series = _build_period_series([k for k, _ in month_asc], [lbl for _, lbl in month_asc], analytics["monthly"], registry)

    scatter_days = []
    if all_daily_asc:
        first_d = datetime.strptime(all_daily_asc[0], "%Y-%m-%d").date()
        last_d = max(datetime.strptime(all_daily_asc[-1], "%Y-%m-%d").date(), datetime.now().date())
        cur = first_d
        while cur <= last_d:
            d_str = cur.strftime("%Y-%m-%d")
            b = analytics["daily"].get(d_str)
            by_m = {}
            tok_m = 0.0
            real_eur = 0.0
            if b:
                tok_m = round((b["tot_in"] + b["tot_out"] + b["tot_cache"]) / 1_000_000.0, 2)
                real_eur = round(b["real_eur"], 2)
                for _, key, _ in registry.ordered_models:
                    sl = b["by_model"].get(key)
                    if sl and ((sl["in"] + sl["out"] + sl["cache"]) > 0 or sl["cost_eur"] > 0):
                        by_m[key] = {
                            "tokens": round((sl["in"] + sl["out"] + sl["cache"]) / 1_000_000.0, 2),
                            "cache": round(sl["cache"] / 1_000_000.0, 2),
                            "new": round((sl["in"] + sl["out"]) / 1_000_000.0, 2),
                            "cost": round(sl["cost_eur"], 2),
                        }
            scatter_days.append({
                "date": d_str,
                "label": _format_date_es(d_str),
                "tokens": tok_m,
                "real_cost": real_eur,
                "by_model": by_m,
            })
            cur += timedelta(days=1)

    stat_tot_by_k = {st["key"]: st["tot_tokens"] for st in analytics["model_stats"]}
    models_meta = [
        {
            "key": key,
            "display_name": cfg["display_name"],
            "short_name": cfg["short_label"],
            "chart_label": cfg["chart_label"],
            "icon": cfg["icon"],
            "color": cfg["color"],
            "cache_color": cfg["cache_color"],
            "new_color": cfg["new_color"],
            "new_border_color": cfg["new_border_color"],
            "cost_color": cfg["cost_color"],
            "split_cache_new_in_bars": bool(cfg["split_cache_new_in_bars"]),
            "always_visible": bool(cfg["always_visible"]),
            "has_usage": stat_tot_by_k.get(key, 0) > 0,
        }
        for _, key, cfg in registry.ordered_models
    ]

    chart_payload = {
        "models_meta": models_meta,
        "daily14": d14_series,
        "daily30": d30_series,
        "weekly": weekly_series,
        "monthly": monthly_series,
        "all_weeks": all_weeks_data,
        "initial_week_start": initial_week_start,
        "scatter_days": scatter_days,
        "ws_labels": chart_ws_labels,
        "ws_tokens": chart_ws_tokens,
        "ws_meta": chart_ws_meta,
        "token_split": [
            round(analytics["tot_cache_all"] / 1_000_000.0, 2),
            round(analytics["tot_in_all"] / 1_000_000.0, 2),
            round(analytics["tot_out_all"] / 1_000_000.0, 2),
        ],
        "model_split": model_split_items,
    }
    json_chart_payload = json.dumps(chart_payload).replace("</", "<\\/")

    cache_eff = (analytics["tot_cache_all"] / tot_all * 100.0) if tot_all > 0 else 0.0
    cw_b = analytics["weekly"].get(analytics["cur_week_key"])
    cur_week_tot = (cw_b["tot_in"] + cw_b["tot_out"] + cw_b["tot_cache"]) if cw_b else 0
    cur_week_flash_eur = eval_bucket_hypothetical(cw_b, primary_key, registry)[1] if cw_b else 0.0

    hyd = next((s for s in analytics["model_stats"] if s["key"] == "hydrogen"), None)
    if not hyd:
        hyd = next((s for s in analytics["model_stats"] if s["tot_tokens"] > 0), None)
    if hyd:
        hyd_label, hyd_icon, hyd_color = hyd["display_name"], hyd["icon"], hyd["color"]
        hyd_tot = hyd["tot_tokens"]
        hyd_cac_pct = (hyd["tot_cache"] / hyd_tot * 100.0) if hyd_tot > 0 else 0.0
        hyd_new = hyd["tot_in"] + hyd["tot_out"]
        hyd_usd, hyd_eur = hyd["cost_usd"], hyd["cost_eur"]
    else:
        hyd_label, hyd_icon, hyd_color = "Gemini 4 Hydrogen", "💧", "#fbbf24"
        hyd_tot = hyd_new = 0
        hyd_cac_pct = hyd_usd = hyd_eur = 0.0

    now = datetime.now().astimezone()
    gen_time = now.strftime("%d/%m/%Y %H:%M")
    today_str = now.strftime("%Y-%m-%d")

    unknown_banner = ""
    if analytics["unknown_enums"]:
        items = "".join(
            f"<span class='cat-pill' style='border-color:rgba(248,113,113,0.5); color:#fecaca;'>"
            f"enum <strong>{u['enum_id']}</strong> · {u['calls']} pasos · {format_tokens(u['tokens'])} tokens "
            f"(ej. {e(u['sample_cid'][:8])})</span>"
            for u in analytics["unknown_enums"]
        )
        unknown_banner = (
            "<div class='cache-banner' style='background:rgba(248,113,113,0.1); border-color:rgba(248,113,113,0.45);'>"
            "<div style='width:100%;'><strong style='color:#f87171;'>⚠️ Detectados "
            f"{len(analytics['unknown_enums'])} enum(s) de modelo sin mapear en pricing.json</strong>"
            "<p style='font-size:12px; color:var(--text-muted); margin-top:4px;'>"
            "Añade su ID en <code>protobuf_enums</code> dentro de <code>pricing.json</code> para desglosarlos al instante sin tocar código:</p>"
            f"<div class='cat-pill-container' style='margin-top:8px;'>{items}</div></div></div>"
        )

    pricing_boxes = []
    for _, key, c in registry.ordered_models:
        if not c["show_in_pricing_cards"]:
            continue
        r_in, r_out, r_cac = registry.effective_rates(key, today_str, 0)
        note_html = (
            f"<div style='margin-top:8px; font-size:11px; color:var(--text-muted); border-top:1px solid rgba(255,255,255,0.05); padding-top:6px;'>{e(c['pricing_notes'])}</div>"
            if c["pricing_notes"].strip()
            else ""
        )
        box_style = (
            f"border-color:{_hex_with_alpha(c['color'], 0.42)}; box-shadow:0 0 15px {_hex_with_alpha(c['color'], 0.08)};"
            if key in (registry.primary_key, "hydrogen")
            else ""
        )
        pricing_boxes.append(
            f"<div class=\"pricing-box\" style=\"{box_style}\">"
            f"<div class=\"pricing-box-header\"><h4>{e(c['icon'])} {e(c['display_name'])}</h4>"
            f"<span class=\"pricing-model-badge\" style=\"background:{c['badge_bg']}; color:{c['badge_color']}; border-color:{c['badge_border']};\">{e(c['pricing_badge'])}</span></div>"
            f"<div class=\"pricing-row\"><span class=\"pricing-label\">📥 Entrada (Prompt / Contexto nuevo):</span>"
            f"<span class=\"pricing-val\">{r_in:.2f} $ <small style=\"color:var(--text-muted);\">(~{r_in * registry.rate_eur:.2f} €) / 1M</small></span></div>"
            f"<div class=\"pricing-row\"><span class=\"pricing-label\">📤 Salida (Respuestas / Código):</span>"
            f"<span class=\"pricing-val\">{r_out:.2f} $ <small style=\"color:var(--text-muted);\">(~{r_out * registry.rate_eur:.2f} €) / 1M</small></span></div>"
            f"<div class=\"pricing-row\" style=\"background:{_hex_with_alpha(c['color'], 0.08)}; padding:5px 8px; border-radius:6px;\">"
            f"<span class=\"pricing-label\" style=\"color:{c['badge_color']}; font-weight:600;\">⚡ Context Caching:</span>"
            f"<span class=\"pricing-val\" style=\"color:{c['badge_color']}; font-weight:bold;\">{r_cac:.4f} $ <small style=\"color:{c['badge_color']};\">(~{r_cac * registry.rate_eur:.4f} €) / 1M</small></span></div>"
            f"{note_html}</div>"
        )

    audit_lbl = (
        f"Auditoría completa ({scan_info['full_rescan_reason']})"
        if scan_info["full_rescan_triggered"]
        else f"Caché incremental · Auditoría completa {scan_info['runs_since_full_scan']}/{scan_info['full_rescan_interval']}"
    )
    meses_lbl = "1 mes" if analytics["num_months"] == 1 else f"{analytics['num_months']} meses"
    savings_sign = "+" if analytics["real_savings_eur"] >= 0 else ""

    html_content = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{e(registry.sub_name)} - Hub de Rendimiento y Analítica</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        :root {{
            --bg: #0b1120;
            --surface: #1e293b;
            --surface-hover: #334155;
            --surface-card: rgba(30, 41, 59, 0.7);
            --border: #334155;
            --text: #f8fafc;
            --text-muted: #94a3b8;
            --primary: #38bdf8;
            --secondary: #818cf8;
            --green: #4ade80;
            --amber: #fbbf24;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: var(--bg);
            color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            padding: 30px 20px;
            line-height: 1.5;
        }}
        .container {{ max-width: 1440px; margin: 0 auto; }}
        header {{
            margin-bottom: 25px;
            border-bottom: 1px solid var(--border);
            padding-bottom: 20px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 15px;
        }}
        h1 {{ font-size: 24px; color: var(--primary); display: flex; align-items: center; gap: 10px; }}
        .subtitle {{ color: var(--text-muted); font-size: 14px; margin-top: 4px; }}
        .badge {{ padding: 4px 10px; border-radius: 9999px; font-size: 12px; font-weight: 600; display: inline-block; }}
        .badge-success {{ background: rgba(74, 222, 128, 0.15); color: var(--green); }}
        .badge-ws {{ background: rgba(56, 189, 248, 0.15); color: var(--primary); }}

        .fitness-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 25px; }}
        .fitness-card {{
            background: var(--surface-card); backdrop-filter: blur(8px);
            border: 1px solid var(--border); border-radius: 14px; padding: 14px 14px;
            position: relative; overflow: hidden; transition: transform 0.15s ease, border-color 0.15s ease;
        }}
        .fitness-card:hover {{ transform: translateY(-2px); border-color: var(--primary); }}
        .fitness-label {{
            color: var(--text-muted); font-size: 11px; font-weight: 700; text-transform: uppercase;
            letter-spacing: 0.5px; display: flex; align-items: center; gap: 5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }}
        .fitness-val {{ font-size: clamp(18px, 1.4vw, 22px); font-weight: 800; color: var(--text); margin: 5px 0; white-space: nowrap; }}
        .fitness-sub {{ font-size: 11px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
        .fitness-card.hero {{ border-color: var(--primary); background: linear-gradient(145deg, #1e293b, #172554); }}
        @media (max-width: 1024px) {{ .fitness-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
        @media (max-width: 560px) {{ .fitness-grid {{ grid-template-columns: 1fr; }} }}

        .chart-controls {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; flex-wrap: wrap; gap: 12px; }}
        .pills-container {{ display: inline-flex; background: #1e293b; border: 1px solid var(--border); border-radius: 10px; padding: 3px; gap: 4px; }}
        .pill-btn {{ background: transparent; border: none; color: var(--text-muted); padding: 6px 14px; border-radius: 7px; font-size: 13px; font-weight: 600; cursor: pointer; transition: all 0.15s ease; }}
        .pill-btn:hover {{ color: var(--text); background: rgba(255, 255, 255, 0.05); }}
        .pill-btn.active {{ background: var(--primary); color: #0b1120; box-shadow: 0 2px 8px rgba(56, 189, 248, 0.3); }}
        .nav-arrow-btn {{ background: #1e293b; border: 1px solid var(--border); color: var(--primary); padding: 5px 12px; border-radius: 7px; font-size: 12px; font-weight: 700; cursor: pointer; transition: all 0.15s ease; display: inline-flex; align-items: center; gap: 4px; }}
        .nav-arrow-btn:hover {{ background: rgba(56, 189, 248, 0.18); border-color: var(--primary); }}
        .nav-arrow-btn:disabled {{ opacity: 0.35; cursor: not-allowed; border-color: var(--border); color: var(--text-muted); background: transparent; }}

        .main-chart-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 22px; margin-bottom: 25px; }}
        .chart-wrapper-main {{ position: relative; height: 612px; width: 100%; }}
        .secondary-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 20px; margin-bottom: 30px; }}
        .chart-card-small {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 20px; }}
        .chart-wrapper-small {{ position: relative; height: 240px; width: 100%; }}

        .tabs-nav {{ display: flex; gap: 8px; border-bottom: 1px solid var(--border); margin-bottom: 20px; overflow-x: auto; padding-bottom: 4px; }}
        .tab-btn {{ background: transparent; border: none; color: var(--text-muted); padding: 8px 16px; border-radius: 8px 8px 0 0; font-size: 14px; font-weight: 600; cursor: pointer; border-bottom: 2px solid transparent; transition: all 0.15s ease; white-space: nowrap; }}
        .tab-btn:hover {{ color: var(--text); }}
        .tab-btn.active {{ color: var(--primary); border-bottom-color: var(--primary); background: rgba(56, 189, 248, 0.06); }}

        table {{ width: 100%; border-collapse: collapse; background: var(--surface); border-radius: 12px; overflow: hidden; margin-bottom: 25px; font-size: 14px; }}
        th, td {{ padding: 12px 14px; text-align: left; border-bottom: 1px solid var(--border); }}
        th {{ background: #1a2234; color: var(--text-muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }}
        tr:last-child td {{ border-bottom: none; }}
        tr:hover td {{ background: var(--surface-hover); }}

        .tab-content {{ display: none; }}
        .tab-content.active {{ display: block; }}
        .cache-banner {{ background: rgba(56, 189, 248, 0.08); border: 1px solid rgba(56, 189, 248, 0.25); border-radius: 12px; padding: 14px 20px; margin-bottom: 25px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }}
        .project-inspector {{ margin-top: 14px; padding: 12px 14px; background: rgba(15, 23, 42, 0.7); border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 10px; font-size: 12px; }}
        .inspector-title {{ font-weight: 700; font-size: 13px; color: var(--primary); margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; }}
        .inspector-cat-row {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }}
        .inspector-bar-bg {{ width: 100%; height: 6px; background: rgba(255, 255, 255, 0.06); border-radius: 3px; overflow: hidden; margin-bottom: 6px; }}
        .inspector-bar-fill {{ height: 100%; background: linear-gradient(90deg, #38bdf8, #818cf8); border-radius: 3px; transition: width 0.3s ease; }}
        .cat-pill-container {{ display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }}
        .cat-pill {{ display: inline-block; padding: 2px 7px; font-size: 11px; border-radius: 6px; background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.08); color: var(--text-muted); }}
        .cat-pill strong {{ color: var(--primary); }}

        .pricing-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 20px 22px; margin-top: 30px; margin-bottom: 25px; }}
        .pricing-title {{ font-size: 14px; font-weight: 700; color: var(--text); margin-bottom: 14px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }}
        .pricing-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; }}
        .pricing-box {{ background: rgba(15, 23, 42, 0.65); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
        .pricing-box-header {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; border-bottom: 1px solid rgba(255, 255, 255, 0.06); padding-bottom: 8px; gap: 6px; }}
        .pricing-box-header h4 {{ margin: 0; font-size: 14px; color: var(--text); }}
        .pricing-model-badge {{ font-size: 10px; font-weight: 700; text-transform: uppercase; padding: 2px 7px; border-radius: 4px; border: 1px solid rgba(56, 189, 248, 0.3); white-space: nowrap; }}
        .pricing-row {{ display: flex; justify-content: space-between; align-items: center; font-size: 13px; margin-bottom: 8px; gap: 8px; }}
        .pricing-row:last-child {{ margin-bottom: 0; }}
        .pricing-label {{ color: var(--text-muted); }}
        .pricing-val {{ font-weight: 600; color: var(--text); white-space: nowrap; }}
    </style>
</head>
<body>
    <div class="container">
        <header>
            <div>
                <h1>⚡ {e(registry.sub_name)} · Hub de Analítica IA</h1>
                <p class="subtitle">Monitorización dinámica (pricing.json v2) · {e(audit_lbl)} · {e(gen_time)}</p>
            </div>
            <div>
                <span class="badge badge-success">● {len(sessions)} Sesiones · {analytics['active_days']} Días Activos</span>
            </div>
        </header>

        {unknown_banner}

        <div class="fitness-grid">
            <div class="fitness-card hero" title="Racha máxima: {analytics['max_streak']} días seguidos">
                <div class="fitness-label">🔥 Racha Actual</div>
                <div class="fitness-val" style="color: var(--primary);">{analytics['cur_streak']} días</div>
                <div class="fitness-sub">Récord histórico: {analytics['max_streak']} días seguidos</div>
            </div>

            <div class="fitness-card" title="Pico máximo de tokens en 1 día">
                <div class="fitness-label">🏆 Récord en 1 Día</div>
                <div class="fitness-val" style="color: var(--amber);">{format_tokens(analytics['record_day']['tokens'])}</div>
                <div class="fitness-sub">{e(analytics['record_day']['date'])} ({e(analytics['record_day']['workspace'])})</div>
            </div>

            <div class="fitness-card" title="Consumo medio durante los días activos vs naturales">
                <div class="fitness-label">⚖️ Ritmo Diario</div>
                <div class="fitness-val">{format_tokens(analytics['avg_active_daily_tokens'])}/día</div>
                <div class="fitness-sub">Media global: {format_tokens(analytics['avg_daily_tokens'])}/día ({analytics['calendar_days']}d)</div>
            </div>

            <div class="fitness-card" title="Semana ISO en curso ({e(analytics['cur_week_key'])})">
                <div class="fitness-label">📆 Semana Actual</div>
                <div class="fitness-val" style="color: var(--green);">{format_tokens(cur_week_tot)}</div>
                <div class="fitness-sub">Semana {e(analytics['cur_week_key'])} · Ref. Flash {cur_week_flash_eur:.2f} €</div>
            </div>

            <div class="fitness-card" title="Tokens totales acumulados ({tot_all:,})">
                <div class="fitness-label">📊 Volumen Total</div>
                <div class="fitness-val">{format_tokens(tot_all)}</div>
                <div class="fitness-sub">In: {format_tokens(analytics['tot_in_all'])} · Out: {format_tokens(analytics['tot_out_all'])} · Caché: {format_tokens(analytics['tot_cache_all'])}</div>
            </div>

            <div class="fitness-card" title="Porcentaje de tokens servidos desde memoria caché">
                <div class="fitness-label">🛡️ Eficiencia Caché</div>
                <div class="fitness-val" style="color: #22d3ee;">{cache_eff:.1f}%</div>
                <div class="fitness-sub">Contexto reutilizado ({format_tokens(analytics['tot_cache_all'])})</div>
            </div>

            <div class="fitness-card" style="border-color: {_hex_with_alpha(hyd_color, 0.45)}; background: linear-gradient(145deg, #1e293b, #422006);" title="Tokens consumidos con {e(hyd_label)}: Caché ({hyd_cac_pct:.1f}%) · Nuevos {format_tokens(hyd_new)} · Valor ${hyd_usd:.2f} USD">
                <div class="fitness-label" style="color: {hyd_color};">{e(hyd_icon)} {e(hyd_label)}</div>
                <div class="fitness-val" style="color: {hyd_color};">{format_tokens(hyd_tot)}</div>
                <div class="fitness-sub">Valor: {hyd_eur:.2f} € · Caché: {hyd_cac_pct:.1f}% · Nuevos: {format_tokens(hyd_new)}</div>
            </div>

            <div class="fitness-card" style="border-color: rgba(244, 114, 182, 0.4); background: linear-gradient(145deg, #1e293b, #3b0764);" title="Coste real ponderado · Ahorro neto: {savings_sign}{analytics['real_savings_eur']:.2f} € frente a {analytics['total_sub_eur']:.2f} €">
                <div class="fitness-label" style="color: #f472b6;">💎 Valor Real Mix (API)</div>
                <div class="fitness-val" style="color: #f472b6;">{analytics['global_real_eur']:.2f} €</div>
                <div class="fitness-sub">ROI: {analytics['real_roi_pct']:.0f}% ({analytics['real_mult']:.1f}x sobre {analytics['total_sub_eur']:.2f} € · {meses_lbl})</div>
            </div>
        </div>

        <div class="secondary-grid">
            <div class="chart-card-small">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <h3 style="font-size: 15px; margin: 0; color: var(--text);">🍩 Distribución de Tokens por Proyecto</h3>
                    <span style="font-size: 11px; color: var(--text-muted); background: rgba(255,255,255,0.05); padding: 2px 8px; border-radius: 4px;">Pasa el ratón por el quesito</span>
                </div>
                <div class="chart-wrapper-small"><canvas id="projectsDoughnut"></canvas></div>
                <div id="projectInspector" class="project-inspector"></div>
            </div>

            <div class="chart-card-small">
                <h3 style="font-size: 15px; margin-bottom: 12px; color: var(--text);">🛡️ Eficiencia: Caché vs Tokens Nuevos</h3>
                <div class="chart-wrapper-small"><canvas id="efficiencyDoughnut"></canvas></div>
            </div>

            <div class="chart-card-small">
                <h3 style="font-size: 15px; margin-bottom: 12px; color: var(--text);">🤖 Reparto por Modelo (Histórico)</h3>
                <div class="chart-wrapper-small"><canvas id="modelsDoughnut"></canvas></div>
                <div class="project-inspector">
                    <div class="inspector-title">
                        <span>Desglose Real por Modelo</span>
                        <span style="font-size: 11px; color: var(--text-muted); font-weight: normal;">Mix: {analytics['global_real_eur']:.2f} €</span>
                    </div>
                    {"".join(model_inspector_rows)}
                </div>
            </div>
        </div>

        <div class="main-chart-card">
            <div class="chart-controls">
                <div>
                    <h2 style="font-size: 18px; color: var(--text);">📈 Evolución Temporal de Consumo y Valor API</h2>
                    <p style="font-size: 13px; color: var(--text-muted);" id="chartPeriodSubtitle">Mostrando los últimos 14 días activos</p>
                </div>
                <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap;">
                    <div id="weeklyNav" style="display: none; align-items: center; gap: 8px;">
                        <button class="nav-arrow-btn" id="btnWeekPrev" onclick="shiftWeeklyWindow(-15)" title="Retroceder 15 semanas">◀ -15 sem</button>
                        <span id="weeklyRangeLabel" style="font-size: 12px; color: var(--primary); font-weight: 700; min-width: 95px; text-align: center;"></span>
                        <button class="nav-arrow-btn" id="btnWeekNext" onclick="shiftWeeklyWindow(15)" title="Avanzar 15 semanas">+15 sem ▶</button>
                    </div>
                    <div class="pills-container">
                        <button class="pill-btn active" onclick="switchMainPeriod('daily14', this)">14 Días</button>
                        <button class="pill-btn" onclick="switchMainPeriod('daily30', this)">30 Días</button>
                        <button class="pill-btn" onclick="switchMainPeriod('scatter', this)">Histórico Diario Completo</button>
                        <button class="pill-btn" onclick="switchMainPeriod('weekly', this)">Semanas (30 sem)</button>
                        <button class="pill-btn" onclick="switchMainPeriod('monthly', this)">Meses</button>
                    </div>
                </div>
            </div>
            <div class="chart-wrapper-main"><canvas id="timelineChart"></canvas></div>
        </div>

        <div class="tabs-nav">
            <button class="tab-btn active" onclick="switchTab('tab-daily', this)">📅 Historial Diario</button>
            <button class="tab-btn" onclick="switchTab('tab-weekly', this)">📆 Semanal</button>
            <button class="tab-btn" onclick="switchTab('tab-monthly', this)">📊 Mes a Mes</button>
            <button class="tab-btn" onclick="switchTab('tab-projects', this)">📁 Proyectos</button>
            <button class="tab-btn" onclick="switchTab('tab-recent', this)">🕒 Sesiones Recientes</button>
        </div>

        <div id="tab-daily" class="tab-content active">
            <table><thead><tr><th>Fecha</th><th>Top Proyecto</th><th>Sesiones</th><th>Entrada</th><th>Salida</th><th>Caché</th><th>Total Tokens</th><th>Ref. 100% {e(primary_short)}</th><th>Valor Real Mix</th></tr></thead>
            <tbody>{daily_rows_html}</tbody></table>
        </div>
        <div id="tab-weekly" class="tab-content">
            <table><thead><tr><th>Semana ISO</th><th>Top Proyecto</th><th>Sesiones</th><th>Entrada</th><th>Salida</th><th>Caché</th><th>Total Tokens</th><th>Ref. 100% {e(primary_short)}</th><th>Valor Real Mix</th></tr></thead>
            <tbody>{weekly_rows_html}</tbody></table>
        </div>
        <div id="tab-monthly" class="tab-content">
            <table><thead><tr><th>Mes</th><th>Top Proyecto</th><th>Sesiones</th><th>Entrada</th><th>Salida</th><th>Caché</th><th>Total Tokens</th><th>Ref. 100% {e(primary_short)}</th><th>Valor Real Mix</th></tr></thead>
            <tbody>{monthly_rows_html}</tbody></table>
        </div>
        <div id="tab-projects" class="tab-content">
            <table><thead><tr><th>Proyecto</th><th>Sesiones</th><th>Entrada</th><th>Salida</th><th>Caché</th><th>Total Tokens</th><th>% Global</th><th>Valor Real Mix / {e(primary_short)}</th></tr></thead>
            <tbody>{"".join(ws_rows) or "<tr><td colspan='8'>No hay proyectos registrados.</td></tr>"}</tbody></table>
        </div>
        <div id="tab-recent" class="tab-content">
            <table><thead><tr><th>Fecha</th><th>Proyecto</th><th>Petición inicial</th><th>Tokens</th><th>Modelo(s)</th><th>Valor Real / Comparativa</th></tr></thead>
            <tbody>{"".join(recent_rows) or "<tr><td colspan='6'>No hay sesiones registradas.</td></tr>"}</tbody></table>
        </div>

        <div class="pricing-card">
            <div class="pricing-title">
                <span>🏷️ Tarifas Oficiales Vigentes (Cargadas 100% desde <code>pricing.json</code> · Fecha ref: {today_str})</span>
                <span style="font-size: 11px; color: var(--text-muted); font-weight: normal;">Cambio ref: 1 USD = {registry.rate_eur:.2f} EUR · Cuota fija: {registry.monthly_sub_eur:.2f} €/mes</span>
            </div>
            <div class="pricing-grid">{"".join(pricing_boxes)}</div>
        </div>
    </div>

    <script>
        Chart.defaults.color = '#94a3b8';
        Chart.defaults.font.family = '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif';

        const chartDataPayload = {json_chart_payload};
        let mainChartInstance = null;
        let weeklyOffset = chartDataPayload.initial_week_start || 0;

        function getActiveModels(periodKey, pData) {{
            return (chartDataPayload.models_meta || []).filter(m => {{
                if (m.always_visible) return true;
                if (periodKey === 'weekly' && chartDataPayload.all_weeks) return m.has_usage;
                const s = (pData && pData.per_model) ? pData.per_model[m.key] : null;
                if (!s) return false;
                return (s.tokens || []).some(v => v > 0) || (s.costs || []).some(v => v > 0);
            }});
        }}

        function getWeeklySlice(startIdx) {{
            const allW = chartDataPayload.all_weeks || [];
            const endIdx = Math.min(allW.length, startIdx + 30);
            const slice = allW.slice(startIdx, endIdx);
            const perModel = {{}};
            (chartDataPayload.models_meta || []).forEach(m => {{
                perModel[m.key] = {{ tokens: [], cache: [], new: [], costs: [] }};
            }});
            slice.forEach(w => {{
                (chartDataPayload.models_meta || []).forEach(m => {{
                    const pt = (w.per_model && w.per_model[m.key]) ? w.per_model[m.key] : null;
                    perModel[m.key].tokens.push(pt ? pt.tokens : 0);
                    perModel[m.key].cache.push(pt ? pt.cache : 0);
                    perModel[m.key].new.push(pt ? pt.new : 0);
                    perModel[m.key].costs.push(pt ? pt.cost : 0);
                }});
            }});
            return {{ labels: slice.map(w => w.label), per_model: perModel, start: startIdx, end: endIdx, total: allW.length }};
        }}

        function updateWeeklyNavUI(pData) {{
            const navDiv = document.getElementById('weeklyNav');
            if (!navDiv) return;
            navDiv.style.display = 'inline-flex';
            const btnPrev = document.getElementById('btnWeekPrev');
            const btnNext = document.getElementById('btnWeekNext');
            const lblSpan = document.getElementById('weeklyRangeLabel');
            const allW = chartDataPayload.all_weeks || [];
            const firstL = (allW[pData.start] && allW[pData.start].key) ? allW[pData.start].key : '';
            const lastL = (allW[pData.end - 1] && allW[pData.end - 1].key) ? allW[pData.end - 1].key : '';
            if (lblSpan) lblSpan.innerText = firstL && lastL ? (firstL + ' → ' + lastL) : '';
            if (btnPrev) btnPrev.disabled = (pData.start <= 0);
            if (btnNext) btnNext.disabled = (pData.end >= pData.total);
        }}

        function shiftWeeklyWindow(delta) {{
            const allW = chartDataPayload.all_weeks || [];
            const maxStart = Math.max(0, allW.length - 30);
            weeklyOffset = Math.max(0, Math.min(maxStart, weeklyOffset + delta));
            initTimelineChart('weekly');
        }}

        function initTimelineChart(periodKey) {{
            const ctx = document.getElementById('timelineChart').getContext('2d');
            if (mainChartInstance) mainChartInstance.destroy();
            const navDiv = document.getElementById('weeklyNav');
            if (navDiv && periodKey !== 'weekly') navDiv.style.display = 'none';

            if (periodKey === 'scatter') {{
                const sDays = chartDataPayload.scatter_days || [];
                const activeScatterModels = (chartDataPayload.models_meta || []).filter(m => m.has_usage);
                const datasets = [{{
                    label: 'Tokens Diarios Totales (M)',
                    data: sDays.map(d => ({{ x: d.label, y: d.tokens }})),
                    borderColor: '#38bdf8',
                    backgroundColor: 'rgba(56, 189, 248, 0.14)',
                    fill: true,
                    tension: 0.35,
                    borderWidth: 2.5,
                    pointRadius: sDays.map(d => d.tokens > 0 ? 3.5 : 0),
                    pointHoverRadius: 6,
                    yAxisID: 'y'
                }}];
                activeScatterModels.forEach(m => {{
                    datasets.push({{
                        label: 'Uso ' + m.short_name + ' (M)',
                        data: sDays.map(d => ({{ x: d.label, y: (d.by_model && d.by_model[m.key]) ? d.by_model[m.key].tokens : 0 }})),
                        borderColor: m.color,
                        backgroundColor: 'transparent',
                        tension: 0.35,
                        borderWidth: 2,
                        pointRadius: sDays.map(d => (d.by_model && d.by_model[m.key] && d.by_model[m.key].tokens > 0) ? 3 : 0),
                        pointHoverRadius: 5.5,
                        yAxisID: 'y'
                    }});
                    datasets.push({{
                        label: 'Coste ' + m.short_name + ' (€)',
                        data: sDays.map(d => ({{ x: d.label, y: (d.by_model && d.by_model[m.key]) ? d.by_model[m.key].cost : 0 }})),
                        borderColor: m.cost_color || m.color,
                        backgroundColor: 'transparent',
                        borderDash: [4, 4],
                        tension: 0.35,
                        borderWidth: 1.5,
                        pointRadius: 0,
                        yAxisID: 'yCost'
                    }});
                }});

                mainChartInstance = new Chart(ctx, {{
                    type: 'line',
                    data: {{ datasets }},
                    options: {{
                        responsive: true,
                        maintainAspectRatio: false,
                        animation: {{ duration: 350 }},
                        interaction: {{ mode: 'index', intersect: false }},
                        scales: {{
                            x: {{ type: 'category', labels: sDays.map(d => d.label), grid: {{ color: 'rgba(255, 255, 255, 0.04)' }}, ticks: {{ maxTicksLimit: 24, maxRotation: 45, font: {{ size: 11 }} }} }},
                            y: {{ title: {{ display: true, text: 'Millones de Tokens (M)' }}, grid: {{ color: 'rgba(255, 255, 255, 0.05)' }}, beginAtZero: true }},
                            yCost: {{ position: 'right', title: {{ display: true, text: 'Valor API (€)' }}, grid: {{ drawOnChartArea: false }}, ticks: {{ callback: v => v + ' €' }}, beginAtZero: true }}
                        }},
                        plugins: {{
                            tooltip: {{
                                mode: 'index',
                                intersect: false,
                                callbacks: {{
                                    title: items => {{ const idx = items[0] ? items[0].dataIndex : -1; return (idx >= 0 && sDays[idx]) ? ('📅 ' + sDays[idx].date) : ''; }},
                                    label: c => {{
                                        const val = (c.parsed && c.parsed.y !== undefined) ? c.parsed.y : 0;
                                        if (val <= 0) return null;
                                        if (c.dataset.yAxisID === 'yCost') return c.dataset.label + ': ' + val.toFixed(2) + ' €';
                                        return c.dataset.label + ': ' + val.toFixed(2) + ' M tokens';
                                    }},
                                    footer: items => {{
                                        const idx = items[0] ? items[0].dataIndex : -1;
                                        if (idx < 0 || !sDays[idx]) return [];
                                        const d = sDays[idx];
                                        const lines = ['─────────────────────', 'Total Real: ' + d.tokens.toFixed(2) + ' M · Valor: ' + d.real_cost.toFixed(2) + ' €'];
                                        activeScatterModels.forEach(m => {{
                                            const bm = d.by_model ? d.by_model[m.key] : null;
                                            if (bm && bm.tokens > 0) {{
                                                const pct = (bm.cache / bm.tokens * 100).toFixed(1);
                                                lines.push(m.icon + ' ' + m.short_name + ': ' + bm.tokens.toFixed(2) + ' M (' + pct + '% caché · ' + bm.new.toFixed(2) + ' M nuevos)');
                                            }}
                                        }});
                                        return lines;
                                    }}
                                }}
                            }}
                        }}
                    }}
                }});
                return;
            }}

            const isWeekly = (periodKey === 'weekly');
            const pData = isWeekly ? getWeeklySlice(weeklyOffset) : chartDataPayload[periodKey];
            if (isWeekly) updateWeeklyNavUI(pData);
            const activeModels = getActiveModels(periodKey, pData);
            const datasets = [];
            const maxBarThickness = isWeekly ? 16 : 36;
            const maxCostPerModel = [50];

            activeModels.forEach(m => {{
                const s = pData.per_model[m.key];
                if (!s) return;
                if (m.split_cache_new_in_bars) {{
                    datasets.push({{ label: m.chart_label + ' Caché (M)', data: s.cache, backgroundColor: m.cache_color, borderColor: m.color, borderWidth: 1, borderRadius: 2, stack: 'tokens', yAxisID: 'y', maxBarThickness, order: 2 }});
                    datasets.push({{ label: m.chart_label + ' Nuevos (M)', data: s.new, backgroundColor: m.new_color, borderColor: m.new_border_color || m.color, borderWidth: 1.5, borderRadius: 4, stack: 'tokens', yAxisID: 'y', maxBarThickness, order: 2 }});
                }} else {{
                    datasets.push({{ label: m.chart_label + ' (M)', data: s.tokens, backgroundColor: m.cache_color, borderColor: m.color, borderWidth: 1.5, borderRadius: 4, stack: 'tokens', yAxisID: 'y', maxBarThickness, order: 2 }});
                }}
            }});
            activeModels.forEach(m => {{
                const s = pData.per_model[m.key];
                if (!s) return;
                const hasCost = (s.costs || []).some(v => v > 0);
                if (!hasCost && !m.always_visible) return;
                (s.costs || []).forEach(v => maxCostPerModel.push(v));
                datasets.push({{ label: 'Valor ' + m.short_name + ' (€)', data: s.costs, type: 'line', borderColor: m.cost_color || m.color, backgroundColor: 'transparent', borderWidth: m.always_visible ? 2.5 : 2, borderDash: m.always_visible ? [] : [4, 4], pointRadius: isWeekly ? 2.5 : 3.5, tension: 0.3, yAxisID: 'yCost', order: 1 }});
            }});

            mainChartInstance = new Chart(ctx, {{
                type: 'bar',
                data: {{ labels: pData.labels, datasets }},
                options: {{
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: {{ duration: isWeekly ? 350 : 400 }},
                    interaction: {{ mode: 'index', intersect: true }},
                    scales: {{
                        x: {{ stacked: true, ticks: isWeekly ? {{ maxRotation: 0, font: {{ size: 10 }} }} : {{}} }},
                        y: {{ stacked: true, title: {{ display: true, text: 'Millones de Tokens (M)' }}, grid: {{ color: 'rgba(255, 255, 255, 0.05)' }} }},
                        yCost: {{ position: 'right', stacked: false, title: {{ display: true, text: 'Valor API (€)' }}, grid: {{ drawOnChartArea: false }}, ticks: {{ stepSize: 10, callback: v => v + ' €' }}, suggestedMax: Math.max(...maxCostPerModel) * 1.5, min: 0 }}
                    }},
                    plugins: {{
                        tooltip: {{
                            mode: 'index',
                            intersect: true,
                            callbacks: {{
                                title: function(items) {{
                                    if (!items || !items.length) return '';
                                    if (isWeekly) {{
                                        const idx = items[0].dataIndex;
                                        const wItem = chartDataPayload.all_weeks[pData.start + idx];
                                        return '📅 Semana ' + (wItem ? wItem.key : items[0].label);
                                    }}
                                    return items[0].label;
                                }},
                                label: function(c) {{
                                    if ((c.raw || 0) <= 0) return null;
                                    if (c.dataset.yAxisID === 'yCost') return c.dataset.label + ': ' + Number(c.raw).toFixed(2) + ' €';
                                    return c.dataset.label + ': ' + Number(c.raw).toFixed(2) + ' M tokens';
                                }},
                                footer: function(items) {{
                                    if (!items || !items.length) return [];
                                    const idx = items[0].dataIndex;
                                    let totTokens = 0, totCost = 0;
                                    items.forEach(item => {{
                                        if (item.dataset.yAxisID === 'yCost') totCost += (item.raw || 0);
                                        else totTokens += (item.raw || 0);
                                    }});
                                    const lines = ['─────────────────────'];
                                    activeModels.forEach(m => {{
                                        const s = pData.per_model[m.key];
                                        if (!s) return;
                                        const t = s.tokens[idx] || 0;
                                        if (m.split_cache_new_in_bars && t > 0) {{
                                            const cac = s.cache[idx] || 0;
                                            const nw = s.new[idx] || 0;
                                            const pct = (cac / t * 100).toFixed(1);
                                            lines.push(m.icon + ' ' + m.short_name + ': ' + t.toFixed(2) + ' M (' + pct + '% caché · Nuevos: ' + nw.toFixed(2) + ' M)');
                                        }}
                                    }});
                                    lines.push('Total Real: ' + totTokens.toFixed(2) + ' M tokens');
                                    lines.push('Valor Real Mix: ' + totCost.toFixed(2) + ' €');
                                    return lines;
                                }}
                            }}
                        }}
                    }}
                }}
            }});
        }}

        function switchMainPeriod(periodKey, btn) {{
            document.querySelectorAll('.pill-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const activeScatterDays = (chartDataPayload.scatter_days || []).filter(d => (d.tokens || 0) > 0).length;
            const subtitleMap = {{
                'daily14': 'Mostrando los últimos 14 días activos',
                'daily30': 'Mostrando los últimos 30 días activos',
                'scatter': 'Evolución diaria continua suavizada por modelo y valor real (' + (chartDataPayload.scatter_days || []).length + ' días naturales · ' + activeScatterDays + ' activos)',
                'weekly': 'Mostrando ventana de 30 semanas (Navega con ◀ / ▶ de 15 en 15 semanas)',
                'monthly': 'Mostrando la evolución mes a mes'
            }};
            document.getElementById('chartPeriodSubtitle').innerText = subtitleMap[periodKey] || '';
            initTimelineChart(periodKey);
        }}

        function switchTab(tabId, btn) {{
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
            btn.classList.add('active');
            const target = document.getElementById(tabId);
            if (target) target.classList.add('active');
        }}

        function renderInspector(idx) {{
            const meta = (chartDataPayload.ws_meta || [])[idx];
            if (!meta) return;
            const container = document.getElementById('projectInspector');
            if (!container) return;
            let html = '<div class="inspector-title"><span>📁 ' + meta.name + ' (' + meta.total_fmt + ' · ' + meta.pct_global + '% global)</span><span style="font-size: 11px; color: var(--text-muted); font-weight: normal;">Categorías &gt; 7%</span></div>';
            if (meta.categories && meta.categories.length > 0) {{
                meta.categories.forEach(cat => {{
                    html += '<div class="inspector-cat-row"><span style="font-weight: 500; color: var(--text);">' + cat.name + '</span><span style="font-size: 11px; color: var(--text-muted);"><strong style="color: var(--primary);">' + cat.pct.toFixed(1) + '%</strong> (' + cat.tokens_fmt + ')</span></div>';
                    html += '<div class="inspector-bar-bg"><div class="inspector-bar-fill" style="width: ' + Math.min(100, cat.pct) + '%;"></div></div>';
                }});
            }} else {{
                html += '<div style="color: var(--text-muted); font-size: 12px;">Sin desglose de tareas.</div>';
            }}
            container.innerHTML = html;
        }}

        window.addEventListener('DOMContentLoaded', () => {{
            initTimelineChart('daily14');
            new Chart(document.getElementById('projectsDoughnut').getContext('2d'), {{
                type: 'doughnut',
                data: {{ labels: chartDataPayload.ws_labels, datasets: [{{ data: chartDataPayload.ws_tokens, backgroundColor: ['#38bdf8', '#818cf8', '#4ade80', '#fbbf24', '#f472b6', '#a78bfa', '#22d3ee', '#fb923c'], borderColor: '#1e293b', borderWidth: 2 }}] }},
                options: {{ responsive: true, maintainAspectRatio: false, cutout: '62%', onHover: (e, els) => {{ if (els && els.length > 0) renderInspector(els[0].index); }}, plugins: {{ legend: {{ position: 'right', labels: {{ boxWidth: 10, padding: 10, font: {{ size: 11 }} }} }}, tooltip: {{ callbacks: {{ label: c => c.label + ': ' + c.raw + ' M tokens' }} }} }} }}
            }});
            if ((chartDataPayload.ws_meta || []).length > 0) renderInspector(0);

            new Chart(document.getElementById('efficiencyDoughnut').getContext('2d'), {{
                type: 'doughnut',
                data: {{ labels: ['Caché Reutilizada (Ahorro)', 'Entrada Nueva', 'Salida Generada'], datasets: [{{ data: chartDataPayload.token_split, backgroundColor: ['#38bdf8', '#818cf8', '#4ade80'], borderColor: '#1e293b', borderWidth: 2 }}] }},
                options: {{ responsive: true, maintainAspectRatio: false, cutout: '65%', plugins: {{ legend: {{ position: 'right', labels: {{ boxWidth: 12, padding: 14, font: {{ size: 12 }} }} }}, tooltip: {{ callbacks: {{ label: c => c.label + ': ' + c.raw + ' M tokens' }} }} }} }}
            }});

            const ms = chartDataPayload.model_split || [];
            new Chart(document.getElementById('modelsDoughnut').getContext('2d'), {{
                type: 'doughnut',
                data: {{ labels: ms.map(x => x.name), datasets: [{{ data: ms.map(x => x.tokens_m), backgroundColor: ms.map(x => x.color), borderColor: '#1e293b', borderWidth: 2 }}] }},
                options: {{ responsive: true, maintainAspectRatio: false, cutout: '62%', plugins: {{ legend: {{ position: 'right', labels: {{ boxWidth: 10, padding: 10, font: {{ size: 11 }} }} }}, tooltip: {{ callbacks: {{ label: c => {{ const it = ms[c.dataIndex]; return it ? (it.name + ': ' + it.tokens_fmt + ' (' + it.eur.toFixed(2) + ' €)') : ''; }} }} }} }} }}
            }});
        }});
    </script>
</body>
</html>"""

    try:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(html_content)
        return output_path
    except Exception as ex:
        print(f"Error generando HTML: {ex}")
        return None


def main():
    parser = argparse.ArgumentParser(description="Monitor de Tokens y Costes (Hub Dinámico pricing.json v2)")
    parser.add_argument("--month", action="store_true", help="Filtra y muestra únicamente el mes en curso")
    parser.add_argument("--all", action="store_true", help="Muestra todo el histórico acumulado (por defecto)")
    parser.add_argument("--html", action="store_true", help="Genera y abre el reporte HTML interactivo")
    parser.add_argument("--no-open", action="store_true", help="No abre el navegador tras generar --html")
    parser.add_argument("--no-color", action="store_true", help="Deshabilita los colores ANSI en terminal")
    parser.add_argument("--no-cache", action="store_true", help="Fuerza reescaneo completo ignorando la caché")
    parser.add_argument("--json", action="store_true", help="Imprime el resumen completo en formato JSON")
    parser.add_argument("--pricing", help="Ruta alternativa a pricing.json")
    parser.add_argument("--output", help="Ruta alternativa para reporte_consumo.html")
    args = parser.parse_args()

    if args.no_color:
        Colors.disable()

    t0 = time.perf_counter()
    pricing, resolved_pricing_path = load_pricing(args.pricing)
    registry = ModelRegistry(pricing)
    sessions, scan_info = scan_antigravity_usage(
        registry,
        use_cache=(not args.no_cache and args.pricing is None),
        persist_cache=(args.pricing is None),
    )

    if not sessions:
        print(f"{Colors.YELLOW}No se encontraron registros de tokens en ~/.gemini/antigravity/brain/{Colors.RESET}")
        return

    analytics = compute_analytics(sessions, registry)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    if args.json:
        out = {
            "sessions": len(sessions),
            "active_days": analytics["active_days"],
            "tot_in": analytics["tot_in_all"],
            "tot_out": analytics["tot_out_all"],
            "tot_cache": analytics["tot_cache_all"],
            "tot_tokens": analytics["tot_tokens_all"],
            "global_real_eur": round(analytics["global_real_eur"], 2),
            "real_roi_pct": round(analytics["real_roi_pct"], 1),
            "real_mult": round(analytics["real_mult"], 1),
            "num_months": analytics["num_months"],
            "elapsed_ms": elapsed_ms,
            "scan_info": scan_info,
            "unknown_enums": analytics["unknown_enums"],
            "models": [
                {
                    "key": m["key"],
                    "display_name": m["display_name"],
                    "in_tok": m["tot_in"],
                    "out_tok": m["tot_out"],
                    "cache_tok": m["tot_cache"],
                    "tot_tokens": m["tot_tokens"],
                    "cost_usd": round(m["cost_usd"], 2),
                    "cost_eur": round(m["cost_eur"], 2),
                }
                for m in analytics["model_stats"]
            ],
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print_cli_report(
            sessions, analytics, registry, scan_info,
            filter_month=args.month, elapsed_ms=elapsed_ms,
        )

    if args.html:
        base_dir = os.path.dirname(os.path.abspath(resolved_pricing_path or __file__))
        out_html = args.output or os.path.join(base_dir, 'reporte_consumo.html')
        html_file = generate_html_report(sessions, analytics, registry, scan_info, out_html)
        if html_file and not args.json:
            print(f"{Colors.GREEN}Reporte HTML interactivo generado con éxito:{Colors.RESET} {html_file}")
        if html_file and not args.no_open:
            try:
                webbrowser.open('file://' + os.path.abspath(html_file))
            except Exception:
                pass


if __name__ == '__main__':
    main()
