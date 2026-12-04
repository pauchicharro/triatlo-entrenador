"""Comentario del entrenador sobre la última actividad (lo bueno + puntos de mejora).

Cada vez que entra una actividad nueva de Garmin, se prepara un contexto compacto
(la actividad con sus vueltas y zonas, la sesión que tocaba en el plan con sus
ritmos y el objetivo) y se le pide a Claude Code sin interfaz un JSON corto. Se
guarda en la tabla activity_feedback y la portada muestra el de la última sesión.

Uso manual:  app/.venv/bin/python app/feedback.py [--force]
"""

import json
import subprocess
import sys
import threading
from datetime import date, timedelta
from pathlib import Path

import db

ROOT = Path(__file__).parent.parent
SPORTS = ("run", "bike", "swim", "gym")
_lock = threading.Lock()

PROMPT = """Eres el entrenador de Pau (triatleta amateur, ahora preparando la San Silvestre 10K del 31/12 en sub-40 y
después su primera maratón). Analiza SOLO la actividad de abajo frente a lo que pedía el plan.

Responde ÚNICAMENTE con un JSON válido, sin texto antes ni después, con esta forma:
{{"bien": "<1 frase concreta sobre lo que salió bien, con datos (ritmo, FC, regularidad)>",
  "mejoras": ["<punto de mejora concreto y accionable, con números>", "<opcional, otro>"]}}

Reglas: castellano, directo y crítico (si algo estuvo mal, dilo). Máximo 2 mejoras, cada una de menos de 25 palabras.
Rodajes suaves: deben ir con FC <140 (el atleta tiende a ir demasiado rápido). Series y umbral: valora si los ritmos
caen dentro del rango pedido y si fueron regulares. En gimnasio/core valora la constancia y la duración.
Si no hubo sesión planificada, valóralo como actividad libre.

{context}
"""


def _ensure_table():
    with db.connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS activity_feedback (
            activity_id INTEGER PRIMARY KEY, good TEXT, improve TEXT, status TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")


def latest(athlete_id):
    """(actividad, feedback|None) de la última actividad de entreno."""
    _ensure_table()
    import views
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM activities WHERE athlete_id=? ORDER BY start_date_local DESC LIMIT 10",
                            (athlete_id,)).fetchall()
        for a in rows:
            if views._disc(a["sport_type"]) in SPORTS:
                fb = conn.execute("SELECT * FROM activity_feedback WHERE activity_id=?", (a["id"],)).fetchone()
                return a, fb
    return None, None


def _fmt_pace(sec_per_km):
    return f"{int(sec_per_km // 60)}:{int(sec_per_km % 60):02d}"


def build_context(athlete_id, a):
    import plan_tool
    import paces as P
    import views
    sport = views._disc(a["sport_type"])
    d = date.fromisoformat(a["start_date_local"][:10])
    lines = [f"ACTIVIDAD: {views.clean_name(a['name'])} · {a['sport_type']} · {d.isoformat()}",
             f"Distancia {(a['distance_m'] or 0) / 1000:.2f} km · tiempo {(a['moving_time_s'] or 0) / 60:.1f} min"
             f" · FC media {a['average_heartrate'] or '–'} · FC máx {a['max_heartrate'] or '–'}"]
    if a["distance_m"] and a["moving_time_s"] and sport == "run":
        lines.append(f"Ritmo medio {_fmt_pace(a['moving_time_s'] / (a['distance_m'] / 1000))}/km")
    with db.connect() as conn:
        det = conn.execute("SELECT laps FROM activity_details WHERE activity_id=?", (a["id"],)).fetchone()
        met = conn.execute("SELECT metrics FROM activity_metrics WHERE activity_id=?", (a["id"],)).fetchone()
    if det and det["laps"]:
        laps = json.loads(det["laps"])[:30]
        out = []
        for i, l in enumerate(laps, 1):
            dist, t = l.get("distance") or 0, l.get("moving_time") or l.get("elapsed_time") or 0
            pace = f"{_fmt_pace(t / dist * 1000)}/km" if dist > 50 and sport == "run" else ""
            out.append(f"{i}) {dist:.0f} m {int(t // 60)}:{int(t % 60):02d} {pace} FC {l.get('average_heartrate') or '–'}")
        lines.append("VUELTAS: " + " | ".join(out))
    if met and met["metrics"]:
        m = json.loads(met["metrics"])
        z = m.get("hr_zone_s")
        if z and sum(z):
            lines.append("ZONAS FC (Z1<130, Z2 130-139, Z3 140-149, Z4 150-174, Z5 ≥175): "
                         + " ".join(f"Z{i + 1} {v / sum(z) * 100:.0f}%" for i, v in enumerate(z)))
        if m.get("decoupling_pct") is not None:
            lines.append(f"Desacople {m['decoupling_pct']}%")
    plan = db.active_plan(athlete_id)
    pz = plan_tool.current_paces(athlete_id)
    if plan:
        rows = db.plan_sessions(plan["id"], (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat())
        acts = db.activities_between(athlete_id, (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat())
        st = views.match_sessions(rows, acts, date.today())
        match = next((r for r in rows if st[r["id"]][2] is not None and st[r["id"]][2]["id"] == a["id"]), None)
        if match:
            s = json.loads(match["session"])
            blocks = " / ".join(f"{b.get('name')}: {P.render_text(b.get('text', ''), pz) if pz else b.get('text', '')}"
                                for b in s.get("blocks") or [])
            lines.append(f"SESIÓN PLANIFICADA ({match['date']}{', CLAVE' if match['key_session'] else ''}): "
                         f"{s.get('title')} · {blocks}"
                         + (f" · Notas: {P.render_text(s['notes'], pz) if pz else s['notes']}" if s.get("notes") else ""))
        else:
            lines.append("SESIÓN PLANIFICADA: ninguna que encaje (actividad libre).")
    if pz:
        lines.append("RITMOS ACTUALES: " + " · ".join(f"{k} {v['text']}" for k, v in pz.items()))
    return "\n".join(lines)


def _claude(prompt):
    import coach_chat
    bin_ = coach_chat._claude_bin()
    if not bin_:
        raise RuntimeError("No encuentro Claude Code")
    r = subprocess.run([bin_, "-p", prompt, "--output-format", "json", "--max-turns", "1"],
                       cwd=ROOT, capture_output=True, text=True, timeout=300)
    out = json.loads(r.stdout or "{}").get("result") or ""
    s, e = out.find("{"), out.rfind("}")
    return json.loads(out[s:e + 1])


def generate(athlete_id, a):
    _ensure_table()
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO activity_feedback (activity_id, status) VALUES (?, 'pending')", (a["id"],))
    try:
        res = _claude(PROMPT.format(context=build_context(athlete_id, a)))
        good, imp = str(res.get("bien", "")).strip(), [str(x).strip() for x in res.get("mejoras", []) if str(x).strip()][:2]
        with db.connect() as conn:
            conn.execute("UPDATE activity_feedback SET good=?, improve=?, status='done' WHERE activity_id=?",
                         (good, json.dumps(imp, ensure_ascii=False), a["id"]))
    except Exception as e:
        with db.connect() as conn:
            conn.execute("UPDATE activity_feedback SET status='error', good=? WHERE activity_id=?", (str(e)[:200], a["id"]))


def ensure_latest(athlete_id, background=True, force=False):
    """Si la última actividad (de los últimos 3 días) no tiene comentario, lo genera."""
    a, fb = latest(athlete_id)
    if not a or (a["start_date_local"][:10] < (date.today() - timedelta(days=3)).isoformat()):
        return
    if fb and not force and fb["status"] in ("done", "pending"):
        return

    def run():
        if not _lock.acquire(blocking=False):
            return
        try:
            generate(athlete_id, a)
        finally:
            _lock.release()
    if background:
        threading.Thread(target=run, daemon=True, name="feedback").start()
    else:
        run()


if __name__ == "__main__":
    db.init()
    aid = db.all_athletes()[0]["id"]
    ensure_latest(aid, background=False, force="--force" in sys.argv)
    a, fb = latest(aid)
    print(dict(fb) if fb else "sin comentario")
