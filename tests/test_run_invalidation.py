"""Uma otimização guardada (cache do solver, rodada da tela, plano do projeto) só vale enquanto os dados que ela leu
forem os mesmos: services/data_stamp. As mudanças são gravadas no mesmo segundo da rodada, com `updated_at` igual."""
from decimal import Decimal as D

import pytest

from tests.test_apply_stored import _bins, _form, small  # noqa: F401
from tests.test_bug_sweep import _cold, _level, site  # noqa: F401


# --------------------------------------------------------------------------- #
# O caso relatado: o máximo muda depois da otimização
# --------------------------------------------------------------------------- #
@pytest.fixture()
def maxed(db, small):  # noqa: F811
    """O SKU do endereço 1 com máximo de 100 un."""
    from models import StockPolicy

    pol = StockPolicy(branch_id=small["b"], product_id=small["p"], default_location_id=small["ids"][0], max_level=D(100))
    db.add(pol)
    db.commit()
    yield pol
    db.rollback()
    db.query(StockPolicy).filter_by(branch_id=small["b"]).delete()
    db.commit()


@pytest.mark.parametrize("url,extra", [("/optimization", {"bins_mode": "unlimited", "objective": "min_volume", "levels": ""}),
                                       ("/optimization/pool", {"bins_mode": "existing", "objective": "min_bins"})])
@pytest.mark.parametrize("engine", ["heuristic", "or"])
def test_new_maximum_from_the_occupancy_plan_voids_the_run(client, db, small, maxed, url, extra, engine):  # noqa: F811
    """Máximo 100, otimiza pelo máximo, o Plano de ocupação grava 300 e tenta aplicar: recusado, sem gravar nada."""
    from services.occupancy_plan import PlanRow, apply

    q = {"branch_id": small["b"], "warehouse_id": "", "run": "1", "engine": engine, "tl": "2", "geometry": "1",
         "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0", "basis": "max", **extra}
    page = client.get(url, params=q)
    data = {**_form(page.text, f"{url}/apply"), "scope": ["all"]}
    before = [_bins(db, i) for i in small["ids"]]
    row = PlanRow.__new__(PlanRow)
    row.product_id, row.new_max = small["p"], 300
    assert apply(db, small["b"], [row]) == 1
    db.commit()
    r = client.post(f"{url}/apply", data=data, follow_redirects=False)
    assert "level=warning" in r.headers["location"] and "mudaram" in r.headers["location"]
    assert [_bins(db, i) for i in small["ids"]] == before
    # otimizando de novo, com o máximo novo, aplica
    data = {**_form(client.get(url, params=q).text, f"{url}/apply"), "scope": ["all"]}
    r = client.post(f"{url}/apply", data=data, follow_redirects=False)
    assert "level=warning" not in r.headers["location"] and "level=danger" not in r.headers["location"]


def test_solver_cache_sees_the_new_maximum(db, small, maxed):  # noqa: F811
    """O cache do motor exato não devolve o plano calculado com o máximo antigo."""
    from services.bin_optimizer import Params
    from services.optimization_service import run

    def need():
        prm = Params(objective="min_volume", engine="or", time_limit=2.0, basis="max")
        res, _s, types = run(db, small["ids"][:1], prm)
        return sum((types[t].volume_cm3 or 0) * n for t, n in (res[0].suggested or {}).items())

    at_100 = need()
    maxed.max_level = D(3000)
    db.commit()
    assert need() > at_100


# --------------------------------------------------------------------------- #
# Tudo o que influencia a otimização
# --------------------------------------------------------------------------- #
@pytest.fixture()
def world(db, site):  # noqa: F811
    """Uma filial com um registro de cada cadastro que a otimização lê."""
    from models import (AppSetting, BayLock, BayStructure, BranchLayout, LevelCapacity, LocationBin, LockReason,
                        PickHistory, StockItem, StockPolicy)

    br, bt, ls, ps = site(3, {(0, 1): {"A": 5}, (1, 1): {"B": 7}})
    _cold(db, br, ["01", "02"])
    lv = _level(db, br, "01")
    pol = StockPolicy(branch_id=br.id, product_id=ps["A"], default_location_id=ls[0], min_level=D(5), max_level=D(100))
    why = LockReason(name=f"{br.code}-motivo")
    db.add_all([pol, why, LevelCapacity(shelf_level_id=lv, bin_type_id=bt.id, max_bins=4, manual_bins=4),
                PickHistory(branch_id=br.id, filename="h", data={"skus": {"A": [1, 2]}}),
                BranchLayout(branch_id=br.id, data={"fences": [{"temp_max": 8}]}), AppSetting(key=f"{br.code}", value={"v": 1})])
    db.flush()
    db.add(BayLock(branch_id=br.id, aisle="V", bay="01", fixed_position=True, reason_id=why.id))
    db.commit()
    yield br, bt, ls, ps, lv
    db.rollback()
    for m in (BayLock, PickHistory, BranchLayout):
        db.query(m).filter(m.branch_id == br.id).delete(synchronize_session=False)
    db.query(LevelCapacity).filter_by(shelf_level_id=lv).delete()
    db.query(LockReason).filter_by(id=why.id).delete()
    db.query(AppSetting).filter_by(key=br.code).delete()
    db.query(LocationBin).filter(LocationBin.location_id.in_(ls)).delete(synchronize_session=False)
    db.query(StockItem).filter(StockItem.location_id.in_(ls)).delete(synchronize_session=False)
    db.commit()


# (nome, tabela, condição, mudança em SQL): {b} filial, {t} tipo de bin, {l0} {l1} endereços, {a} {b_} produtos, {v} nível
CHANGES = [
    ("máximo", "stock_policies", "product_id = {a}", "max_level = 3000000"),
    ("mínimo", "stock_policies", "product_id = {a}", "min_level = 200000"),
    ("endereço padrão", "stock_policies", "product_id = {a}", "default_location_id = {l1}"),
    ("tipo de material na filial", "stock_policies", "product_id = {a}", "material_type = 'Frágil'"),
    ("saldo trocado entre dois itens", "stock_items", "location_id IN ({l0}, {l1})", "quantity = 120000 - quantity"),
    ("saldo em outro endereço", "stock_items", "location_id = {l0}", "location_id = {l2}"),
    ("bin em outro endereço", "location_bins", "location_id = {l2}", "location_id = {l1}, shelf_level_id = {v}"),
    ("item da bin", "bin_contents", "location_id = {l0}", "seq = 2"),
    ("medida da bin", "bin_types", "id = {t}", "height = 200000"),
    ("medida externa da bin", "bin_types", "id = {t}", "ext_width = 200000"),
    ("bin aberta em cima", "bin_types", "id = {t}", "open_top = NOT open_top"),
    ("medida do produto", "products", "id = {a}", "height = 200000"),
    ("condição do produto", "products", "id = {a}", "storage_condition = 'congelado'"),
    ("faixa do produto", "products", "id = {a}", "temp_max = 80000"),
    ("só direto na estrutura", "products", "id = {a}", "handling = 'direct'"),
    ("vão do nível", "shelf_levels", "id = {v}", "height_cm = 500000"),
    ("nível direto", "shelf_levels", "id = {v}", "direct = NOT direct"),
    ("capacidade do nível", "level_capacities", "shelf_level_id = {v}", "manual_bins = 2"),
    ("endereço genérico", "storage_locations", "id = {l0}", "is_generic = NOT is_generic"),
    ("condição da estrutura", "structure_kinds", "name = '{code}-frio'", "condition = 'congelado'"),
    ("medida da estrutura", "structure_types", "code = '{code}-F'", "width = 2000000"),
    ("estrutura da estante", "bay_structures", "branch_id = {b} AND bay = '01'", "first_level_cm = 300000"),
    ("estrutura em outra estante", "bay_structures", "branch_id = {b} AND bay = '02'", "bay = '03'"),
    ("trava da estante", "bay_locks", "branch_id = {b}", "no_recompose = NOT no_recompose"),
    ("cercas da planta", "branch_layouts", "branch_id = {b}", "data = '{{\"fences\": []}}'"),
    ("histórico de saídas", "pick_histories", "branch_id = {b}", "data = '{{\"skus\": {{\"A\": [2, 1]}}}}'"),
    ("unitização da filial", "branches", "id = {b}", "unitization = 'full'"),
    ("configurações", "app_settings", "key = '{code}'", "value = '{{\"v\": 2}}'"),
]


@pytest.mark.parametrize("name,table,where,change", CHANGES, ids=[c[0] for c in CHANGES])
def test_any_change_in_what_the_optimization_reads_voids_the_run(db, world, name, table, where, change):
    """Muda o valor sem mexer em `updated_at` (como duas gravações no mesmo segundo): a rodada guardada não vale mais, e
    volta a valer se o valor voltar."""
    from sqlalchemy import text

    from services import run_store
    from services.run_history import data_fingerprint

    br, bt, ls, ps, lv = world
    v = dict(b=br.id, t=bt.id, l0=ls[0], l1=ls[1], l2=ls[2], a=ps["A"], v=lv, code=br.code)
    token = run_store.save(db, "pool", ls, [])
    before = data_fingerprint(db)
    assert run_store.load(db, token, "pool", ls)[0] is not None
    sql = f"UPDATE {table} SET {change.format(**v)} WHERE {where.format(**v)}".replace(":", "\\:")
    assert db.execute(text(sql)).rowcount > 0, name
    e, why = run_store.load(db, token, "pool", ls)
    assert e is None and "mudaram" in why, name
    assert data_fingerprint(db) != before, name  # e vira outra execução no histórico, sem gravar por cima da anterior
    db.rollback()
    assert run_store.load(db, token, "pool", ls)[0] is not None


def test_what_does_not_change_the_plan_keeps_the_run(db, world):
    """Gravar de novo o mesmo conteúdo, ou mudar só o desenho no 3D, não obriga a otimizar outra vez."""
    from models import BinContent, StockItem
    from services import run_store

    _br, bt, ls, ps, _lv = world
    token = run_store.save(db, "pool", ls, [])
    si = db.query(StockItem).filter_by(location_id=ls[0]).one()
    bc = db.query(BinContent).filter_by(location_id=ls[0]).one()
    again = [StockItem(location_id=ls[0], product_id=ps["A"], quantity=si.quantity),
             BinContent(location_id=ls[0], bin_type_id=bt.id, seq=bc.seq, product_id=ps["A"], quantity=bc.quantity,
                        presumed=bc.presumed)]
    db.delete(si)
    db.delete(bc)
    db.flush()
    db.add_all(again)
    bt.look_model = "simple"
    db.commit()
    assert run_store.load(db, token, "pool", ls)[0] is not None


def test_every_table_the_optimization_reads_is_in_the_stamp(client, db, seeded):
    """Vigia: roda as duas otimizações, com e sem posição pela saída, e confere cada tabela lida."""
    import re

    from sqlalchemy import event

    from database import Base, engine
    from services.data_stamp import digest
    from services.optimization_service import run
    from services.bin_optimizer import Params
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool
    from models import StorageLocation

    ids = list(db.scalars(StorageLocation.__table__.select().with_only_columns(StorageLocation.id)
                          .where(StorageLocation.branch_id == seeded["b"])))
    covered = {t[0] for t in digest(db)}
    read: set = set()

    def spy(_c, _cur, sql, *_a):
        read.update(re.findall(r"(?:FROM|JOIN)\s+\"?(\w+)", sql))

    event.listen(engine, "before_cursor_execute", spy)
    try:
        run(db, ids, Params(objective="min_volume", limit_inventory=True, basis="max"))
        run_pool(db, ids, PoolParams(short_add=True, short_reuse=True, short_rearrange=True), "max", None)
    finally:
        event.remove(engine, "before_cursor_execute", spy)
        db.rollback()
    assert {"stock_policies", "structure_kinds", "stock_items"} <= read
    assert not (read & set(Base.metadata.tables)) - covered


@pytest.mark.parametrize("url,where", [("/optimization", "routers.optimization.run"),
                                       ("/optimization/pool", "routers.optimization.run_pool")])
def test_change_while_the_solver_works_voids_the_run(client, db, small, monkeypatch, url, where):  # noqa: F811
    """Alguém muda o saldo enquanto a otimização roda: o plano já nasce desatualizado e não é aplicado."""
    import importlib

    from database import SessionLocal
    from models import StockItem

    mod, name = where.rsplit(".", 1)
    real = getattr(importlib.import_module(mod), name)

    def add(v):  # em outra sessão, como outro usuário
        with SessionLocal() as other:
            assert other.query(StockItem).filter_by(product_id=small["p"]).update({"quantity": StockItem.quantity + D(v)})
            other.commit()

    def slow(session, *a, **k):
        out = real(session, *a, **k)
        session.commit()
        add(1)
        return out

    monkeypatch.setattr(where, slow)
    q = {"branch_id": small["b"], "run": "1", "bins_mode": "existing", "engine": "heuristic", "geometry": "1",
         "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0", "basis": "stock", "levels": ""}
    try:
        data = {**_form(client.get(url, params=q).text, f"{url}/apply"), "scope": ["all"]}
        r = client.post(f"{url}/apply", data=data, follow_redirects=False)
        assert "level=warning" in r.headers["location"] and "mudaram" in r.headers["location"]
    finally:
        add(-1)


# --------------------------------------------------------------------------- #
# O que a própria rodada também grava: o limite do nível e o conteúdo das bins
# --------------------------------------------------------------------------- #
def _run_while(client, monkeypatch, small, mode, engine, change):  # noqa: F811
    """Roda pela tela; `change(sessão)` é gravado por outro usuário depois do cálculo e antes de guardar o resultado.
    Devolve o endereço da tela depois de tentar aplicar tudo."""
    import importlib

    from database import SessionLocal

    url, where = MODES[mode]
    mod, name = where.rsplit(".", 1)
    real = getattr(importlib.import_module(mod), name)
    ran = []

    def slow(session, *a, **k):
        out = real(session, *a, **k)
        session.commit()
        if change is not None and not ran:
            with SessionLocal() as other:
                change(other)
                other.commit()
        ran.append(1)
        return out

    monkeypatch.setattr(where, slow)
    q = {"branch_id": small["b"], "run": "1", "bins_mode": "unlimited" if mode == "address" else "existing",
         "objective": "min_volume" if mode == "address" else "min_bins", "engine": engine, "tl": "2", "geometry": "1",
         "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0", "basis": "stock", "levels": ""}
    data = {**_form(client.get(url, params=q).text, f"{url}/apply"), "scope": ["all"]}
    return client.post(f"{url}/apply", data=data, follow_redirects=False).headers["location"]


MODES = {"address": ("/optimization", "routers.optimization.run"),
         "pool": ("/optimization/pool", "routers.optimization.run_pool")}


def _state(db, small):  # noqa: F811
    from models import BinContent

    db.expire_all()
    return ([_bins(db, i) for i in small["ids"]],
            sorted((c.location_id, c.bin_type_id, c.seq, c.product_id, c.quantity)
                   for c in db.query(BinContent).filter(BinContent.location_id.in_(small["ids"]))))


@pytest.fixture()
def limited(db, small):  # noqa: F811
    """Limites manuais no nível 1 da estante: 4 pequenas e 4 grandes."""
    from models import LevelCapacity, ShelfLevel
    from services.level_service import set_capacity

    keys = [(small["b"], None, "P", "01", "1")]
    for t in ("small", "big"):
        set_capacity(db, keys, small[t], 4)
    db.commit()
    yield keys
    db.rollback()
    lv = [i for (i,) in db.query(ShelfLevel.id).filter_by(branch_id=small["b"])]
    db.query(LevelCapacity).filter(LevelCapacity.shelf_level_id.in_(lv)).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize("engine", ["heuristic", "or"])
@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("new", [1, None])
def test_manual_limit_changed_while_the_solver_works_voids_the_run(client, db, small, limited, monkeypatch, mode,  # noqa: F811
                                                                   engine, new):
    """O limite de bins do nível muda (ou sai) depois do cálculo: o plano feito com o limite antigo é recusado."""
    from services.level_service import set_capacity

    before = _state(db, small)[0]
    loc = _run_while(client, monkeypatch, small, mode, engine, lambda s: set_capacity(s, limited, small["small"], new))
    assert "level=warning" in loc and "mudaram" in loc, loc
    assert _state(db, small)[0] == before  # nenhuma bin mudou


@pytest.mark.parametrize("engine", ["heuristic", "or"])
@pytest.mark.parametrize("mode", list(MODES))
def test_bin_content_informed_while_the_solver_works_voids_the_run(client, db, small, monkeypatch, mode, engine):  # noqa: F811
    """Alguém confere o arranjo (o saldo não muda, só o que está em cada bin) depois do cálculo."""
    from models import BinContent

    def tell(s):
        s.query(BinContent).filter_by(location_id=small["ids"][0]).delete()
        s.add(BinContent(location_id=small["ids"][0], bin_type_id=small["big"], seq=1, product_id=small["p"],
                         quantity=D(2), presumed=False))  # 2 na bin e 1 fora

    try:
        loc = _run_while(client, monkeypatch, small, mode, engine, tell)
        assert "level=warning" in loc and "mudaram" in loc, loc
        assert [c[4] for c in _state(db, small)[1] if c[0] == small["ids"][0]] == [2]  # a conferência ficou
    finally:
        db.query(BinContent).filter(BinContent.location_id.in_(small["ids"])).delete(synchronize_session=False)
        db.commit()


def test_what_the_run_recalculates_does_not_void_it(db, small):  # noqa: F811
    """A rodada recalcula capacidades (inclusive tira o limite de um tipo que não cabe no nível) e refaz o conteúdo que
    não bate com o saldo: isso não a deixa desatualizada. Limite igual, com a capacidade calculada diferente, também não."""
    from models import BinContent, BinType, BayStructure, LevelCapacity, ShelfLevel, StructureType
    from services import run_store
    from services.bin_content_service import refresh_contents
    from services.level_service import set_capacity
    from services.structure_service import apply_structure, recalc_capacities

    st = StructureType(code="RI-E", name="RI", kind="Estante", width=D(100), depth=D(90), height=D(200), levels=2,
                       level_height=D(60))
    tall = BinType(code="RI-T", name="Alta", height=D(90), width=D(20), length=D(20))
    db.add_all([st, tall])
    db.flush()
    bay = (small["b"], None, "P", "01")
    keys = [(*bay, "1")]
    apply_structure(db, [bay], st)
    set_capacity(db, keys, small["small"], 2)
    set_capacity(db, keys, tall.id, 5)  # não cabe no vão de 60
    lv = db.query(ShelfLevel.id).filter_by(branch_id=small["b"], level="1").scalar()
    db.query(LevelCapacity).filter_by(shelf_level_id=lv, bin_type_id=small["small"]).update({"calc_bins": 1, "max_bins": 1})
    db.query(BinContent).filter_by(location_id=small["ids"][0]).delete()
    db.add(BinContent(location_id=small["ids"][0], bin_type_id=small["big"], seq=9, product_id=small["p"], quantity=D(3),
                      presumed=False))  # bin 9 não existe
    db.commit()
    try:
        before = run_store.inputs(db)
        assert recalc_capacities(db, [bay]) >= 2 and refresh_contents(db, small["ids"]) == [small["ids"][0]]
        db.commit()
        assert db.query(LevelCapacity).filter_by(shelf_level_id=lv, bin_type_id=tall.id).count() == 0
        token = run_store.save(db, "pool", small["ids"], [], before)
        assert run_store.load(db, token, "pool", small["ids"])[0] is not None
    finally:
        db.rollback()
        lvs = [i for (i,) in db.query(ShelfLevel.id).filter_by(branch_id=small["b"])]
        db.query(LevelCapacity).filter(LevelCapacity.shelf_level_id.in_(lvs)).delete(synchronize_session=False)
        db.query(BinContent).filter(BinContent.location_id.in_(small["ids"])).delete(synchronize_session=False)
        db.query(BayStructure).filter_by(branch_id=small["b"]).delete()
        db.query(StructureType).filter_by(code="RI-E").delete()
        db.query(BinType).filter_by(code="RI-T").delete()
        db.commit()


def test_site_plan_is_recalculated_when_the_structure_kind_changes(db, world):
    """Projeto de filial: o plano exibido não vale mais quando muda o tipo de estrutura (porta, coluna, condição)."""
    from models import StructureKind
    from routers.site import _cfg_key

    br, *_x = world
    before = _cfg_key(db, {})
    assert _cfg_key(db, {}) == before
    db.query(StructureKind).filter_by(name=f"{br.code}-frio").update({"door_type": "swing"})
    assert _cfg_key(db, {}) != before
    db.rollback()
