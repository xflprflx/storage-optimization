"""Aparência 3D de bins e estruturas: biblioteca, código colado (gerado por IA), cadastro, prévia e o 3D."""
import json
from decimal import Decimal

import pytest

from services.appearance import (CUSTOM, LIBRARY_BINS, LIBRARY_STRUCTS, MAX_PARTS, SIMPLE, look_of, normalize, parse,
                                 prompt, suggest)

CODE = {"parts": [{"shape": "box", "x": 0, "y": 0, "z": 0, "w": 1, "h": 0.1, "d": 1, "color": "#8B5A2B"},
                  {"shape": "cylinder", "axis": "x", "x": 0.1, "y": 0.1, "z": 0.1, "w": 0.8, "h": 0.2, "d": 0.2,
                   "color": "#2f6db5", "tint": True, "repeat": {"count": 3, "dz": 0.25}},
                  {"shape": "box", "x": 0, "y": -0.04, "z": 0, "w": 1, "h": 0.04, "d": 0.05, "color": "#e8772e",
                   "each_level": True, "opacity": 0.5}]}


def test_parse_accepts_the_chat_answer_and_normalizes():
    obj, err, _notes = parse("Aqui está:\n```json\n" + json.dumps(CODE) + "\n```\nQualquer dúvida…")
    assert err == "" and obj["parts"][0]["color"] == "#8b5a2b" and len(obj["parts"]) == 3
    look, err = normalize(obj, structure=True)
    parts = look["parts"]
    assert len(parts) == 1 + 3 + 1  # o repeat vira 3 peças
    assert parts[0] == {"s": "b", "x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0, "h": 0.1, "d": 1.0, "c": "#8b5a2b"}
    assert [p["z"] for p in parts[1:4]] == [0.1, 0.35, 0.6] and all(p["a"] == "x" and p["t"] == 1 for p in parts[1:4])
    assert parts[4]["l"] == 1 and parts[4]["o"] == 0.5 and look["tint"]
    # em bin não existe "por nível": a peça vale uma vez
    assert not any(p.get("l") for p in normalize(obj, structure=False)[0]["parts"])
    deep = {"parts": [{**CODE["parts"][2], "y": -0.2}]}
    assert normalize(deep, structure=True)[0] and normalize(deep, structure=False)[0] is None


@pytest.mark.parametrize("text, part", [
    ("não é json", "JSON válido"),
    ('{"foo": 1}', "parts"),
    ('{"parts": [{"x": 2, "w": 0.5, "h": 1, "d": 1}]}', "x fora do intervalo"),
    ('{"parts": [{"x": "abc", "w": 0.5, "h": 1, "d": 1}]}', "x inválido"),
    ('{"parts": [{"x": 0, "y": 0, "z": 0, "color": "#ff0000"}]}', "sem tamanho"),
    ('{"parts": [{"w": 0.1, "repeat": {"count": 61}}]}', "repeat.count"),
    (json.dumps({"parts": [{"w": 0.01, "repeat": {"count": 31, "dx": 0.01}}] * 2}), str(MAX_PARTS)),
])
def test_invalid_codes_explain_why(text, part):
    obj, err, _notes = parse(text)
    assert obj is None and part in err


def test_parse_fixes_what_ai_chats_usually_get_wrong():
    """Comentários, vírgula sobrando, True do Python, forma e cor por nome, números em texto, medidas em cm, valores
    um pouco fora de 0–1 e a lista em outra chave: o código entra, com o aviso do que foi ajustado."""
    text = """Claro! Segue:
```json
{
  // base do palete
  "model": {"components": [
    {"shape": "cube", "x": 0, "y": 0, "z": 0, "w": 100, "h": 14, "d": 120, "color": "brown"},  /* madeira */
    {"type": "box", "x": 2, "y": 14, "z": 2, "w": 96, "h": 136, "d": 116, "color": "#36c", "tint": True,},
  ]},
}
```"""
    obj, err, notes = parse(text, (100, 150, 120), structure=False)
    assert err == "" and len(obj["parts"]) == 2
    p0, p1 = obj["parts"]
    assert p0["shape"] == "box" and p0["color"] == "#8b5a2b" and p0["h"] == pytest.approx(14 / 150)
    assert p1["color"] == "#3366cc" and p1["tint"] is True and p1["x"] == pytest.approx(0.02)
    assert any("cm" in n for n in notes) and any("cor" in n for n in notes)
    obj, err, notes = parse('[{"x": -0.1, "w": "1,2", "h": 0.5, "d": 1, "color": "vermelho"}]')
    assert err == "" and obj["parts"][0]["x"] == -0.05 and obj["parts"][0]["w"] == 1.1 and any("ajustado" in n for n in notes)
    # sem as medidas do item, cm não tem como virar fração: recusa explicando
    assert parse('{"parts": [{"w": 50, "h": 20, "d": 30}]}')[0] is None


def test_parse_reads_position_and_size_in_other_formats():
    """A IA nem sempre usa x/y/z/w/h/d: position + size (lista ou objeto), center, width/height/depth, radius e origem
    no meio do item. Sem isso, toda peça virava o item inteiro e a prévia ficava sempre igual."""
    code = {"parts": [
        {"shape": "box", "position": [0, 0, 0], "size": [1, 0.1, 1], "color": "#8b5a2b"},
        {"shape": "box", "position": {"x": 0.1, "y": 0.1, "z": 0.1}, "dimensions": {"width": 0.3, "height": 0.5, "depth": 0.3}},
        {"center": [0.5, 0.5, 0.5], "size": [0.2, 0.2, 0.2]},
        {"shape": "cylinder", "x": 0.2, "y": 0, "z": 0.2, "radius": 0.3, "height": 1}]}
    obj, err, _n = parse(json.dumps(code))
    box = [tuple(round(p[k], 2) for k in "xyzwhd") for p in obj["parts"]]
    assert err == "" and box == [(0, 0, 0, 1, 0.1, 1), (0.1, 0.1, 0.1, 0.3, 0.5, 0.3), (0.4, 0.4, 0.4, 0.2, 0.2, 0.2),
                                 (0.2, 0, 0.2, 0.6, 1, 0.6)]
    centered = {"parts": [{"x": -0.5, "y": 0, "z": -0.5, "w": 1, "h": 0.1, "d": 1}, {"x": -0.1, "y": 0.1, "z": -0.1, "w": 0.2, "h": 0.5, "d": 0.2}]}
    obj, err, notes = parse(json.dumps(centered))
    assert err == "" and obj["parts"][1]["x"] == pytest.approx(0.4) and any("origem" in n for n in notes)


def test_library_models_fit_any_size_and_suggestions():
    for key, (_lbl, fn) in LIBRARY_BINS.items():
        for dims in ((40, 30, 60), (100, 150, 120), (5, 5, 5)):
            look = look_of("bin", key, None, dims)
            assert look and look["model"] == key and len(look["parts"]) <= MAX_PARTS and look["tint"], key
    for key in LIBRARY_STRUCTS:
        for dims in ((100, 200, 60), (270, 500, 110), (30, 20, 40)):
            look = look_of("struct", key, None, dims)
            assert look and look["model"] == key, key
        assert any(p.get("l") for p in look_of("struct", key, None, (100, 200, 60))["parts"])  # algo em cada nível
    assert suggest("bin", "Palete PBR 1,0 × 1,2") == "pallet" and suggest("bin", "Caixa plástica") == "tote"
    assert suggest("bin", "Tambor 200 L") == "drum" and suggest("bin", "Sem pista") is None
    assert suggest("struct", "Porta-palete", "PP seletivo") == "rack"
    assert suggest("struct", "Estante", "Câmara fria de congelados") == "cold_room"  # o nome manda
    assert suggest("struct", "Palete no chão", "Blocado") is None  # palete no chão: desenho próprio do 3D
    # automático sem sugestão e "desenho simples": nenhuma peça (o 3D usa o desenho de sempre)
    assert look_of("bin", "", None, (40, 30, 60), "XPTO") is None
    assert look_of("bin", SIMPLE, None, (40, 30, 60), "Palete") is None
    assert look_of("bin", CUSTOM, CODE, (40, 30, 60))["parts"][0]["c"] == "#8b5a2b"
    assert "{w}" in prompt("bin") and "{levels}" in prompt("struct") and "{levels}" not in prompt("bin")


def test_structure_kind_form_saves_library_and_pasted_code(client, db):
    """A aparência das estruturas fica no TIPO de estrutura: vale para todas as estruturas do tipo."""
    from models import StructureKind, StructureType
    from services.appearance import struct_look
    from services.structure_kinds import kind_of

    r = client.post("/structure-kinds/new", data={"name": "Câmara fria AP", "look_model": "", "look_code": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    k = db.query(StructureKind).filter_by(name="Câmara fria AP").one()
    assert k.look_model == "" and k.appearance is None
    st = StructureType(code="AP-EST", name="Câmara 1", kind=k.name, kind_id=k.id, width=120, depth=60, height=200,
                       levels=3, level_height=60)
    db.add(st)
    db.commit()
    assert struct_look(st, kind_of(db, st))["model"] == "cold_room"  # automático pelo nome do tipo
    bad = client.post(f"/structure-kinds/{k.id}/edit", data={"name": k.name, "look_model": CUSTOM, "look_code": '{"parts": []}'})
    assert bad.status_code == 422 and "parts" in bad.text
    ok = client.post(f"/structure-kinds/{k.id}/edit", data={"name": k.name, "look_model": "", "look_code": json.dumps(CODE)},
                     follow_redirects=False)
    assert ok.status_code == 303
    db.expire_all()
    k = db.get(StructureKind, k.id)
    assert k.look_model == CUSTOM and k.appearance["parts"][1]["repeat"] == CODE["parts"][1]["repeat"]  # vale o código
    assert len(struct_look(st, k)["parts"]) == 5
    page = client.get(f"/structure-kinds/{k.id}/edit").text
    assert 'value="custom" selected' in page and "#8b5a2b" in page and "Copiar prompt" in page
    assert "Copiar prompt" not in client.get(f"/structures/{st.id}/edit").text  # saiu do cadastro de estrutura
    client.post(f"/structure-kinds/{k.id}/edit", data={"name": k.name, "look_model": "rack", "look_code": ""})
    db.expire_all()
    assert db.get(StructureKind, k.id).look_model == "rack" and db.get(StructureKind, k.id).appearance is None
    db.delete(db.get(StructureType, st.id))
    db.commit()


def test_bin_form_and_preview(client, db):
    from models import BinType

    r = client.post("/bin-types/new", data={"code": "AP-PAL", "name": "Palete com carga", "height": "150", "width": "100",
                                            "length": "120", "look_model": "simple"}, follow_redirects=False)
    assert r.status_code == 303
    assert db.query(BinType).filter_by(code="AP-PAL").one().look_model == "simple"
    pv = client.post("/appearance/preview", json={"kind": "bin", "model": "", "w": 100, "h": 150, "d": 120,
                                                  "name": "Palete PBR"}).json()
    assert pv["auto"] == "pallet" and pv["look"]["model"] == "pallet" and not pv["error"]
    pv = client.post("/appearance/preview", json={"kind": "struct", "model": "custom", "code": "x", "w": 1, "h": 1, "d": 1}).json()
    assert pv["look"] is None and pv["error"]
    pv = client.post("/appearance/preview", json={"kind": "bin", "model": "custom", "w": 100, "h": 150, "d": 120,
                                                  "code": '{"parts": [{"w": 100, "h": 15, "d": 120, "color": "wood"}]}'}).json()
    assert pv["look"] and not pv["error"] and pv["notes"]
    pv = client.post("/appearance/preview", json={"kind": "struct", "model": "simple", "w": 100, "h": 200, "d": 60}).json()
    assert pv["look"] is None and not pv["error"]


def test_3d_payload_carries_the_appearance(client, seeded):
    d = client.get(f"/layout/plan/plan3d.json?branch_id={seeded['b']}&warehouse_id={seeded['w']}").json()
    st = next(s for s in d["structs"] if s["code"] == "H-EST")
    assert st["look"]["model"] == "shelving"  # tipo "Estante": estante de aço
    assert all("look" in t for t in d["types"]) and all("ff" in m for m in d["modules"])
    html = client.get(f"/layout/plan/3d?branch_id={seeded['b']}&warehouse_id={seeded['w']}").text
    assert 'id="nkLook"' in html and "/static/look3d.js?v=" in html  # versão na URL: depois do deploy o navegador não usa o módulo antigo


def test_pasted_code_previews_even_before_the_measurements(client):
    """Código real de um chat de IA (17 peças, estrutura com longarina por nível) colado com o formulário ainda sem
    medidas: a prévia usa medidas de exemplo em vez de cair no desenho padrão (antes, a forma nunca mudava)."""
    from pathlib import Path

    code = (Path(__file__).parent / "data" / "look_carrinho.json").read_text(encoding="utf-8")
    obj, err, notes = parse(code, (0, 0, 0), structure=True)
    assert err == "" and len(obj["parts"]) == 17 and not notes
    look = look_of("struct", CUSTOM, obj, (0, 0, 0))
    assert look and len(look["parts"]) == 17 and look["parts"][0].get("l") == 1
    assert look_of("bin", "pallet", None, (None, None, None))["model"] == "pallet"  # biblioteca: idem
    pv = client.post("/appearance/preview", json={"kind": "struct", "model": "", "code": code, "w": "", "h": "", "d": ""}).json()
    assert pv["look"] and len(pv["look"]["parts"]) == 17 and not pv["error"] and pv["model"] == CUSTOM


def test_piece_colors_from_the_ai_and_the_register(client, db):
    """Cada peça da composição tem cor (cadastro); a IA marca cada parte do desenho com a peça ("piece") e a cor real;
    no 3D a estrutura usa essas cores (sem tingir pela vista)."""
    from models import StructureKind, StructurePiece, StructureType
    from services.appearance import piece_colors, struct_look
    from services.structure_kinds import kind_of

    client.post("/structure-pieces/new", data={"code": "CL-MONT", "name": "Montante CL"})
    client.post("/structure-pieces/new", data={"code": "CL-LONG", "name": "Longarina CL"})
    mont, long_ = (db.query(StructurePiece).filter_by(code=c).one() for c in ("CL-MONT", "CL-LONG"))
    # prompt de estrutura: pede o código e a cor de cada peça, não o "tint"
    p = prompt("struct")
    assert "{pieces}" in p and '"piece"' in p and "Marque pelo menos uma" not in p and "Marque pelo menos uma" in prompt("bin")
    # cor inválida na composição: recusada
    bad = client.post("/structure-kinds/new", data={"name": "PP CL", "cp_piece": [str(mont.id)], "cp_qty": ["2"],
                                                    "cp_per": ["module"], "cp_color": ["azul"]})
    assert bad.status_code == 422 and "#rrggbb" in bad.text
    r = client.post("/structure-kinds/new", data={"name": "PP CL", "look_model": "rack",
                                                  "cp_piece": [str(mont.id), str(long_.id)], "cp_qty": ["2", "2"],
                                                  "cp_per": ["module", "level"], "cp_color": ["#FFCC00", ""]},
                    follow_redirects=False)
    assert r.status_code == 303
    k = db.query(StructureKind).filter_by(name="PP CL").one()
    assert [(p_.piece.code, p_.color) for p_ in k.pieces] == [("CL-MONT", "#ffcc00"), ("CL-LONG", None)]
    st = StructureType(code="CL-PP", name="PP CL", kind=k.name, kind_id=k.id, width=270, depth=110, height=500,
                       levels=4, level_height=110)
    db.add(st)
    db.commit()
    look = struct_look(st, kind_of(db, st))
    assert look["solid"] and not any(p_.get("t") for p_ in look["parts"])
    frame = {p_["c"] for p_ in look["parts"] if p_.get("pc") == "@FRAME"}
    level = {p_["c"] for p_ in look["parts"] if p_.get("pc") == "@LEVEL"}
    assert frame == {"#ffcc00"} and level == {"#e8772e"}  # longarina sem cor: a do modelo
    # código da IA com a peça e a cor de cada parte: a cor é identificada; a da composição manda no desenho
    code = {"parts": [{"x": 0, "y": 0, "z": 0, "w": 0.05, "h": 1, "d": 1, "color": "#1E4D8C", "piece": "cl-mont"},
                      {"x": 0, "y": -0.04, "z": 0, "w": 1, "h": 0.04, "d": 0.05, "color": "#F07F1A", "piece": "CL-LONG",
                       "each_level": True},
                      {"x": 0.4, "y": 0, "z": 0, "w": 0.2, "h": 0.2, "d": 0.01, "color": "#ffffff"}]}
    assert piece_colors(code) == {"CL-MONT": "#1e4d8c", "CL-LONG": "#f07f1a"}
    pv = client.post("/appearance/preview", json={"kind": "struct", "model": "custom", "code": json.dumps(code),
                                                  "w": 270, "h": 500, "d": 110,
                                                  "pieces": [{"code": "CL-MONT", "per": "module", "color": "#ffcc00"},
                                                             {"code": "CL-LONG", "per": "level", "color": ""}]}).json()
    assert pv["piece_colors"] == {"CL-MONT": "#1e4d8c", "CL-LONG": "#f07f1a"}
    cols = [p_["c"] for p_ in pv["look"]["parts"]]
    assert cols == ["#ffcc00", "#f07f1a", "#ffffff"] and pv["look"]["solid"]
    page = client.get(f"/structure-kinds/{k.id}/edit").text
    assert 'name="cp_color" value="#ffcc00"' in page and 'data-code="CL-MONT"' in page
    db.delete(db.get(StructureType, st.id))
    db.commit()


def test_bins_start_in_the_usable_area_of_the_structure():
    from services.appearance import fit_bins, look_of, usable_insets

    rack = look_of("struct", "rack", None, (100, 200, 60))
    left, right, floor = usable_insets(rack, 100, 200)
    assert left == pytest.approx(6) and right == pytest.approx(6) and floor == pytest.approx(0)
    assert usable_insets(None, 100, 200) == (4.0, 4.0, 2.5)  # desenho simples: montante de 4 cm e bandeja de 2,5 cm
    cold = look_of("struct", "cold_room", None, (100, 200, 60))
    assert usable_insets(cold, 100, 200)[:2] == pytest.approx((6, 6))  # a porta e a cortina não contam como montante

    def bin_(x, y, z, w, mi=0):  # [x, y, z, w, d, h, tipo, ocupação, módulo]
        return [x, y, z, w, 40, 30, 0, None, mi]

    # a frente cadastrada é o espaço livre entre as colunas: lateral livre por fora (as bins usam a frente inteira);
    # lateral compartilhada centrada na divisa (meia coluna para dentro de cada módulo)
    data = {"structs": [{"id": 1, "look": rack, "h": 200}, {"id": 2, "look": None, "h": 200, "floor": True}],
            "modules": [{"x": 100, "y": 0, "w": 100, "d": 60, "h": 200, "s": 1, "fx": True, "ff": False},
                        {"x": 0, "y": 500, "w": 60, "d": 100, "h": 200, "s": 1, "fx": False, "ff": True,
                         "shared": ["lo"]},
                        {"x": 300, "y": 0, "w": 100, "d": 60, "h": 200, "s": 1, "fx": True, "ff": False,
                         "shared": ["lo", "hi"]},
                        {"x": 500, "y": 0, "w": 100, "d": 60, "h": 200, "s": 2, "fx": True, "ff": False}],
            "bins": [bin_(100, 0, 2, 30), bin_(130, 0, 2, 30), bin_(100, 0, 52, 30),  # 2 cm acima da base do nível
                     bin_(0, 500, 2, 30, 1),  # frente ao longo de Y, começo compartilhado
                     bin_(300, 0, 2, 40, 2), bin_(340, 0, 2, 40, 2), bin_(380, 0, 2, 40, 2),  # fila maior que a frente
                     bin_(500, 0, 14, 30, 3)],  # palete no chão: fica como está
            "loads": [[101, 1, 32, 10, 10, 10, 0, 0], [1, 501, 32, 10, 10, 10, 3, 0]]}
    fit_bins(data)
    b = data["bins"]
    assert [b[0][0], b[1][0], b[2][0]] == [100, 130, 100] and [b[0][2], b[2][2]] == [0, 50]  # em cima da longarina
    assert b[3][1] == 500 and b[3][0] == 0  # lado compartilhado: a coluna fica no vão entre os módulos
    assert [b[4][0], b[5][0], b[6][0]] == [290, 330, 370]  # não cabe na frente: centrada no módulo
    assert b[7][:3] == [500, 0, 14]
    assert data["loads"][0][:3] == [101, 1, 30] and data["loads"][1][:3] == [1, 501, 30]  # as caixas andam junto


def test_levels_follow_the_registered_clearance_and_beam(db):
    """A planta e o 3D põem cada nível como na estrutura real: o 1º na altura cadastrada e cada um em cima do de baixo
    (vão útil + espessura do nível, do tipo). Nada é repartido: o que sobra da altura fica acima do último nível."""
    from decimal import Decimal

    from models import StructureKind, StructureType
    from services.branch_layout import level_stack
    from services.site_planner import StructureSpec, level_bases, level_top
    from services.structure_kinds import beam_of

    def st_(levels, vao):
        return StructureType(code=f"E{levels}", name="E", kind="Mini Porta Palete", width=Decimal(100),
                             depth=Decimal(50), height=Decimal(220), levels=levels, level_height=Decimal(vao),
                             first_level_cm=Decimal(6), level_heights=None)

    # medidas reais: 9 níveis de 21,5 e 14 de 9,5 com prateleira de 2,5 cm — terminam juntas porque as medidas fecham
    for levels, vao in ((9, 21.5), (14, 9.5)):
        stk = level_stack(st_(levels, vao), [str(i) for i in range(1, levels + 1)], {}, beam=2.5)
        top = stk["levels"][-1]
        assert stk["levels"][0]["z"] == 6 and all(x["h"] == vao for x in stk["levels"])
        assert top["z"] + top["h"] == pytest.approx(level_top(6, [vao] * levels, 2.5))
        spec = StructureSpec(1, "E", "E", 100, 50, 220, levels, vao, base=6, beam=2.5)
        assert [round(spec.z(n), 3) for n in range(1, levels + 1)] == [round(x["z"], 3) for x in stk["levels"]]
    assert level_bases(6, [21.5] * 3, 2.5) == [6, 30, 54]
    assert level_top(6, [21.5] * 9, 2.5) == pytest.approx(219.5)  # 6 + 193,5 + 8 × 2,5: sobra 0,5 cm no topo
    st = st_(9, 21.5)
    z = lambda stack: [round(x["z"], 2) for x in stack["levels"]]  # noqa: E731
    assert z(level_stack(st, [str(i) for i in range(1, 10)], {}))[:3] == [6, 27.5, 49]  # sem espessura: encostados
    # endereços com um nível a mais que a estrutura: ele fica com o vão útil, em cima do último
    lv = level_stack(st_(14, 9.5), [str(i) for i in range(1, 16)], {}, beam=2.5)["levels"]
    assert len(lv) == 15 and all(x["h"] == 9.5 for x in lv) and lv[-1]["z"] == pytest.approx(6 + 14 * 12)
    st.level_heights = [30, 20]  # vão por nível; os outros ficam com o vão útil
    lv = level_stack(st, [str(i) for i in range(1, 10)], {}, beam=2.5)["levels"]
    assert [x["h"] for x in lv[:3]] == [30, 20, 21.5] and [x["z"] for x in lv[:3]] == [6, 38.5, 61]
    # a espessura vem do tipo de estrutura
    k = StructureKind(name="Mini Porta Palete", floor=False, notes="", beam_cm=Decimal("2.5"))
    db.add(k)
    db.flush()
    assert beam_of(db, st, k) == 2.5 and beam_of(db, None) == 0.0


def test_niche_dividers_are_not_sides_and_fixed_models_are_flagged():
    """Nicho: as divisórias do miolo perto da borda não são lateral (só as encostadas na borda ou altas); um modelo de
    estrutura sem nenhuma peça "por nível" é avisado (não acompanha os níveis cadastrados)."""
    import json

    from services.appearance import normalize, parse, side_band

    fixed = {"parts": [{"shape": "box", "x": 0, "y": 0.6, "z": 0, "w": 1, "h": 0.015, "d": 1, "color": "#d8dadc"},
                       {"shape": "box", "x": 0, "y": 0.615, "z": 0, "w": 0.01, "h": 0.37, "d": 1, "color": "#d8dadc",
                        "repeat": {"count": 10, "dx": 0.11, "dy": 0, "dz": 0}}]}
    look, _e = normalize(fixed, structure=True)
    left, right = side_band(look)
    assert round(left, 3) == 0.01 and round(right, 3) == 0.01  # antes: 0,12 (dois nichos espremidos na coluna)
    obj, err, notes = parse(json.dumps(fixed), (41.4, 227, 32.5), True)
    assert not err and any("each_level" in n for n in notes)
    per_level = {"parts": [dict(p, each_level=True, y=0) for p in fixed["parts"]]}
    _o, err, notes = parse(json.dumps(per_level), (41.4, 227, 32.5), True)
    assert not err and not any("each_level" in n for n in notes)
    # montante alto encostado na borda e porta alta perto da borda (câmara fria) continuam lateral
    tall = {"parts": [{"shape": "box", "x": 0.88, "y": 0, "z": 0, "w": 0.05, "h": 0.97, "d": 0.01, "color": "#a8d8f0"},
                      {"shape": "box", "x": 0, "y": 0, "z": 0, "w": 0.06, "h": 1, "d": 1, "color": "#eef2f4"}]}
    left, right = side_band(normalize(tall, structure=True)[0])
    assert round(left, 2) == 0.06 and round(right, 2) == 0.12


def test_base_top_finds_the_feet_and_compressor_and_the_form_warns():
    """Base do desenho (pés, compressor): o topo vai no look ("f") para o 3D levá-lo ao 1º nível cadastrado; porta-
    palete, estante e peças por nível não contam; o formulário do modelo recebe a base de cada tipo."""
    from services.appearance import base_top, kind_base

    fridge = {"parts": [
        {"shape": "cylinder", "axis": "y", "x": 0.05, "y": 0, "z": 0.05, "w": 0.05, "h": 0.035, "d": 0.05, "color": "#2b2f33"},
        {"shape": "box", "x": 0, "y": 0.035, "z": 0, "w": 1, "h": 0.185, "d": 1, "color": "#eef1f2"},
        {"shape": "box", "x": 0.12, "y": 0.07, "z": -0.003, "w": 0.28, "h": 0.006, "d": 0.005, "color": "#9aa3a8"},
        {"shape": "box", "x": 0, "y": 0.22, "z": 0, "w": 0.04, "h": 0.65, "d": 1, "color": "#eef1f2"},
        {"shape": "box", "x": 0, "y": 0.87, "z": 0, "w": 1, "h": 0.13, "d": 1, "color": "#eef1f2"},
        {"shape": "box", "x": 0.05, "y": -0.012, "z": 0.07, "w": 0.9, "h": 0.012, "d": 0.86, "color": "#9aa3a8",
         "each_level": True}]}
    look, err = normalize(fridge, structure=True)
    assert not err and look["f"] == 0.22
    unit = {"parts": [{"shape": "box", "x": 0, "y": 0.03, "z": 0.01, "w": 1, "h": 0.15, "d": 0.99, "color": "#b9bcbf",
                       "each_unit": True},
                      {"shape": "box", "x": 0.03, "y": 0, "z": 0.1, "w": 0.94, "h": 0.01, "d": 0.8, "color": "#444444",
                       "each_level": True}]}
    assert normalize(unit, structure=True)[0]["f"] == 0.18
    assert "f" not in normalize(fridge, structure=False)[0]  # bin: sem níveis
    for key in LIBRARY_STRUCTS:
        assert "f" not in look_of("struct", key, None, (100, 200, 60))
    assert base_top([{"x": 0, "y": 0, "w": 1, "h": 0.9}]) == 0.0  # parede inteira não é base
    assert base_top([{"x": 0, "y": 0, "w": 1, "h": 0.2, "l": 1}]) == 0.0

    class K:
        look_model, appearance, name = CUSTOM, fridge, "Refrigerador"
    assert kind_base(K) == 0.22 and kind_base(None) == 0.0


def test_niche_dividers_and_back_are_not_a_floor_for_the_bins():
    """Nicho com divisórias e fundo "por nível" começando na base: só a prateleira (plana) é piso; o conteúdo direto
    na estrutura fica apoiado no nível, não 18 cm acima."""
    from services.appearance import usable_insets

    look = {"parts": [
        {"x": 0, "y": -0.0088, "w": 1, "h": 0.0088, "d": 1, "l": 1},  # prateleira abaixo da base
        {"x": 0, "y": 0.1211, "w": 1, "h": 0.0088, "d": 1, "l": 1},  # prateleira do topo (nível de cima)
        {"x": 0, "y": 0, "w": 0.01, "h": 0.1211, "d": 1, "l": 1},  # divisória
        {"x": 0, "y": 0, "z": 0.97, "w": 1, "h": 0.1211, "d": 0.03, "l": 1}]}  # fundo
    assert usable_insets(look, 399.7, 227, 32.5)[2] == pytest.approx(0)
    tray = {"parts": [{"x": 0, "y": 0, "w": 1, "h": 0.01, "d": 1, "l": 1}]}  # bandeja apoiada na base: é piso
    assert usable_insets(tray, 100, 200, 60)[2] == pytest.approx(2)


def test_direct_content_sits_on_the_level_of_a_niche(client, db):
    from models import Branch, ShelfLevel, StorageLocation, StructureKind, StructureType, Product, StockItem
    from services.appearance import enrich, parse
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    code = {"parts": [
        {"shape": "box", "x": 0, "y": -0.0088, "z": 0, "w": 1, "h": 0.0088, "d": 1, "color": "#d8dadc", "each_level": True},
        {"shape": "box", "x": 0, "y": 0.1211, "z": 0, "w": 1, "h": 0.0088, "d": 1, "color": "#d8dadc", "each_level": True},
        {"shape": "box", "x": 0, "y": 0, "z": 0, "w": 0.01, "h": 0.1211, "d": 1, "color": "#d8dadc", "each_level": True,
         "repeat": {"count": 10, "dx": 0.11, "dy": 0, "dz": 0}},
        {"shape": "box", "x": 0, "y": 0, "z": 0.97, "w": 1, "h": 0.1211, "d": 0.03, "color": "#c9cbce", "each_level": True}]}
    br = Branch(code="NIA", name="NIA")
    db.add(br)
    k = StructureKind(name="Nicho Aéreo R", floor=False, notes="", beam_cm=Decimal(2), column_cm=Decimal(2),
                      look_model="custom", appearance=code)
    db.add(k)
    st = StructureType(code="NIA-R", name="N", kind=k.name, kind_id=k.id, width=Decimal("399.7"), depth=Decimal("32.5"),
                       height=Decimal(227), levels=2, level_height=Decimal("27.5"), first_level_cm=Decimal(165),
                       level_heights=[27.5, 27.5])
    db.add(st)
    p = Product(sku="NIA-P", name="x", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add(p)
    db.flush()
    locs = []
    for lv in ("1", "2"):
        l = StorageLocation(branch_id=br.id, warehouse_id=None, aisle="A", bay="01", level=lv, position="1",
                            compartment="", address=f"A-01-{lv}-1")
        db.add(l); locs.append(l)
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id):
        sl.direct = True
    for l in locs:
        db.add(StockItem(product_id=p.id, location_id=l.id, quantity=Decimal(20)))
    db.commit()
    bays = scope_bays(db, br.id, None)
    g = build(clean(auto_layout(bays)), bays, with_net=True)
    d = enrich(db, layout_3d(db, g, br.id, None))
    zs = sorted(b[2] for b in d["bins"] if b[9] in ("A-01-1-1", "A-01-2-1"))
    assert zs == pytest.approx([165, 194.5])
