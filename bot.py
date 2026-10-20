"""
Botk2-IA — Motor del Chatbot de WhatsApp
============================================
Maneja conversaciones con pacientes por WhatsApp para sacar, cancelar
y consultar turnos de forma totalmente automática.

Funciona como una "máquina de estados": cada número de teléfono tiene
su propio estado de conversación guardado en memoria.

Cada clínica elige el estilo: "clasico" (menús numerados) o "conversacional"
(habla como una persona y muestra opciones sin números). En los dos el
paciente puede responder con números o con sus palabras ("el martes",
"a las 4", "sí dale"), y escribir *ayuda* o *volver* en cualquier paso.

Estados:
  INICIO           → Saludo y menú principal
  MENU             → Esperando que elija 1, 2 o 3
  PACIENTE_LISTA   → Eligiendo para quién es el turno (el mismo número puede ser de una familia)
  ESPECIALIDAD_LISTA → Eligiendo especialidad (Odontología, Kinesiología, etc.)
  PROF_LISTA       → Eligiendo profesional (solo si hay más de uno en la especialidad)
  FECHA_LISTA      → Eligiendo fecha disponible
  HORA_LISTA       → Eligiendo hora disponible
  CONFIRMAR        → Confirmando el turno
  CANCELAR_LISTA   → Eligiendo turno a cancelar
  REPROGRAMAR_LISTA → Eligiendo turno a reprogramar (después sigue por FECHA/HORA/CONFIRMAR)
  REPETIR_CANTIDAD → Eligiendo cuántas semanas repetir el turno recién sacado
  NOMBRE           → Pidiendo nombre y apellido del paciente (paciente nuevo)
"""

import copy
import difflib
import re
import unicodedata
from datetime import date, timedelta, datetime
from sqlalchemy.orm import Session
import models

# ── Sesiones en memoria ──────────────────────────────────────────────────────
# Clave: número de teléfono (ej: "5491112345678")
# Valor: dict con estado y datos temporales de la conversación
_sessions: dict[str, dict] = {}

TIMEOUT_MINUTOS = 30  # sesión expira si no hay actividad

SLOT_OPCIONES       = (15, 20, 30, 45, 60)   # duraciones de turno permitidas (minutos)
SLOT_DEFAULT        = 30
DIAS_VENTANA_DEFAULT = 14                    # con cuántos días de anticipación se puede reservar
DIAS_VENTANA_MAX    = 90
FECHAS_POR_PAGINA   = 8
MAX_SEMANAS_REPETIR = 8


def _get_session(phone: str) -> dict:
    now = datetime.now()
    s = _sessions.get(phone)
    if s is None:
        s = _new_session()
        _sessions[phone] = s
    else:
        # Expirar sesión inactiva
        if (now - s["last_activity"]).seconds > TIMEOUT_MINUTOS * 60:
            s = _new_session()
            _sessions[phone] = s
    s["last_activity"] = now
    return s


def _new_session() -> dict:
    return {
        "state": "INICIO",
        "last_activity": datetime.now(),
        "clinic_id": None,
        "patient_id": None,
        "patient_name": None,
        "specialty_name": None,     # especialidad elegida (Odontología, etc.)
        "professional_id": None,
        "professional_name": None,
        "fecha": None,
        "hora": None,
        "opciones": {},   # mapeo número → valor para los menús
        "fecha_offset": 0,            # página actual de la lista de fechas
        "reprogramar_appt_id": None,  # turno que se está moviendo (None = turno nuevo)
        "ultimo_turno": None,         # último turno sacado, para ofrecer repetirlo
        "cancelar_appt_id": None,
        "fechas_todas": [],           # todas las fechas libres (no solo la página visible)
        "historial": [],              # pasos anteriores, para "volver"
        "ultimo_mensaje": "",         # última pregunta hecha al paciente
        "modo": "clasico",            # estilo del bot de la clínica: clasico | conversacional
    }


def _reset(phone: str):
    _sessions[phone] = _new_session()


# ── Helpers de disponibilidad ────────────────────────────────────────────────

def _to_mins(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":")[:2])
    return h * 60 + m


def slot_minutes(prof) -> int:
    """Duración de cada turno del profesional (15, 20, 30, 45 o 60 minutos)."""
    value = getattr(prof, "slot_minutes", None) or SLOT_DEFAULT
    return value if value in SLOT_OPCIONES else SLOT_DEFAULT


def dias_ventana(clinic) -> int:
    """Con cuántos días de anticipación ofrece turnos el bot de esta clínica."""
    value = getattr(clinic, "bot_days_ahead", None) or DIAS_VENTANA_DEFAULT
    return max(1, min(int(value), DIAS_VENTANA_MAX))


def _intervalos_ocupados(db: Session, clinic_id: int, professional_id: int, fecha: str,
                         exclude_appt_id: int = None) -> list[tuple[int, int]]:
    """Intervalos (inicio, fin) en minutos de los turnos activos del profesional ese día."""
    turnos = db.query(models.Appointment).filter(
        models.Appointment.clinic_id == clinic_id,
        models.Appointment.professional_id == professional_id,
        models.Appointment.date == fecha,
        models.Appointment.status.in_(["pending", "confirmed"]),
    ).all()
    ocupados = []
    for a in turnos:
        if exclude_appt_id and a.id == exclude_appt_id:
            continue
        try:
            inicio = _to_mins(a.time)
        except (ValueError, AttributeError):
            continue
        ocupados.append((inicio, inicio + (a.duration_min or SLOT_DEFAULT)))
    return ocupados


def slot_ocupado(db: Session, clinic_id: int, professional_id: int, fecha: str, hora: str,
                 duracion: int, exclude_appt_id: int = None) -> bool:
    """True si el profesional ya tiene un turno que se pisa con ese horario."""
    inicio = _to_mins(hora)
    return any(
        inicio < fin and ini < inicio + duracion
        for ini, fin in _intervalos_ocupados(db, clinic_id, professional_id, fecha, exclude_appt_id)
    )


def _get_horas_disponibles(db: Session, clinic_id: int, professional_id: int, fecha: str,
                           exclude_appt_id: int = None) -> list[str]:
    """Devuelve lista de horas disponibles según el horario y la duración de turno del profesional."""
    prof = db.query(models.Professional).filter_by(id=professional_id).first()
    if not prof:
        return []

    # Verificar que el día de la semana esté habilitado (0=Lun, 6=Dom)
    fecha_date = date.fromisoformat(fecha)
    dia_semana = str(fecha_date.weekday())
    dias_habilitados = (prof.work_days or "0,1,2,3,4").split(",")
    if dia_semana not in dias_habilitados:
        return []

    ocupados = _intervalos_ocupados(db, clinic_id, professional_id, fecha, exclude_appt_id)

    # Generar grilla según horario del profesional y la duración de sus turnos
    start_mins = _to_mins(prof.work_start or "09:00")
    end_mins   = _to_mins(prof.work_end   or "18:00")
    paso = slot_minutes(prof)

    horas = []
    cur = start_mins
    while cur + paso <= end_mins:
        if not any(cur < fin and ini < cur + paso for ini, fin in ocupados):
            horas.append(f"{cur // 60:02d}:{cur % 60:02d}")
        cur += paso
    return horas


def _get_fechas_disponibles(db: Session, clinic_id: int, professional_id: int, dias: int = DIAS_VENTANA_DEFAULT,
                            exclude_appt_id: int = None) -> list[str]:
    """Devuelve días con al menos un horario libre en los próximos N días."""
    disponibles = []
    hoy = date.today()
    for i in range(1, dias + 1):
        d = (hoy + timedelta(days=i)).isoformat()
        horas = _get_horas_disponibles(db, clinic_id, professional_id, d, exclude_appt_id)
        if horas:
            disponibles.append(d)
    return disponibles


def _fecha_legible(fecha_iso: str) -> str:
    """'2025-01-27' → 'Lunes 27/01'"""
    dias = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    d = date.fromisoformat(fecha_iso)
    nombre_dia = dias[d.weekday()]
    return f"{nombre_dia} {d.day:02d}/{d.month:02d}"


def phone_key(phone: str) -> str:
    """
    Número argentino normalizado a código de área + número (10 dígitos), para
    comparar teléfonos escritos de formas distintas:
    "whatsapp:+5491128280367", "+54 9 11 2828-0367", "011 15 2828-0367" y
    "11 2828 0367" dan todos "1128280367".
    """
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("54") and len(digits) > 11:
        digits = digits[2:]
        if digits.startswith("9"):
            digits = digits[1:]
    digits = digits.lstrip("0")
    # Formato local con "15" después del código de área (2, 3 o 4 dígitos)
    if len(digits) == 12:
        for n in (2, 3, 4):
            if digits[n:n + 2] == "15":
                digits = digits[:n] + digits[n + 2:]
                break
    return digits[-10:]


def pacientes_del_telefono(db: Session, clinic_id: int, phone: str) -> list:
    """
    Pacientes activos de la clínica con exactamente este teléfono. Puede haber
    varios: una misma persona saca turnos para toda su familia desde su WhatsApp.
    Los pacientes eliminados desde el panel no se tienen en cuenta.
    """
    key = phone_key(phone)
    if len(key) < 8:
        return []
    candidatos = db.query(models.Patient).filter(
        models.Patient.clinic_id == clinic_id,
        models.Patient.active == True,
        models.Patient.phone != "",
        models.Patient.phone.isnot(None),
    ).order_by(models.Patient.name).all()
    return [p for p in candidatos if phone_key(p.phone) == key]


def buscar_paciente(db: Session, clinic_id: int, phone: str):
    """Primer paciente activo con este teléfono, o None."""
    pacientes = pacientes_del_telefono(db, clinic_id, phone)
    return pacientes[0] if pacientes else None


def _find_or_create_patient(db: Session, clinic_id: int, phone: str, name: str) -> models.Patient:
    """Busca un paciente con este teléfono y este nombre; si no existe lo crea."""
    nombre = " ".join(name.split()).lower()
    for p in pacientes_del_telefono(db, clinic_id, phone):
        if " ".join((p.name or "").split()).lower() == nombre:
            return p
    patient = models.Patient(
        clinic_id=clinic_id,
        name=name,
        phone=phone.replace("whatsapp:", ""),
        active=True,
    )
    db.add(patient)
    db.commit()
    db.refresh(patient)
    return patient


# ── Lenguaje: entender respuestas escritas con palabras ───────────────────────

MEDIA_PREFIX = "__media__:"   # el webhook manda "__media__:audio", "__media__:image", etc.

SALUDOS = ("hola", "holis", "holaa", "hi", "buenas", "buen dia", "buenos dias", "buenas tardes",
           "buenas noches", "que tal", "como estas", "como va")
REINICIO = {"inicio", "menu", "menu principal", "0", "cancelar todo", "empezar", "empezar de nuevo", "reiniciar"}
AYUDA = {"ayuda", "help", "no entiendo", "no entendi", "como funciona", "como hago", "que hago",
         "que tengo que hacer", "que pongo", "que escribo", "socorro", "auxilio", "necesito ayuda"}
VOLVER = {"volver", "atras", "volver atras", "paso anterior", "anterior", "me equivoque", "regresar", "vuelve"}
GRACIAS = {"gracias", "muchas gracias", "mil gracias", "gracias genial", "genial gracias", "ok gracias",
           "dale gracias", "perfecto gracias", "graciass", "gracias!", "joya gracias", "buenisimo gracias"}
CHAU = {"chau", "chao", "adios", "hasta luego", "nos vemos", "bye", "saludos"}
SI = {"si", "s", "sii", "siii", "sip", "dale", "ok", "okey", "okay", "oka", "de una", "perfecto", "listo",
      "confirmo", "confirmar", "correcto", "esta bien", "bueno", "claro", "por supuesto", "va", "genial",
      "joya", "buenisimo", "si por favor", "si dale", "dale si", "obvio", "afirmativo", "yes", "1"}
NO = {"no", "n", "nop", "nope", "nah", "negativo", "2", "cambiar", "otra", "otro", "otra fecha", "otro dia",
      "otro horario", "mejor no", "no gracias"}
NUMEROS = {"uno": 1, "una": 1, "primero": 1, "primera": 1, "primer": 1, "dos": 2, "segundo": 2, "segunda": 2,
           "tres": 3, "tercero": 3, "tercera": 3, "tercer": 3, "cuatro": 4, "cuarto": 4, "cuarta": 4,
           "cinco": 5, "quinto": 5, "quinta": 5, "seis": 6, "sexto": 6, "sexta": 6, "siete": 7,
           "septimo": 7, "septima": 7, "ocho": 8, "octavo": 8, "octava": 8, "nueve": 9, "noveno": 9,
           "novena": 9, "diez": 10, "decimo": 10, "decima": 10}
DIAS_SEMANA = {"lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3, "viernes": 4, "sabado": 5, "domingo": 6}
NOMBRES_DIA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
RELLENO = {"dr", "dra", "doctor", "doctora", "lic", "licenciado", "licenciada", "prof", "el", "la", "los",
           "las", "con", "de", "del", "quiero", "para", "turno", "un", "una", "por", "favor", "porfa", "que",
           "me", "mi", "es", "en", "y", "a", "al", "lo"}


def normalizar(texto: str) -> str:
    """Minúsculas, sin acentos ni signos: 'Sí, dale!!' → 'si dale'."""
    t = unicodedata.normalize("NFD", (texto or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"(\d)\.(\d)", r"\1:\2", t)          # 16.30 → 16:30
    t = re.sub(r"[^a-z0-9:/ ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _sin_saludo(norm: str) -> str:
    for sal in sorted(SALUDOS, key=len, reverse=True):
        if norm == sal:
            return ""
        if norm.startswith(sal + " "):
            return norm[len(sal) + 1:].strip()
    return norm


def es_si(norm: str, raw: str = "") -> bool:
    return norm in SI or norm.startswith(("si ", "dale", "ok ", "confirmo", "perfecto", "listo")) or "👍" in raw


def es_no(norm: str) -> bool:
    return norm in NO or norm.startswith("no ")


def _indice(norm: str, total: int):
    """'2', 'la 2', 'opción 2', 'la segunda', 'el último' → número de opción (o None)."""
    m = re.fullmatch(r"(?:(?:la|el|opcion|numero|nro|n)\s*)?(\d{1,2})(?:\s*(?:por favor|porfa|gracias))?", norm)
    if m:
        k = int(m.group(1))
        return k if 1 <= k <= total else None
    toks = norm.split()
    if 0 < len(toks) <= 4:
        for tk in toks:
            if tk in NUMEROS and NUMEROS[tk] <= total:
                return NUMEROS[tk]
        if any(tk in ("ultimo", "ultima") for tk in toks):
            return total
    return None


def _tokens(texto: str) -> list:
    return [x for x in normalizar(texto).split() if x not in RELLENO and len(x) > 2]


def _por_etiqueta(opciones: dict, norm: str):
    """Busca la opción cuyo texto coincide con lo escrito (tolera errores de tipeo)."""
    if len(norm) < 3:
        return None
    escritos = _tokens(norm)
    candidatos = []
    for key, op in opciones.items():
        lab = normalizar(op.get("label", ""))
        if not lab:
            continue
        puntaje = 0
        if norm == lab:
            puntaje = 3
        elif lab in norm or (len(norm) >= 4 and norm in lab):
            puntaje = 2
        else:
            for a in escritos:
                for b in _tokens(lab):
                    if a == b or (len(a) >= 4 and (b.startswith(a) or a.startswith(b))) \
                            or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8:
                        puntaje = 1
        if puntaje:
            candidatos.append((puntaje, key))
    if not candidatos:
        return None
    mejor = max(p for p, _ in candidatos)
    top = [k for p, k in candidatos if p == mejor]
    return top[0] if len(top) == 1 else None


def _elegir(opciones: dict, norm: str):
    """Opción elegida por número o por texto."""
    idx = _indice(norm, len(opciones))
    if idx and str(idx) in opciones:
        return str(idx)
    return _por_etiqueta(opciones, norm)


def _elegir_fecha(s: dict, norm: str):
    """
    Devuelve (fecha, reconocida). 'reconocida' indica que el paciente nombró un
    día concreto aunque no esté disponible (para explicarle en vez de decir 'no entendí').
    """
    todas = s.get("fechas_todas") or [op["fecha"] for op in s["opciones"].values()]
    hoy = date.today()

    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})\b", norm)
    if m:
        dia, mes = int(m.group(1)), int(m.group(2))
        for f in todas:
            d = date.fromisoformat(f)
            if d.day == dia and d.month == mes:
                return f, True
        return None, True

    dia_num = None
    m = re.search(r"\b(?:el|dia)\s+(\d{1,2})\b", norm)
    if m:
        dia_num = int(m.group(1))
    semana = next((DIAS_SEMANA[t] for t in norm.split() if t in DIAS_SEMANA), None)
    if semana is not None:
        if dia_num is None:
            m = re.search(r"\b(\d{1,2})\b", norm)
            dia_num = int(m.group(1)) if m else None
        for f in todas:
            d = date.fromisoformat(f)
            if d.weekday() == semana and (dia_num is None or d.day == dia_num):
                return f, True
        return None, True
    if dia_num is not None:
        coincide = [f for f in todas if date.fromisoformat(f).day == dia_num]
        if coincide:
            return coincide[0], True
        idx = _indice(str(dia_num), len(s["opciones"]))
        if idx:
            return s["opciones"][str(idx)]["fecha"], True
        return None, True

    if "pasado manana" in norm:
        f = (hoy + timedelta(days=2)).isoformat()
        return (f if f in todas else None), True
    if re.search(r"\bmanana\b", norm) and "a la manana" not in norm and "por la manana" not in norm:
        f = (hoy + timedelta(days=1)).isoformat()
        return (f if f in todas else None), True
    if re.search(r"\bhoy\b", norm):
        return None, True

    idx = _indice(norm, len(s["opciones"]))
    if idx:
        return s["opciones"][str(idx)]["fecha"], True
    if norm.isdigit():
        coincide = [f for f in todas if date.fromisoformat(f).day == int(norm)]
        if coincide:
            return coincide[0], True
    return None, False


def _elegir_hora(s: dict, norm: str):
    """Devuelve (hora, reconocida) a partir de '3', '16:30', 'a las 4', '10 y media', '5 de la tarde'."""
    horas = [op["hora"] for op in s["opciones"].values()]
    pide_hora = bool(re.search(r"\ba las?\b|\bhs?\b|\bhoras?\b|\bhrs\b|:|y media|y cuarto|tarde|manana|noche|\bpm\b|\bam\b", norm))
    if not pide_hora:
        idx = _indice(norm, len(horas))
        if idx:
            return horas[idx - 1], True

    h = mm = None
    m = re.search(r"\b(\d{1,2}):(\d{2})\b", norm)
    if m:
        h, mm = int(m.group(1)), int(m.group(2))
    else:
        m = re.search(r"\b(\d{1,2})\s*(?:hs|h|horas|hrs)?\b", norm)
        if m:
            h = int(m.group(1))
        elif re.search(r"\ba la una\b", norm):
            h = 1
        if h is not None:
            mm = 30 if "y media" in norm else 15 if "y cuarto" in norm else 0
    if h is None:
        return None, False

    tarde = bool(re.search(r"tarde|noche|\bpm\b", norm))
    manana = bool(re.search(r"manana|\bam\b", norm))
    if tarde and h < 12:
        candidatos = [h + 12]
    elif manana:
        candidatos = [h]
    else:
        candidatos = [h, h + 12] if h < 12 else [h]
    for hh in candidatos:
        txt = f"{hh:02d}:{mm:02d}"
        if txt in horas:
            return txt, True
    return None, True


def _intencion(norm: str):
    """Qué quiere hacer el paciente cuando escribe con sus palabras (opción del menú)."""
    if not norm:
        return None
    if re.search(r"\b(cancel|anul|dar de baja|no voy a (ir|poder)|no puedo ir)", norm):
        return "2"
    if re.search(r"\b(reprogram|cambiar|cambio|mover|pasar el turno|otro dia|otro horario|postergar|adelantar)", norm):
        return "4"
    if re.search(r"\b(mis turnos|ver (el |mi |mis )?turno|cuando tengo|que turnos? tengo|tengo turno|que dia tengo|consultar mi)", norm):
        return "3"
    if re.search(r"\b(precio|cuanto (sale|cuesta|cobran|es)|valor|costo|info|direccion|donde (queda|estan|atienden|es)|obras? social|prepaga|horario de atencion)", norm):
        return "5"
    if re.search(r"\b(sacar|pedir|reservar|agendar|necesito|quiero|turno|consulta|atender|atienda|reserva)", norm):
        return "1"
    return None


# ── Estilo de conversación (clásico o conversacional) ────────────────────────

MODOS = ("clasico", "conversacional")


def modo_de(clinic) -> str:
    modo = (getattr(clinic, "bot_mode", "") or "clasico") if clinic else "clasico"
    return modo if modo in MODOS else "clasico"


def _conv(s: dict) -> bool:
    return s.get("modo") == "conversacional"


def _item(s: dict, i: int, texto: str) -> str:
    return f"• {texto}" if _conv(s) else f"{i}️⃣ {texto}"


def _pista(s: dict) -> str:
    """Qué tiene que responder el paciente en el paso actual, con un ejemplo."""
    conv, st = _conv(s), s.get("state")
    if st in ("INICIO", "MENU"):
        return ("Contame qué necesitás, por ejemplo: *quiero un turno*, *cancelar mi turno* o *ver mis turnos*."
                if conv else "Respondé con el número de la opción, por ejemplo *1* para sacar un turno.")
    if st == "PACIENTE_LISTA":
        return ("Decime para quién es: el nombre de la lista u *otra persona*."
                if conv else "Respondé con el número de la persona, o el de *Otra persona* si es para alguien nuevo.")
    if st == "NOMBRE":
        return "Escribí el nombre y apellido de quien se va a atender, por ejemplo *Laura Gómez*."
    if st == "ESPECIALIDAD_LISTA":
        return ("Decime qué especialidad necesitás, por ejemplo *pediatría*."
                if conv else "Respondé con el número o el nombre de la especialidad, por ejemplo *2* o *pediatría*.")
    if st == "PROF_LISTA":
        return ("Decime con quién preferís, por ejemplo el apellido."
                if conv else "Respondé con el número o el apellido del profesional.")
    if st == "FECHA_LISTA":
        return ("Decime qué día preferís, por ejemplo *martes* o *el 15*. Si ninguno te sirve, escribí *más*."
                if conv else "Respondé con el número o el día, por ejemplo *2*, *martes* o *el 15*. Escribí *más* para ver otras fechas.")
    if st == "HORA_LISTA":
        return ("Decime qué horario preferís, por ejemplo *16:30* o *a las 10*."
                if conv else "Respondé con el número o la hora, por ejemplo *3* o *16:30*.")
    if st == "CONFIRMAR":
        return "Escribí *sí* para confirmar o *no* para elegir otra fecha."
    if st in ("CANCELAR_LISTA", "REPROGRAMAR_LISTA"):
        return ("Decime cuál turno, por ejemplo el día: *martes*."
                if conv else "Respondé con el número del turno, por ejemplo *1*, o el día, por ejemplo *martes*.")
    if st == "CANCELAR_CONFIRMAR":
        return "Escribí *sí* para cancelar el turno o *no* para dejarlo como está."
    if st == "REPETIR_CANTIDAD":
        return f"Decime cuántas semanas más, del 1 al {MAX_SEMANAS_REPETIR}, por ejemplo *4*. O *no* para dejarlo así."
    return "Escribí *hola* para ver las opciones."


def _no_entendi(s: dict) -> str:
    if _conv(s):
        return f"Perdón, no te entendí 🙈 {_pista(s)}\n\nSi te perdiste, escribí *volver* o *ayuda*."
    return f"No entendí tu respuesta 😅\n{_pista(s)}\n\nEscribí *volver* para ir al paso anterior o *ayuda* si necesitás ayuda."


def _ayuda(db: Session, clinic, s: dict) -> str:
    msg = (
        "🆘 *Ayuda*\n\n"
        f"*Ahora:* {_pista(s)}\n\n"
        "*Podés escribir en cualquier momento:*\n"
        "• *volver* → paso anterior\n"
        "• *hola* → empezar de nuevo\n"
        "• *cancelar* → cancelar un turno\n"
        "• *reprogramar* → cambiar un turno\n"
    )
    if _tiene_info(db, clinic):
        msg += "• *precios* → información y valores\n"
    if clinic and (clinic.phone or "").strip():
        msg += f"\nSi preferís hablar con una persona, llamanos al {clinic.phone.strip()}."
    return msg.rstrip()


def _respuesta_media(tipo: str, s: dict) -> str:
    if tipo in ("audio", "voice"):
        msg = "🎧 Todavía no puedo escuchar audios. ¿Me lo escribís, por favor?"
    elif tipo in ("image", "video", "document", "sticker"):
        msg = "📷 No puedo ver fotos, videos ni archivos. Escribime con texto, por favor."
    else:
        msg = "Por ahora solo entiendo mensajes de texto 🙏"
    return f"{msg}\n\n{_pista(s)}"


# ── Procesador principal ─────────────────────────────────────────────────────

_CAMPOS_PASO = ("state", "opciones", "patient_id", "patient_name", "specialty_name", "professional_id",
                "professional_name", "fecha", "hora", "fecha_offset", "reprogramar_appt_id",
                "cancelar_appt_id", "fechas_todas")


def process_message(phone: str, text: str, db: Session, clinic_id: int) -> str:
    """
    Recibe un mensaje del paciente y devuelve la respuesta del bot ("" = no responder).

    Además del flujo de turnos, en cualquier paso entiende *ayuda*, *volver*,
    audios/fotos y respuestas escritas con palabras.
    """
    text = (text or "").strip()
    s = _get_session(phone)
    s["clinic_id"] = clinic_id
    clinic = db.query(models.Clinic).filter_by(id=clinic_id).first()
    s["modo"] = modo_de(clinic)

    if text.startswith(MEDIA_PREFIX):
        tipo = text[len(MEDIA_PREFIX):]
        return "" if tipo == "reaction" else _respuesta_media(tipo, s)
    if not text:
        return _respuesta_media("", s)

    norm = normalizar(text)
    if norm in AYUDA or norm.startswith("ayuda") or text.strip() == "?":
        return _ayuda(db, clinic, s)
    if norm in VOLVER:
        return _volver(db, clinic, s)

    antes = {k: copy.deepcopy(s.get(k)) for k in _CAMPOS_PASO}
    antes["prompt"] = s.get("ultimo_mensaje", "")
    respuesta = _procesar(phone, text, norm, db, clinic_id, clinic)

    actual = _sessions.get(phone)
    if actual is s:
        cambio_paso = s["state"] != antes["state"]
        cambio_opciones = s.get("opciones") != antes["opciones"]
        if cambio_paso and antes["state"] not in ("INICIO",) and antes["prompt"]:
            s.setdefault("historial", []).append(antes)
            s["historial"] = s["historial"][-15:]
        if cambio_paso or cambio_opciones:
            s["ultimo_mensaje"] = respuesta
    elif actual is not None:
        actual["ultimo_mensaje"] = respuesta
    return respuesta


def _volver(db: Session, clinic, s: dict) -> str:
    historial = s.get("historial") or []
    if not historial:
        s["state"] = "MENU"
        s["ultimo_mensaje"] = _menu_principal(db, clinic, s, saludo=False)
        return ("Estás al principio 🙂\n\n" if _conv(s) else "Ya estás en el menú principal.\n\n") + s["ultimo_mensaje"]
    paso = historial.pop()
    for k in _CAMPOS_PASO:
        s[k] = paso.get(k)
    s["ultimo_mensaje"] = paso["prompt"]
    intro = "Dale, volvamos un paso 👇" if _conv(s) else "↩️ Volvimos al paso anterior."
    return f"{intro}\n\n{paso['prompt']}"


def _menu_principal(db: Session, clinic, s: dict, saludo: bool = True) -> str:
    clinic_name = clinic.name if clinic else "la clínica"
    bienvenida = (getattr(clinic, "bot_welcome", "") or "").strip() if clinic else ""
    if _conv(s):
        if not bienvenida:
            bienvenida = f"👋 ¡Hola! Soy el asistente virtual de *{clinic_name}*."
        extra = " También te paso precios e información del consultorio." if _tiene_info(db, clinic) else ""
        cuerpo = (
            "Puedo sacarte un turno, cancelarlo, cambiarlo o decirte qué turnos tenés." + extra +
            "\n\n¿En qué te ayudo? Contame con tus palabras 😊"
        )
        return f"{bienvenida}\n\n{cuerpo}" if saludo else cuerpo
    if not bienvenida:
        bienvenida = f"👋 ¡Hola! Soy el asistente de *{clinic_name}*."
    cuerpo = (
        f"¿En qué te puedo ayudar?\n\n{_opciones_menu(db, clinic)}\n\n"
        f"Respondé con el número de la opción 👆\n"
        f"_Si necesitás ayuda, escribí *ayuda*._"
    )
    return f"{bienvenida}\n\n{cuerpo}" if saludo else cuerpo


def _accion_menu(opcion: str, phone: str, db: Session, clinic_id: int, clinic, s: dict) -> str:
    if opcion == "1":
        return _preguntar_paciente(db, s, clinic_id, phone)
    if opcion == "2":
        s["state"] = "CANCELAR_LISTA"
        return _mostrar_turnos_paciente(phone, db, clinic_id, s)
    if opcion == "3":
        return _mostrar_turnos_paciente(phone, db, clinic_id, s, solo_ver=True)
    if opcion == "4":
        s["state"] = "REPROGRAMAR_LISTA"
        return _mostrar_turnos_paciente(phone, db, clinic_id, s, solo_ver=False, reprogramar=True)
    if opcion == "5":
        cierre = ("¿Querés sacar un turno? Decime *quiero un turno*." if _conv(s)
                  else "Respondé con otra opción del menú o escribí *hola* para verlo de nuevo.")
        return _info_text(db, clinic) + "\n\n" + cierre
    return _no_entendi(s)


def _procesar(phone: str, text: str, norm: str, db: Session, clinic_id: int, clinic) -> str:
    s = _sessions[phone]
    clinic_name = clinic.name if clinic else "la clínica"
    conv = _conv(s)

    # Saludos y palabras para empezar de nuevo
    resto = _sin_saludo(norm)
    if norm in REINICIO or resto != norm:
        modo = s.get("modo")
        _reset(phone)
        s = _get_session(phone)
        s["clinic_id"] = clinic_id
        s["modo"] = modo
        if resto == norm:      # "menu", "inicio", "0"
            resto = ""

    # Respuesta al recordatorio: SI confirma, NO cancela — solo en estado INICIO
    if s["state"] == "INICIO" and norm not in ("1", "2") and (es_si(norm, text) or norm in ("no", "no puedo", "no voy", "no voy a poder")):
        pacientes_rem = pacientes_del_telefono(db, clinic_id, phone)
        if pacientes_rem:
            tomorrow = (date.today() + timedelta(days=1)).isoformat()
            appt_rem = db.query(models.Appointment).filter(
                models.Appointment.patient_id.in_([p.id for p in pacientes_rem]),
                models.Appointment.date == tomorrow,
                models.Appointment.status.in_(["pending", "confirmed"]),
            ).order_by(models.Appointment.time).first()
            if appt_rem:
                if es_si(norm, text):
                    appt_rem.status = "confirmed"
                    db.commit()
                    return (
                        f"✅ ¡Perfecto! Tu turno del {_fecha_legible(appt_rem.date)} "
                        f"a las {appt_rem.time} hs está confirmado.\n\n"
                        f"Te esperamos en *{clinic_name}*. 🏥"
                    )
                appt_rem.status = "cancelled"
                db.commit()
                return (
                    f"❌ Turno del {_fecha_legible(appt_rem.date)} a las {appt_rem.time} hs cancelado.\n\n"
                    f"Cuando quieras sacar otro turno, escribí *hola*. 😊"
                )

    # Atajo: información y precios (no cambia el paso en el que está)
    if norm in ("info", "informacion", "precio", "precios", "valor", "valores", "cuanto sale", "cuanto cuesta"):
        return _info_text(db, clinic) + ("\n\n" + _pista(s) if s["state"] not in ("INICIO", "MENU") else "\n\nEscribí *hola* para volver al menú.")

    # Atajo: repetir el turno recién sacado las próximas semanas
    if norm in ("repetir", "repetir turno", "varias sesiones", "repetir sesiones") and s.get("ultimo_turno") and s["state"] == "INICIO":
        s["state"] = "REPETIR_CANTIDAD"
        u = s["ultimo_turno"]
        dia = _fecha_legible(u["fecha"]).split()[0].lower()
        return (
            f"🔁 Puedo reservarte el mismo horario las próximas semanas:\n"
            f"todos los *{dia}* a las *{u['hora']} hs* con *{u['professional_name']}*.\n\n"
            f"¿Cuántas semanas más querés reservar? Decime un número del 1 al {MAX_SEMANAS_REPETIR}."
        )

    # Atajos directos a reprogramar y cancelar
    if norm in ("reprogramar", "quiero reprogramar", "cambiar turno", "cambiar mi turno") and s["state"] != "REPROGRAMAR_LISTA":
        modo = s.get("modo"); _reset(phone); s = _get_session(phone); s["clinic_id"] = clinic_id; s["modo"] = modo
        s["state"] = "REPROGRAMAR_LISTA"
        return _mostrar_turnos_paciente(phone, db, clinic_id, s, solo_ver=False, reprogramar=True)
    if norm in ("cancelar", "quiero cancelar", "cancelar turno", "cancelar mi turno") and s["state"] not in ("CANCELAR_LISTA", "CANCELAR_CONFIRMAR"):
        modo = s.get("modo"); _reset(phone); s = _get_session(phone); s["clinic_id"] = clinic_id; s["modo"] = modo
        s["state"] = "CANCELAR_LISTA"
        return _mostrar_turnos_paciente(phone, db, clinic_id, s)

    # ── ESTADO: INICIO ────────────────────────────────────────────────────────
    if s["state"] == "INICIO":
        if norm in GRACIAS or norm.startswith("gracias"):
            return "¡De nada! 😊 Si necesitás algo más, escribime." if conv else "¡De nada! 😊 Escribí *hola* si necesitás algo más."
        if norm in CHAU:
            return "¡Hasta luego! 👋 Que tengas un lindo día."
        intencion = _intencion(resto) if resto else None
        s["state"] = "MENU"
        if intencion:
            saludo = (f"👋 ¡Hola! Soy el asistente virtual de *{clinic_name}*." if conv
                      else f"👋 ¡Hola! Soy el asistente de *{clinic_name}*.")
            return saludo + "\n\n" + _accion_menu(intencion, phone, db, clinic_id, clinic, s)
        return _menu_principal(db, clinic, s)

    # ── ESTADO: MENÚ PRINCIPAL ────────────────────────────────────────────────
    if s["state"] == "MENU":
        total = 5 if _tiene_info(db, clinic) else 4
        idx = _indice(norm, total)
        opcion = str(idx) if idx else _intencion(norm)
        if opcion == "5" and not _tiene_info(db, clinic):
            return "Por el momento no hay información cargada. " + (
                f"Podés llamarnos al {clinic.phone.strip()}." if clinic and (clinic.phone or "").strip() else "Consultá en la clínica.")
        if opcion:
            return _accion_menu(opcion, phone, db, clinic_id, clinic, s)
        if norm in GRACIAS:
            return "¡De nada! 😊 " + _pista(s)
        return _no_entendi(s) + ("" if conv else "\n\n" + _opciones_menu(db, clinic))

    # ── ESTADO: PARA QUIÉN ES EL TURNO ────────────────────────────────────────
    if s["state"] == "PACIENTE_LISTA":
        if re.search(r"\b(otra persona|otro|otra|alguien mas|nuevo|nueva|otro paciente)\b", norm):
            clave = next(k for k, op in s["opciones"].items() if op.get("nuevo"))
        else:
            clave = _elegir(s["opciones"], norm)
            if not clave and norm in ("para mi", "yo", "mio", "a mi") and len(s["opciones"]) == 2:
                clave = "1"
        if not clave:
            return _no_entendi(s)
        opcion = s["opciones"][clave]
        if opcion.get("nuevo"):
            s["state"] = "NOMBRE"
            return "📝 Escribí el *nombre y apellido* de la persona que va a atenderse."
        s["patient_id"] = opcion["id"]
        s["patient_name"] = opcion["name"]
        return _iniciar_eleccion_profesional(db, s, clinic_id)

    # ── ESTADO: PEDIR NOMBRE (paciente nuevo) ─────────────────────────────────
    if s["state"] == "NOMBRE":
        if len(text) < 3 or text.isdigit() or len(norm.split()) > 6:
            return "Por favor escribí solo el nombre y apellido de la persona que va a atenderse, por ejemplo *Laura Gómez* 😊"
        s["patient_id"] = None
        s["patient_name"] = " ".join(text.split()).title()
        return f"👤 Turno para *{s['patient_name']}*.\n\n" + _iniciar_eleccion_profesional(db, s, clinic_id)

    # ── ESTADO: ELEGIR ESPECIALIDAD ───────────────────────────────────────────
    if s["state"] == "ESPECIALIDAD_LISTA":
        clave = _elegir(s["opciones"], norm)
        if not clave:
            return _no_entendi(s)
        s["specialty_name"] = s["opciones"][clave]["specialty"]
        profesionales = db.query(models.Professional).filter_by(
            clinic_id=clinic_id, active=True
        ).filter(models.Professional.specialty == s["specialty_name"]).all()
        if not profesionales:
            profesionales = db.query(models.Professional).filter_by(clinic_id=clinic_id, active=True).all()
        return _resolver_profesionales(db, s, clinic_id, profesionales)

    # ── ESTADO: ELEGIR PROFESIONAL ────────────────────────────────────────────
    if s["state"] == "PROF_LISTA":
        clave = _elegir(s["opciones"], norm)
        if not clave:
            return _no_entendi(s)
        s["professional_id"] = s["opciones"][clave]["id"]
        s["professional_name"] = s["opciones"][clave]["name"]
        s["state"] = "FECHA_LISTA"
        s["fecha_offset"] = 0
        return _mostrar_fechas(db, s, clinic_id)

    # ── ESTADO: ELEGIR FECHA ──────────────────────────────────────────────────
    if s["state"] == "FECHA_LISTA":
        if norm in ("mas", "+", "ver mas", "siguiente", "otras", "otras fechas", "mas fechas", "ninguna", "ninguno",
                    "otra fecha", "otro dia", "ninguna me sirve", "no me sirve"):
            s["fecha_offset"] = s.get("fecha_offset", 0) + FECHAS_POR_PAGINA
            return _mostrar_fechas(db, s, clinic_id)
        fecha, reconocida = _elegir_fecha(s, norm)
        if not fecha:
            if reconocida:
                return ("😕 Ese día no tengo turnos libres." if conv else "😕 No hay turnos libres ese día.") + \
                       "\n\n" + _mostrar_fechas(db, s, clinic_id)
            return _no_entendi(s)
        s["fecha"] = fecha
        s["state"] = "HORA_LISTA"
        return _mostrar_horas(db, s, clinic_id)

    # ── ESTADO: ELEGIR HORA ───────────────────────────────────────────────────
    if s["state"] == "HORA_LISTA":
        hora, reconocida = _elegir_hora(s, norm)
        if not hora:
            if reconocida:
                return "😕 A esa hora no hay lugar ese día. Estos son los horarios libres:\n\n" + _mostrar_horas(db, s, clinic_id)
            return _no_entendi(s)
        s["hora"] = hora
        if not s.get("patient_name"):
            s["state"] = "NOMBRE"
            return "📝 Escribí el *nombre y apellido* de la persona que va a atenderse."
        s["state"] = "CONFIRMAR"
        return _mostrar_confirmacion(db, s)

    # ── ESTADO: CONFIRMAR TURNO ───────────────────────────────────────────────
    if s["state"] == "CONFIRMAR":
        if es_si(norm, text):
            reprogramar_id = s.get("reprogramar_appt_id")
            horas_libres = _get_horas_disponibles(db, clinic_id, s["professional_id"], s["fecha"], reprogramar_id)
            if s["hora"] not in horas_libres:
                s["state"] = "HORA_LISTA"
                return "⚠️ Lo siento, ese horario se acaba de ocupar. Por favor elegí otro:\n\n" + _mostrar_horas(db, s, clinic_id)

            prof_obj = db.query(models.Professional).filter_by(id=s["professional_id"]).first()
            duracion = slot_minutes(prof_obj) if prof_obj else SLOT_DEFAULT
            nota = (getattr(clinic, "bot_confirm_note", "") or "").strip() if clinic else ""
            nota_txt = f"\n\n{nota}" if nota else ""

            # Reprogramación: se mueve el turno existente (recién ahora se libera el horario anterior)
            if reprogramar_id:
                appt = db.query(models.Appointment).filter_by(id=reprogramar_id, clinic_id=clinic_id).first()
                if not appt or appt.status not in ("pending", "confirmed"):
                    _reset(phone)
                    return "No encontré el turno a reprogramar. Escribí *hola* para empezar de nuevo."
                appt.professional_id = s["professional_id"]
                appt.date = s["fecha"]
                appt.time = s["hora"]
                appt.duration_min = duracion
                appt.status = "confirmed"
                appt.reminder_sent = False
                db.commit()
                detalle = _resumen_turno(db, s)
                _reset(phone)
                return (
                    f"✅ *¡Turno reprogramado!*\n\n{detalle}\n🏥 {clinic_name}{nota_txt}\n\n"
                    f"Te vamos a mandar un recordatorio el día anterior."
                )

            patient = None
            if s.get("patient_id"):
                patient = next((p for p in pacientes_del_telefono(db, clinic_id, phone) if p.id == s["patient_id"]), None)
            if not patient:
                patient = _find_or_create_patient(db, clinic_id, phone, s["patient_name"])
            s["patient_id"] = patient.id

            appt = models.Appointment(
                clinic_id=clinic_id,
                patient_id=patient.id,
                professional_id=s["professional_id"],
                date=s["fecha"],
                time=s["hora"],
                duration_min=duracion,
                reason="Turno solicitado por WhatsApp",
                status="confirmed",
            )
            db.add(appt)
            db.commit()

            nombre = s["patient_name"]
            detalle = _resumen_turno(db, s, con_paciente=False)
            ultimo = {
                "patient_id": patient.id,
                "professional_id": s["professional_id"],
                "professional_name": s["professional_name"],
                "fecha": s["fecha"],
                "hora": s["hora"],
            }
            modo = s.get("modo")
            _reset(phone)
            _sessions[phone]["clinic_id"] = clinic_id
            _sessions[phone]["modo"] = modo
            _sessions[phone]["ultimo_turno"] = ultimo

            return (
                f"✅ *¡Turno confirmado, {nombre}!*\n\n{detalle}\n🏥 {clinic_name}{nota_txt}\n\n"
                f"Te vamos a mandar un recordatorio el día anterior.\n"
                f"Si necesitás cancelar, escribí *cancelar* en cualquier momento.\n\n"
                f"🔁 ¿Son varias sesiones? Escribí *repetir* para reservar este mismo día y horario las próximas semanas."
            )

        if es_no(norm):
            s["state"] = "FECHA_LISTA"
            s["hora"] = None
            s["fecha_offset"] = 0
            return _mostrar_fechas(db, s, clinic_id)

        return f"{_no_entendi(s)}\n\n{_resumen_turno(db, s)}"

    # ── ESTADO: REPETIR TURNO (sesiones) ──────────────────────────────────────
    if s["state"] == "REPETIR_CANTIDAD":
        u = s.get("ultimo_turno")
        if not norm.isdigit() and (es_no(norm) or norm in ("ninguna", "cancelar")) or not u:
            _reset(phone)
            return "De acuerdo, no se reservó ningún turno adicional. Escribí *hola* si necesitás algo más."
        m = re.search(r"\b(\d{1,2})\b", norm)
        semanas = int(m.group(1)) if m else next((NUMEROS[t] for t in norm.split() if t in NUMEROS), None)
        if not semanas or not (1 <= semanas <= MAX_SEMANAS_REPETIR):
            return _no_entendi(s)

        prof_obj = db.query(models.Professional).filter_by(id=u["professional_id"]).first()
        duracion = slot_minutes(prof_obj) if prof_obj else SLOT_DEFAULT
        base = date.fromisoformat(u["fecha"])
        reservados, no_disponibles = [], []
        for semana in range(1, semanas + 1):
            fecha = (base + timedelta(days=7 * semana)).isoformat()
            if u["hora"] in _get_horas_disponibles(db, clinic_id, u["professional_id"], fecha):
                db.add(models.Appointment(
                    clinic_id=clinic_id,
                    patient_id=u["patient_id"],
                    professional_id=u["professional_id"],
                    date=fecha,
                    time=u["hora"],
                    duration_min=duracion,
                    reason="Turno solicitado por WhatsApp (sesión repetida)",
                    status="confirmed",
                ))
                db.commit()
                reservados.append(fecha)
            else:
                no_disponibles.append(fecha)
        _reset(phone)

        msg = ""
        if reservados:
            msg += f"✅ *Sesiones reservadas* a las {u['hora']} hs con {u['professional_name']}:\n"
            msg += "".join(f"📅 {_fecha_legible(f)}\n" for f in reservados)
        if no_disponibles:
            msg += ("\n" if msg else "") + "⚠️ Estas fechas no tenían ese horario libre y *no* se reservaron:\n"
            msg += "".join(f"▫️ {_fecha_legible(f)}\n" for f in no_disponibles)
            msg += "Para esas fechas escribí *hola* y elegí otro horario.\n"
        msg += "\nPodés ver todos tus turnos escribiendo *ver mis turnos*."
        return msg

    # ── ESTADO: REPROGRAMAR_LISTA ─────────────────────────────────────────────
    if s["state"] == "REPROGRAMAR_LISTA":
        clave = _elegir(s.get("opciones") or {}, norm)
        if not clave:
            return _no_entendi(s)
        appt = db.query(models.Appointment).filter_by(id=s["opciones"][clave]["appt_id"], clinic_id=clinic_id).first()
        if not appt or appt.status not in ("pending", "confirmed"):
            _reset(phone)
            return "No encontré ese turno. Escribí *hola* para empezar de nuevo."

        # El turno original NO se cancela: se mueve recién cuando el paciente confirma el nuevo horario
        s["reprogramar_appt_id"] = appt.id
        s["patient_id"] = appt.patient_id
        s["patient_name"] = appt.patient.name if appt.patient else ""
        s["fecha_offset"] = 0
        prof = appt.professional
        if prof and prof.active:
            s["professional_id"] = prof.id
            s["professional_name"] = prof.name
            s["specialty_name"] = prof.specialty or "General"
            s["state"] = "FECHA_LISTA"
            return _mostrar_fechas(db, s, clinic_id)
        return f"🔄 *Turno a reprogramar:*\n{_detalle_turno(appt)}\n\n" + _iniciar_eleccion_profesional(db, s, clinic_id)

    # ── ESTADO: CANCELAR TURNO ────────────────────────────────────────────────
    if s["state"] == "CANCELAR_LISTA":
        if es_no(norm) or norm in ("ninguno", "ninguna"):
            modo = s.get("modo"); _reset(phone); s = _get_session(phone); s["clinic_id"] = clinic_id; s["modo"] = modo
            s["state"] = "MENU"
            return "De acuerdo, no se canceló ningún turno.\n\n" + _menu_principal(db, clinic, s, saludo=False)
        clave = _elegir(s["opciones"], norm)
        if not clave:
            return _no_entendi(s)
        appt = db.query(models.Appointment).filter_by(id=s["opciones"][clave]["appt_id"], clinic_id=clinic_id).first()
        if appt:
            s["state"] = "CANCELAR_CONFIRMAR"
            s["cancelar_appt_id"] = appt.id
            return (
                f"⚠️ ¿Confirmás que querés cancelar este turno?\n\n{_detalle_turno(appt)}\n\n"
                f"Escribí *sí* para cancelarlo o *no* para dejarlo como está."
            )
        return "No encontré ese turno. Escribí *hola* para empezar de nuevo."

    # ── ESTADO: CONFIRMAR CANCELACIÓN ─────────────────────────────────────────
    if s["state"] == "CANCELAR_CONFIRMAR":
        if es_si(norm, text):
            appt = db.query(models.Appointment).filter_by(id=s.get("cancelar_appt_id"), clinic_id=clinic_id).first()
            _reset(phone)
            if appt:
                appt.status = "cancelled"
                db.commit()
                return (
                    f"✅ Turno cancelado correctamente.\n\n📅 {_fecha_legible(appt.date)} · ⏰ {appt.time} hs\n\n"
                    f"Si querés sacar un nuevo turno, escribí *hola* cuando quieras."
                )
            return "No encontré el turno. Escribí *hola* para empezar de nuevo."
        if es_no(norm):
            _reset(phone)
            return "De acuerdo, tu turno sigue como estaba 👍 Escribí *hola* si necesitás algo más."
        return _no_entendi(s)

    # Fallback
    _reset(phone)
    return "No entendí tu mensaje 😅\nEscribí *hola* para empezar de nuevo."


# ── Helpers de presentación ───────────────────────────────────────────────────

def _profesionales_con_precio(db: Session, clinic) -> list:
    if not clinic:
        return []
    profesionales = db.query(models.Professional).filter_by(clinic_id=clinic.id, active=True).all()
    return [p for p in profesionales if (getattr(p, "price", "") or "").strip()]


def _tiene_info(db: Session, clinic) -> bool:
    """True si la clínica cargó información o precios para mostrar en el bot."""
    if not clinic:
        return False
    return bool((getattr(clinic, "bot_info", "") or "").strip() or _profesionales_con_precio(db, clinic))


def _opciones_menu(db: Session, clinic) -> str:
    opciones = (
        "1️⃣ Sacar un turno\n"
        "2️⃣ Cancelar un turno\n"
        "3️⃣ Ver mis turnos\n"
        "4️⃣ Reprogramar un turno"
    )
    if _tiene_info(db, clinic):
        opciones += "\n5️⃣ Información y precios"
    return opciones


def _info_text(db: Session, clinic) -> str:
    """Información personalizada por la clínica: texto libre, precios por profesional y contacto."""
    if not clinic:
        return "No hay información cargada por el momento."
    partes = [f"ℹ️ *{clinic.name}*"]
    info = (getattr(clinic, "bot_info", "") or "").strip()
    if info:
        partes.append(info)
    con_precio = _profesionales_con_precio(db, clinic)
    if con_precio:
        lineas = "💲 *Valor de la consulta:*\n"
        for p in con_precio:
            esp = f" ({p.specialty})" if p.specialty else ""
            lineas += f"• {p.name}{esp}: {p.price.strip()}\n"
        partes.append(lineas.rstrip())
    contacto = ""
    if (clinic.address or "").strip():
        contacto += f"📍 {clinic.address.strip()}\n"
    if (clinic.phone or "").strip():
        contacto += f"📞 {clinic.phone.strip()}\n"
    if contacto:
        partes.append(contacto.rstrip())
    if len(partes) == 1:
        return "Por el momento no hay información cargada. Llamanos al teléfono de la clínica."
    return "\n\n".join(partes)


def _detalle_turno(appt) -> str:
    """Fecha, hora, profesional y especialidad de un turno existente."""
    prof = appt.professional
    return (
        f"📅 {_fecha_legible(appt.date)}\n"
        f"⏰ {appt.time} hs\n"
        f"👨‍⚕️ {prof.name if prof else 'Profesional a confirmar'}\n"
        f"🩺 {(prof.specialty if prof and prof.specialty else 'General')}"
    )


def _preguntar_paciente(db: Session, s: dict, clinic_id: int, phone: str) -> str:
    """Primer paso al sacar un turno: para quién es (el número puede ser de una familia)."""
    pacientes = pacientes_del_telefono(db, clinic_id, phone)
    s["patient_id"] = None
    s["patient_name"] = None
    if not pacientes:
        s["state"] = "NOMBRE"
        return (
            "👤 ¿Para quién es el turno?\n\n"
            "Escribí el *nombre y apellido* de la persona que va a atenderse."
        )
    s["state"] = "PACIENTE_LISTA"
    s["opciones"] = {}
    msg = "👤 ¿Para quién es el turno?\n\n"
    for i, p in enumerate(pacientes, 1):
        s["opciones"][str(i)] = {"id": p.id, "name": p.name, "label": p.name}
        msg += _item(s, i, p.name) + "\n"
    otro = str(len(pacientes) + 1)
    s["opciones"][otro] = {"nuevo": True, "label": "Otra persona"}
    msg += _item(s, int(otro), "Otra persona") + "\n\n"
    msg += "Decime el nombre, o *otra persona* si es para alguien nuevo." if _conv(s) else "Respondé con el número 👆"
    return msg


def _iniciar_eleccion_profesional(db: Session, s: dict, clinic_id: int) -> str:
    """Arranca el flujo especialidad → profesional → fecha."""
    profesionales = db.query(models.Professional).filter_by(clinic_id=clinic_id, active=True).all()
    if not profesionales:
        s["state"] = "MENU"
        return "😕 No hay profesionales disponibles por ahora. Llamanos al teléfono de la clínica."

    especialidades, seen = [], set()
    for p in profesionales:
        esp = p.specialty or "General"
        if esp not in seen:
            especialidades.append(esp)
            seen.add(esp)

    if len(especialidades) == 1:
        s["specialty_name"] = especialidades[0]
        return _resolver_profesionales(db, s, clinic_id, profesionales)

    s["state"] = "ESPECIALIDAD_LISTA"
    s["opciones"] = {}
    msg = "🏥 ¿Qué especialidad necesitás?\n\n"
    for i, esp in enumerate(especialidades, 1):
        s["opciones"][str(i)] = {"specialty": esp, "label": esp}
        msg += _item(s, i, esp) + "\n"
    msg += "\nDecime cuál necesitás 😊" if _conv(s) else "\nRespondé con el número de la especialidad 👆"
    return msg


def _resolver_profesionales(db: Session, s: dict, clinic_id: int, profesionales: list) -> str:
    """Con 1 profesional lo asigna y va a fechas; con varios, el paciente elige."""
    if not profesionales:
        s["state"] = "MENU"
        return "😕 No hay profesionales disponibles para esa especialidad. Llamanos para coordinar."

    if len(profesionales) == 1:
        s["professional_id"] = profesionales[0].id
        s["professional_name"] = profesionales[0].name
        s["state"] = "FECHA_LISTA"
        s["fecha_offset"] = 0
        return _mostrar_fechas(db, s, clinic_id)

    s["state"] = "PROF_LISTA"
    s["opciones"] = {}
    esp = s.get("specialty_name", "")
    msg = f"👨‍⚕️ ¿Con qué profesional de *{esp}* querés el turno?\n\n"
    for i, p in enumerate(profesionales, 1):
        s["opciones"][str(i)] = {"id": p.id, "name": p.name, "label": p.name}
        precio = (getattr(p, "price", "") or "").strip()
        msg += _item(s, i, p.name + (f" — {precio}" if precio else "")) + "\n"
    msg += "\n¿Con quién preferís?" if _conv(s) else "\nRespondé con el número."
    return msg


def _mostrar_fechas(db: Session, s: dict, clinic_id: int) -> str:
    clinic = db.query(models.Clinic).filter_by(id=clinic_id).first()
    dias = dias_ventana(clinic)
    reprogramar_id = s.get("reprogramar_appt_id")
    fechas = _get_fechas_disponibles(db, clinic_id, s["professional_id"], dias, reprogramar_id)
    esp = s.get("specialty_name") or ""
    prof = s.get("professional_name") or "el profesional"
    if not fechas:
        s["state"] = "MENU"
        s["reprogramar_appt_id"] = None
        aviso = "Tu turno actual sigue como estaba.\n" if reprogramar_id else ""
        return (
            f"😕 No hay turnos disponibles con *{prof}* ({esp}) en los próximos {dias} días.\n"
            f"{aviso}Llamanos para coordinar una fecha especial."
        )

    s["fechas_todas"] = fechas
    offset = s.get("fecha_offset", 0)
    if offset >= len(fechas):
        offset = 0
    s["fecha_offset"] = offset
    pagina = fechas[offset:offset + FECHAS_POR_PAGINA]

    msg = ""
    if reprogramar_id:
        appt = db.query(models.Appointment).filter_by(id=reprogramar_id, clinic_id=clinic_id).first()
        if appt:
            msg += f"🔄 *Turno a reprogramar:*\n{_detalle_turno(appt)}\n\n"
        msg += f"📅 Elegí la nueva fecha con *{prof}* ({esp}):\n\n"
    elif _conv(s):
        msg += f"📅 Estos días tengo lugar con *{prof}* ({esp}):\n\n"
    else:
        msg += f"📅 Fechas disponibles con *{prof}* ({esp}):\n\n"

    s["opciones"] = {}
    for i, fecha in enumerate(pagina, 1):
        s["opciones"][str(i)] = {"fecha": fecha, "label": _fecha_legible(fecha)}
        msg += _item(s, i, _fecha_legible(fecha)) + "\n"
    msg += "\n¿Qué día te queda mejor?" if _conv(s) else "\nElegí el número de la fecha que preferís 👆"
    if len(fechas) > FECHAS_POR_PAGINA:
        if offset + FECHAS_POR_PAGINA < len(fechas):
            msg += "\nSi ninguno te sirve, escribí *más*." if _conv(s) else "\nEscribí *más* para ver fechas posteriores."
        else:
            msg += "\nEscribí *más* para volver a las primeras fechas."
    return msg


def _mostrar_horas(db: Session, s: dict, clinic_id: int) -> str:
    horas = _get_horas_disponibles(db, clinic_id, s["professional_id"], s["fecha"], s.get("reprogramar_appt_id"))
    if not horas:
        s["state"] = "FECHA_LISTA"
        return f"😕 No quedan horarios libres para {_fecha_legible(s['fecha'])}.\nPor favor elegí otra fecha:\n\n" + \
               _mostrar_fechas(db, s, clinic_id)

    s["opciones"] = {}
    for i, hora in enumerate(horas, 1):
        s["opciones"][str(i)] = {"hora": hora, "label": hora}
    if _conv(s):
        lista = ", ".join(horas[:-1]) + (" y " if len(horas) > 1 else "") + horas[-1]
        return f"⏰ El *{_fecha_legible(s['fecha'])}* tengo estos horarios: {lista}.\n\n¿Cuál te sirve?"
    msg = f"⏰ Horarios disponibles el *{_fecha_legible(s['fecha'])}*:\n\n"
    for i, hora in enumerate(horas, 1):
        msg += f"🔵 *{i}.* {hora} hs\n"
    msg += "\nElegí el número del horario que preferís 👆"
    return msg


def _mostrar_confirmacion(db: Session, s: dict) -> str:
    if s.get("reprogramar_appt_id"):
        appt = db.query(models.Appointment).filter_by(id=s["reprogramar_appt_id"]).first()
        antes = f"*Turno actual:*\n{_detalle_turno(appt)}\n\n" if appt else ""
        return (
            f"Por favor confirmá el cambio de turno:\n\n{antes}"
            f"*Nuevo turno:*\n{_resumen_turno(db, s, con_paciente=False)}\n\n"
            f"Escribí *sí* para confirmar el cambio ✅ o *no* para elegir otra fecha ❌"
        )
    if _conv(s):
        return (
            f"¡Genial! ¿Te lo reservo? 👇\n\n{_resumen_turno(db, s)}\n\n"
            f"Decime *sí* para confirmar o *no* para buscar otra fecha."
        )
    return (
        f"Por favor confirmá tu turno:\n\n{_resumen_turno(db, s)}\n\n"
        f"Respondé *SI* para confirmar ✅\n"
        f"Respondé *NO* para elegir otra fecha ❌"
    )


def _resumen_turno(db: Session, s: dict, con_paciente: bool = True) -> str:
    """Fecha, hora, profesional, especialidad y (si la clínica lo cargó) valor de la consulta."""
    lineas = []
    if con_paciente and s.get("patient_name"):
        lineas.append(f"👤 *{s['patient_name']}*")
    lineas.append(f"📅 {_fecha_legible(s['fecha'])}")
    lineas.append(f"⏰ {s['hora']} hs")
    lineas.append(f"👨‍⚕️ {s['professional_name']}")
    if s.get("specialty_name"):
        lineas.append(f"🩺 {s['specialty_name']}")
    prof = db.query(models.Professional).filter_by(id=s["professional_id"]).first()
    precio = (getattr(prof, "price", "") or "").strip() if prof else ""
    if precio:
        lineas.append(f"💲 Consulta: {precio}")
    return "\n".join(lineas)


def _mostrar_turnos_paciente(phone: str, db: Session, clinic_id: int, s: dict, solo_ver: bool = False, reprogramar: bool = False) -> str:
    pacientes = pacientes_del_telefono(db, clinic_id, phone)
    nombres = {p.id: p.name for p in pacientes}
    accion = "reprogramar" if reprogramar else "cancelar"
    sacar = "Si querés sacar uno, decime *quiero un turno*." if _conv(s) else "Escribí *1* para sacar un turno."

    if not pacientes:
        s["state"] = "MENU"
        return ("📋 No encontré turnos registrados con tu número." if solo_ver
                else "📋 No encontré turnos activos con tu número.") + f"\n\n{sacar}"

    hoy = date.today().isoformat()
    turnos = db.query(models.Appointment).filter(
        models.Appointment.patient_id.in_(list(nombres)),
        models.Appointment.clinic_id == clinic_id,
        models.Appointment.date >= hoy,
        models.Appointment.status.in_(["pending", "confirmed"]),
    ).order_by(models.Appointment.date, models.Appointment.time).all()

    if not turnos:
        s["state"] = "MENU"
        return ("📋 No tenés turnos próximos agendados." if solo_ver
                else f"📋 No tenés turnos activos para {accion}.") + f"\n\n{sacar}"

    if solo_ver:
        msg = "📋 *Próximos turnos de este número:*\n\n" if len(pacientes) > 1 else f"📋 *Tus próximos turnos, {pacientes[0].name}:*\n\n"
        for t in turnos:
            if len(pacientes) > 1:
                msg += f"👤 *{nombres.get(t.patient_id, '')}*\n"
            msg += _detalle_turno(t) + "\n\n"
        msg += "Escribí *hola* si necesitás algo más."
        s["state"] = "INICIO"
        return msg

    s["opciones"] = {}
    msg = f"¿Cuál turno querés {accion}?\n\n"
    for i, t in enumerate(turnos, 1):
        prof = t.professional.name if t.professional else "Profesional a confirmar"
        esp = t.professional.specialty if t.professional and t.professional.specialty else "General"
        quien = nombres.get(t.patient_id, "")
        s["opciones"][str(i)] = {"appt_id": t.id, "label": f"{_fecha_legible(t.date)} {t.time} {prof} {esp} {quien}"}
        linea_quien = f"      👤 {quien}\n" if len(pacientes) > 1 else ""
        if _conv(s):
            msg += f"• {_fecha_legible(t.date)} · {t.time} hs · {prof} ({esp})\n{linea_quien}"
        else:
            msg += f"🔵 *{i}.* {_fecha_legible(t.date)} · {t.time} hs\n      {prof} · {esp}\n{linea_quien}"
    msg += "\nDecime cuál (por ejemplo el día)." if _conv(s) else f"\nElegí el número del turno a {accion}."
    return msg
