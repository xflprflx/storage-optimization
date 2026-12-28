"""Ida e volta dos formulários: abrir a tela de edição e salvar sem mudar nada não pode alterar o banco.

Pega dados que se perdem porque não estão no formulário (vieram de importação, de planilha, de outra tela) ou porque o
formulário não os mostra de volta. Os dados de teste preenchem TODOS os campos opcionais (ver
`test_fixture_fills_every_optional_column`): uma coluna nova precisa entrar aqui, e passa a ser conferida.

O envio imita o navegador sem JavaScript: campos com valor, caixas marcadas, a opção escolhida de cada lista e o botão
de salvar. Linhas regravadas com o mesmo conteúdo (listas como "Contém" e as peças de um tipo) contam como iguais."""
import copy
import json
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlparse

import pytest
from sqlalchemy import MetaData, select

P = "RTF"  # prefixo dos cadastros deste teste
IGNORED_COLUMNS = {"created_at", "updated_at", "last_seen_at", "expires_at", "last_login_at"}
IGNORED_TABLES = {"user_sessions", "app_settings"}  # sessão do login; Configurações grava os padrões (conferido à parte)
REWRITTEN = {"location_bins", "packaging_model_contents", "structure_kind_pieces", "packaging_pallets"}  # lista regravada
# colunas opcionais que só fazem sentido em outro tipo de registro, já coberto por outra linha da tabela
# storage_locations.arranged_sig: assinatura do saldo arranjado, gravada pelo rearranjo (não é campo de tela)
# storage_locations.direct_levels: os outros níveis que o endereço direto ocupa, gravados no mapa do estoque
OPTIONAL_OK = {"users.last_login_at", "storage_locations.arranged_sig", "storage_locations.direct_levels"}


# --------------------------------------------------------------------------- #
# O que o navegador envia
# --------------------------------------------------------------------------- #
class _Forms(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.cur, self.sel, self.text = [], None, None, None
        self.inert = 0  # dentro de <template> (linha-modelo do JavaScript): o navegador não envia

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "template":
            self.inert += 1
        if self.inert:
            return
        if tag == "form":
            self.cur = {"action": a.get("action") or "", "method": (a.get("method") or "get").lower(), "fields": [],
                        "buttons": []}
            self.forms.append(self.cur)
            return
        if self.cur is None or "disabled" in a:
            return
        name = a.get("name")
        if tag == "input":
            kind = (a.get("type") or "text").lower()
            if kind in ("submit", "image"):
                self.cur["buttons"].append((name, a.get("value", "")))
            elif name and kind in ("checkbox", "radio"):
                if "checked" in a:
                    self.cur["fields"].append((name, a.get("value", "on")))
            elif name and kind not in ("button", "reset", "file"):
                self.cur["fields"].append((name, a.get("value", "")))
        elif tag == "button" and (a.get("type") or "submit").lower() == "submit" and not a.get("form"):
            self.cur["buttons"].append((name, a.get("value", "")))
        elif tag == "select" and name:
            self.sel = {"name": name, "multiple": "multiple" in a, "chosen": [], "first": None}
        elif tag == "option" and self.sel is not None and "disabled" not in a:
            self.sel["opt"] = a.get("value")
            self.sel["opt_selected"] = "selected" in a
            self.sel["opt_text"] = ""
        elif tag == "textarea" and name:
            self.text = [name, ""]

    def handle_data(self, data):
        if self.inert:
            return
        if self.text is not None:
            self.text[1] += data
        if self.sel is not None and "opt_text" in self.sel:
            self.sel["opt_text"] += data

    def handle_endtag(self, tag):
        if tag == "template":
            self.inert -= 1
            return
        if self.inert:
            return
        if tag == "option" and self.sel is not None and "opt_text" in self.sel:
            v, text = self.sel.pop("opt"), self.sel.pop("opt_text")
            v = text.strip() if v is None else v
            if self.sel.pop("opt_selected"):
                self.sel["chosen"].append(v)
            if self.sel["first"] is None:
                self.sel["first"] = v
        elif tag == "select" and self.sel is not None:
            s, self.sel = self.sel, None
            chosen = s["chosen"] if s["multiple"] else s["chosen"][-1:]
            if not chosen and not s["multiple"] and s["first"] is not None:
                chosen = [s["first"]]
            self.cur["fields"].extend((s["name"], v) for v in chosen)
        elif tag == "textarea" and self.text is not None:
            name, value = self.text
            self.text = None
            self.cur["fields"].append((name, value[1:] if value.startswith("\n") else value))
        elif tag == "form":
            self.cur = None


def _errors(html: str) -> list[str]:
    import re

    return [re.sub(r"<[^>]+>|\\s+", " ", m).strip() for m in
            re.findall(r'class="[^"]*(?:invalid-feedback|alert-danger)[^"]*"[^>]*>(.*?)</div>', html, re.S)][:8]


def _submit(client, url: str, target: str):
    """Abre `url`, acha o formulário que grava em `target` e o envia como está. Retorna a resposta."""
    page = client.get(url)
    assert page.status_code == 200, url
    parser = _Forms()
    parser.feed(page.text)
    forms = [f for f in parser.forms if f["method"] == "post" and urlparse(urljoin("http://t" + url, f["action"])).path == target]
    assert forms, f"{url}: formulário que grava em {target} não encontrado"
    form = max(forms, key=lambda f: len(f["fields"]))
    data = list(form["fields"])
    button = next((b for b in form["buttons"] if not any(w in f"{b[0]} {b[1]}".lower() for w in ("delete", "run"))), None)
    if button and button[0]:
        data.append(button)
    return _post(client, target, data)


def _post(client, url: str, fields: list):
    return client.post(url, content=urlencode(fields), follow_redirects=False,
                       headers={"Content-Type": "application/x-www-form-urlencoded"})


# --------------------------------------------------------------------------- #
# Fotografia do banco
# --------------------------------------------------------------------------- #
def _snapshot() -> dict:
    from database import engine

    md = MetaData()
    md.reflect(engine)
    out = {}
    with engine.connect() as c:
        for t in md.sorted_tables:
            if t.name in IGNORED_TABLES:
                continue
            rows = [{k: v for k, v in r.items() if k not in IGNORED_COLUMNS} for r in c.execute(select(t)).mappings()]
            if t.name in REWRITTEN:  # o conteúdo, sem o id
                out[t.name] = sorted(json.dumps({k: v for k, v in r.items() if k != "id"}, sort_keys=True, default=str)
                                     for r in rows)
            else:
                pk = [col.name for col in t.primary_key.columns] or [col.name for col in t.columns]
                out[t.name] = {tuple(r[k] for k in pk): r for r in rows}
    return out


def _diff(a: dict, b: dict) -> list[str]:
    out = []
    for t in sorted(set(a) | set(b)):
        x, y = a.get(t), b.get(t)
        if x == y:
            continue
        if t in REWRITTEN:
            out += [f"{t}: sumiu {r}" for r in x if r not in y] + [f"{t}: apareceu {r}" for r in y if r not in x]
            continue
        for k in sorted(set(x) | set(y), key=str):
            if k not in y:
                out.append(f"{t}{list(k)} apagada")
            elif k not in x:
                out.append(f"{t}{list(k)} criada")
            elif x[k] != y[k]:
                out += [f"{t}{list(k)}.{c}: {x[k][c]!r} -> {y[k].get(c)!r}" for c in x[k] if x[k][c] != y[k].get(c)]
    return out


# --------------------------------------------------------------------------- #
# Dados com todos os campos preenchidos
# --------------------------------------------------------------------------- #
def _look(kind: str) -> dict:
    from services.appearance import parse

    code = json.dumps({"parts": [{"shape": "box", "x": 0, "y": 0, "z": 0, "w": 1, "h": 0.1, "d": 1, "color": "#8b5a2b"},
                                 {"shape": "cylinder", "axis": "y", "x": 0.4, "y": 0.1, "z": 0.4, "w": 0.2, "h": 0.8,
                                  "d": 0.2, "color": "#336699", "opacity": 0.8}]})
    look, err, _n = parse(code, None, structure=kind == "struct")
    assert look and not err, err
    return look


@pytest.fixture(scope="module")
def rich(client):
    from database import SessionLocal
    from models import (BinType, Branch, LevelCapacity, LocationBin, LockReason, PackagingModel, PackagingModelContent,
                        PackagingPallet, Product, ProductPackaging, ShelfLevel, StockItem, StockPolicy, StorageLocation,
                        StructureKind, StructureKindPiece, StructurePiece, StructureType, User, UserCompany, Warehouse)
    from services import tenancy
    from services.auth import hash_password  # noqa: F401

    D = Decimal
    with SessionLocal() as db, tenancy.use(1):
        br = Branch(code=f"{P}B", name="Filial ida e volta", unitization="full",
                    plan_params={"target": "70", "cover_days": "45", "days": "30", "avg": "adj", "recent": "20", "peak": ""})
        wh = Warehouse(code=f"{P}W", name="Armazém ida e volta")
        br.warehouses.append(wh)
        cx = BinType(code=f"{P}-CX", name="Caixa", height=D(30), width=D(40), length=D(60), ext_height=D(32), ext_width=D(42), ext_length=D(62), max_weight=D(25),
                     max_volume=D(70), cost=D("12.5"), store_as="both", split_axis="grid", look_model="custom",
                     appearance=_look("bin"))
        pal = BinType(code=f"{P}-PAL", name="Palete", height=D(15), width=D(100), length=D(120), max_weight=D(1000),
                      store_as="pallet", open_top=True, over_cm=D(150), split_axis="grid")
        db.add_all([br, cx, pal])
        db.flush()
        half = BinType(code=f"{P}-CX/2", name="Meia caixa", height=D(30), width=D("19.75"), length=D(60), parent_id=cx.id, div_thick=D("0.5"),
                       max_weight=D("12.5"), max_volume=D("34.5625"),  # metade da caixa (medidas automáticas)
                       div_w=2, div_l=1, fraction_num=1, fraction_den=2, split_axis="grid", dims_auto=True,
                       allow_split=True)
        db.add(half)
        piece = StructurePiece(code=f"{P}-COL", name="Coluna", cost=D("80.5"), notes="peça com nota")
        db.add(piece)
        db.flush()
        kind = StructureKind(name=f"{P} câmara", floor=False, pitch_cm=D(5), shared_sides=True, unit_modules=3, beam_cm=D(10), column_cm=D(8),
                             look_model="custom", appearance=_look("struct"), notes="tipo com nota",
                             condition="refrigerado", door_type="swing", door_leaves=2, door_hinge="left", door_angle=90,
                             door_time_s=D(6),
                             pieces=[StructureKindPiece(piece_id=piece.id, qty=D(2), per="side", color="#123456")])
        db.add(kind)
        db.flush()
        st = StructureType(code=f"{P}-EST", name="Estante", kind=kind.name, kind_id=kind.id, width=D(100), depth=D(60),
                           height=D(240), levels=4, level_height=D(50), max_load=D(300), cost=D(900),
                           golden_from=D(60), golden_to=D(160), first_level_cm=D(10), level_heights=[50, 50, 50, 50],
                           notes="modelo com nota", look_model="custom", appearance=_look("struct"))
        db.add(st)
        loc = StorageLocation(branch_id=br.id, warehouse_id=wh.id, aisle=f"{P}A", bay="01", level="1", position="02",
                              compartment="", address=f"{P}A-01-1-02", is_generic=False)
        db.add(loc)
        db.flush()
        sl2 = ShelfLevel(branch_id=br.id, warehouse_id=wh.id, aisle=f"{P}A", bay="01", level="2", height_cm=D(45),
                         notes="nível com nota")
        db.add(sl2)
        db.flush()
        db.add_all([LocationBin(location_id=loc.id, bin_type_id=cx.id, quantity=2),
                    LocationBin(location_id=loc.id, bin_type_id=half.id, quantity=1, shelf_level_id=sl2.id),
                    LevelCapacity(shelf_level_id=sl2.id, bin_type_id=cx.id, max_bins=4, calc_bins=4, manual_bins=3)])
        dsp = PackagingModel(code=f"{P}-DSP", name="Display", height=D(10), width=D(15), length=D(20), tare=D("0.2"),
                             in_height=D(9), in_width=D(14), in_length=D(19), notes="display com nota",
                             look_model="custom", appearance=_look("pack"))
        mst = PackagingModel(code=f"{P}-MST", name="Master", height=D(22), width=D(32), length=D(42), tare=D("0.8"),
                             in_height=D(21), in_width=D(31), in_length=D(41), notes="master com nota")
        db.add_all([dsp, mst])
        db.flush()
        mst.contents.append(PackagingModelContent(inner_model=dsp, qty=4, sort=1))
        pr = Product(sku=f"{P}-SKU", name="Produto ida e volta", material_type="Material", storage_condition="refrigerado",
                     height=D(8), width=D(5), length=D(5), weight=D("0.35"), unitization="never", mixed_packs=True,
                     store_pref="cases", temp_min=D("-2.5"), temp_max=D(8), rh_max=D(65), light_protect=True,
                     hazard_class="3")
        db.add(pr)
        db.flush()
        k1 = ProductPackaging(product_id=pr.id, name=dsp.code, model_id=dsp.id, inner_qty=6, weight=D("2.3"), sort=1)
        db.add(k1)
        db.flush()
        k2 = ProductPackaging(product_id=pr.id, name=mst.code, model_id=mst.id, inner_id=k1.id, inner_qty=4,
                              weight=D("10.5"), sort=2)
        k2.pallets.append(PackagingPallet(pallet_type_id=pal.id, layer=6, layers=4))
        k2.branches.append(br)
        k1.branches.append(br)
        db.add(k2)
        db.add_all([StockItem(product_id=pr.id, location_id=loc.id, quantity=D(48)),
                    StockPolicy(branch_id=br.id, product_id=pr.id, default_location_id=loc.id, min_level=D(12),
                                max_level=D(96), material_type="Material na filial"),
                    LockReason(name=f"{P} manutenção", notes="motivo com nota")])
        u = User(username=f"{P.lower()}_user", name="Usuário ida e volta", password_hash=hash_password("senhaIdaVolta1"),
                 active=True, tour_seen={"home": "done"}, prefs={"welcome_hidden": True})
        db.add(u)
        db.flush()
        db.add(UserCompany(user_id=u.id, company_id=1, is_admin=True))
        db.flush()
        from services.bin_content_service import refresh_contents
        from services.stock_service import refresh_occupancy

        from services.structure_service import recalc_capacities

        refresh_occupancy(db, [loc.id])  # o que o sistema calcula a partir das bins e saldos
        refresh_contents(db, [loc.id])
        recalc_capacities(db)  # tipos de bin novos: a capacidade calculada das estantes (salvar um tipo refaz a conta)
        db.commit()
        ids = {"br": br.id, "wh": wh.id, "bins": [cx.id, pal.id, half.id], "loc": loc.id, "models": [dsp.id, mst.id],
               "pr": pr.id, "packs": [k1.id, k2.id], "piece": piece.id, "kind": kind.id, "st": st.id, "user": u.id,
               "stock": db.scalar(select(StockItem.id).where(StockItem.location_id == loc.id)),
               "reason": db.scalar(select(LockReason.id).where(LockReason.name == f"{P} manutenção"))}
    return ids


RICH_TABLES = ["bin_types", "branches", "warehouses", "storage_locations", "location_bins", "shelf_levels",
               "level_capacities", "packaging_models", "packaging_model_contents", "products", "product_packagings",
               "packaging_pallets", "stock_items", "stock_policies", "structure_pieces", "structure_kinds",
               "structure_kind_pieces", "structure_types", "lock_reasons", "users"]


def test_fixture_fills_every_optional_column(rich):
    """Toda coluna opcional tem valor em ao menos uma linha dos dados de teste (senão a ida e volta não a confere)."""
    from database import engine

    md = MetaData()
    md.reflect(engine)
    empty = []
    with engine.connect() as c:
        for name in RICH_TABLES:
            t = md.tables[name]
            for col in t.columns:
                if col.nullable and f"{name}.{col.name}" not in OPTIONAL_OK and col.name not in IGNORED_COLUMNS:
                    if c.execute(select(col).where(col.is_not(None)).limit(1)).first() is None:
                        empty.append(f"{name}.{col.name}")
    assert not empty, f"preencha nos dados de `rich` (ou justifique em OPTIONAL_OK): {empty}"


PAGES = {  # tela -> (endereço da tela, endereço que grava; None = o mesmo)
    "bin-type": lambda i: (f"/bin-types/{i['bins'][0]}/edit", None),
    "bin-type-pallet": lambda i: (f"/bin-types/{i['bins'][1]}/edit", None),
    "bin-type-fraction": lambda i: (f"/bin-types/{i['bins'][2]}/edit", None),
    "branch": lambda i: (f"/branches/{i['br']}/edit", None),
    "warehouse": lambda i: (f"/warehouses/{i['wh']}/edit", None),
    "location": lambda i: (f"/locations/{i['loc']}/edit", None),
    "product": lambda i: (f"/products/{i['pr']}/edit", None),
    "stock": lambda i: (f"/stock/{i['stock']}/edit", None),
    "structure-piece": lambda i: (f"/structure-pieces/{i['piece']}/edit", None),
    "structure-kind": lambda i: (f"/structure-kinds/{i['kind']}/edit", None),
    "structure": lambda i: (f"/structures/{i['st']}/edit", None),
    "lock-reason": lambda i: (f"/lock-reasons/{i['reason']}/edit", None),
    "user": lambda i: (f"/users/{i['user']}/edit", None),
    "company": lambda i: ("/companies/1", "/companies/1/edit"),
    "account": lambda i: ("/account", None),
    "settings": lambda i: ("/settings", None),
    "packaging-model": lambda i: (f"/packaging-models/{i['models'][0]}/edit", None),
    "packaging-model-with-contents": lambda i: (f"/packaging-models/{i['models'][1]}/edit", None),
    "product-packaging": lambda i: (f"/products/{i['pr']}/packagings/{i['packs'][0]}/edit", None),
    "product-packaging-with-inner-and-pallet": lambda i: (f"/products/{i['pr']}/packagings/{i['packs'][1]}/edit", None),
}


@pytest.mark.parametrize("page", list(PAGES))
def test_saving_an_unchanged_form_changes_nothing(client, rich, page):
    url, target = PAGES[page](rich)
    before = _snapshot()
    r = _submit(client, url, target or url)
    assert r.status_code == 303, f"{url}: {r.status_code} {_errors(r.text)}"
    loc = r.headers["location"]
    assert "msg_level=danger" not in loc and not loc.split("?")[0].endswith("/edit"), f"{url}: não salvou ({loc})"
    changes = _diff(before, _snapshot())
    assert not changes, f"{url}:\n" + "\n".join(changes)


def test_saving_settings_keeps_the_values(client):
    """Configurações: salvar sem mudar grava os padrões que faltavam, mas não muda nenhum valor."""
    from services import app_settings

    before = {k: app_settings.get(k) for k in app_settings.DEFAULTS}
    r = _submit(client, "/settings", "/settings")
    assert r.status_code == 303 and "danger" not in r.headers["location"]
    assert {k: app_settings.get(k) for k in app_settings.DEFAULTS} == before


def test_saving_the_project_keeps_what_came_from_the_spreadsheet(client, db, tmp_path):
    """Projeto de filial nova: "Só salvar" sem mudanças mantém a configuração (inclusive o que veio da planilha)."""
    from models import SiteProject
    from services.site_examples import BY_SLUG, write_workbook
    from services.site_import import import_file
    from services.site_service import merged

    cfg, _m, _e = import_file(db, write_workbook(BY_SLUG["unitizacao"], tmp_path / "u.xlsx"), merged(None))
    sp = SiteProject(name=f"{P} projeto", config=cfg)
    db.add(sp)
    db.commit()
    before = copy.deepcopy(merged(copy.deepcopy(sp.config)))
    url = f"/optimization/site/{sp.id}"
    page = client.get(url).text
    parser = _Forms()
    parser.feed(page)
    form = max((f for f in parser.forms if f["method"] == "post" and f["action"] in ("", url)), key=lambda f: len(f["fields"]))
    r = _post(client, url, [*form["fields"], ("action", "save")])
    assert r.status_code == 303 and "danger" not in r.headers["location"]
    db.expire_all()
    after = merged(copy.deepcopy(db.get(SiteProject, sp.id).config))
    assert {k for k in before if before[k] != after.get(k)} == set(), \
        {k: (str(before[k])[:200], str(after.get(k))[:200]) for k in before if before[k] != after.get(k)}


# --------------------------------------------------------------------------- #
# Duplicar: o formulário de novo, preenchido com os dados do cadastro (…/new?copy=id)
# --------------------------------------------------------------------------- #
COPIES = {  # tela -> (id na fixture -> (tabela, id do original, endereço da cópia, onde grava), campos trocados,
    #                colunas que podem diferir do original, tabelas filhas: (tabela, coluna do pai, colunas comparadas))
    "lock-reason": (lambda i: ("lock_reasons", i["reason"], f"/lock-reasons/new?copy={i['reason']}", "/lock-reasons/new"),
                    {}, {"name"}, []),
    "structure-piece": (lambda i: ("structure_pieces", i["piece"], f"/structure-pieces/new?copy={i['piece']}",
                                   "/structure-pieces/new"), {"code": f"{P}-COL2"}, {"code"}, []),
    "structure-kind": (lambda i: ("structure_kinds", i["kind"], f"/structure-kinds/new?copy={i['kind']}",
                                  "/structure-kinds/new"), {}, {"name"},
                       [("structure_kind_pieces", "kind_id", ("piece_id", "qty", "per", "color"))]),
    "structure": (lambda i: ("structure_types", i["st"], f"/structures/new?copy={i['st']}", "/structures/new"),
                  {"code": f"{P}-EST2"}, {"code", "look_model", "appearance"}, []),  # aparência: legado (fica no tipo)
    "bin-type": (lambda i: ("bin_types", i["bins"][0], f"/bin-types/new?copy={i['bins'][0]}", "/bin-types/new"),
                 {"code": f"{P}-CX2"}, {"code"}, []),
    "bin-type-fraction": (lambda i: ("bin_types", i["bins"][2], f"/bin-types/new?copy={i['bins'][2]}", "/bin-types/new"),
                          {"code": f"{P}-CX/2B"}, {"code"}, []),
    "packaging-model": (lambda i: ("packaging_models", i["models"][1], f"/packaging-models/new?copy={i['models'][1]}",
                                   "/packaging-models/new"), {"code": f"{P}-MST2"}, {"code"},
                        [("packaging_model_contents", "model_id", ("inner_model_id", "qty", "sort"))]),
    "warehouse": (lambda i: ("warehouses", i["wh"], f"/warehouses/new?copy={i['wh']}", "/warehouses/new"),
                  {"code": f"{P}W2"}, {"code"}, [("branch_warehouse", "warehouse_id", ("branch_id",))]),
    "location": (lambda i: ("storage_locations", i["loc"], f"/locations/new?copy={i['loc']}", "/locations/new"),
                 {"position": "03"}, {"position", "address", "is_occupied"},  # ocupado: vem do saldo, que não é copiado
                 [("location_bins", "location_id", ("bin_type_id", "quantity"))]),
    "product": (lambda i: ("products", i["pr"], f"/products/new?copy={i['pr']}", "/products/new"),
                {"sku": f"{P}-SKU2"}, {"sku"}, [("stock_policies", "product_id", ("branch_id", "min_level", "max_level"))]),
    "product-packaging": (lambda i: ("product_packagings", i["packs"][1],
                                     f"/products/{i['pr']}/packagings/new?copy={i['packs'][1]}",
                                     f"/products/{i['pr']}/packagings/new"),
                          {"model_id": "@other"}, {"sort", "model_id", "name"},  # o produto não repete o modelo
                          [("packaging_pallets", "packaging_id", ("pallet_type_id", "layer", "layers")),
                           ("packaging_branches", "packaging_id", ("branch_id",))]),
}


def _rows(table: str, where: dict) -> list[dict]:
    from database import engine

    md = MetaData()
    md.reflect(engine, only=[table])
    t = md.tables[table]
    with engine.connect() as c:
        q = select(t)
        for k, v in where.items():
            q = q.where(t.c[k] == v)
        return [dict(r) for r in c.execute(q).mappings()]


@pytest.mark.parametrize("page", list(COPIES))
def test_duplicate_copies_everything_but_the_identifier(client, rich, page):
    """Duplicar abre o formulário de novo com tudo do original; salvando (só trocando o que identifica o cadastro), o
    novo é igual ao original e o original não muda."""
    spec, changes, may_differ, children = COPIES[page]
    table, src_id, url, target = spec(rich)
    html = client.get(url).text
    assert 'id="copyOf"' in html, url  # o aviso "Cópia de …"
    parser = _Forms()
    parser.feed(html)
    form = max((f for f in parser.forms if f["method"] == "post" and not f["action"]), key=lambda f: len(f["fields"]))
    if changes.get("model_id") == "@other":  # outro modelo de embalagem, ainda sem uso no produto
        from database import SessionLocal
        from models import PackagingModel
        from services import tenancy

        with SessionLocal() as s, tenancy.use(1):
            m = PackagingModel(code=f"{P}-CXE", name="Caixa extra", height=Decimal(30), width=Decimal(40),
                               length=Decimal(50), notes="")
            s.add(m)
            s.commit()
            changes = {**changes, "model_id": str(m.id)}
    fields = [(k, changes.get(k, v)) for k, v in form["fields"]]
    before = _rows(table, {})
    r = _post(client, target, fields)
    assert r.status_code == 303 and "msg_level=danger" not in r.headers["location"], f"{url}: {r.status_code} {_errors(r.text)}"
    new = [x for x in _rows(table, {}) if x["id"] not in {b["id"] for b in before}]
    assert len(new) == 1, url
    src = next(x for x in _rows(table, {"id": src_id}))
    assert src == next(b for b in before if b["id"] == src_id)  # o original não muda
    skip = {"id"} | IGNORED_COLUMNS | may_differ
    diff = {k: (src[k], new[0][k]) for k in src if k not in skip and src[k] != new[0][k]}
    assert not diff, f"{page}: {diff}"
    assert all(str(new[0][k]) != str(src[k]) for k in changes), page
    for ct, fk, cols in children:
        pick = lambda rows: sorted(tuple(str(x[c]) for c in cols) for x in rows)  # noqa: E731
        assert pick(_rows(ct, {fk: new[0]["id"]})) == pick(_rows(ct, {fk: src_id})), f"{page}: {ct}"
