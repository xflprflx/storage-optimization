"""Cálculo do motor exato em segundo plano: avançar etapa, terminar agora, cancelar, um por vez, indicador e tolerância."""
import random
import threading
import time

import pytest

import services.or_engine as oe
from services import calc_jobs, solve_control
from services.pool_parts import SlotCost
from tests.test_exact_slotting import T, _case, _check, _run


# ---------------------------------------------------------------- o motor
def _hard():
    """Encher caixas com três critérios: acha solução logo e não prova nenhum ótimo em segundos."""
    from ortools.sat.python import cp_model

    r, n, b = random.Random(1), 100, 60
    m = cp_model.CpModel()
    w = [r.randint(20, 70) for _ in range(n)]
    x = {(i, j): m.NewBoolVar("") for i in range(n) for j in range(b)}
    u = [m.NewBoolVar("") for _ in range(b)]
    for i in range(n):
        m.AddExactlyOne(x[i, j] for j in range(b))
    for j in range(b):
        m.Add(sum(w[i] * x[i, j] for i in range(n)) <= 100 * u[j])
    cost = [sum(r.randint(1, 997) * v for v in x.values()) for _ in range(2)]
    return m, [("volume", cost[0]), ("width", cost[1]), ("bins", sum(u))], [*x.values(), *u]


def _lex(act, tol=0.0):
    """Roda as etapas com alguém apertando os botões: `act(ctl)` é chamado quando cada etapa já tem solução."""
    m, objectives, hv = _hard()
    ctl, lex, seen = solve_control.Control(), oe._Lex(m, None), set()
    over = threading.Event()

    def user():
        while not over.wait(0.02):
            st = ctl.status()
            if st["can_skip"] and st["cur"] not in seen and st["stages"][st["cur"]]["value"] is not None:
                seen.add(st["cur"])
                act(ctl, st)
    threading.Thread(target=user, daemon=True).start()
    try:
        with solve_control.use(ctl):
            ok = lex.run(objectives, hv, tol=tol)
    finally:
        over.set()
    return ok, lex, ctl


def test_skip_keeps_the_best_value_and_goes_on():
    def act(ctl, st):
        assert ctl.press("skip", st["seq"])
        assert not ctl.press("skip", st["seq"] - 1)  # clique atrasado: era da etapa anterior

    ok, lex, ctl = _lex(act)
    assert ok and ctl.interrupted and not lex.all_optimal
    assert [s["criterion"] for s in lex.stages] == ["volume", "width", "bins"]
    assert [s.get("skipped") for s in lex.stages[:2]] == ["skip", "skip"]
    assert all(s["state"] in ("skipped", "optimal") for s in ctl.status()["stages"])


def test_finish_stops_everything_with_the_plan_found():
    ok, lex, ctl = _lex(lambda ctl, st: ctl.press("finish"))
    assert ok and lex.values and len(lex.stages) == 1 and lex.stages[0]["skipped"] == "finish"
    assert [s["state"] for s in ctl.status()["stages"]] == ["skipped", "todo", "todo"]


def test_cancel_discards_the_run():
    with pytest.raises(solve_control.Cancelled):
        _lex(lambda ctl, st: ctl.press("cancel"))


def test_finish_by_parts_keeps_what_improved(monkeypatch):
    """Escopo grande sem limite de tempo: terminar agora fica com o plano melhorado até ali; avançar não existe."""
    monkeypatch.setattr(oe, "FULL_MODEL_MAX", 0)
    case, ctl = _case(60, 45), solve_control.Control()

    def user():
        while True:
            st = ctl.status()
            if st["mode"] == "parts" and st["stages"][0]["value"] is not None and st["stages"][0]["value"] < st["stages"][0]["heur"]:
                assert not st["can_skip"] and not ctl.press("skip")
                ctl.press("finish")
                return
            time.sleep(0.01)
    threading.Thread(target=user, daemon=True).start()
    with solve_control.use(ctl):
        res, prm = _run(case, "or", time_limit=None)
    _check(res, case[1], prm)
    assert res.solver["final"]["ease"] < res.solver["heuristic"]["ease"]
    assert res.solver["status"] == "feasible" and res.solver["stopped"] and res.solver["finished"]


def test_large_scope_without_limit_stops_when_nothing_improves(monkeypatch):
    monkeypatch.setattr(oe, "FULL_MODEL_MAX", 0)
    case = _case(14, 9)
    res, prm = _run(case, "or", time_limit=None)
    _check(res, case[1], prm)
    assert res.solver["status"] == "feasible" and "parou quando" in res.solver["status_help"]


def test_interrupted_result_is_not_cached():
    from services.pool_optimizer import PoolParams

    ctl, n = solve_control.Control(), []

    class Db:
        pass
    orig = oe._fingerprint
    oe._fingerprint = lambda db: ()
    try:
        with solve_control.use(ctl):
            ctl.finish = True
            for _i in range(2):
                oe.cached(Db(), "pool", [1], PoolParams(engine="or"), None, lambda: n.append(1))
            ctl.finish = False
            for _i in range(2):
                oe.cached(Db(), "pool", [1], PoolParams(engine="or"), None, lambda: n.append(1))
    finally:
        oe._fingerprint = orig
    assert len(n) == 3


# ---------------------------------------------------------------- a tolerância
@pytest.mark.parametrize("whole", [True, False], ids=["modelo completo", "por partes"])
def test_tolerance_trades_the_main_criterion_for_the_next(whole, monkeypatch):
    """Até 10% a mais de caminhada, e nada além disso, para mexer em menos unidades."""
    if not whole:
        monkeypatch.setattr(oe, "FULL_MODEL_MAX", 0)
    case = _case(12, 9) if whole else _case(40, 28)
    kw = {"objective": "min_walk", "priority": ["changes"], "time_limit": 6.0 if whole else 4.0}
    zero, _p = _run(case, "or", **kw)
    some, prm = _run(case, "or", **kw, tolerance=0.1)
    _check(some, case[1], prm)
    cost = SlotCost(case[2], [d.sku for d in case[1]])
    best, got = cost.metrics(zero)["ease"], cost.metrics(some)["ease"]
    assert got <= best * (1.1 if whole else 1.13) + 1e-3  # (por partes, o "melhor" de cada rodada varia um pouco)
    moved = lambda r: oe._pool_metrics(r, T)["changes"]  # noqa: E731
    assert moved(some) < moved(zero)


def test_heuristic_wins_only_beyond_the_tolerance():
    prio = ["bins", "volume"]
    h, e = {"short": 0, "bins": 100, "volume": 50}, {"short": 0, "bins": 101, "volume": 40}
    assert oe._better(h, e, prio) and not oe._better(h, e, prio, 0.01)
    assert oe._better(h, {**e, "bins": 103}, prio, 0.01)
    assert oe._better(h, {**e, "volume": 50}, prio, 0.01)  # dentro da tolerância, mas sem ganhar nada em troca
    assert oe._better(h, {**e, "short": 1}, prio, 0.2)  # falta de bin nunca entra na tolerância


def test_tolerance_field_is_validated(client, seeded):
    q = f"branch_id={seeded['b']}&objective=min_bins&bins_mode=existing&basis=stock&fill_limit=85&engine=or&run=1"
    for bad in ("30", "-1", "abc"):
        assert "Tolerância por etapa" in client.get(f"/optimization/pool?{q}&tol={bad}").text.split("optForm")[0]
    page = client.get(f"/optimization/pool?{q}&tol=1,5").text
    assert 'name="tol" id="tol" value="1,5"' in page and 'data-tour="opt-solver"' in page


# ---------------------------------------------------------------- as telas
@pytest.fixture
def gate(monkeypatch):
    """Segura os cálculos do Pool e do Por endereço até `gate.set()`; a tela não espera."""
    import routers.optimization as ro

    ev = threading.Event()
    for name in ("run_pool", "run"):
        real = getattr(ro, name)

        def slow(*a, real=real, **kw):
            while not ev.wait(0.01):
                solve_control.check()
            return real(*a, **kw)
        monkeypatch.setattr(ro, name, slow)
    monkeypatch.setattr(calc_jobs, "INLINE_WAIT", 0)
    yield ev
    for j in list(calc_jobs._JOBS.values()):
        j.control.press("cancel")
        ev.set()
        j.over.wait(20)


def _url(seeded, mode, **kw):
    q = {"branch_id": seeded["b"], "objective": "min_bins" if mode == "/pool" else "min_volume", "bins_mode": "existing",
         "basis": "stock", "fill_limit": "85", "engine": "or", "time_limit": "5", "run": "1", **kw}
    return f"/optimization{mode}?" + "&".join(f"{k}={v}" for k, v in q.items())


def _done(token):
    assert calc_jobs._JOBS[token].over.wait(30)


@pytest.mark.parametrize("mode", ["/pool", ""])
def test_leave_come_back_and_open_the_result(client, seeded, gate, mode):
    url = _url(seeded, mode)
    r = client.get(url, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/optimization/calc/")
    page = r.headers["location"]
    token = page.rsplit("/", 1)[1]
    assert 'id="finish"' in client.get(page).text
    home = client.get("/products").text  # outra tela: o indicador leva de volta ao andamento
    assert 'id="nkCalc"' in home and f'href="{page}"' in home and 'data-running="1"' in home
    assert client.get(url, follow_redirects=False).headers["location"] == page  # o mesmo pedido volta ao mesmo cálculo
    st = client.get(f"{page}/status.json").json()
    assert not st["done"] and st["mode"] == "prep"
    gate.set()
    _done(token)
    assert client.get("/optimization/calc/status.json").json() == {"token": token, "running": False, "error": False,
                                                                   "title": calc_jobs._JOBS[token].title}
    assert "Resultado pronto" in client.get("/products").text
    res = client.get(page, follow_redirects=False).headers["location"]
    assert f"job={token}" in res
    html = client.get(res).text
    assert 'data-tour="opt-solver"' in html and 'data-tour="opt-kpis"' in html
    assert 'id="nkCalc"' not in client.get("/products").text  # aberto: o aviso some
    assert calc_jobs._JOBS[token].seen and client.get(res + "&sort=sku").status_code == 200


def test_result_says_where_the_user_stopped(client, seeded, gate):
    page = client.get(_url(seeded, "/pool", tol="1"), follow_redirects=False).headers["location"]
    gate.set()
    job = calc_jobs._JOBS[page.rsplit("/", 1)[1]]
    _done(job.token)
    sv = job.value[1][1][0][0].solver
    sv.update(status="feasible", stopped=True, finished=True, tolerance=0.01, stages=[
        {"criterion": "bins", "value": 0, "best": 0, "bound": 0, "optimal": False, "skipped": "skip"},
        {"criterion": "changes", "value": 9, "best": 9, "bound": 0, "optimal": False, "skipped": "finish"}])
    sv["final"]["bins"] = 1
    card = client.get(page).text.split('data-tour="opt-solver"')[1].split('data-tour="opt-kpis"')[0]
    for text in ("você avançou · melhor encontrado", "você parou · melhor encontrado", "não calculado", "melhor valor: 0 (dentro da tolerância)",
                 "Parou antes da prova de ótimo: Bins, Mudanças / unidades movimentadas."):
        assert text in card


def test_one_calculation_at_a_time(client, seeded, gate):
    page = client.get(_url(seeded, "/pool"), follow_redirects=False).headers["location"]
    other = client.get(_url(seeded, "/pool", fill_limit="90"), follow_redirects=False).headers["location"]
    assert other.startswith(page + "?next=")
    assert 'id="swap"' in client.get(other).text and 'id="swap"' not in client.get(page).text
    assert 'id="swap"' not in client.get(page + "?next=https://example.com/optimization").text
    client.post(page + "/cancel")
    _done(page.rsplit("/", 1)[1])
    r = client.get(page, follow_redirects=False).headers["location"]
    assert "run=1" not in r and "fill_limit=85" in r  # volta aos parâmetros, sem calcular
    assert client.get("/optimization/calc/status.json").json() == {}
    assert client.get(_url(seeded, "/pool", fill_limit="90"), follow_redirects=False).headers["location"] != page


def test_other_users_do_not_see_it(client, seeded, gate):
    from services import auth, tenancy

    token = client.get(_url(seeded, "/pool"), follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    job = calc_jobs._JOBS[token]
    try:
        tenancy.set_company(job.owner[0])
        auth.set_current({"id": job.owner[1]})
        assert calc_jobs.get(token) is job and calc_jobs.badge()["token"] == token
        auth.set_current({"id": -1})
        assert calc_jobs.get(token) is None and calc_jobs.badge() is None
        tenancy.set_company(99)
        auth.set_current({"id": job.owner[1]})
        assert calc_jobs.get(token) is None  # o mesmo usuário em outra empresa
    finally:
        tenancy.set_company(1)
        auth.set_current(None)


def test_error_shows_on_the_result_page(client, seeded, gate):
    page = client.get(_url(seeded, "/pool", objective="min_walk"), follow_redirects=False)  # sem histórico ou com: não importa
    gate.set()
    token = page.headers["location"].rsplit("/", 1)[1]
    _done(token)
    calc_jobs._JOBS[token].error = "falta o histórico"
    assert "falta o histórico" in client.get(page.headers["location"]).text


def test_data_changed_during_the_calculation_voids_the_apply(client, seeded, gate, db):
    """O resultado abre, mas o Aplicar pede para otimizar de novo."""
    from models import StockItem
    from services import run_store

    page = client.get(_url(seeded, "/pool"), follow_redirects=False).headers["location"]
    time.sleep(0.3)  # a preparação já leu os dados
    item = db.query(StockItem).filter(StockItem.quantity > 0).first()
    item.quantity += 1
    db.commit()  # o cálculo não prende o banco: outra pessoa consegue gravar
    gate.set()
    _done(page.rsplit("/", 1)[1])
    assert 'data-tour="opt-kpis"' in client.get(page).text
    tok, e = next(iter(run_store._STORE.items()))
    stored, why = run_store.load(db, tok, e["kind"], e["ids"])
    assert stored is None and "mudaram" in why


def test_writes_go_through_while_the_solver_works(client, seeded, monkeypatch, db):
    """A preparação recalcula capacidades: isso é gravado antes de o motor começar, e não prende o banco até o fim."""
    from models import LevelCapacity, StockItem

    db.query(LevelCapacity).delete()
    db.commit()
    ev, at = threading.Event(), threading.Event()
    real = oe.solve_addresses

    def slow(*a, **kw):
        at.set()
        ev.wait(20)
        return real(*a, **kw)
    monkeypatch.setattr(oe, "solve_addresses", slow)
    monkeypatch.setattr(calc_jobs, "INLINE_WAIT", 0)
    page = client.get(_url(seeded, ""), follow_redirects=False).headers["location"]
    try:
        assert at.wait(20)
        t0 = time.monotonic()
        db.query(StockItem).filter(StockItem.quantity > 0).first().quantity += 1
        db.commit()
        assert time.monotonic() - t0 < 2
    finally:
        ev.set()
        _done(page.rsplit("/", 1)[1])
