"""Autenticação: senhas (PBKDF2-SHA256 da biblioteca padrão), sessões no banco e o usuário da requisição.

- Senha: guardada só como hash "pbkdf2_sha256$<iterações>$<sal>$<hash>" (base64); a comparação é em tempo constante.
- Sessão: o cookie nk_session leva um token aleatório; o banco guarda só o SHA-256 dele, com validade de
  SESSION_DAYS dias (renovada com o uso). Sair, trocar a senha ou desativar o usuário encerra as sessões.
- Primeiro uso: sem nenhum usuário, cria o administrador "admin". A senha inicial vem de SLOTTA_ADMIN_PASSWORD (ou NEOKIOSKI_ADMIN_PASSWORD)
  ou, sem ela, é a senha de instalação (só o hash fica no código) e precisa ser trocada no primeiro acesso.
- Tentativas erradas: depois de MAX_FAILS seguidas, o usuário fica bloqueado por LOCK_MINUTES minutos.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

COOKIE = "nk_session"
SESSION_DAYS = 14
ITERATIONS = 600_000
MIN_PASSWORD = 8
MAX_FAILS, LOCK_MINUTES = 5, 5
ADMIN_USERNAME = "admin"
# hash da senha de instalação do administrador (a senha em si não fica no código)
INSTALL_ADMIN_HASH = "pbkdf2_sha256$600000$gjMVMzrG+/03FTtVGRhyCw==$ma7oceRoY4QU0Z6XoZlZjMj+kJPsNF1lbNUIDJjdxR0="

_current: ContextVar[Optional[dict]] = ContextVar("nk_user", default=None)
_fails: dict[str, list] = {}  # usuário -> [tentativas erradas seguidas, bloqueado até (epoch)]


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), base64.b64decode(salt), int(it))
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def password_problem(password: str, username: str = "") -> Optional[str]:
    """Motivo para recusar a senha nova (None = aceita)."""
    from services.i18n import _

    if len(password or "") < MIN_PASSWORD:
        return _("A senha precisa ter pelo menos {n} caracteres.", n=MIN_PASSWORD)
    if username and password.strip().lower() == username.strip().lower():
        return _("A senha não pode ser igual ao nome de usuário.")
    return None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def ensure_admin(db: Session) -> None:
    """Sem nenhum usuário (instalação nova), cria o administrador: superadmin (cria empresas) e administrador da
    primeira empresa."""
    from models import Company, User, UserCompany

    if db.scalar(select(func.count()).select_from(User)):
        return
    env = os.getenv("SLOTTA_ADMIN_PASSWORD") or os.getenv("NEOKIOSKI_ADMIN_PASSWORD")  # nome antigo também vale
    admin = User(username=ADMIN_USERNAME, name="Administrador", is_admin=True, is_superadmin=True, active=True,
                 password_hash=hash_password(env) if env else INSTALL_ADMIN_HASH, must_change_password=not env)
    db.add(admin)
    db.flush()
    first = db.scalar(select(func.min(Company.id)))
    if first is not None:
        db.add(UserCompany(user_id=admin.id, company_id=first, is_admin=True))
    db.commit()


def companies_of(db: Session, user) -> list[dict]:
    """Empresas ativas que o usuário acessa (o superadmin acessa todas): [{id, name, is_admin}]."""
    from models import Company, UserCompany

    if user.is_superadmin:
        return [{"id": c.id, "name": c.name, "is_admin": True}
                for c in db.scalars(select(Company).where(Company.active.is_(True)).order_by(Company.name, Company.id))]
    rows = db.execute(select(Company, UserCompany.is_admin, UserCompany.branch_ids)
                      .join(UserCompany, UserCompany.company_id == Company.id)
                      .where(UserCompany.user_id == user.id, Company.active.is_(True))
                      .order_by(Company.name, Company.id)).all()
    # branches: filiais permitidas (None = todas; o administrador da empresa vê sempre todas)
    return [{"id": c.id, "name": c.name, "is_admin": bool(adm),
             "branches": None if adm or br is None else [int(i) for i in br]} for c, adm, br in rows]


def locked_for(username: str) -> int:
    """Segundos que faltam do bloqueio por tentativas erradas (0 = liberado)."""
    n, until = _fails.get(username.lower(), [0, 0])
    return max(0, int(until - time.time()))


def authenticate(db: Session, username: str, password: str):
    """Usuário se a senha confere (e ele está ativo e não bloqueado); None caso contrário."""
    from models import User

    key = (username or "").strip().lower()
    if not key or locked_for(key):
        return None
    user = db.scalar(select(User).where(func.lower(User.username) == key))
    if user is not None and user.active and verify_password(password, user.password_hash):
        _fails.pop(key, None)
        return user
    if user is None:  # mesmo custo de uma senha errada: não revela se o usuário existe
        verify_password(password, INSTALL_ADMIN_HASH)
    n = _fails.get(key, [0, 0])[0] + 1
    _fails[key] = [0, time.time() + LOCK_MINUTES * 60] if n >= MAX_FAILS else [n, 0]
    return None


def start_session(db: Session, user) -> str:
    from models import UserSession

    token = secrets.token_urlsafe(32)
    now = datetime.now()
    db.add(UserSession(token_hash=_token_hash(token), user_id=user.id, expires_at=now + timedelta(days=SESSION_DAYS),
                       last_seen_at=now))
    user.last_login_at = now
    db.execute(delete(UserSession).where(UserSession.expires_at < now))  # limpa as vencidas
    db.commit()
    return token


def end_session(db: Session, token: Optional[str]) -> None:
    from models import UserSession

    if token:
        db.execute(delete(UserSession).where(UserSession.token_hash == _token_hash(token)))
        db.commit()


def end_user_sessions(db: Session, user_id: int, keep_token: Optional[str] = None) -> None:
    """Encerra as sessões do usuário (troca de senha, desativação); keep_token mantém a sessão atual."""
    from models import UserSession

    stmt = delete(UserSession).where(UserSession.user_id == user_id)
    if keep_token:
        stmt = stmt.where(UserSession.token_hash != _token_hash(keep_token))
    db.execute(stmt)


def user_for_token(db: Session, token: Optional[str]) -> Optional[dict]:
    """Dados do usuário da sessão (válida e com usuário ativo); renova a validade com o uso."""
    from models import User, UserSession

    if not token:
        return None
    now = datetime.now()
    row = db.execute(select(UserSession, User).join(User, User.id == UserSession.user_id)
                     .where(UserSession.token_hash == _token_hash(token))).first()
    if row is None:
        return None
    sess, user = row
    if sess.expires_at < now or not user.active:
        db.delete(sess)
        db.commit()
        return None
    if not sess.last_seen_at or now - sess.last_seen_at > timedelta(minutes=10):  # renova sem gravar a cada clique
        sess.last_seen_at = now
        sess.expires_at = now + timedelta(days=SESSION_DAYS)
        db.commit()
    companies = companies_of(db, user)
    company = next((c for c in companies if c["id"] == sess.company_id), companies[0] if companies else None)
    if company is not None and sess.company_id != company["id"]:  # empresa da sessão: a escolhida ou a primeira
        sess.company_id = company["id"]
        db.commit()
    return {"id": user.id, "username": user.username, "name": user.name or user.username,
            "is_admin": bool(company and company["is_admin"]), "is_superadmin": user.is_superadmin,
            "must_change": user.must_change_password, "companies": companies,
            "company_id": company["id"] if company else None, "company_name": company["name"] if company else "",
            "branches": company.get("branches") if company else None}


def switch_company(db: Session, token: Optional[str], company_id: int) -> bool:
    """Troca a empresa da sessão (só para uma empresa que o usuário acessa)."""
    from models import User, UserSession

    row = db.execute(select(UserSession, User).join(User, User.id == UserSession.user_id)
                     .where(UserSession.token_hash == _token_hash(token or ""))).first()
    if row is None or company_id not in {c["id"] for c in companies_of(db, row[1])}:
        return False
    row[0].company_id = company_id
    db.commit()
    return True


def current_user() -> Optional[dict]:
    return _current.get()


def set_current(user: Optional[dict]):
    return _current.set(user)


def reset_current(token) -> None:
    _current.reset(token)


# --------------------------------------------------------------------------- #
# Usuários de uma empresa (a tela de usuários é por empresa)
# --------------------------------------------------------------------------- #
def company_admins(db: Session, company_id: int, exclude: Optional[list] = None) -> int:
    """Administradores ativos da empresa (fora `exclude`)."""
    from models import User, UserCompany

    stmt = (select(func.count()).select_from(UserCompany).join(User, User.id == UserCompany.user_id)
            .where(UserCompany.company_id == company_id, UserCompany.is_admin.is_(True), User.active.is_(True)))
    if exclude:
        stmt = stmt.where(UserCompany.user_id.not_in(exclude))
    return db.scalar(stmt) or 0


def owns_account(db: Session, me: dict, user) -> bool:
    """Se `me` pode mexer na conta de `user` (nome, senha, ativo, excluir): o superadmin sempre; o administrador da
    empresa só em quem é só desta empresa e não é superadmin (senão, ao trocar a senha, entraria nas outras)."""
    from models import UserCompany

    if me.get("is_superadmin"):
        return True
    if user.is_superadmin:
        return False
    others = db.scalar(select(func.count()).select_from(UserCompany).where(
        UserCompany.user_id == user.id, UserCompany.company_id != me.get("company_id")))
    return not others
