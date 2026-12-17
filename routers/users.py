"""Usuários da empresa ativa (só administradores dela): criar, editar, redefinir senha, ativar/desativar e zerar o
onboarding. A conta (nome, senha, ativo) só é alterada por aqui se o usuário for só desta empresa; quem acessa outras
empresas é gerenciado pelo superadmin (tela Empresas)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import User, UserCompany
from routers.common import form_data, redirect, render
from services import auth
from services.i18n import N_, _

router = APIRouter(prefix="/users", tags=[N_("Usuários")])


def require_admin() -> dict:
    u = auth.current_user()
    if not u or not u["is_admin"] or not u.get("company_id"):
        raise HTTPException(403, _("Só administradores podem gerenciar usuários."))
    return u


def _member(db: Session, me: dict, uid: int):
    """(usuário, vínculo com a empresa ativa) ou (None, None) se não é desta empresa."""
    row = db.execute(select(User, UserCompany).join(UserCompany, UserCompany.user_id == User.id)
                     .where(User.id == uid, UserCompany.company_id == me["company_id"])).first()
    return (row[0], row[1]) if row else (None, None)


def _branches(db: Session) -> list:
    from models import Branch

    return list(db.scalars(select(Branch).order_by(Branch.code)))


def _read_branches(form: FormData, db: Session):
    """(branch_ids para gravar, erro). "all" = todas (None); senão as marcadas, que precisam existir. O
    administrador da empresa acessa sempre todas."""
    if form.get("is_admin") == "1" or (form.get("branch_scope") or "all") != "some":
        return None, None
    valid = {b.id for b in _branches(db)}
    ids = sorted({int(v) for v in form.getlist("branch_ids") if str(v).isdigit() and int(v) in valid})
    if not ids:
        return [], _("Marque ao menos uma filial (ou escolha \"Todas as filiais\").")
    return ids, None


@router.get("")
def users_page(request: Request, db: Session = Depends(get_db), me: dict = Depends(require_admin)):
    rows = db.execute(select(User, UserCompany).join(UserCompany, UserCompany.user_id == User.id)
                      .where(UserCompany.company_id == me["company_id"]).order_by(func.lower(User.username))).all()
    users = [{"id": u.id, "username": u.username, "name": u.name, "is_admin": m.is_admin, "is_superadmin": u.is_superadmin,
              "active": u.active, "must_change_password": u.must_change_password, "last_login_at": u.last_login_at,
              "tour_seen": u.tour_seen, "branch_ids": m.branch_ids} for u, m in rows]
    codes = {b.id: b.code for b in _branches(db)}
    for u in users:
        u["branch_codes"] = [codes[i] for i in u["branch_ids"] or [] if i in codes]
    return render(request, "users/list.html", users=users, me=me)


@router.get("/new")
def user_new(request: Request, db: Session = Depends(get_db), me: dict = Depends(require_admin)):
    return render(request, "users/form.html", user=None, data={"active": True, "branch_ids": None}, error=None, owns=True,
                  branches=_branches(db))


@router.post("/new")
def user_create(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db),
                me: dict = Depends(require_admin)):
    username = (form.get("username") or "").strip()
    branch_ids, error = _read_branches(form, db)
    data = {"username": username, "name": (form.get("name") or "").strip()[:150], "is_admin": form.get("is_admin") == "1",
            "active": True, "branch_ids": branch_ids}
    pw = form.get("password") or ""
    if not error and (not username or len(username) > 60 or any(c.isspace() for c in username)):
        error = _("Informe um nome de usuário sem espaços (até 60 caracteres).")
    elif not error and db.scalar(select(User.id).where(func.lower(User.username) == username.lower())):
        error = _("Já existe um usuário {u}.", u=username)
    elif not error:
        error = auth.password_problem(pw, username)
    if error:
        return render(request, "users/form.html", status_code=400, user=None, data=data, error=error, owns=True,
                      branches=_branches(db))
    user = User(username=username, name=data["name"], is_admin=False, active=True,
                password_hash=auth.hash_password(pw), must_change_password=form.get("must_change") == "1")
    db.add(user)
    db.flush()
    db.add(UserCompany(user_id=user.id, company_id=me["company_id"], is_admin=data["is_admin"],
                       branch_ids=None if data["is_admin"] else branch_ids))
    db.commit()
    return redirect("/users", _("Usuário {u} criado.", u=username))


@router.get("/{uid}/edit")
def user_edit(uid: int, request: Request, db: Session = Depends(get_db), me: dict = Depends(require_admin)):
    user, m = _member(db, me, uid)
    if not user:
        return redirect("/users", _("Usuário não encontrado."), "danger")
    return render(request, "users/form.html", user=user, owns=auth.owns_account(db, me, user), error=None,
                  branches=_branches(db), data={"username": user.username, "name": user.name, "is_admin": m.is_admin,
                                                "active": user.active, "branch_ids": m.branch_ids})


@router.post("/{uid}/edit")
def user_update(uid: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db),
                me: dict = Depends(require_admin)):
    user, m = _member(db, me, uid)
    if not user:
        return redirect("/users", _("Usuário não encontrado."), "danger")
    owns = auth.owns_account(db, me, user)
    is_admin = form.get("is_admin") == "1"
    active = form.get("active") == "1" if owns else user.active
    name = (form.get("name") or "").strip()[:150] if owns else user.name
    branch_ids, error = _read_branches(form, db)
    data = {"username": user.username, "name": name, "is_admin": is_admin, "active": active, "branch_ids": branch_ids}
    if not error and (not is_admin or not active) and m.is_admin and user.active and not auth.company_admins(db, me["company_id"], [user.id]):
        error = _("Mantenha pelo menos um administrador ativo.")
    pw = (form.get("password") or "") if owns else ""
    if not error and pw:
        error = auth.password_problem(pw, user.username)
    if error:
        return render(request, "users/form.html", status_code=400, user=user, data=data, error=error, owns=owns,
                      branches=_branches(db))
    m.is_admin = is_admin
    m.branch_ids = branch_ids  # as filiais valem a partir da próxima tela (a sessão relê o acesso a cada requisição)
    user.name, user.active = name, active
    if pw:  # senha redefinida pelo administrador: provisória, o usuário troca no próximo acesso
        user.password_hash = auth.hash_password(pw)
        user.must_change_password = True
        auth.end_user_sessions(db, user.id)
    if not active:
        auth.end_user_sessions(db, user.id)
    db.commit()
    return redirect("/users", _("Usuário {u} atualizado.", u=user.username))


@router.post("/{uid}/reset-onboarding")
def user_reset_onboarding(uid: int, db: Session = Depends(get_db), me: dict = Depends(require_admin)):
    user, _m = _member(db, me, uid)
    if user:
        from services.onboarding import reset_progress

        reset_progress(user)
        db.commit()
    return redirect("/users", _("Onboarding de {u} zerado: tudo marcado como não visto.", u=user.username if user else ""))
