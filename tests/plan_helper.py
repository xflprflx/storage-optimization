"""O Aplicar cria uma execução passo a passo: estes ajudantes fazem todos os passos dela, como "Apontar todos como feitos"."""
import re


def finish(client, r):
    """Conclui a execução para onde a resposta `r` do Aplicar redirecionou. Retorna o nº dela."""
    m = re.search(r"/optimization/executions/(\d+)", r.headers["location"])
    assert m, r.headers["location"]
    for _i in range(500):
        j = client.post(f"/optimization/executions/{m.group(1)}/batch", json={"key": "teste"}).json()
        assert not j.get("why") and not j.get("error"), j
        if j["state"]["status"] != "open":
            assert j["state"]["status"] == "done"
            return int(m.group(1))
    raise AssertionError("a execução não terminou")


def finish_db(db, ex):
    """O mesmo, direto no serviço."""
    from services import plan_exec

    while ex.status == "open":
        made, why = plan_exec.run_batch(db, plan_exec.lock(db, ex.id))
        assert made and not why, why
        db.refresh(ex)
    assert ex.status == "done"
