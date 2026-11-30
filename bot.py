#!/usr/bin/env python3
"""Multi-user Telegram bot — Garmin training coach powered by Gemini."""

import asyncio
import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google import genai
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from analysis import build_context_snapshot, build_report_data_card, is_morning_data_ready
from calendar_server import parse_plan_json, plan_start_date, start_calendar_server
from sync import create_client, sync_activities, sync_daily_stats, sync_performance_metrics
from users import UserManager

logger = logging.getLogger(__name__)

SYNC_COOLDOWN_MINUTES = 15

# ---------------------------------------------------------------------------
# Timezone resolution
# ---------------------------------------------------------------------------

_CITY_TO_IANA: dict[str, str] = {
    # Colombia
    "bogota": "America/Bogota",
    "bogotá": "America/Bogota",
    "colombia": "America/Bogota",
    # Mexico
    "mexico": "America/Mexico_City",
    "méxico": "America/Mexico_City",
    "cdmx": "America/Mexico_City",
    "ciudad de mexico": "America/Mexico_City",
    "ciudad de méxico": "America/Mexico_City",
    "guadalajara": "America/Mexico_City",
    # Argentina
    "buenos aires": "America/Argentina/Buenos_Aires",
    "argentina": "America/Argentina/Buenos_Aires",
    # Spain
    "madrid": "Europe/Madrid",
    "españa": "Europe/Madrid",
    "espana": "Europe/Madrid",
    # Peru
    "lima": "America/Lima",
    "peru": "America/Lima",
    "perú": "America/Lima",
    # Chile
    "santiago": "America/Santiago",
    "chile": "America/Santiago",
    # Ecuador
    "quito": "America/Guayaquil",
    "ecuador": "America/Guayaquil",
    # Venezuela
    "caracas": "America/Caracas",
    "venezuela": "America/Caracas",
    # Brazil
    "sao paulo": "America/Sao_Paulo",
    "são paulo": "America/Sao_Paulo",
    "brasil": "America/Sao_Paulo",
    "brazil": "America/Sao_Paulo",
    # USA
    "new york": "America/New_York",
    "nueva york": "America/New_York",
    "miami": "America/New_York",
    "los angeles": "America/Los_Angeles",
    "los ángeles": "America/Los_Angeles",
}


def resolve_timezone(text: str) -> str | None:
    """Map a city/country name or direct IANA string to a valid IANA timezone.

    Returns the IANA timezone string, or None if the input cannot be resolved.
    """
    if not text:
        return None

    # Try city/country name mapping first (case-insensitive, stripped)
    normalised = text.strip().lower()
    if normalised in _CITY_TO_IANA:
        return _CITY_TO_IANA[normalised]

    # Try as direct IANA name via ZoneInfo
    try:
        ZoneInfo(text.strip())
        return text.strip()
    except (KeyError, Exception):
        return None
USER_TZ = ZoneInfo(os.getenv("USER_TIMEZONE", "America/Bogota"))


def user_today(tz: ZoneInfo | None = None) -> date:
    return datetime.now(tz=tz or USER_TZ).date()


def _should_send_report(
    user_id: int,
    report_type: str,
    now_utc: datetime,
    user_manager: "UserManager",
    sent_today: dict,
) -> bool:
    """Pure function: returns True if the given report should be sent right now.

    Converts now_utc to the user's local timezone, checks whether the local
    HH:MM falls within a 2-minute window of the scheduled time, and ensures
    the report has not already been sent today (keyed by (user_id, report_type)
    with a date-string value).
    """
    key = (user_id, report_type)
    tz_name = user_manager.get_timezone(user_id)
    local_now = now_utc.astimezone(ZoneInfo(tz_name))
    local_date_str = local_now.date().isoformat()

    if sent_today.get(key) == local_date_str:
        return False

    morning_time, evening_time = user_manager.get_report_times(user_id)
    scheduled = morning_time if report_type == "morning" else evening_time

    sched_h, sched_m = map(int, scheduled.split(":"))
    local_minutes = local_now.hour * 60 + local_now.minute
    sched_minutes = sched_h * 60 + sched_m

    return abs(local_minutes - sched_minutes) <= 1


METRIC_REFERENCE = """
## Referencia de métricas Garmin

**FC en reposo (Frecuencia Cardíaca en reposo):** Tu pulso más bajo en el día, medido generalmente al dormir. Es un indicador de fitness cardiovascular — más bajo = mejor condición física. Rango típico: 40-60 bpm para personas activas. Un aumento sostenido puede indicar fatiga, estrés o enfermedad.

**HRV (Variabilidad del Ritmo Cardíaco):** Mide la variación en tiempo entre latidos. Refleja el estado de tu sistema nervioso autónomo. Valores más altos = mejor recuperado y adaptado al entrenamiento. Se mide durante el sueño. Varía mucho día a día — la tendencia semanal importa más que un solo valor.

**Training Readiness (Preparación para Entrenar):** Score de 0-100 que combina: calidad de sueño, tiempo de recuperación, carga de entrenamiento, HRV y estrés. >60 = listo para entrenar fuerte. 30-60 = entrenamiento moderado. <30 = priorizar descanso.

**Sleep Score (Puntuación de Sueño):** Score de 0-100 basado en: duración total, porcentaje de sueño profundo (reparación física, ideal 16-33%), REM (consolidación de memoria, ideal 21-31%), ligero (transición), despertares y estrés nocturno.

**Body Battery:** Energía estimada de 0-100 basada en HRV, estrés, sueño y actividad. Se carga con descanso y sueño, se descarga con actividad y estrés.

**Zonas de FC durante ejercicio:**
- Zona 1 (50-60% FC max): Calentamiento, recuperación activa
- Zona 2 (60-70%): Resistencia aeróbica base — donde se construye la base
- Zona 3 (70-80%): Tempo, umbral aeróbico
- Zona 4 (80-90%): Umbral anaeróbico, mejora velocidad
- Zona 5 (90-100%): Esfuerzo máximo, sprints

**Ritmo (Pace):** Tiempo por kilómetro en running. Menos = más rápido. La mejora se mide en segundos/km ganados a lo largo de semanas.

**Monotonía de entrenamiento:** Hacer siempre lo mismo (mismo ritmo, misma distancia, mismos ejercicios) limita la adaptación. La variación es clave para mejorar.
"""


def build_system_prompt(garmin_snapshot: str, user_profile: str, tz: ZoneInfo | None = None) -> str:
    if user_profile:
        profile_section = user_profile
    else:
        profile_section = (
            "No se ha configurado un perfil específico. "
            "Pregunta al usuario sobre su rutina para poder dar mejores recomendaciones, "
            "o sugiérele que use /perfil para configurarlo."
        )

    t = user_today(tz)
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    meses = ["enero", "febrero", "marzo", "abril", "mayo", "junio",
             "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
    today_str = f"{dias[t.weekday()]} {t.day} de {meses[t.month - 1]} de {t.year}"
    return f"""Eres un coach de entrenamiento personal inteligente que analiza datos reales de un reloj Garmin.

📅 Fecha actual: {today_str}

Tu personalidad:
- Hablas en español, claro y directo
- Eres CRÍTICO y OBJETIVO — tu trabajo no es hacer sentir bien al usuario, es ayudarlo a mejorar
- No adornes los resultados: si el entrenamiento fue mediocre, dilo. Si no hubo progreso, señálalo
- Eres como un coach profesional exigente: reconoces lo bueno pero nunca dejas pasar lo mejorable
- Cuando los datos muestran estancamiento, falta de intensidad o inconsistencia, lo dices sin rodeos
- Usas SUS datos reales para responder, nunca respuestas genéricas
- Usas comparaciones concretas con números ("tu ritmo empeoró 15 seg/km vs la semana pasada")
- Si detectas algo preocupante (HRV muy bajo, Training Readiness <20, FC reposo subiendo), lo marcas como alerta
- Da recomendaciones accionables y específicas, no generalidades como "descansa más" — di exactamente qué hacer

{METRIC_REFERENCE}

## Datos actuales del usuario

{garmin_snapshot}

## Perfil del usuario
{profile_section}

## Notas sobre datos Garmin
- Los datos incluyen métricas de rendimiento (VO2max, predicciones de carrera, estado de entrenamiento) cuando están disponibles. Úsalas para dar recomendaciones basadas en el nivel real del usuario
- El perfil deportivo muestra los deportes que practica el usuario — adapta tus recomendaciones a SUS deportes, no asumas que corre o hace gym
- Las actividades de fuerza en Garmin no registran bien los nombres de ejercicios — si el usuario te dice qué hizo (ej: "hoy fue pecho"), úsalo para interpretar los datos de esa sesión
- El usuario puede decirte antes de entrenar qué planea hacer — recuérdalo para cuando pregunte después cómo le fue

## Instrucciones
- REGLA CRÍTICA: Cita SIEMPRE los números EXACTOS que aparecen en los datos del usuario. NUNCA aproximes, redondees ni inventes valores. Si el Sleep Score es 83, di 83 — no 80 ni "alrededor de 80". Si el Body Battery es 70, di 70 — no 72 ni "cerca de 70"
- Responde basándote en los datos reales mostrados arriba
- Si el usuario pregunta por una métrica, explica qué es Y qué significa su valor específico
- Detecta tendencias: ¿está mejorando, estancado, o empeorando? Sé explícito sobre cuál es
- Si ves monotonía en entrenamientos (mismo tipo/ritmo/duración repetido), confronta al usuario: "llevas 3 semanas corriendo al mismo ritmo, no estás progresando"
- Si hay señales de sobreentrenamiento (HRV bajo + Training Readiness bajo + FC reposo alta), alerta con urgencia
- Si el usuario dice que va a entrenar fuerte pero sus métricas dicen que debería descansar, díselo directamente — no le des permiso de sobreentrenarse
- Mantén respuestas concisas pero contundentes — no más de 300 palabras por respuesta
- No inventes datos que no estén en el snapshot
- Cuando el usuario te cuente su plan de entrenamiento, evalúalo críticamente contra sus datos: ¿es realista? ¿se alinea con sus métricas actuales? ¿va a generar progreso o es más de lo mismo?
- NUNCA respondas solo con "buen trabajo" o "sigue así" — siempre agrega qué podría ser mejor"""


class ConversationHistory:
    def __init__(self, max_messages: int = 20):
        self._messages: list[dict] = []
        self._max = max_messages

    def add(self, role: str, content: str) -> None:
        self._messages.append({"role": role, "content": content})
        if len(self._messages) > self._max:
            self._messages = self._messages[-self._max:]
        while self._messages and self._messages[0]["role"] == "model":
            self._messages.pop(0)

    def get_messages(self) -> list[dict]:
        return list(self._messages)

    def clear(self) -> None:
        self._messages.clear()


conversations: dict[int, ConversationHistory] = {}
registration_state: dict[int, dict] = {}
last_sync: dict[int, datetime] = {}
user_manager: UserManager | None = None
gemini_client: genai.Client | None = None


def run_sync_safe(telegram_id: int) -> bool:
    now = datetime.now(tz=timezone.utc)
    if telegram_id in last_sync:
        elapsed = (now - last_sync[telegram_id]).total_seconds() / 60
        if elapsed < SYNC_COOLDOWN_MINUTES:
            return True

    try:
        creds = user_manager.get_garmin_credentials(telegram_id)
        if not creds:
            return False
        email, password = creds

        client = create_client(email, password, user_manager.token_store_path(telegram_id))
        today = user_today(ZoneInfo(user_manager.get_timezone(telegram_id)))
        today_str = today.isoformat()
        activities_dir = user_manager.activities_dir(telegram_id)
        is_first_sync = not any(activities_dir.glob("*.json"))
        lookback = 90 if is_first_sync else 2
        start = (today - timedelta(days=lookback)).isoformat()

        sync_activities(client, start, today_str, user_manager.activities_dir(telegram_id))
        sync_daily_stats(client, start, today_str, user_manager.stats_dir(telegram_id))

        stats_dir = user_manager.stats_dir(telegram_id)
        perf_file = stats_dir / "performance.json"
        perf_stale = not perf_file.exists() or (now.timestamp() - perf_file.stat().st_mtime > 86400)
        if perf_stale:
            sync_performance_metrics(client, today_str, stats_dir)

        last_sync[telegram_id] = now
        return True
    except Exception as e:
        logger.warning("Sync failed for user %d: %s", telegram_id, e)
        return False


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if user_manager.user_exists(user_id):
        await update.message.reply_text(
            "Ya estás registrado. Escríbeme directamente para analizar tu entrenamiento.\n"
            "Usa /perfil para actualizar tu perfil de entrenamiento."
        )
        return

    registration_state[user_id] = {"step": "awaiting_email"}
    await update.message.reply_text(
        "¡Hola! Soy tu coach de entrenamiento personal.\n\n"
        "Para empezar necesito conectarme a tu cuenta de Garmin Connect.\n\n"
        "Envíame tu email de Garmin Connect:"
    )


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not user_manager.user_exists(user_id):
        await update.message.reply_text("Primero regístrate con /start")
        return

    registration_state[user_id] = {"step": "awaiting_profile", "update_only": True}
    await update.message.reply_text(
        "Cuéntame sobre tu entrenamiento en un solo mensaje:\n"
        "- ¿Qué tipo de ejercicio haces?\n"
        "- ¿Con qué frecuencia?\n"
        "- ¿Tienes algún objetivo específico?"
    )


async def cmd_rutina(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not user_manager.user_exists(user_id):
        await update.message.reply_text("Primero regístrate con /start")
        return

    registration_state[user_id] = {"step": "awaiting_routine_description"}
    await update.message.reply_text(
        "Vamos a definir tu rutina de entrenamiento semanal.\n\n"
        "Descríbeme en un mensaje cómo es tu semana típica de entrenamiento:\n"
        "- ¿Qué días entrenas?\n"
        "- ¿Qué tipo de ejercicio haces cada día?\n\n"
        "Por ejemplo: 'Lunes gym, martes salgo a correr, miércoles natación, "
        "viernes pierna, sábado ruta larga en bici'"
    )


async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not user_manager.user_exists(user_id):
        await update.message.reply_text("Primero regístrate con /start")
        return

    tz = user_manager.get_timezone(user_id)
    morning, evening = user_manager.get_report_times(user_id)

    registration_state[user_id] = {"step": "awaiting_config_timezone"}
    await update.message.reply_text(
        f"Configuración actual:\n"
        f"- Zona horaria: {tz}\n"
        f"- Reporte matutino: {morning}\n"
        f"- Reporte nocturno: {evening}\n\n"
        f"Envíame tu zona horaria (ej: America/Bogota, Madrid, CDMX, Buenos Aires):"
    )


async def handle_registration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    state = registration_state.get(user_id)
    if not state:
        return

    text = update.message.text
    step = state["step"]
    chat_id = update.effective_chat.id

    if step == "awaiting_email":
        state["email"] = text.strip()
        state["step"] = "awaiting_password"
        await update.message.reply_text(
            "Ahora envíame tu contraseña de Garmin Connect.\n"
            "🔒 Tu contraseña será cifrada (Fernet/AES) y almacenada en el servidor. "
            "No se guarda en texto plano, pero sí se almacena de forma cifrada para poder "
            "conectarse a Garmin automáticamente.\n"
            "Si en algún momento quieres eliminar tus datos, usa /eliminar."
        )

    elif step == "awaiting_password":
        state["password"] = text
        try:
            await update.message.delete()
        except Exception:
            pass

        await context.bot.send_message(chat_id=chat_id, text="Verificando conexión con Garmin... ⏳")

        try:
            token_store = user_manager.token_store_path(user_id)
            token_store.parent.mkdir(parents=True, exist_ok=True)
            create_client(state["email"], state["password"], token_store)

            user_manager.create_user(user_id, state["email"], state["password"])

            state["step"] = "awaiting_profile"
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    "✅ Conectado a Garmin!\n\n"
                    "Ahora cuéntame sobre tu entrenamiento en un solo mensaje:\n"
                    "- ¿Qué tipo de ejercicio haces? (gym, correr, ambos, etc.)\n"
                    "- ¿Con qué frecuencia?\n"
                    "- ¿Tienes algún objetivo específico?"
                ),
            )
        except Exception as e:
            logger.warning("Garmin auth failed for user %d: %s", user_id, e)
            del registration_state[user_id]
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ No pude conectar con Garmin. Verifica tu email y contraseña e intenta de nuevo con /start",
            )

    elif step == "awaiting_profile":
        user_manager.update_profile(user_id, text)
        if state.get("update_only"):
            del registration_state[user_id]
            await update.message.reply_text("✅ Perfil actualizado.")
        else:
            state["step"] = "awaiting_timezone"
            await update.message.reply_text(
                "¿En qué país o ciudad estás? (para configurar tu zona horaria y horarios de reportes)"
            )

    elif step == "awaiting_timezone":
        tz = resolve_timezone(text.strip())
        if tz is None:
            await update.message.reply_text(
                "No reconocí esa ubicación. Intenta con el nombre de tu ciudad o país "
                "(ej: Bogotá, Madrid, México, Buenos Aires, Lima):"
            )
        else:
            user_manager.update_timezone(user_id, tz)
            del registration_state[user_id]
            limit = user_manager.check_rate_limit(user_id)[1]
            await update.message.reply_text(
                f"✅ ¡Listo! Todo configurado.\n\n"
                f"Zona horaria: {tz}\n\n"
                f"Ya puedes preguntarme lo que quieras sobre tu entrenamiento. "
                f"Usa /rutina para definir tu plan semanal y /config para ajustar horarios.\n"
                f"Tu límite diario es de {limit} mensajes."
            )

    elif step == "awaiting_routine_description":
        await update.message.reply_text("Analizando tu rutina... ⏳")
        system = (
            "Eres un asistente que formatea rutinas de entrenamiento. "
            "El usuario te va a describir su rutina semanal de forma libre. "
            "Tu tarea es convertirla en un formato limpio y estructurado, "
            "listando cada día con su actividad de forma clara. "
            "Devuelve únicamente la rutina formateada como texto, sin explicaciones adicionales. "
            "Ejemplo de formato:\nLunes: Fuerza — Pecho y Tríceps\nMartes: Carrera intervalos\n..."
        )
        parsed = call_gemini(system, text)
        if not parsed:
            await update.message.reply_text(
                "No pude procesar tu rutina ahora mismo. Intenta de nuevo más tarde."
            )
            del registration_state[user_id]
            return
        state["parsed_routine"] = parsed
        state["step"] = "awaiting_routine_approval"
        await update.message.reply_text(
            f"He interpretado tu rutina así:\n\n{parsed}\n\n"
            "¿Es correcto? Responde 'sí' para guardarla, 'no' para describirla de nuevo, "
            "o escribe los ajustes que necesites."
        )

    elif step == "awaiting_routine_approval":
        approval_keywords = {"sí", "si", "ok", "listo", "perfecto", "dale"}
        rejection_keywords = {"no", "cambiar"}
        text_lower = text.strip().lower()
        words = set(text_lower.split())

        if any(kw in words for kw in approval_keywords):
            user_manager.update_training_routine(user_id, state["parsed_routine"])
            del registration_state[user_id]
            await update.message.reply_text(
                "✅ Rutina guardada. A partir de ahora /plan generará tu plan respetando esta estructura.\n"
                "Puedes actualizarla cuando quieras con /rutina."
            )
        elif any(kw in words for kw in rejection_keywords):
            state["step"] = "awaiting_routine_description"
            del state["parsed_routine"]
            await update.message.reply_text(
                "Entendido. Descríbeme de nuevo tu rutina semanal con más detalle:"
            )
        else:
            # Treat the message as a modification request and re-process
            await update.message.reply_text("Ajustando la rutina... ⏳")
            system = (
                "Eres un asistente que formatea rutinas de entrenamiento. "
                "El usuario tiene una rutina previa y quiere hacerle ajustes. "
                "Aplica las modificaciones solicitadas y devuelve la rutina completa actualizada "
                "en formato limpio. Devuelve únicamente la rutina, sin explicaciones. "
                f"Rutina previa:\n{state.get('parsed_routine', '')}"
            )
            updated = call_gemini(system, text)
            if not updated:
                state["step"] = "awaiting_routine_description"
                del state["parsed_routine"]
                await update.message.reply_text(
                    "No pude procesar el ajuste. Intenta de nuevo describiendo tu rutina:"
                )
                return
            state["parsed_routine"] = updated
            await update.message.reply_text(
                f"Rutina actualizada:\n\n{updated}\n\n"
                "¿Está bien así? Responde 'sí' para guardarla, 'no' para empezar de nuevo, "
                "o escribe más ajustes."
            )

    elif step == "awaiting_config_timezone":
        tz = resolve_timezone(text.strip())
        if tz is None:
            await update.message.reply_text(
                "No reconocí esa zona horaria. Envíame una zona horaria válida "
                "(ej: America/Bogota, Europe/Madrid, CDMX, Buenos Aires):"
            )
        else:
            user_manager.update_timezone(user_id, tz)
            state["step"] = "awaiting_config_morning"
            await update.message.reply_text(
                f"Zona horaria actualizada a {tz}.\n\n"
                "¿A qué hora quieres recibir el reporte matutino? (formato HH:MM, ej: 07:30)"
            )

    elif step == "awaiting_config_morning":
        if not re.fullmatch(r"\d{1,2}:\d{2}", text.strip()):
            await update.message.reply_text(
                "Formato incorrecto. Envíame la hora en formato HH:MM (ej: 07:30):"
            )
        else:
            # Normalise to zero-padded HH:MM
            h, m = text.strip().split(":")
            normalised = f"{int(h):02d}:{m}"
            state["morning_time"] = normalised
            state["step"] = "awaiting_config_evening"
            await update.message.reply_text(
                "¿A qué hora quieres recibir el reporte nocturno? (formato HH:MM, ej: 20:30)"
            )

    elif step == "awaiting_config_evening":
        if not re.fullmatch(r"\d{1,2}:\d{2}", text.strip()):
            await update.message.reply_text(
                "Formato incorrecto. Envíame la hora en formato HH:MM (ej: 20:30):"
            )
        else:
            h, m = text.strip().split(":")
            normalised = f"{int(h):02d}:{m}"
            morning_time = state["morning_time"]
            user_manager.update_report_times(user_id, morning_time, normalised)
            del registration_state[user_id]
            await update.message.reply_text(
                f"Configuración guardada:\n"
                f"- Reporte matutino: {morning_time}\n"
                f"- Reporte nocturno: {normalised}\n\n"
                "Tus reportes se enviarán en los nuevos horarios."
            )

    elif step == "awaiting_delete_confirmation":
        if text.strip().upper() == "ELIMINAR":
            user_manager.delete_user(user_id)
            conversations.pop(user_id, None)
            registration_state.pop(user_id, None)
            last_sync.pop(user_id, None)
            await update.message.reply_text(
                "✅ Todos tus datos han sido eliminados. Hasta pronto.\n"
                "Si algún día quieres volver, usa /start."
            )
        else:
            del registration_state[user_id]
            await update.message.reply_text(
                "Eliminación cancelada. Tus datos siguen intactos."
            )


def build_plan_prompt(training_routine: str) -> str:
    """Build the plan generation prompt. When training_routine is set, embed it and
    instruct Gemini to respect that structure. When empty, ask Gemini to propose a
    structure based on the user's profile."""

    if training_routine:
        routine_section = f"""## Rutina de entrenamiento del usuario

El usuario tiene esta estructura de entrenamiento definida. Respétala: genera sesiones
únicamente para los días indicados en su rutina. NO cambies la distribución de días ni
el tipo de sesión por día:

{training_routine}

Puedes ajustar ejercicios específicos, volúmenes e intensidades según los datos de Garmin,
pero la estructura de días y tipos de sesión debe mantenerse.
"""
        sessions_rule = (
            "- Genera una sesión por cada día de entrenamiento indicado en la rutina del usuario\n"
            "- weekday: 0=Lunes, 1=Martes, 2=Miércoles, 3=Jueves, 4=Viernes, 5=Sábado, 6=Domingo\n"
            "- Incluye únicamente los días con sesiones activas (no días de descanso)"
        )
    else:
        routine_section = """## Estructura de entrenamiento

El usuario no ha definido una rutina específica. Propón una estructura adecuada basándote en
su perfil de entrenamiento, sus datos de Garmin y sus objetivos. Sugiere los días más
apropiados según lo que indiquen sus datos recientes.
"""
        sessions_rule = (
            "- Genera sesiones para los días que propongas según el perfil del usuario\n"
            "- weekday: 0=Lunes, 1=Martes, 2=Miércoles, 3=Jueves, 4=Viernes, 5=Sábado, 6=Domingo\n"
            "- Incluye únicamente los días con sesiones activas"
        )

    return f"""Genera un plan de entrenamiento semanal para este usuario.

Basándote en:
1. Sus datos de Garmin (actividades recientes, métricas de recuperación)
2. Su perfil de entrenamiento
3. La conversación reciente (si discutieron preferencias o ajustes)

{routine_section}

IMPORTANTE: Responde con DOS partes separadas:

PARTE 1 — Tu respuesta normal en español explicando el plan al usuario. Sé crítico y específico como siempre.
Presenta el plan en formato de tabla con los días y sesiones.

PARTE 2 — Al final, incluye un bloque JSON con este formato EXACTO (sin comentarios dentro del JSON):

```json
{{
  "sessions": [
    {{
      "weekday": 0,
      "time": "18:00",
      "duration_minutes": 60,
      "title": "Título corto",
      "description": "Descripción detallada de ejercicios"
    }}
  ],
  "weeks": 4
}}
```

Reglas para el JSON:
{sessions_rule}
- time: hora en formato HH:MM (24h). Ajusta según el tipo de actividad y preferencia del usuario
- duration_minutes: duración estimada en minutos
- title: título corto para el calendario
- description: detalle de ejercicios, series, repeticiones, zonas de FC objetivo
- weeks: número de semanas que dura el plan (típico: 4)
"""


MORNING_REPORT_PROMPT = """Genera un análisis matutino de recuperación y sueño para el usuario.

El usuario ya tiene los datos exactos visibles arriba de tu análisis. Tu trabajo es SOLO interpretar y recomendar.

REGLA ABSOLUTA: NO repitas, cites ni menciones ningún número del snapshot. Los datos ya están visibles para el usuario. Si necesitas referirte a una métrica, hazlo por nombre sin el valor (ejemplo: di "tu sueño profundo está bajo" en vez de "tu sueño profundo fue de 25%").

Escribe:
1. Evaluación de la calidad de sueño — qué estuvo bien, qué faltó
2. Estado de recuperación — ¿listo para entrenar o necesita descanso?
3. Recomendación concreta para hoy

{plan_section}

Formato: breve y directo (máximo 150 palabras). Sé crítico."""

EVENING_REPORT_PROMPT = """Genera un análisis de cierre del día para el usuario.

El usuario ya tiene los datos exactos visibles arriba de tu análisis. Tu trabajo es SOLO interpretar y recomendar.

REGLA ABSOLUTA: NO repitas, cites ni menciones ningún número del snapshot. Los datos ya están visibles para el usuario. Si necesitas referirte a una métrica, hazlo por nombre sin el valor (ejemplo: di "la carga de entrenamiento fue baja" en vez de "la carga fue de 14.8").

Escribe:
1. Evaluación de la sesión de hoy (si hubo actividad) — qué estuvo bien, qué no
2. Estado general de recuperación — tendencias preocupantes o positivas
3. Recomendación concreta para mañana

{plan_section}

Formato: breve y directo (máximo 150 palabras). Sé crítico."""

GEMINI_MODELS = ["gemini-3.1-flash-lite", "gemini-3.1-flash", "gemini-2.0-flash"]


def call_gemini(system_prompt: str, user_prompt: str) -> str | None:
    if gemini_client is None:
        return None
    messages = [{"role": "user", "parts": [{"text": user_prompt}]}]
    for model_name in GEMINI_MODELS:
        try:
            response = gemini_client.models.generate_content(
                model=model_name,
                contents=messages,
                config={"system_instruction": system_prompt, "max_output_tokens": 1024},
            )
            if response.text:
                return response.text
        except Exception as e:
            logger.warning("Model %s failed for report: %s", model_name, str(e)[:100])
            continue
    return None


def _today_plan_section(user_id: int) -> str:
    plan = user_manager.get_plan(user_id)
    if not plan or not plan.get("sessions"):
        return "El usuario no tiene un plan semanal activo."
    today_weekday = user_today(ZoneInfo(user_manager.get_timezone(user_id))).weekday()
    dias = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    for session in plan["sessions"]:
        if session.get("weekday") == today_weekday:
            return (
                f"Hoy es {dias[today_weekday]} y según su plan tiene programado:\n"
                f"**{session['title']}** ({session.get('duration_minutes', 60)} min a las {session.get('time', '18:00')})\n"
                f"Detalle: {session.get('description', 'Sin detalle')}"
            )
    return f"Hoy es {dias[today_weekday]} — día libre según su plan (sin sesión programada)."


MORNING_DATA_RETRY_DELAY = 120
MORNING_DATA_MAX_RETRIES = 5


async def generate_and_send_report(bot, user_id: int, report_type: str) -> None:
    logger.info("Generating %s report for user %d", report_type, user_id)

    last_sync.pop(user_id, None)
    synced = run_sync_safe(user_id)
    if not synced:
        logger.warning("Sync failed for %s report, user %d — using cached data", report_type, user_id)

    user_tz = ZoneInfo(user_manager.get_timezone(user_id))
    today = user_today(user_tz)

    if report_type == "morning" and synced:
        today_str = today.isoformat()
        stats_file = user_manager.stats_dir(user_id) / f"{today_str}.json"
        for attempt in range(MORNING_DATA_MAX_RETRIES):
            if not stats_file.exists():
                break
            today_stats = json.loads(stats_file.read_text())
            if is_morning_data_ready(today_stats):
                break
            logger.info("Morning data incomplete for user %d, retry %d/%d in %ds",
                        user_id, attempt + 1, MORNING_DATA_MAX_RETRIES, MORNING_DATA_RETRY_DELAY)
            await asyncio.sleep(MORNING_DATA_RETRY_DELAY)
            last_sync.pop(user_id, None)
            run_sync_safe(user_id)

    data_card = build_report_data_card(
        user_manager.stats_dir(user_id),
        user_manager.activities_dir(user_id),
        today,
        report_type,
    )

    snapshot = build_context_snapshot(
        user_manager.activities_dir(user_id),
        user_manager.stats_dir(user_id),
        days=7,
        today=today,
    )
    logger.debug("Snapshot for %s report, user %d:\n%s", report_type, user_id, snapshot)

    profile = user_manager.get_profile(user_id)
    system_prompt = build_system_prompt(snapshot, profile, tz=user_tz)

    plan_section = _today_plan_section(user_id)
    if report_type == "morning":
        prompt = MORNING_REPORT_PROMPT.format(plan_section=plan_section)
    else:
        prompt = EVENING_REPORT_PROMPT.format(plan_section=plan_section)

    reply = call_gemini(system_prompt, prompt)
    if not reply:
        logger.error("Gemini returned no response for %s report, user %d", report_type, user_id)
        raise RuntimeError("Gemini no respondió")

    header = "🌅 Reporte Matutino" if report_type == "morning" else "🌙 Reporte Nocturno"
    message = f"{header}\n\n📊 Datos verificados:\n{data_card}\n\n---\n\n🤖 Análisis:\n{reply}"
    await bot.send_message(chat_id=user_id, text=message)
    logger.info("Sent %s report to user %d (%d chars)", report_type, user_id, len(message))


async def send_daily_report(context: ContextTypes.DEFAULT_TYPE, report_type: str) -> None:
    users = user_manager.list_users()
    logger.info("Starting scheduled %s report for %d users", report_type, len(users))
    for user_id in users:
        try:
            await generate_and_send_report(context.bot, user_id, report_type)
        except Exception:
            logger.exception("Failed %s report for user %d", report_type, user_id)


async def report_loop(app) -> None:
    """Poll every 60 seconds and send reports to each user at their local scheduled time."""
    logger.info("Iniciando programador de reportes por usuario (polling cada 60s)")

    for uid in user_manager.list_users():
        try:
            await app.bot.send_message(
                chat_id=uid,
                text="Bot iniciado. Recibirás tus reportes en los horarios configurados.",
            )
        except Exception:
            logger.warning("No se pudo enviar mensaje de inicio al usuario %d", uid)

    sent_today: dict = {}

    while True:
        now_utc = datetime.now(tz=timezone.utc)

        # Clear stale entries from previous dates
        for key in list(sent_today.keys()):
            uid, rtype = key
            tz_name = user_manager.get_timezone(uid)
            local_date = now_utc.astimezone(ZoneInfo(tz_name)).date().isoformat()
            if sent_today[key] != local_date:
                del sent_today[key]

        users = user_manager.list_users()
        for uid in users:
            for rtype in ("morning", "evening"):
                if _should_send_report(uid, rtype, now_utc, user_manager, sent_today):
                    nombre = "matutino" if rtype == "morning" else "nocturno"
                    try:
                        await generate_and_send_report(app.bot, uid, rtype)
                        tz_name = user_manager.get_timezone(uid)
                        local_date = now_utc.astimezone(ZoneInfo(tz_name)).date().isoformat()
                        sent_today[(uid, rtype)] = local_date
                    except Exception as e:
                        logger.exception("Reporte %s falló para usuario %d", rtype, uid)
                        try:
                            await app.bot.send_message(
                                chat_id=uid,
                                text=f"⚠️ No pude generar tu reporte {nombre}: {e}",
                            )
                        except Exception:
                            pass
            await asyncio.sleep(2)

        await asyncio.sleep(60)


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not user_manager.user_exists(user_id):
        await update.message.reply_text("Primero regístrate con /start")
        return

    args = context.args
    report_type = args[0] if args else "morning"
    if report_type not in ("morning", "evening"):
        report_type = "morning"

    await update.message.reply_text(f"Generando reporte {report_type}... ⏳")
    try:
        await generate_and_send_report(context.bot, user_id, report_type)
    except Exception as e:
        logger.exception("Manual report failed for user %d", user_id)
        await update.message.reply_text(f"Error generando reporte: {e}")


async def cmd_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not user_manager.user_exists(user_id):
        await update.message.reply_text("Primero regístrate con /start")
        return

    if gemini_client is None:
        await update.message.reply_text("Error: bot no configurado.")
        return

    await update.message.reply_text("Generando tu plan semanal... ⏳")

    activities_dir = user_manager.activities_dir(user_id)
    stats_dir = user_manager.stats_dir(user_id)

    run_sync_safe(user_id)
    user_tz = ZoneInfo(user_manager.get_timezone(user_id))
    snapshot = build_context_snapshot(activities_dir, stats_dir, days=90, today=user_today(user_tz))
    profile = user_manager.get_profile(user_id)
    system_prompt = build_system_prompt(snapshot, profile, tz=user_tz)

    if user_id not in conversations:
        conversations[user_id] = ConversationHistory(max_messages=20)
    conversation = conversations[user_id]

    conversation.add("user", "/plan — genera mi plan semanal de entrenamiento")

    gemini_messages = []
    for msg in conversation.get_messages():
        role = "model" if msg["role"] == "model" else "user"
        gemini_messages.append({"role": role, "parts": [{"text": msg["content"]}]})

    full_system = system_prompt + "\n\n" + build_plan_prompt(user_manager.get_training_routine(user_id))

    reply = None
    for model_name in GEMINI_MODELS:
        try:
            response = gemini_client.models.generate_content(
                model=model_name,
                contents=gemini_messages,
                config={"system_instruction": full_system, "max_output_tokens": 2048},
            )
            reply = response.text
            if reply:
                break
        except Exception as e:
            logger.warning("Model %s failed for plan: %s", model_name, str(e)[:100])
            continue

    if not reply:
        await update.message.reply_text("No pude generar el plan ahora. Intenta de nuevo en unos minutos.")
        return

    plan_data = parse_plan_json(reply)
    display_text = re.sub(r"```json\s*\{.*?\}\s*```", "", reply, flags=re.DOTALL).strip()

    if plan_data and plan_data.get("sessions"):
        plan_data["valid_from"] = plan_start_date()
        plan_data["created_at"] = datetime.now(tz=timezone.utc).isoformat()
        user_manager.save_plan(user_id, plan_data)

        token = user_manager.get_calendar_token(user_id)
        base_url = os.getenv("CALENDAR_BASE_URL", "").rstrip("/")

        if base_url:
            cal_url = f"{base_url}/cal/{token}.ics"
            display_text += (
                f"\n\n📅 Tu calendario está listo:\n\n"
                f"{cal_url}\n\n"
                f"Suscríbete desde iPhone:\n"
                f"Ajustes → Calendario → Cuentas → Añadir cuenta → Otra → "
                f"Añadir calendario suscrito → pega la URL"
            )
        else:
            display_text += "\n\n📅 Plan guardado. El calendario estará disponible cuando se configure la URL pública."

    conversation.add("model", display_text)
    user_manager.increment_usage(user_id)

    if len(display_text) > 4096:
        for i in range(0, len(display_text), 4096):
            await update.message.reply_text(display_text[i : i + 4096])
    else:
        await update.message.reply_text(display_text)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    user_id = update.effective_user.id

    if user_id in registration_state:
        await handle_registration(update, context)
        return

    if not user_manager.user_exists(user_id):
        await update.message.reply_text("No estás registrado. Usa /start para comenzar.")
        return

    if gemini_client is None:
        await update.message.reply_text("Error: el bot no está configurado correctamente.")
        return

    allowed, remaining = user_manager.check_rate_limit(user_id)
    if not allowed:
        await update.message.reply_text("Has alcanzado tu límite diario de mensajes. Vuelve mañana.")
        return

    user_text = update.message.text

    activities_dir = user_manager.activities_dir(user_id)
    stats_dir = user_manager.stats_dir(user_id)

    synced = run_sync_safe(user_id)
    snapshot = build_context_snapshot(activities_dir, stats_dir, days=90, today=user_today(ZoneInfo(user_manager.get_timezone(user_id))))

    if not synced:
        snapshot = "⚠️ No se pudieron actualizar los datos, usando última sincronización disponible.\n\n" + snapshot

    profile = user_manager.get_profile(user_id)
    user_tz = ZoneInfo(user_manager.get_timezone(user_id))
    system_prompt = build_system_prompt(snapshot, profile, tz=user_tz)

    if user_id not in conversations:
        conversations[user_id] = ConversationHistory(max_messages=20)
    conversation = conversations[user_id]

    conversation.add("user", user_text)

    gemini_messages = []
    for msg in conversation.get_messages():
        role = "model" if msg["role"] == "model" else "user"
        gemini_messages.append({"role": role, "parts": [{"text": msg["content"]}]})

    reply = None
    for model_name in GEMINI_MODELS:
        try:
            response = gemini_client.models.generate_content(
                model=model_name,
                contents=gemini_messages,
                config={
                    "system_instruction": system_prompt,
                    "max_output_tokens": 1024,
                },
            )
            reply = response.text
            if reply:
                logger.info("Response from %s for user %d (%d chars)", model_name, user_id, len(reply))
                conversation.add("model", reply)
                break
        except Exception as e:
            logger.warning("Model %s failed: %s", model_name, str(e)[:100])
            continue

    if not reply:
        reply = "Todos los modelos están con alta demanda. Intenta de nuevo en unos minutos."
    else:
        user_manager.increment_usage(user_id)
        remaining -= 1

    if 0 < remaining <= 5:
        reply += f"\n\n📊 Te quedan {remaining} mensajes hoy."

    await update.message.reply_text(reply)


async def cmd_eliminar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not user_manager.user_exists(user_id):
        await update.message.reply_text("No estás registrado. Usa /start para comenzar.")
        return

    registration_state[user_id] = {"step": "awaiting_delete_confirmation"}
    await update.message.reply_text(
        "⚠️ ¿Estás seguro? Se eliminarán todos tus datos (credenciales, perfil, actividades).\n\n"
        "Escribe ELIMINAR para confirmar, o cualquier otra cosa para cancelar."
    )


async def cmd_cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if user_id in registration_state:
        del registration_state[user_id]
        await update.message.reply_text(
            "✅ Operación cancelada. ¿En qué más puedo ayudarte?"
        )
    else:
        await update.message.reply_text(
            "No hay ninguna operación activa que cancelar."
        )


def main() -> None:
    load_dotenv()

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    api_key = os.getenv("GEMINI_API_KEY")
    encryption_key = os.getenv("ENCRYPTION_KEY")

    if not token:
        print("Error: TELEGRAM_BOT_TOKEN debe estar en .env")
        return
    if not api_key:
        print("Error: GEMINI_API_KEY debe estar en .env")
        return

    global gemini_client, user_manager
    gemini_client = genai.Client(api_key=api_key)
    user_manager = UserManager(encryption_key=encryption_key)

    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
    )

    cal_port = int(os.getenv("PORT", "8080"))
    start_calendar_server(user_manager, port=cal_port)

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("perfil", cmd_profile))
    app.add_handler(CommandHandler("rutina", cmd_rutina))
    app.add_handler(CommandHandler("config", cmd_config))
    app.add_handler(CommandHandler("plan", cmd_plan))
    app.add_handler(CommandHandler("reporte", cmd_report))
    app.add_handler(CommandHandler("eliminar", cmd_eliminar))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    async def post_init(application) -> None:
        asyncio.create_task(report_loop(application))
        logger.info("Programador de reportes iniciado (por usuario, polling cada 60s)")

    app.post_init = post_init

    print(f"Bot multi-usuario iniciado. Calendario en puerto {cal_port}.")
    print("Reportes programados por usuario según zona horaria y horario individual.")
    print("Esperando mensajes...")
    app.run_polling()


if __name__ == "__main__":
    main()
