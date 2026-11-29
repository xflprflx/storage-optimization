"""Cópia barata do uso dos níveis (LevelLedger.fork): lê do livro de origem, copia só o nível alterado e nunca altera a
origem — é o que o motor de pesquisa operacional usa para simular cada endereço (antes, deepcopy da filial inteira)."""
from services.bin_optimizer import LevelLedger, LevelSlot


def test_fork_reads_parent_and_never_changes_it():
    slots = {"L1": LevelSlot("L1", "A-01-1", {1: 4}), "L2": LevelSlot("L2", "A-01-2", {1: 4})}
    base = LevelLedger(slots, {"L1": {1: 2}})
    f = base.fork()
    assert f.slots is base.slots and f.free("L1") == 0.5 and f.free("L2") == 1.0
    f.commit({"L1": {1: 1}}, {"L2": {1: 4}})
    assert f.free("L1") == 0.75 and f.free("L2") == 0.0 and f.over("L2") is False
    assert base.usage == {"L1": {1: 2}} and base.free("L2") == 1.0  # a origem não muda
    g = f.fork()  # cópia da cópia
    g.commit({}, {"L1": {1: 4}})  # 1 + 4 = 5 bins para 4 de capacidade
    assert g.over("L1") and not f.over("L1") and base.usage == {"L1": {1: 2}}
    assert dict(g.usage.items()) == {"L1": {1: 5}, "L2": {1: 4}}
