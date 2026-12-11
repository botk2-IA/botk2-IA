import os
import secrets
import time
from datetime import datetime, timedelta
from typing import Optional
from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session
from database import get_db
import models

SECRET_KEY = os.environ.get("SECRET_KEY", "")
if not SECRET_KEY:
    # Sin clave fija en el código: se genera una por proceso.
    # Las sesiones se pierden en cada reinicio hasta que se configure SECRET_KEY.
    SECRET_KEY = secrets.token_hex(32)
    print("[Auth] ADVERTENCIA: SECRET_KEY no configurada, usando una clave temporal")
ALGORITHM  = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 días

# Cookies solo por HTTPS cuando la app corre en un dominio https (producción)
COOKIE_SECURE = os.environ.get("APP_URL", "").startswith("https://")

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/login", auto_error=False)


# ── Límite de intentos de login ──────────────────────────────────────────────
MAX_LOGIN_ATTEMPTS   = 10
LOGIN_WINDOW_SECONDS = 15 * 60
_login_failures: dict[str, list[float]] = {}


def client_ip(request: Request) -> str:
    """IP real del cliente detrás del proxy de Railway."""
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        # El último valor lo agrega el proxy; los anteriores los puede inventar el cliente
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def login_blocked(key: str) -> bool:
    cutoff = time.time() - LOGIN_WINDOW_SECONDS
    recent = [t for t in _login_failures.get(key, []) if t > cutoff]
    if recent:
        _login_failures[key] = recent
    else:
        _login_failures.pop(key, None)
    return len(recent) >= MAX_LOGIN_ATTEMPTS


def register_login_failure(key: str) -> None:
    _login_failures.setdefault(key, []).append(time.time())


def clear_login_failures(key: str) -> None:
    _login_failures.pop(key, None)


# ── Anti-bots del registro ───────────────────────────────────────────
MAX_REGISTROS_POR_IP    = 3
REGISTRO_WINDOW_SECONDS = 60 * 60
FORM_MIN_SECONDS        = 3          # una persona tarda más que esto en completar el formulario
FORM_MAX_SECONDS        = 2 * 60 * 60
_registros: dict[str, list[float]] = {}


def _firma_form(ts: str) -> str:
    import hmac, hashlib
    return hmac.new(f"registro:{SECRET_KEY}".encode(), ts.encode(), hashlib.sha256).hexdigest()[:32]


def form_token() -> str:
    """Token firmado con la hora en que se mostró el formulario."""
    ts = str(int(time.time()))
    return f"{ts}.{_firma_form(ts)}"


def form_token_valido(token: str) -> bool:
    """El formulario se pidió desde la página y se completó en un tiempo humano."""
    import hmac
    try:
        ts, firma = token.split(".", 1)
        edad = time.time() - int(ts)
    except (ValueError, AttributeError):
        return False
    if not hmac.compare_digest(firma, _firma_form(ts)):
        return False
    return FORM_MIN_SECONDS <= edad <= FORM_MAX_SECONDS


def registro_bloqueado(ip: str) -> bool:
    cutoff = time.time() - REGISTRO_WINDOW_SECONDS
    recientes = [t for t in _registros.get(ip, []) if t > cutoff]
    if recientes:
        _registros[ip] = recientes
    else:
        _registros.pop(ip, None)
    return len(recientes) >= MAX_REGISTROS_POR_IP


def anotar_registro(ip: str) -> None:
    _registros.setdefault(ip, []).append(time.time())


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_clinic_from_token(token: str, db: Session) -> Optional[models.Clinic]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        clinic_id: int = payload.get("sub")
        if clinic_id is None:
            return None
    except JWTError:
        return None
    return db.query(models.Clinic).filter(models.Clinic.id == int(clinic_id)).first()


def get_current_clinic(
    request: Request,
    db: Session = Depends(get_db)
) -> models.Clinic:
    """Lee el token del cookie o del header Authorization."""
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autenticado",
            headers={"WWW-Authenticate": "Bearer"},
        )

    clinic = get_clinic_from_token(token, db)
    if not clinic or not clinic.active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión inválida o expirada",
        )
    return clinic


def get_current_clinic_optional(
    request: Request,
    db: Session = Depends(get_db)
) -> Optional[models.Clinic]:
    token = request.cookies.get("access_token")
    if not token:
        return None
    return get_clinic_from_token(token, db)
