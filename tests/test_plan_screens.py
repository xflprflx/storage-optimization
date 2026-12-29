"""Cada tela da filial fictícia (mapa, 3D, endereços, saldos) mostra o fim do plano de ação que o usuário abriu na tela da
otimização: roda pelas telas, executa os passos do plano e compara. As filiais têm planta e histórico de saídas."""
import html
import random
import re
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.datastructures import QueryParams

from tests.test_apply_stored import _form
from tests.test_plan_replay import LOOSE, STAGING, _clean, _replay, _state, world  # noqa: F401

BASE = "/optimization/fictitious"
Q = {"warehouse_id": "", "run": "1", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0",
     "focus": "1", "bins_mode": "existing", "staging": STAGING[0], "slot_metric": "lines"}
POOL = {
    "saida": dict(engine="or", time_limit="2", objective="min_bins", basis="stock", slot="1"),
    "caminhada": dict(engine="heuristic", objective="min_walk", basis="stock"),
    "exato": dict(engine="or", time_limit="1", objective="min_volume", basis="stock"),
    "maximo": dict(engine="heuristic", objective="min_bins", basis="max", split="1", short_staging="1"),
}


@pytest.fixture()
def branch(db, world):  # noqa: F811
    """`branch(seed)`: filial do test_plan_replay com planta desenhada e histórico de saídas."""
    from models import BranchLayout, PickHistory, Product, StockItem, StockPolicy
    from services.branch_layout import auto_layout, scope_bays

    make, types = world
    made, zero = [], []

    def new(seed: int, **kw):
        bid, ids = make(db, seed, **kw)
        made.append(bid)
        r = random.Random(seed)
        skus = sorted(db.query(Product.sku).filter(Product.id.in_(
            db.query(StockItem.product_id).filter(StockItem.location_id.in_(ids)))))
        for i, lid in enumerate(ids):  # sem saldo, só com endereço padrão: cedem o lugar e o plano os realoca
            p = Product(sku=f"ZERO{bid}-{i:02d}", name="Sem saldo", **{k: Decimal(4) for k in ("height", "width", "length")})
            db.add(p)
            db.flush()
            zero.append(p.id)
            db.add(StockPolicy(branch_id=bid, product_id=p.id, default_location_id=lid))
        db.add(PickHistory(branch_id=bid, filename="h", data={"orders": 50, "skus": {s: [r.randint(1, 99), 100] for s, in skus}, "pairs": []}))
        db.add(BranchLayout(branch_id=bid, data=auto_layout(scope_bays(db, bid, None))))
        db.commit()
        return bid, ids, types

    yield new
    db.query(StockPolicy).filter(StockPolicy.product_id.in_(zero)).delete(synchronize_session=False)
    db.query(Product).filter(Product.id.in_(zero)).delete(synchronize_session=False)
    for model in (BranchLayout, PickHistory):
        db.query(model).filter(model.branch_id.in_(made)).delete(synchronize_session=False)
    db.commit()


def _run(client, db, mode: str, bid: int, types, **q):
    """(plano aberto pelo link da tela, formulário da tela)."""
    from routers.optimization import _build_plan

    path = "/optimization/pool" if mode == "pool" else "/optimization"
    page = client.get(path, params={**Q, "branch_id": bid, "types": sorted(types), **q}).text
    link = html.unescape(re.search(rf'href="({path}/plan\?[^"]*)"', page).group(1))
    assert client.get(link, follow_redirects=False).status_code == 200
    db.expire_all()
    return _build_plan(db, QueryParams(urlsplit(link).query), mode)[0], _form(page, f"{path}/apply")


def _open(client, mode: str, form: dict) -> str:
    r = client.post(f"{BASE}/{mode}", data={**form, "scope": ["all"]}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def _leaves(node):
    for c in node.get("children") or []:
        yield from _leaves(c)
    if node.get("leaf"):
        yield node["leaf"]


def _screens(client, url: str, bid: int, ids: list, types: dict) -> dict:
    """{tela: o que ela mostra}; por bin: {(endereço, bin): {SKU: un.}}; por endereço: {(endereço, SKU): un.}."""
    v, q = f"{url}/v", {"branch_id": bid, "warehouse_id": "none"}
    out = {}
    amap = client.get(f"{v}/layout/data", params=q).json()
    leaves = [x for a in amap["aisles"] for x in _leaves(a)]
    out["mapa"] = {(x["address"], i["sku"]): i["qty"] for x in leaves for i in x["items"] if i["qty"]}
    out["bins do mapa"] = {(x["address"], types[b["type"]]): b["qty"] for x in leaves for b in x["bins"]}
    d3 = client.get(f"{v}/layout/plan/plan3d.json", params=q).json()
    tp = [t["code"] for t in d3["types"]]
    per, drawn = {}, {}
    for a, s in d3["stock"].items():
        for k, b in (s.get("per") or {}).items():
            t, seq = k.split(":")
            per[(a, f"{tp[int(t)]} #{seq}")] = {i[0]: i[1] for i in b["items"]}
        if s.get("out"):
            per[(a, LOOSE)] = {i[0]: i[1] for i in s["out"]}
        elif "per" not in s:
            per[(a, LOOSE)] = {i[0]: i[1] for i in s["items"]}
    for b, seq in zip(d3["bins"], d3["bin_seq"]):
        if seq is not None:
            drawn[(b[9], tp[b[6]])] = drawn.get((b[9], tp[b[6]]), 0) + 1
    out["3D"], out["bins do 3D"] = per, drawn
    out["saldos"] = client.get(f"{v}/stock", params={**q, "per_page": 500}).text
    out["endereços"] = client.get(f"{v}/locations", params={**q, "per_page": 500}).text
    out["endereço"] = {i: client.get(f"{v}/locations/{i}/edit").text for i in ids}
    return out


@pytest.mark.parametrize("name", POOL)
def test_pool_screens_show_the_end_of_the_plan(client, db, branch, name):
    from models import BinType, StorageLocation

    codes = {t.id: t.code for t in db.query(BinType)}
    rehomed = 0
    for seed in range(200, 206):
        bid, ids, types = branch(seed, scarce=seed % 2 == 1, loose=seed % 3 == 2)
        plan, form = _run(client, db, "pool", bid, types, **POOL[name])
        start = _state(db, ids)
        bins = {(a, f"{codes[t]} #{s}") for a, t, n in _bins(db, ids) for s in range(1, n + 1)}
        final, _b = _replay(plan, start, bins)
        staged = final.pop(STAGING, {})
        want = _clean(final)
        url = _open(client, "pool", form)
        got = _screens(client, url, bid, ids, codes)
        d3 = _clean(got["3D"])
        for (a, tag), items in d3.items():
            if tag == LOOSE:
                for sku in list(items):
                    if staged.get(sku, 0) > 1e-6:
                        staged[sku] -= items.pop(sku)
        assert _clean(d3) == want, (name, seed)
        by_addr = {}
        for (a, _t), items in _clean(got["3D"]).items():
            for s, x in items.items():
                by_addr[(a, s)] = by_addr.get((a, s), 0) + x
        assert got["mapa"] == by_addr, (name, seed)
        assert got["bins do mapa"] == got["bins do 3D"], (name, seed)
        assert {k for k in want if k[1] != LOOSE} <= {(a, f"{t} #{s}") for (a, t), n in got["bins do 3D"].items() for s in range(1, n + 1)}
        addr = dict(db.query(StorageLocation.id, StorageLocation.address).filter(StorageLocation.id.in_(ids)))
        for i, page in got["endereço"].items():
            shown = {s for (a, s) in by_addr if a == addr[i]}
            assert {s for s in re.findall(r"RPL\d+-\d\d", page)} == shown, (name, seed, addr[i])
        # itens sem saldo: a tela Endereços filtrada pelo SKU mostra o endereço padrão que o plano deu
        home = {f"ZERO{bid}-{i}": addr[lid] for i, lid in _homes(db, bid)}
        moved = {re.match(r"\S+", s.detail).group(0): s.to.split(" · ")[0] for s in plan.steps if s.action == "Realocar"}
        rehomed += len(moved)
        for sku, a in (home | moved).items():
            page = client.get(f"{url}/v/locations", params={"branch_id": bid, "warehouse_id": "none", "sku": sku}).text
            assert set(re.findall(r"R-\d\d-\d-1", page)) == {a}, (name, seed, sku)
        client.post(f"{url}/close")
    assert rehomed


def _homes(db, bid):
    from models import Product, StockPolicy

    return [(sku.split("-")[1], lid) for sku, lid in db.query(Product.sku, StockPolicy.default_location_id).filter(
        StockPolicy.product_id == Product.id, StockPolicy.branch_id == bid, Product.sku.like(f"ZERO{bid}-%"))]


def _bins(db, ids):
    from models import LocationBin, StorageLocation

    return db.query(StorageLocation.address, LocationBin.bin_type_id, LocationBin.quantity).filter(
        StorageLocation.id == LocationBin.location_id, StorageLocation.id.in_(ids)).all()


@pytest.mark.parametrize("q", [dict(engine="heuristic", objective="min_volume", mix="1"),
                               dict(engine="or", time_limit="1", objective="min_width"),
                               dict(engine="heuristic", objective="min_volume", basis="max")])
def test_address_screens_show_the_end_of_the_plan(client, db, branch, q):
    from models import BinType

    codes = {t.id: t.code for t in db.query(BinType)}
    for seed in range(300, 306):
        bid, ids, types = branch(seed, loose=seed % 2 == 1)
        plan, form = _run(client, db, "address", bid, types, **{"basis": "stock", **q})
        have = {(a, codes[t]): n for a, t, n in _bins(db, ids)}
        now = _state(db, ids)
        names, stored = {}, {}  # as que ficam mudam de nº; o que é guardado já vem com o nº de depois
        for s in plan.steps:
            m = re.fullmatch(r"(\d+)× (\S+)", s.qty or "")
            if s.action in ("Retirar", "Colocar"):
                k = (s.where, m.group(2))
                have[k] = have.get(k, 0) + int(m.group(1)) * (1 if s.action == "Colocar" else -1)
                assert have[k] >= 0, s
            elif s.action == "Esvaziar":
                n, sku, tag = re.match(r"Tirar (\d+) un\. de (\S+) da (\S+ #\d+)", s.detail).groups()
                now[(s.where, tag)][sku] -= int(n)
            elif s.action == "Manter":
                names.update({(s.where, a): (s.where, b) for a, b in re.findall(r"(\S+ #\d+) passa a ser (\S+ #\d+)", s.detail)})
            elif s.action == "Guardar":
                tag, what, src = re.match(r"(\S+ #\d+): guardar (.*?) \((.*)\)", s.detail).groups()
                for n, sku in re.findall(r"(\d+) un\. de (\S+) que estavam fora", src):
                    now[(s.where, LOOSE)][sku] -= int(n)
                for n, sku in re.findall(r"(\d+) un\. de (\S+)", what):
                    d = stored.setdefault((s.where, tag), {})
                    d[sku] = d.get(sku, 0) + int(n)
            elif s.action == "Deixar fora de bin":
                n, sku = re.match(r"(\d+) un\. de (\S+)", s.detail).groups()
                stored.setdefault((s.where, LOOSE), {})[sku] = int(n)
        want: dict = {}
        for src in ({names.get(k, k): v for k, v in _clean(now).items()}, stored):
            for k, items in src.items():
                for sku, n in items.items():
                    want.setdefault(k, {})[sku] = want.get(k, {}).get(sku, 0) + n
        url = _open(client, "address", form)
        got = _screens(client, url, bid, ids, codes)
        assert _clean(got["3D"]) == _clean(want), (seed, q)
        assert got["bins do mapa"] == got["bins do 3D"] == {k: n for k, n in have.items() if n}, (seed, q)
        client.post(f"{url}/close")


def test_stock_stays_in_bins_instead_of_making_room_for_the_reserve(db, branch):
    """No nível máximo falta bin, mas o saldo de hoje cabe onde está: só a reserva fica sem bin, nunca o saldo."""
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    short = 0
    for seed in range(400, 412):
        _bid, ids, types = branch(seed, scarce=seed % 2 == 0)
        for kw in ({}, {"short_fill": True, "short_reuse": True, "short_staging": True}):
            for r in run_pool(db, ids, PoolParams(fill_limit=1.0, allowed_types=types, **kw), "max")[0]:
                short += sum(1 for p in r.plans if p.shortage)
                for p in r.plans:
                    assert p.unplaced < 1e-6, (seed, kw, p.sku, p.unplaced)
                    assert sum(m for _b, m in p.allocations) + p.shortage == p.needed, (seed, kw, p.sku)
                assert all(len(b.contents) <= 1 and b.used <= 1.0001 for b in r.bins), (seed, kw)
    assert short
