"""Pool com tudo ao mesmo tempo: item em condição errada, endereço com item sem medidas, filtro de SKUs, item fora do
filtro com saldo em parte fora de bin, remanejamento para abrir espaço e "só os completos". O plano de ação, a filial
fictícia e o Aplicar têm de dar o mesmo resultado, sem perder saldo nem mexer em quem está fora do escopo."""
import random
from decimal import Decimal as D
from urllib.parse import unquote_plus

import pytest

from tests.plan_helper import finish
from tests.test_apply_stored import _form
from tests.test_bug_sweep import _cold, _level, _now, site  # noqa: F401
from tests.test_plan_replay import STAGING, _clean, _replay, _state

SEEDS = range(36)
FRACTIONS = range(100, 118)  # os mesmos casos, com saldos como 2,5 e 0,75 un.


def _prm(bt, seed: int):
    """Todas as alternativas para falta de bin; a cada 3 sementes, uma sem dividir o SKU (aí outros precisam mudar de lugar)
    e uma sem bins novas; a cada 9, o motor exato."""
    from services.pool_optimizer import PoolParams

    split = seed % 3 != 0
    return PoolParams(fill_limit=1.0, allowed_types={bt.id}, allow_split=split, short_split=split, short_reuse=True,
                      short_add=seed % 3 != 1, short_rearrange=True, short_fill=True,
                      **(dict(engine="or", time_limit=1.0) if seed % 9 == 8 else {}))


@pytest.fixture()
def mixed(db, site):  # noqa: F811
    """`make(seed)`: 8 endereços de 1 a 3 bins de 10 un.; as estantes 07 e 08 são refrigeradas. Letras: F e G exigem frio
    (podem estar no salão), N não tem medidas, X e Y ficam fora do filtro com parte do saldo fora de bin, A a E são comuns."""
    from models import LocationBin
    from services.level_service import set_manual

    def make(seed):
        r = random.Random(seed)
        n = {l: r.randint(1, 3) for l in range(8)}
        free = [(l, s) for l in n for s in range(1, n[l] + 1)]
        r.shuffle(free)
        content, loose = {}, []
        hot = [x for x in free if x[0] < 6]
        x0 = hot.pop()
        content[x0] = {"F": r.randint(1, 10)}  # sempre há um refrigerado no salão
        n0 = hot.pop()
        content[n0] = {"N": r.randint(1, 9)}
        loose.append((n0[0], "A", r.randint(1, 12)))  # junto do item sem medidas, fora de bin
        for s in "XY":
            at = hot.pop()
            content[at] = {s: r.randint(1, 8)}
            loose.append((at[0], s, r.randint(1, 6)))
        for s in "ABCDEG":
            for _x in range(r.choice([0, 1, 1, 2])):
                pool = [x for x in free if x not in content and (x[0] >= 6) == (s == "G")]
                if pool:
                    content[pool[0]] = {s: r.randint(1, 10)}
            if r.random() < .5:
                loose.append((r.randrange(6) if s != "G" else r.randrange(6, 8), s, r.randint(1, 14)))
        if seed in FRACTIONS:
            content = {k: {s: q - r.choice([0, 0.5, 0.25]) for s, q in c.items()} for k, c in content.items()}
            loose = [(l, s, q + r.choice([0, 0.5, 0.75])) for l, s, q in loose]
        br, bt, ls, ps = site(8, content, bins=0, cond="FG", no_dims="N", loose=loose)
        db.add_all([LocationBin(location_id=ls[l], bin_type_id=bt.id, quantity=k) for l, k in n.items()])
        db.commit()
        _cold(db, br, ["07", "08"])
        for l, k in n.items():
            set_manual(db, _level(db, br, f"{l + 1:02d}"), bt.id, k + r.choice([0, 0, 1, 2]))
        db.commit()
        return br, bt, ls, ps, r
    return make


def _total(st) -> dict:
    out: dict = {}
    for (_l, s), q in st.items():
        out[s] = out.get(s, 0) + q
    return out


def _where(state: dict, skus) -> list:
    """Como cada SKU está guardado, sem o nº da bin (uma bin que sai do endereço renumera as outras)."""
    return sorted((s, a, tag.split(" #")[0], round(q, 3)) for (a, tag), c in state.items() for s, q in c.items() if s in skus)


def _check(db, bt, ls, ps, before, touch):
    """O que vale para qualquer aplicação do plano."""
    from models import BinContent, LocationBin

    (st0, bc0), (st, bc) = before, _now(db, ls, ps)
    assert _total(st) == _total(st0)  # nenhum SKU perde ou ganha saldo
    bins = {i: 0 for i in range(len(ls))}
    for x in db.query(LocationBin).filter(LocationBin.location_id.in_(ls)):
        bins[ls.index(x.location_id)] += x.quantity
    inside: dict = {}
    for (l, seq), c in bc.items():
        assert 1 <= seq <= bins[l], "conteúdo numa bin que não existe"
        assert len(c) == 1 and sum(c.values()) <= 10, "mais do que cabe na bin"
        for s, q in c.items():
            inside[(l, s)] = inside.get((l, s), 0) + q
    assert all(q <= st.get(k, 0) + 1e-6 for k, q in inside.items()), "mais unidades nas bins do que no saldo"
    for (l, s), q in st.items():  # ninguém é levado para um endereço de outra condição
        if (l >= 6) != (s in "FG"):
            assert q <= st0.get((l, s), 0), f"{s} foi levado para outra condição"
    for s in set(ps) - set(touch):  # fora do filtro, sem medidas ou incompleto: como estava
        assert {k: v for k, v in st.items() if k[1] == s} == {k: v for k, v in st0.items() if k[1] == s}
        assert sorted((l, c[s]) for (l, _n), c in bc.items() if s in c) == sorted((l, c[s]) for (l, _n), c in bc0.items() if s in c)
    assert db.query(BinContent).filter(BinContent.location_id.in_(ls), BinContent.bin_type_id != bt.id).count() == 0
    return sum(bins.values())


@pytest.mark.parametrize("complete", [True, False], ids=["só os completos", "plano inteiro"])
@pytest.mark.parametrize("seed", [*SEEDS, *FRACTIONS])
def test_everything_at_once(db, mixed, seed, complete):
    from models import LocationBin, Product, StorageLocation
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.pool_service import apply_pool, run_pool

    br, bt, ls, ps, r = mixed(seed)
    sku = {s: f"{br.code}-{s}" for s in ps}
    focus = {i for s, i in ps.items() if s not in "XY"}
    prm = _prm(bt, seed)
    results, locs, specs, _n = run_pool(db, ls, prm, "stock", focus)
    plan = build_pool_plan(results, locs, specs, [], [], False)
    ops = [op for x in results for op in x.reshape or []]
    new = {c.id for op in ops for c in op["created"]}
    have = {(b.address, b.tag) for x in results for b in x.bins if b.id not in new} | {
        (b.address, b.tag) for op in ops for b in op["removed"]}
    before, s0 = _now(db, ls, ps), _state(db, ls)
    n0 = sum(x.quantity for x in db.query(LocationBin).filter(LocationBin.location_id.in_(ls)))
    final, _back = _replay(plan, s0, have)
    assert not _clean({0: final.pop(STAGING, {})})
    got: dict = {}

    def go(mem, res):
        try:
            got["applied"] = apply_pool(mem, ls, prm, "stock", None, focus, results=res, complete_only=complete,
                                        partial=not complete)[2:]
        except ValueError as exc:
            mem.rollback()
            got["why"] = str(exc)
        got["state"] = _clean(_state(mem, ls))
        return {}

    fictitious.close(fictitious.create(db, br.id, go, results).token)
    assert _now(db, ls, ps) == before  # a cópia não mexe na filial
    if not complete:  # o plano incompleto só vale na filial fictícia: ela mostra o fim do passo a passo
        assert got["state"] == _clean(final)
        if any(p.shortage > p.staged for x in results for p in x.plans):
            with pytest.raises(ValueError, match="incompleto"):
                apply_pool(db, ls, prm, "stock", None, focus, results=results)
            db.rollback()
            assert _now(db, ls, ps) == before
            return
    try:
        _c, _l, applied, left = apply_pool(db, ls, prm, "stock", None, focus, results=results, complete_only=complete)
    except ValueError as exc:
        db.rollback()
        assert got.get("why") == str(exc) and _now(db, ls, ps) == before  # os dois recusam, pelo mesmo motivo
        return
    assert "why" not in got and got["applied"] == (applied, left)
    after = _state(db, ls)
    assert _clean(after) == got["state"]  # filial fictícia = Aplicar
    done = {s for s in ps if sku[s] in applied}
    assert not done & set("XYN") and not done & {s for s in ps if sku[s] in left}
    n1 = _check(db, bt, ls, ps, before, done)
    assert n1 - n0 == (sum(len(op["created"]) - len(op["removed"]) for op in ops) if not left else n1 - n0) and n1 >= n0
    # quem foi aplicado termina onde o passo a passo manda; sem ninguém de fora, a filial inteira
    assert _where(_clean(after), {sku[s] for s in done}) == _where(_clean(final), {sku[s] for s in done})
    if not left:
        assert _clean(after) == _clean(final)
        had, has = ({db.get(StorageLocation, ls[l]).address for l, _s in st} for st in (before[0], _now(db, ls, ps)[0]))
        assert {s.where for s in plan.steps if s.action == "Liberado"} == had - has
    db.expire_all()
    assert db.get(Product, ps["N"]) is not None


def test_the_sample_really_mixes_the_cases(db, mixed):
    """As sementes acima têm de passar por todos os casos: senão o teste combinado não prova nada."""
    from services.pool_service import pool_blocked, run_pool

    seen: set = set()
    for seed in SEEDS:
        br, bt, ls, ps, _r = mixed(seed)
        focus = {i for s, i in ps.items() if s not in "XY"}
        res, *_x = run_pool(db, ls, _prm(bt, seed), "stock", focus)
        plans = {p.sku[-1]: p for r in res for p in r.plans}
        good, left = pool_blocked(res)
        seen |= {"completo com incompletos"} if good and left else set()
        seen |= {"tudo completo"} if not left else set()
        seen |= {"refrigerado sai do salão"} if any(m.src_loc in ls[:6] for m in plans["F"].moves) else {"refrigerado fica"}
        seen |= {f"bin: {op['kind']}" for r in res for op in r.reshape or []}
        still = _prm(bt, seed)
        still.short_rearrange = False
        res0, *_x = run_pool(db, ls, still, "stock", focus)
        lack = lambda rs: sum(p.shortage for r in rs for p in r.plans)  # noqa: E731
        seen |= {"abrir espaço resolveu falta"} if lack(res) < lack(res0) else set()
        seen |= {"sai de endereço com item sem medidas"} if any(
            m.src_loc in r.reserved_locations for r in res for p in r.plans for m in p.moves) else set()
    assert {"completo com incompletos", "tudo completo", "refrigerado sai do salão", "refrigerado fica", "bin: move", "bin: add",
            "abrir espaço resolveu falta",
            "sai de endereço com item sem medidas"} <= seen, seen


def test_screens_agree_on_the_combined_case(client, db, mixed):
    """Pelas telas: otimiza com filtro de SKUs, abre a filial fictícia e aplica "só os completos", com a mesma rodada; os
    saldos ficam iguais, e o Desfazer devolve a filial ao que era."""
    from database import SessionLocal, use_engine
    from models import OptimizationApply
    from services import fictitious

    for seed in SEEDS:  # a primeira com completos e incompletos
        br, bt, ls, ps, _r = mixed(seed)
        q = {"branch_id": br.id, "run": "1", "bins_mode": "existing", "objective": "min_bins", "engine": "heuristic",
             "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "100", "growth": "0", "basis": "stock",
             "focus": "1", "types": [bt.id], "sku": ", ".join(f"{br.code}-{s}" for s in ps if s not in "XY"), "split": "1",
             **{f"short_{k}": "1" for k in ("split", "reuse", "add", "rearrange", "fill")}}
        page = client.get("/optimization/pool", params=q).text
        data = {**_form(page, "/optimization/pool/apply"), "scope": ["complete"]}
        before = _state(db, ls), _now(db, ls, ps)
        r = client.post("/optimization/fictitious/pool", data=data, follow_redirects=False)
        if r.status_code != 303:
            continue
        token = r.headers["location"].rsplit("/", 1)[1]
        with use_engine(fictitious._STORE[token].engine), SessionLocal() as mem:
            copy_ = _clean(_state(mem, ls))
        client.post(f"/optimization/fictitious/{token}/close")
        assert _state(db, ls) == before[0]
        r = client.post("/optimization/pool/apply", data=data, follow_redirects=False)
        msg = unquote_plus(r.headers["location"])
        assert "Lista de passos criada" in msg, msg
        assert _state(db, ls) == before[0]  # criar a lista de passos não muda nada
        finish(client, r)
        if "Ficaram de fora" in msg:
            break
    else:
        pytest.fail("nenhuma semente com completos e incompletos")
    db.expire_all()
    assert _clean(_state(db, ls)) == copy_ and _total(_now(db, ls, ps)[0]) == _total(before[1][0])
    log = db.query(OptimizationApply).filter_by(branch_id=br.id).one()
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert r.status_code == 303 and "level=danger" not in r.headers["location"], r.headers["location"]
    db.expire_all()
    assert _state(db, ls) == before[0]
