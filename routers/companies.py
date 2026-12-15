"""Empresas (multiempresa). Cadastro só do superadmin: criar, renomear, desativar e dar acesso aos usuários. Qualquer
usuário troca a empresa ativa pelo seletor do menu (só entre as que acessa)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import Company, User, UserCompany, UserSession
from routers.common import form_data, redirect, render
from services import auth
from services.i18n import N_, _

router = APIRouter(tags=[N_("Empresas")])


def require_superadmin() -> dict:
    u = auth.current_user()
    if not u or not u.get("is_superadmin"):
        raise HTTPException(403, _("Só o superadmin cadastra empresas."))
    return u


@router.post("/company/switch")
def company_switch(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Seletor de empresa do menu do usuário."""
    try:
        cid = int(form.get("company_id") or 0)
    except ValueError:
        cid = 0
    if not auth.switch_company(db, request.cookies.get(auth.COOKIE), cid):
        return redirect("/", _("Empresa não encontrada."), "danger")
    name = db.scalar(select(Company.name).where(Company.id == cid))
    return redirect("/", _("Empresa ativa: {n}.", n=name))


@router.get("/companies")
def companies_page(request: Request, db: Session = Depends(get_db), me: dict = Depends(require_superadmin)):
    n_users = dict(db.execute(select(UserCompany.company_id, func.count()).group_by(UserCompany.company_id)).all())
    companies = list(db.scalars(select(Company).order_by(func.lower(Company.name), Company.id)))
    return render(request, "companies/list.html", companies=companies, n_users=n_users, me=me)


def _name(form: FormData) -> str:
    return " ".join((form.get("name") or "").split())[:150]


@router.post("/companies/new")
def company_create(form: FormData = Depends(form_data), db: Session = Depends(get_db),
                   me: dict = Depends(require_superadmin)):
    name = _name(form)
    if not name:
        return redirect("/companies", _("Informe o nome da empresa."), "danger")
    if db.scalar(select(Company.id).where(func.lower(Company.name) == name.lower())):
        return redirect("/companies", _("Já existe uma empresa {n}.", n=name), "danger")
    c = Company(name=name, active=True)
    db.add(c)
    db.commit()
    from database import init_company
    from services import tenancy

    with tenancy.use(c.id):  # dados padrão da empresa nova (tipos de estrutura e peças)
        init_company()
    return redirect(f"/companies/{c.id}", _("Empresa {n} criada. Dê acesso aos usuários abaixo.", n=name))


def _company(db: Session, cid: int) -> Company:
    c = db.get(Company, cid)
    if c is None:
        raise HTTPException(404, _("Empresa não encontrada."))
    return c


@router.get("/companies/{cid}")
def company_page(cid: int, request: Request, db: Session = Depends(get_db), me: dict = Depends(require_superadmin)):
    c = _company(db, cid)
    members = db.execute(select(User, UserCompany).join(UserCompany, UserCompany.user_id == User.id)
                         .where(UserCompany.company_id == cid).order_by(func.lower(User.username))).all()
    inside = {u.id for u, _m in members}
    others = [u for u in db.scalars(select(User).order_by(func.lower(User.username))) if u.id not in inside]
    return render(request, "companies/form.html", company=c, members=members, others=others, me=me)


@router.post("/companies/{cid}/edit")
def company_update(cid: int, form: FormData = Depends(form_data), db: Session = Depends(get_db),
                   me: dict = Depends(require_superadmin)):
    c = _company(db, cid)
    name = _name(form)
    if not name:
        return redirect(f"/companies/{cid}", _("Informe o nome da empresa."), "danger")
    if db.scalar(select(Company.id).where(func.lower(Company.name) == name.lower(), Company.id != cid)):
        return redirect(f"/companies/{cid}", _("Já existe uma empresa {n}.", n=name), "danger")
    c.name, c.active = name, form.get("active") == "1"
    db.commit()
    return redirect("/companies", _("Empresa {n} atualizada.", n=name))


@router.post("/companies/{cid}/members")
def company_member_add(cid: int, form: FormData = Depends(form_data), db: Session = Depends(get_db),
                       me: dict = Depends(require_superadmin)):
    _company(db, cid)
    try:
        uid = int(form.get("user_id") or 0)
    except ValueError:
        uid = 0
    user = db.get(User, uid)
    if user is None:
        return redirect(f"/companies/{cid}", _("Usuário não encontrado."), "danger")
    m = db.get(UserCompany, (uid, cid)) or UserCompany(user_id=uid, company_id=cid)
    m.is_admin = form.get("is_admin") == "1"
    db.add(m)
    db.commit()
    return redirect(f"/companies/{cid}", _("{u} agora acessa a empresa.", u=user.username))


@router.post("/companies/{cid}/members/{uid}/admin")
def company_member_admin(cid: int, uid: int, form: FormData = Depends(form_data), db: Session = Depends(get_db),
                         me: dict = Depends(require_superadmin)):
    m = db.get(UserCompany, (uid, cid))
    if m is not None:
        m.is_admin = form.get("is_admin") == "1"
        db.commit()
    return redirect(f"/companies/{cid}", _("Acesso atualizado."))


@router.post("/companies/{cid}/members/{uid}/remove")
def company_member_remove(cid: int, uid: int, db: Session = Depends(get_db), me: dict = Depends(require_superadmin)):
    db.execute(delete(UserCompany).where(UserCompany.user_id == uid, UserCompany.company_id == cid))
    db.execute(delete(UserSession).where(UserSession.user_id == uid, UserSession.company_id == cid))
    db.commit()
    return redirect(f"/companies/{cid}", _("Acesso removido."))
