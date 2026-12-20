"""Catálogo de projetos de exemplo da filial nova (planilhas prontas para importar).

Cada exemplo tem os dados do imóvel, zonas, obstáculos, estruturas, bins e um gerador de SKUs. Os mesmos dados
servem para gerar a planilha (`write_workbook`, usado por scripts/generate_site_seed.py) e para desenhar a prévia
da planta na tela de escolha (`preview_svg`), antes de criar o projeto.

As estruturas e bins usam os mesmos códigos e medidas em todos os exemplos (ao importar, um exemplo não altera o
que outro cadastrou); muda só o modo de cada estrutura no projeto.
"""
from __future__ import annotations

import random
from functools import lru_cache
from pathlib import Path
from typing import Optional
from services.i18n import N_

BASE_DIR = Path(__file__).resolve().parent.parent
EXAMPLES_DIR = BASE_DIR / "samples" / "exemplos"

# código, nome, tipo, frente, profundidade, altura, níveis, vão, carga/nível, custo
STRUCTURES = {
    "EST-100-40": ("Estante leve 100 × 40, 6 níveis", "Estante", 100, 40, 210, 6, 33, 100, 420),
    "EST-100-60": ("Estante média 100 × 60, 5 níveis", "Estante", 100, 60, 210, 5, 40, 150, 560),
    "EST-120-60": ("Estante reforçada 120 × 60, 4 níveis", "Estante", 120, 60, 240, 4, 58, 250, 790),
    "PP-270-110": ("Porta-palete 270 × 110, 3 níveis", "Porta-palete", 270, 110, 600, 3, 160, 2000, 2400),
    "CAM-120-70": ("Câmara refrigerada 120 × 70, 5 prateleiras", "Câmara refrigerada", 120, 70, 200, 5, 32, 80, 6800),
    # usadas só no exemplo completo (códigos próprios: não mudam as estruturas dos outros exemplos)
    "EST-VAR-100-50": ("Estante 100 × 50 com vãos variáveis, 5 níveis", "Estante", 100, 50, 220, 5, 35, 120, 610),
    "FRZ-70-80": ("Freezer vertical (módulo de 70 cm; equipamento de 3 portas)", "Freezer", 70, 80, 200, 5, 32, 60, 5200),
    "ARM-90-45": ("Armário de segurança 90 × 45, 5 prateleiras", "Armário de segurança", 90, 45, 200, 5, 34, 80, 1900),
}
# do tipo de estrutura (colunas opcionais): condição de armazenagem, porta, folhas, abertura (°), tempo da porta (s)
KIND_EXTRA = {"CAM-120-70": ("Refrigerado", "De giro", 2, 90, 6), "FRZ-70-80": ("Congelado", "De correr", 1, None, 4),
              "ARM-90-45": ("Controlado (seguro)", "De giro", 1, 180, 3)}
# da estrutura (colunas opcionais): altura do 1º nível (cm) e vãos de cada nível (cm, de baixo para cima)
LEVELS_EXTRA = {"EST-VAR-100-50": (15, "50; 40; 35; 30; 25")}
UNIT_MODULES = {"FRZ-70-80": 3}  # módulos por equipamento (o freezer de 3 portas é uma estrutura só)
# módulos vizinhos compartilham a lateral (colunas / quadro de montantes), pelo tipo; a câmara tem paredes próprias
SHARED_SIDES = {"Estante": "sim", "Porta-palete": "sim", "Câmara refrigerada": "não", "Freezer": "não",
                "Armário de segurança": "não"}
# zona de ouro (cm do piso) das estantes: entre a cintura e o ombro
GOLDEN = {"EST-100-40": (75, 150), "EST-100-60": (75, 150), "EST-120-60": (75, 150),
          "EST-VAR-100-50": (75, 150), "FRZ-70-80": (60, 160), "ARM-90-45": (60, 160),
          "PP-270-110": (0, 160)}  # porta-palete: a separação boa é no nível do chão
# código, nome, altura, largura, comprimento (cm, internas), peso máx. (kg), volume (L, vazio = calculado), custo (R$)
BINS = {
    "BIN-3": ("Caixa bin nº 3", 12, 14, 25, 5, None, 6.90),
    "BIN-5": ("Caixa bin nº 5", 17, 19, 33, 10, None, 12.50),
    "BIN-7": ("Caixa bin nº 7", 18, 30, 38, 15, None, 24.90),
    "BIN-8": ("Caixa bin nº 8", 21, 40, 55, 25, None, 46.00),
    "CX-50": ("Caixa organizadora 50 L", 32, 38, 52, 30, 50, 58.00),
    "PALETE": ("Palete PBR 120 × 100 (aberto em cima, carga até 150 cm)", 15, 120, 100, 1000, None, 85.00),
    "MEIO-PAL": ("Meio palete 60 × 80 (aberto em cima, carga até 150 cm)", 15, 60, 80, 500, None, 50.00),
    "BIN-CX": ("Bandeja de caixas 60 × 80", 30, 60, 80, 40, None, 35.00),
}
# bins abertas em cima: máximo acima da borda (cm) — o palete de 15 cm leva a carga até 150 cm
OPEN_BINS = {"PALETE": 135, "MEIO-PAL": 135}
# unitização: o que cada bin guarda (vazio = unidades soltas)
STORE_AS = {"BIN-8": "ambos", "CX-50": "ambos", "PALETE": "palete", "MEIO-PAL": "palete", "BIN-CX": "caixas"}
# modelos de embalagem (caixas-padrão): código, nome, altura, largura, comprimento (cm), tara (kg)
PACKAGING = [("CX-P", "Caixa de papelão pequena 15 × 20 × 30", 15, 20, 30, 0.25),
             ("CX-M", "Caixa de papelão média 25 × 30 × 40", 25, 30, 40, 0.45),
             ("CX-G", "Caixa de papelão grande 40 × 40 × 60", 40, 40, 60, 0.9)]
CASE_QTYS = (6, 10, 12, 20, 24, 50, 100)
PACK_COLS = ["Unidades por caixa", "Modelo de embalagem", "Altura da caixa (cm)", "Largura da caixa (cm)",
             "Comprimento da caixa (cm)", "Peso da caixa cheia (kg)", "Palete (tipo de bin)", "Caixas por camada (lastro)",
             "Camadas", "Guardar em (automático/unidades/caixa)"]


EXTRA_COLS = ["Guardar em (automático/unidades/caixa)", "Unitização do SKU (conforme a filial/nunca)",
              "Embalagens diferentes por bin (sim/não)"]
SKU_PACK_HEAD = ["SKU", "Modelo de embalagem", "Feita de (modelo; vazio = unidades)", "Quantidade", "Peso cheia (kg)",
                 "Habilitada", "Ordem", "Palete (tipo de bin)", "Caixas por camada", "Camadas"]

# --------------------------------------------------------------------------- #
# Exemplo de unitização: um SKU para cada situação (embalagens em hierarquia, habilitadas ou não, várias
# paletizações, palete sem paletização, SKU que nunca usa embalagem, "guardar em"…)
# --------------------------------------------------------------------------- #
# SKU, produto, material, alt, larg, comp (cm), peso (kg), saldo, min, max
UNIT_SKUS = [
    ("UN0001", "Parafuso sextavado M8 (display → caixa → master; só o master habilitado: palete baixo e alto)", "Fixação", 5, 4.5, 4.5, 0.2, 4600, 1200, 4600),
    ("UN0002", "Lâmpada LED 9 W (sempre na caixa: bandeja de caixas)", "Elétrico", 12, 6, 6, 0.08, 480, 120, 480),
    ("UN0003", "Tinta 18 L (lata: paletização cadastrada no palete inteiro e no meio palete)", "Químico", 36, 32, 32, 23, 180, 60, 180),
    ("UN0004", "Argamassa 20 kg (saco: sem paletização no meio palete — calculada e avisada)", "Construção", 11, 35, 45, 20, 360, 120, 360),
    ("UN0005", "Fita isolante (tem caixa, mas o SKU nunca usa embalagem)", "Elétrico", 2.5, 9.5, 9.5, 0.05, 300, 80, 300),
    ("UN0006", "Luva de proteção (sempre na caixa)", "EPI", 3, 13, 26, 0.1, 240, 60, 240),
    ("UN0007", "Joelho PVC 25 mm (sempre em unidades soltas)", "Hidráulico", 5, 5, 7, 0.05, 400, 100, 400),
    ("UN0008", "Disjuntor 20 A (sem embalagem cadastrada)", "Elétrico", 8.5, 2, 7, 0.12, 120, 40, 120),
    ("UN0009", "Cabo flexível 2,5 mm² — rolo (caixa não habilitada)", "Elétrico", 10, 22, 22, 3.5, 60, 20, 60),
    ("UN0010", "Silicone (display e caixa sem quantidade: calculadas pelas medidas)", "Químico", 5.5, 5.5, 24, 0.33, 288, 72, 288),
    ("UN0011", "Cimento 50 kg (lastro informado maior que a base: aviso)", "Construção", 12, 40, 61, 50, 200, 80, 200),
    ("UN0012", "Rejunte 5 kg (caixa de 4 sacos na bin \"unidades ou caixas\"; master no palete)", "Construção", 10, 15, 20, 5, 240, 80, 240),
]
UNIT_EXTRA = {"UN0001": ("caixa", "conforme a filial", "sim"), "UN0002": ("caixa", "conforme a filial", "não"),
              "UN0005": ("automático", "nunca", "não"), "UN0006": ("caixa", "conforme a filial", "não"),
              "UN0007": ("unidades", "conforme a filial", "não"), "UN0012": ("caixa", "conforme a filial", "sim")}
# modelos de embalagem do exemplo: código, nome, altura, largura, comprimento (cm), tara (kg), contém (modelo), quantidade
# — a hierarquia fica no modelo (o master contém 4 caixas), sem depender de produto nenhum
UNIT_MODELS = [("DSP-PAR", "Display de parafusos (6 un.)", 5, 14, 9.5, 0.05, None, None),
               ("CX-PAR", "Caixa de parafusos (4 displays)", 15, 20, 30, 0.3, "DSP-PAR", 4),
               # a lista do "contém": o master leva 4 CX-PAR ou 4 CX-P (vale a que o produto já tem; senão a 1ª)
               ("MST-PAR", "Master de parafusos (4 caixas)", 31, 40, 50, 1.0, "CX-PAR:4, CX-P:4", None),
               ("LATA-18", "Lata de 18 L", 37, 33, 33, 1.0, None, None),
               ("SACO-20", "Saco de 20 kg", 11, 35, 45, 0.1, None, None),
               ("SACO-50", "Saco de 50 kg", 12, 40, 61, 0.2, None, None),
               ("CX-ROLO", "Caixa de 4 rolos", 22, 46, 46, 0.6, None, None),
               ("DSP-SIL", "Display de silicone", 12, 25, 25, 0.15, None, None),
               ("CX-REJ", "Caixa de rejunte (4 sacos)", 21, 31, 41, 0.5, None, None),
               ("MST-REJ", "Master de rejunte (6 caixas)", 42, 62, 82, 1.5, "CX-REJ", 6)]
# SKU, modelo, feita de (modelo; vazio = a do modelo ou unidades), quantidade, peso cheia, habilitada, ordem, palete,
# caixas por camada, camadas
UNIT_PACKS = [
    ("UN0001", "DSP-PAR", "", 6, None, "não", 1, None, None, None),
    ("UN0001", "CX-PAR", "", None, None, "não", 2, None, None, None),  # contém 4 displays (do modelo)
    ("UN0001", "MST-PAR", "", None, None, "sim", 3, "PALETE", 6, 2),  # contém 4 caixas (do modelo): palete baixo…
    ("UN0001", "MST-PAR", "", None, None, "sim", 3, "PALETE", 6, 4),  # …e alto
    ("UN0002", "CX-P", "", 12, None, "sim", 1, None, None, None),
    ("UN0003", "LATA-18", "", 1, 23.5, "sim", 1, "PALETE", 9, 3),
    ("UN0003", "LATA-18", "", 1, 23.5, "sim", 1, "MEIO-PAL", 2, 3),
    ("UN0004", "SACO-20", "", 1, 20, "sim", 1, "PALETE", 6, 5),
    ("UN0004", "SACO-20", "", 1, 20, "sim", 1, "PALETE", 6, 10),
    ("UN0005", "CX-P", "", 10, None, "sim", 1, None, None, None),  # o SKU é "nunca": fica em unidades
    ("UN0006", "CX-M", "", 12, None, "sim", 1, None, None, None),
    ("UN0007", "CX-M", "", 50, None, "sim", 1, None, None, None),
    ("UN0009", "CX-ROLO", "", 4, None, "não", 1, "PALETE", None, None),  # não habilitada
    ("UN0010", "DSP-SIL", "", None, None, "sim", 1, None, None, None),  # quantidades calculadas pelas medidas
    ("UN0010", "CX-M", "DSP-SIL", None, None, "sim", 2, None, None, None),
    ("UN0011", "SACO-50", "", 1, 50, "sim", 1, "PALETE", 4, 5),  # lastro maior que a base: aviso
    ("UN0012", "CX-REJ", "", 4, None, "sim", 1, "PALETE", 6, 5),
    ("UN0012", "MST-REJ", "", None, None, "sim", 2, "PALETE", 1, 3),  # contém 6 caixas (do modelo)
]


def _packaging(row: tuple) -> tuple:
    """Embalagem fictícia do SKU (sorteio próprio por SKU: não muda os SKUs nem os pedidos do exemplo).
    Volumosos: a própria unidade é a caixa, no palete PBR com o lastro e as camadas pelas medidas. Demais: cerca de
    metade vem em caixa-padrão, com a quantidade de fornecedor que cabe; o resto fica sem embalagem (unidades soltas)."""
    from types import SimpleNamespace

    from services.packaging import fit_in_case, suggest_pallet

    sku, name, _mat, h, w, ln, peso = row[:7]
    empty = (None,) * len(PACK_COLS)
    if not (h and w and ln):
        return empty
    rng = random.Random(f"embalagem-{sku}")
    if any(name.startswith(b[0]) for b in BULKY):
        _c, ph, pw, pl, pmax, _v, _custo = BINS["PALETE"]
        pallet = SimpleNamespace(width=pw, length=pl, max_weight=pmax, over_cm=OPEN_BINS["PALETE"])
        layer, layers = suggest_pallet((h, w, ln), peso, pallet)
        return (1, None, h, w, ln, peso, "PALETE", layer or None, layers or None, "automático")
    if rng.random() < 0.5:
        return empty
    for code, _n, ch, cw, cl, tare in PACKAGING:
        fit = fit_in_case((h, w, ln), peso, (ch, cw, cl))
        qtys = [q for q in CASE_QTYS if q <= fit]
        if qtys:
            return (rng.choice(qtys[-3:]), code, None, None, None, None, None, None, None,
                    rng.choice(["automático"] * 4 + ["unidades"]))
    return empty
# família, material, (alt, larg, comp) mín–máx (cm), peso (kg) mín–máx, giro (multiplicador de saldo)
SMALL = [
    ("Parafuso sextavado", "Fixação", (2, 6), (2, 6), (4, 10), (0.05, 0.4), 3.0),
    ("Bucha de nylon", "Fixação", (2, 5), (3, 6), (5, 9), (0.02, 0.2), 4.0),
    ("Abraçadeira", "Fixação", (2, 4), (4, 9), (10, 22), (0.05, 0.3), 2.0),
    ("Disjuntor", "Elétrico", (8, 9), (2, 6), (6, 8), (0.1, 0.5), 1.5),
    ("Tomada", "Elétrico", (3, 5), (6, 8), (10, 12), (0.08, 0.2), 2.0),
    ("Cabo flexível (rolo)", "Elétrico", (8, 12), (18, 25), (18, 25), (1.5, 6.0), 0.6),
    ("Lâmpada LED", "Elétrico", (6, 7), (6, 7), (11, 13), (0.05, 0.1), 2.5),
    ("Joelho PVC", "Hidráulico", (4, 9), (4, 9), (5, 11), (0.02, 0.2), 2.5),
    ("Registro de gaveta", "Hidráulico", (6, 10), (6, 12), (10, 16), (0.3, 1.2), 0.8),
    ("Torneira", "Hidráulico", (8, 12), (10, 16), (18, 28), (0.4, 1.5), 0.6),
    ("Fita isolante", "Elétrico", (2, 3), (9, 10), (9, 10), (0.03, 0.06), 3.0),
    ("Luva de proteção", "EPI", (2, 4), (12, 14), (24, 28), (0.05, 0.15), 2.0),
    ("Óculos de segurança", "EPI", (5, 6), (6, 7), (16, 18), (0.04, 0.08), 1.5),
    ("Chave combinada", "Ferramentas", (1, 2), (3, 5), (14, 30), (0.1, 0.5), 0.8),
    ("Broca", "Ferramentas", (1, 2), (2, 3), (10, 18), (0.02, 0.1), 1.5),
    ("Trena", "Ferramentas", (5, 8), (6, 9), (7, 10), (0.15, 0.4), 0.7),
    ("Silicone (tubo)", "Químico", (5, 6), (5, 6), (22, 25), (0.3, 0.35), 1.2),
    ("Lixa", "Abrasivo", (1, 1), (23, 23), (28, 28), (0.01, 0.02), 3.0),
]
BULKY = [  # itens volumosos/pesados, que vão para palete
    ("Argamassa 20 kg", "Construção", (10, 12), (35, 36), (45, 47), (20, 20), 4.0),
    ("Tinta 18 L", "Químico", (36, 37), (32, 33), (32, 33), (22, 24), 2.0),
    ("Caixa de piso 2,5 m²", "Construção", (8, 9), (45, 46), (45, 46), (21, 23), 3.0),
    ("Rejunte 5 kg (caixa c/ 4)", "Construção", (20, 22), (30, 31), (40, 41), (20, 21), 2.0),
    ("Cimento 50 kg", "Construção", (12, 13), (40, 41), (60, 62), (50, 50), 5.0),
]
SIZES = ["3/16", "1/4", "5/16", "3/8", "1/2", "M6", "M8", "M10", "M12", "6 mm", "8 mm", "10 mm", "16 A", "20 A",
         "25 A", "32 A", "20 mm", "25 mm", "32 mm", "P", "M", "G", "GG", "1,5 mm²", "2,5 mm²", "4 mm²", "9 W", "12 W"]
COLD = [  # refrigerados (vão para a câmara): condição "Refrigerado" na aba SKUs
    ("Iogurte", "Laticínios", (8, 11), (6, 8), (6, 8), (0.1, 0.2), 8.0),
    ("Bebida láctea", "Laticínios", (18, 22), (7, 8), (7, 8), (0.9, 1.0), 6.0),
    ("Queijo", "Frios", (5, 8), (9, 12), (14, 18), (0.2, 0.5), 3.0),
    ("Presunto fatiado", "Frios", (2, 3), (14, 16), (18, 20), (0.15, 0.2), 4.0),
    ("Manteiga", "Laticínios", (5, 6), (7, 8), (12, 13), (0.2, 0.2), 3.0),
    ("Requeijão", "Laticínios", (7, 8), (9, 10), (9, 10), (0.2, 0.25), 3.0),
]
FROZEN = [  # congelados (vão para os freezers): condição "Congelado"
    ("Sorvete 2 L", "Congelados", (11, 12), (16, 17), (20, 21), (1.1, 1.2), 4.0),
    ("Pão de queijo 1 kg", "Congelados", (6, 8), (20, 22), (28, 30), (1.0, 1.0), 3.0),
    ("Hambúrguer (caixa)", "Congelados", (5, 6), (12, 13), (24, 26), (0.6, 0.7), 3.0),
    ("Polpa de fruta", "Congelados", (3, 4), (13, 14), (17, 18), (0.4, 0.5), 2.5),
]
SECURE = [  # itens de alto valor (vão para os armários de segurança): condição "Controlado (seguro)"
    ("Fone bluetooth", "Eletrônicos", (5, 6), (10, 12), (15, 17), (0.2, 0.3), 1.5),
    ("Carregador portátil", "Eletrônicos", (3, 4), (8, 9), (14, 16), (0.25, 0.35), 1.2),
    ("Furadeira de impacto", "Ferramentas elétricas", (9, 10), (25, 27), (30, 33), (1.8, 2.4), 0.6),
]
FLAVORS = ["natural", "morango", "light", "zero", "integral", "tradicional", "cremoso", "fatiado", "coco", "ameixa"]
COLORS = ["branco", "gelo", "cinza", "areia", "grafite", "bege", "marfim", "preto", "azul", "verde"]


def _skus(rng: random.Random, families: list, per_family: tuple, variants: list, start: int = 1,
          extras: bool = True, scale: float = 1.0, prefix: str = "NV") -> list[tuple]:
    out, n = [], start - 1
    for fam, mat, (h0, h1), (w0, w1), (l0, l1), (p0, p1), giro in families:
        for v in rng.sample(variants, k=min(len(variants), rng.randint(*per_family))):
            n += 1
            h, w, ln = (round(rng.uniform(a, b), 1) for a, b in ((h0, h1), (w0, w1), (l0, l1)))
            peso = round(rng.uniform(p0, p1), 3)
            # max level ~ consumo de 30–60 dias; min ~ 30% do max; saldo entre o min e o max
            mx = max(4, int(rng.lognormvariate(3.6, 0.9) * giro * scale))
            mn = max(1, int(mx * rng.uniform(0.2, 0.4)))
            out.append((f"{prefix}{n:05d}", f"{fam} {v}", mat, h, w, ln, peso, rng.randint(mn, mx), mn, mx))
    if extras:  # casos para mostrar avisos: sem dimensão e sem quantidade
        out.append((f"{prefix}90001", "Item sem dimensões cadastradas", "Diversos", None, None, None, 1.0, 10, 5, 20))
        out.append((f"{prefix}90002", "Item descontinuado (sem quantidade)", "Diversos", 5, 5, 5, 0.1, 0, None, None))
    return out


EXAMPLES = [
    {
        "slug": "galpao-medio",
        "title": N_("Galpão médio de picking"),
        "description": N_("Galpão de 48 × 30 m com docas na frente, um corredor transversal e estantes de 3 tamanhos "
                       "(porta-palete desligado). Zona única, orientação automática."),
        "tags": ["48 × 30 m", N_("zona única"), "~400 SKUs", N_("cabeceiras"), N_("pedidos")],
        "building": {"length_m": 48, "width_m": 30, "clear_height_m": 7.5, "aisle_m": 1.2, "wall_gap_m": 0.3,
                     "front_reserved_m": 8, "back_reserved_m": 3, "cross_aisles": 1, "cross_aisle_m": 2,
                     "avenue_m": 2, "orientation": "automática", "end_caps": "sim", "cap_align": "encostada"},
        "zones": [], "obstacles": [],
        "structures": {"EST-100-40": ("Otimizar", None, None, None), "EST-100-60": ("Otimizar", None, None, None),
                       "EST-120-60": ("Otimizar", None, None, 60), "PP-270-110": ("Não usar", None, None, None)},
        "bins": ["BIN-3", "BIN-5", "BIN-7", "BIN-8", "CX-50"],
        "skus": lambda rng: _skus(rng, SMALL, (18, 28), SIZES, prefix="GM"),
        "orders": 1800,  # aba Pedidos: um mês de histórico (saídas com sinal negativo)
    },
    {
        "slug": "perimetro-escritorio",
        "title": N_("Fileiras nas paredes + escritório no canto"),
        "description": N_("Imóvel de 24 × 26 m com zonas posicionadas por X/Y: fileiras perpendiculares encostadas nas "
                       "paredes da esquerda e da direita (esta abaixo do escritório), fileiras horizontais no meio (mais "
                       "curtas no alto), uma fileira curta perpendicular junto ao escritório e circulação entre as zonas."),
        "tags": ["24 × 26 m", N_("5 zonas X/Y"), N_("obstáculo"), "~350 SKUs", N_("pedidos")],
        "building": {"length_m": 24, "width_m": 26, "clear_height_m": 6, "aisle_m": 1.5, "wall_gap_m": 0.1,
                     "front_reserved_m": 0, "back_reserved_m": 0, "cross_aisles": 0, "cross_aisle_m": 2,
                     "avenue_m": 1.5, "orientation": "automática", "end_caps": "sim", "cap_align": "encostada"},
        "zones": [("Parede esquerda", 0.1, 0.1, 0.6, 25.8, "perpendicular", None, None, "EST-100-40"),
                  ("Central alto", 2.2, 0.1, 14.0, 7.3, "ao longo do comprimento", None, None, "EST-100-60"),
                  ("Junto ao escritório", 19.1, 0.1, 0.6, 7.3, "perpendicular", None, None, "EST-100-40"),
                  ("Central", 2.2, 9.0, 18.6, 16.9, "ao longo do comprimento", None, None, "EST-100-60"),
                  ("Parede direita", 23.3, 9.0, 0.6, 16.9, "perpendicular", None, None, "EST-100-40")],
        "obstacles": [("Escritório", 19.8, 0, 4.2, 7.4)],
        # paredes com a estante leve (mínimo de 45 módulos: preenche as fileiras de parede); centro com a média
        "structures": {"EST-100-60": ("Otimizar", None, None, None), "EST-100-40": ("Otimizar", None, 45, None)},
        "bins": ["BIN-3", "BIN-5", "BIN-7", "BIN-8"],
        "skus": lambda rng: _skus(rng, SMALL, (16, 24), SIZES, scale=4.5, prefix="PE"),
        "orders": 1500,  # aba Pedidos: um mês de histórico (saídas com sinal negativo)
    },
    {
        "slug": "imovel-estreito",
        "title": N_("Imóvel estreito com avenida no fundo"),
        "description": N_("Loja/depósito de 14 × 3,2 m onde só cabe um corredor. Em vez de o corredor terminar na parede "
                       "(o colaborador vai até o fundo e volta), uma zona no fundo com fileira perpendicular de frente "
                       "para a avenida abre a circulação."),
        "tags": ["14 × 3,2 m", N_("2 zonas"), N_("avenida"), "~110 SKUs", N_("pedidos")],
        "building": {"length_m": 14, "width_m": 3.2, "clear_height_m": 4.5, "aisle_m": 1.2, "wall_gap_m": 0.1,
                     "front_reserved_m": 1.5, "back_reserved_m": 0, "cross_aisles": 0, "cross_aisle_m": 2,
                     "avenue_m": 1.2, "orientation": "automática", "end_caps": "sim", "cap_align": "encostada"},
        "zones": [("Picking", None, None, None, None, "ao longo do comprimento", None, None, ""),
                  ("Fundo", None, None, 1.4, None, "perpendicular", None, None, "")],
        "obstacles": [],
        "structures": {"EST-100-40": ("Otimizar", None, None, None), "EST-100-60": ("Otimizar", None, None, None)},
        "bins": ["BIN-3", "BIN-5", "BIN-7"],
        "skus": lambda rng: _skus(rng, SMALL[:12], (8, 10), SIZES, scale=0.5, prefix="IE"),
        "orders": 600,  # aba Pedidos: um mês de histórico (saídas com sinal negativo)
    },
    {
        "slug": "cd-paletes-picking",
        "title": N_("CD com porta-paletes e picking"),
        "description": N_("Centro de distribuição de 60 × 36 m: zona de porta-paletes junto às docas, com corredor de "
                       "empilhadeira de 3,2 m, e zona de picking em estantes com corredor de 1,2 m e um transversal, "
                       "separadas por uma avenida de 3,5 m. Itens volumosos vão em palete; os pequenos, em bins. "
                       "Recebimento (60 m²) e expedição (45 m²) posicionados pelo sistema junto às docas."),
        "tags": ["60 × 36 m", N_("2 zonas"), N_("porta-paletes"), N_("setores"), "~350 SKUs", N_("pedidos")],
        "building": {"length_m": 60, "width_m": 36, "clear_height_m": 9, "aisle_m": 1.2, "wall_gap_m": 0.3,
                     "front_reserved_m": 10, "back_reserved_m": 0, "cross_aisles": 0, "cross_aisle_m": 2,
                     "avenue_m": 3.5, "orientation": "automática", "end_caps": "sim", "cap_align": "encostada"},
        "zones": [("Porta-paletes", None, None, 28, None, "ao longo do comprimento", 3.2, None, "PP-270-110"),
                  ("Picking", None, None, None, None, "ao longo do comprimento", None, 1, "EST-100-60, EST-120-60")],
        "obstacles": [],
        # setores: só a área necessária; o sistema escolhe o lugar junto às docas
        "sectors": [("Recebimento", 60, 5, "docas"), ("Expedição", 45, 5, "docas")],
        "orders": 2500,  # aba Pedidos: histórico de um mês (saídas com sinal negativo)
        "structures": {"PP-270-110": ("Otimizar", None, None, None), "EST-100-60": ("Otimizar", None, None, None),
                       "EST-120-60": ("Otimizar", None, None, None)},
        "bins": ["BIN-3", "BIN-5", "BIN-7", "BIN-8", "PALETE"],
        "skus": lambda rng: _skus(rng, SMALL, (14, 20), SIZES, extras=False, prefix="CD")
        + _skus(rng, BULKY, (8, 10), COLORS, start=5001, extras=True, scale=3, prefix="CD"),
    },
]
EXAMPLES.append({
    "slug": "unitizacao",
    "title": N_("Unitização: caixas, masters e paletes"),
    "description": N_("Depósito de 36 × 22 m com porta-paletes junto às docas e picking em estantes, para ver a "
                   "unitização: bins de unidades, de caixas e de \"unidades ou caixas\", palete PBR e meio palete. Cada "
                   "SKU mostra uma situação: embalagens em hierarquia (display → caixa → master), embalagem não "
                   "habilitada, duas paletizações no mesmo palete (baixo e alto), palete sem paletização (calculada e "
                   "avisada), SKU que nunca usa embalagem, \"guardar sempre na caixa\" ou \"em unidades soltas\" e "
                   "quantidades calculadas pelas medidas. Aba Embalagens dos SKUs; unitização ligada (caixas e paletes)."),
    "tags": ["36 × 22 m", N_("unitização"), N_("hierarquia de embalagens"), N_("paletes"), "~70 SKUs", N_("pedidos")],
    "building": {"length_m": 36, "width_m": 22, "clear_height_m": 8, "aisle_m": 1.2, "wall_gap_m": 0.3,
                 "front_reserved_m": 6, "back_reserved_m": 0, "cross_aisles": 0, "cross_aisle_m": 2,
                 "avenue_m": 3.5, "orientation": "automática", "end_caps": "sim", "cap_align": "encostada"},
    "zones": [("Porta-paletes", None, None, 14, None, "ao longo do comprimento", 3.2, None, "PP-270-110"),
              ("Picking", None, None, None, None, "ao longo do comprimento", None, 0, "EST-100-60, EST-120-60")],
    "obstacles": [],
    "sectors": [("Recebimento", 30, 4, "docas"), ("Expedição", 25, 4, "docas")],
    "structures": {"PP-270-110": ("Otimizar", None, None, None), "EST-100-60": ("Otimizar", None, None, None),
                   "EST-120-60": ("Otimizar", None, None, None)},
    "bins": ["BIN-5", "BIN-7", "BIN-8", "BIN-CX", "PALETE", "MEIO-PAL"],
    "skus": lambda rng: list(UNIT_SKUS) + _skus(rng, SMALL, (3, 4), SIZES, start=101, extras=False, prefix="UN"),
    "orders": 1500,  # aba Pedidos: histórico de um mês (saídas com sinal negativo)
    "sku_extra": UNIT_EXTRA,
    "sku_packs": UNIT_PACKS,
    "models": UNIT_MODELS,
})
EXAMPLES.append({
    "slug": "loja-camaras",
    "title": N_("Loja com câmaras refrigeradas"),
    "description": N_("Loja/depósito de 24 × 14 m: zona de seco em estantes (corredor de 1,2 m) e, no fundo, zona de "
                   "câmaras refrigeradas de armazenagem com porta de giro de 2 folhas (corredor de 2 m: a folha de "
                   "60 cm abre e sobra a passagem). Laticínios e frios têm a condição Refrigerado e só vão para as "
                   "câmaras; a porta soma 6 s no simulador a cada câmara aberta."),
    "tags": ["24 × 14 m", N_("2 zonas"), N_("câmara refrigerada"), N_("portas"), "~260 SKUs", N_("pedidos")],
    "building": {"length_m": 24, "width_m": 14, "clear_height_m": 4.5, "aisle_m": 1.2, "wall_gap_m": 0.2,
                 "front_reserved_m": 2, "back_reserved_m": 0, "cross_aisles": 0, "cross_aisle_m": 2,
                 "avenue_m": 2, "orientation": "automática", "end_caps": "sim", "cap_align": "encostada"},
    "zones": [("Seco", None, None, 13, None, "ao longo do comprimento", None, None, "EST-100-40, EST-100-60"),
              ("Câmaras", None, None, None, None, "ao longo do comprimento", 2.0, None, "CAM-120-70")],
    "obstacles": [],
    "structures": {"EST-100-40": ("Otimizar", None, None, None), "EST-100-60": ("Otimizar", None, None, None),
                   "CAM-120-70": ("Otimizar", None, None, None)},
    "bins": ["BIN-3", "BIN-5", "BIN-7"],
    "skus": lambda rng: _skus(rng, SMALL[:12], (10, 14), SIZES, scale=1.5, prefix="LC")
    + [(*r, "Refrigerado") for r in _skus(rng, COLD, (6, 9), FLAVORS, start=5001, extras=False, scale=1.2, prefix="LC")],
    "orders": 1200,
})
RANGE_COLS = ["Temperatura mínima (°C)", "Temperatura máxima (°C)", "Umidade máxima (%)", "Proteger da luz (sim/não)",
              "Classe de risco"]
FENCE_HEAD = ["Nome", "X (m)", "Y (m)", "Comprimento em X (m)", "Largura em Y (m)", "Temperatura mínima (°C)",
              "Temperatura máxima (°C)", "Umidade máxima (%)", "Protegido da luz (sim/não)", "Classes de risco permitidas",
              "Faixa ajustável (sim/não)", "Altura de (m)", "Altura até (m)"]
# faixa exigida por família de produto: (temp. mín., temp. máx., umidade máx., proteger da luz, classe de risco)
FULL_RANGES = {"Iogurte": (4, 7, None, None, None), "Bebida láctea": (2, 8, None, None, None),
               "Queijo": (2, 8, None, None, None), "Presunto fatiado": (2, 8, None, None, None),
               "Manteiga": (2, 8, None, None, None), "Requeijão": (2, 8, None, None, None),
               "Sorvete 2 L": (-30, -18, None, None, None), "Pão de queijo 1 kg": (-25, -15, None, None, None),
               "Hambúrguer (caixa)": (-25, -15, None, None, None), "Polpa de fruta": (-25, -15, None, None, None),
               "Fone bluetooth": (None, 30, None, "sim", None), "Carregador portátil": (10, 30, None, None, "9"),
               "Tinta 18 L": (5, 35, None, None, None), "Argamassa 20 kg": (None, None, 70, None, None),
               "Cimento 50 kg": (None, None, 70, None, None), "Rejunte 5 kg (caixa c/ 4)": (None, None, 70, None, None),
               "Silicone (tubo)": (5, 30, None, None, None)}


def _full_range(row: tuple) -> tuple:
    """Faixa do SKU do exemplo completo pela família (o nome começa com ela); só nos SKUs FC (os de unitização, não)."""
    if not str(row[0]).startswith("FC"):
        return (None,) * 5
    fam = next((f for f in sorted(FULL_RANGES, key=len, reverse=True) if str(row[1]).startswith(f)), None)
    return FULL_RANGES.get(fam, (None,) * 5)


# um modelo com medidas internas (paredes grossas): a caixa térmica dos congelados
FULL_MODELS = UNIT_MODELS + [("CX-TERM", "Caixa térmica 30 × 40 × 50 (paredes de 4 cm)", 30, 40, 50, 0.8, None, None,
                              22, 32, 42)]
EXAMPLES.append({
    "slug": "filial-completa",
    "title": N_("Filial completa: todas as funcionalidades"),
    "description": N_("Galpão de 62 × 30 m para ver tudo junto: zonas de porta-paletes, picking (com transversal), câmaras, "
                   "freezers e seguros; estrutura em modo fixo, com mínimo e máximo e desligada; estante com 1º nível e vãos "
                   "diferentes por nível; câmara refrigerada (porta de giro de 2 folhas), freezer de 3 portas de correr "
                   "(um equipamento com 3 módulos) e armário de segurança; escritório e pilares como obstáculos; setores "
                   "junto às docas, no fundo e em posição fixa; endereçamento por rua em serpentina; SKUs ambiente, "
                   "refrigerados, congelados e controlados; unitização com hierarquia de embalagens, paletes e meio "
                   "palete; pedidos de um mês com horário de liberação; SKUs com faixa de temperatura, umidade, luz e classe de risco e "
                   "cercas de condição (salão, porta-paletes alto, câmaras com faixa ajustável, freezers e área segura) que "
                   "entram na planta da filial criada."),
    "tags": ["62 × 30 m", N_("5 zonas"), N_("cercas"), N_("câmara refrigerada"), N_("freezer"), N_("armário de segurança"),
             N_("vãos variáveis"), N_("setores"), N_("unitização"), "~190 SKUs", N_("pedidos")],
    "building": {"length_m": 62, "width_m": 30, "clear_height_m": 9, "aisle_m": 1.2, "wall_gap_m": 0.3,
                 "front_reserved_m": 6, "back_reserved_m": 0, "cross_aisles": 0, "cross_aisle_m": 2,
                 "avenue_m": 2.5, "orientation": "automática", "end_caps": "sim", "cap_align": "borda",
                 "address_mode": "rua", "serpentine": "sim"},
    "zones": [("Porta-paletes", None, None, 12, None, "ao longo do comprimento", 3.2, None, "PP-270-110"),
              ("Picking", None, None, 15, None, "ao longo do comprimento", None, 1,
               "EST-100-40, EST-100-60, EST-VAR-100-50"),
              ("Câmaras", None, None, 5, None, "ao longo do comprimento", 2.0, None, "CAM-120-70"),
              ("Freezers", None, None, 4.5, None, "ao longo do comprimento", 1.5, None, "FRZ-70-80"),
              ("Seguros", None, None, None, None, "perpendicular", 1.8, None, "ARM-90-45")],
    "obstacles": [("Escritório", 56, 24, 6, 6), ("Pilar 1", 24, 10, 0.4, 0.4), ("Pilar 2", 24, 20, 0.4, 0.4)],
    "sectors": [("Recebimento", 60, 5, "docas"), ("Expedição", 45, 5, "docas"), ("Devoluções", 15, 3, "fundo"),
                ("Conferência", None, None, "fixa", 27, 12.5, 5, 5)],
    # modo: (Otimizar/Fixa/Não usar, qtd fixa, mín., máx.)
    "structures": {"PP-270-110": ("Otimizar", None, None, None), "EST-100-40": ("Fixa", 16, None, None),
                   "EST-100-60": ("Otimizar", None, 10, 80), "EST-VAR-100-50": ("Otimizar", None, 8, None),
                   "EST-120-60": ("Não usar", None, None, None), "CAM-120-70": ("Otimizar", None, None, None),
                   "FRZ-70-80": ("Otimizar", None, None, None), "ARM-90-45": ("Otimizar", None, None, None)},
    "bins": list(BINS),
    "skus": lambda rng: list(UNIT_SKUS)
    + _skus(rng, SMALL, (4, 6), SIZES, start=101, extras=False, scale=0.6, prefix="FC")
    + _skus(rng, BULKY, (3, 4), COLORS, start=3001, extras=False, scale=0.5, prefix="FC")
    + [(*r, "Refrigerado") for r in _skus(rng, COLD, (4, 6), FLAVORS, start=5001, extras=False, scale=0.3, prefix="FC")]
    + [(*r, "Congelado") for r in _skus(rng, FROZEN, (4, 6), FLAVORS, start=6001, extras=False, scale=0.3, prefix="FC")]
    + [(*r, "Controlado (seguro)") for r in _skus(rng, SECURE, (5, 7), COLORS, start=7001, extras=True, scale=0.5, prefix="FC")],
    "orders": 1800,
    "sku_extra": UNIT_EXTRA,
    "sku_packs": UNIT_PACKS,
    "models": FULL_MODELS,
    "ranges": _full_range,
    # cercas de condição (vão para a planta da filial criada): salão, porta-paletes alto (só acima de 3 m), câmaras
    # com faixa ajustável, freezers e a área segura (protegida da luz, classe de risco 9)
    "fences": [("Salão", 0, 0, 62, 30, 15, 30, 70, None, None, None, None, None),
               ("Porta-paletes alto", 6.3, 0, 12, 30, 15, 35, 70, None, None, None, 3, None),
               ("Câmaras", 38, 0, 5.6, 30, 0, 10, 90, None, None, "sim", None, None),
               ("Freezers", 45.5, 0, 5.1, 30, -25, -18, None, None, None, None, None, None),
               ("Seguros", 52.5, 0, 9.5, 30, 15, 25, 60, "sim", "9", None, None, None)],
})
BY_SLUG = {e["slug"]: e for e in EXAMPLES}
DEFAULT = "galpao-medio"


def path_of(slug: str) -> Path:
    return EXAMPLES_DIR / f"{slug}.xlsx"


# --------------------------------------------------------------------------- #
# Planilha
# --------------------------------------------------------------------------- #
def _release(rng: random.Random):
    """Horário de liberação fictício para separação: ondas ao longo do turno (7h–17h), mais pedidos de manhã e logo
    depois do almoço; ~8% dos pedidos sem horário (o simulador considera esses disponíveis desde o início do dia)."""
    import datetime as dt

    if rng.random() < 0.08:
        return None
    wave = rng.choices([(7, 9), (9, 11), (11, 12), (13, 15), (15, 17)], weights=[30, 25, 10, 25, 10])[0]
    minute = rng.randrange(wave[0] * 60, wave[1] * 60)
    return dt.time(minute // 60, minute % 60)


def _orders(rng: random.Random, skus: list[str], n_orders: int, rel_rng: Optional[random.Random] = None) -> list[tuple]:
    """Histórico de pedidos fictício de um mês, no formato de relatório de movimentação (saída com sinal negativo):
    popularidade bem desigual (poucos SKUs saem muito) e grupos de itens que costumam sair juntos (ex.: parafuso,
    porca e arruela da mesma medida = SKUs vizinhos no código). Com `rel_rng`, cada linha leva também o horário de
    liberação do pedido (sorteio à parte: os pedidos, datas e SKUs são os mesmos com ou sem ele)."""
    import datetime as dt

    order = skus[:]
    rng.shuffle(order)
    weights = [1 / (i + 1) ** 1.1 for i in range(len(order))]  # Zipf: o 1º sai muito mais que o 100º
    idx = {s: i for i, s in enumerate(skus)}
    rows = []
    start = dt.date(2026, 10, 1)
    for n in range(1, n_orders + 1):
        lines = set(rng.choices(order, weights=weights, k=rng.choice((1, 1, 2, 2, 3, 4, 6))))
        for s in sorted(lines):  # itens "irmãos" (código vizinho) entram junto com boa chance (em ordem fixa: o
            # sorteio não pode depender da ordem de um set, que muda a cada execução do Python)
            i = idx[s]
            for j in (i + 1, i + 2):
                if j < len(skus) and rng.random() < 0.45:
                    lines.add(skus[j])
        day = start + dt.timedelta(days=rng.randrange(31))
        rel = _release(rel_rng) if rel_rng is not None else None
        for s in sorted(lines):
            row = (f"P{n:05d}", day, s, -rng.choice((1, 1, 2, 3, 5, 10, 12)))
            rows.append(row + (rel,) if rel_rng is not None else row)
    return rows


def example_skus(ex: dict) -> set[str]:
    """Códigos dos SKUs do exemplo (o mesmo sorteio da planilha), sem abrir a planilha."""
    return {r[0] for r in ex["skus"](random.Random(f"neokioski-{ex['slug']}"))}


def write_workbook(ex: dict, path: Optional[Path] = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    from services.site_service import BUILDING_FIELDS

    path = path or path_of(ex["slug"])
    rng = random.Random(f"neokioski-{ex['slug']}")
    head = (Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0F2A2A"))
    wb = Workbook()

    def sheet(ws, cols, rows, widths=None):
        ws.append(cols)
        for c in ws[1]:
            c.font, c.fill = head
        for r in rows:
            ws.append(list(r))
        for i, _ in enumerate(cols, start=1):
            ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, 15)
        ws.freeze_panes = "A2"

    ws = wb.active
    ws.title = "Instruções"
    for line in [
        f"Projeto de exemplo — {ex['title']}",
        "",
        ex["description"],
        "",
        "Dados fictícios, prontos para importar: Otimização de bins → Projeto de filial nova → escolha o exemplo "
        "(ou Criar projeto a partir de planilha / Importar, dentro do projeto).",
        "Imóvel: medidas em metros. Zonas: faixas ao longo do comprimento a partir da frente; Obstáculos: X ao longo "
        "do comprimento e Y ao longo da largura, a partir do canto superior esquerdo da planta.",
        "Estruturas: medidas em cm; Modo = Otimizar, Fixa ou Não usar. Bins: medidas internas em cm, peso em kg, custo "
        "em R$. SKUs: dimensões em cm, peso em kg por unidade, saldo/min/max em unidades.",
        "Embalagem (unitização, ligada no projeto pela linha Unitização da aba Imóvel): a aba Embalagens traz as caixas-padrão; na aba SKUs, unidades por caixa, modelo de "
        "embalagem (ou medidas próprias da caixa), palete, caixas por camada, camadas e Guardar em. Na aba Bins, "
        "Armazena em: BIN-8 e CX-50 guardam caixas inteiras + o resto solto (ambos), o PALETE é palete fechado.",
        "Ao importar, as estruturas e bins são cadastradas (códigos existentes de bins mantêm as medidas; o custo é "
        "atualizado). Os SKUs ficam só no projeto.",
        "Pedidos: um mês de histórico (pedido, data, SKU, quantidade e horário de liberação para separação), no formato "
        "de relatório de movimentação — a saída vem com sinal negativo: marque \"Converter quantidades para valor "
        "absoluto\" no mapeamento. Serve para a posição dos SKUs pela saída (curva ABC e itens que saem juntos), no "
        "projeto e nos modos Por endereço e Pool. A Liberação (opcional) permite simular o dia com o horário em que cada "
        "pedido foi liberado; os pedidos sem horário ficam disponíveis desde o início do dia.",
    ]:
        ws.append([line])
    ws["A1"].font = Font(bold=True, size=13)
    ws.column_dimensions["A"].width = 130
    bd = ex["building"]
    rows = [(label, bd.get(k)) for k, label, _, _ in BUILDING_FIELDS if k in bd]
    rows += [("Orientação das fileiras", bd["orientation"]), ("Cabeceiras (sim/não)", bd["end_caps"]),
             ("Posição da cabeceira (encostada/borda)", bd["cap_align"]),
             ("Unitização (desligada/só caixas/caixas e paletes)", "caixas e paletes")]
    if bd.get("address_mode"):
        rows.append(("Endereçamento (corredor/rua)", bd["address_mode"]))
    if bd.get("serpentine"):
        rows.append(("Ruas em serpentina (sim/não)", bd["serpentine"]))
    sheet(wb.create_sheet("Imóvel"), ["Campo", "Valor"], rows, {1: 50, 2: 22})
    sheet(wb.create_sheet("Zonas"), ["Nome", "X (m)", "Y (m)", "Comprimento em X (m)", "Largura em Y (m)",
                                     "Orientação das fileiras", "Corredor (m)", "Corredores transversais",
                                     "Estruturas permitidas (códigos)"],
          ex["zones"], {1: 22, 6: 30, 9: 34})
    sheet(wb.create_sheet("Obstáculos"), ["Nome", "X (m)", "Y (m)", "Comprimento em X (m)", "Largura em Y (m)"],
          ex["obstacles"], {1: 24})
    secs = ex.get("sectors") or []
    sec_xy = any(len(r) > 4 for r in secs)  # setor em posição fixa: X, Y, comprimento e largura
    sheet(wb.create_sheet("Setores"), ["Nome", "Área necessária (m²)", "Lado mínimo (m)",
                                       "Onde (automático, docas, fundo, lateral, fixa)"]
          + (["X (m)", "Y (m)", "Comprimento em X (m)", "Largura em Y (m)"] if sec_xy else []),
          [tuple(r) + (None,) * ((8 if sec_xy else 4) - len(r)) for r in secs], {1: 22, 4: 40})
    lv_cols = any(c in LEVELS_EXTRA or c in UNIT_MODULES for c in ex["structures"])
    sheet(wb.create_sheet("Estruturas"),
          ["Código", "Nome", "Tipo", "Frente (cm)", "Profundidade (cm)", "Altura (cm)", "Níveis", "Vão útil (cm)",
           "Carga por nível (kg)", "Custo por módulo (R$)", "Modo", "Qtd fixa", "Mín.", "Máx.",
           "Zona de ouro início (cm)", "Zona de ouro fim (cm)", "Condição de armazenagem", "Porta", "Folhas",
           "Abertura (°)", "Tempo da porta (s)", "Vizinhos compartilham a lateral (sim/não)"]
          + (["Altura do 1º nível (cm)", "Vãos por nível (cm, ex.: 45; 40; 35)", "Módulos por equipamento"]
             if lv_cols else []),
          [(code, *STRUCTURES[code], *mode, *GOLDEN.get(code, (None, None)), *KIND_EXTRA.get(code, (None,) * 5),
            SHARED_SIDES.get(STRUCTURES[code][1]))
           + ((*LEVELS_EXTRA.get(code, (None, None)), UNIT_MODULES.get(code)) if lv_cols else ())
           for code, mode in ex["structures"].items()], {2: 36, 17: 22, 22: 22, 24: 30})
    models = PACKAGING + list(ex.get("models") or [])
    inner = any(len(m) > 8 for m in models)  # medidas internas (paredes grossas)
    sheet(wb.create_sheet("Embalagens"), ["Código", "Nome", "Altura (cm)", "Largura (cm)", "Comprimento (cm)", "Tara (kg)",
                                          "Contém (modelos: CX-P:4, CX-M:2)", "Quantidade"]
          + (["Altura interna (cm)", "Largura interna (cm)", "Comprimento interno (cm)"] if inner else []),
          [tuple(m) + (None,) * ((11 if inner else 8) - len(m)) for m in models], {2: 40, 7: 16})
    sheet(wb.create_sheet("Bins"),
          ["Código", "Nome", "Altura (cm)", "Largura (cm)", "Comprimento (cm)", "Peso máx. (kg)", "Volume (L)",
           "Custo por bin (R$)", "Aberta em cima (sim/não)", "Máximo acima da borda (cm)",
           "Armazena em (unidades/caixas/ambos/palete)"],
          [(code, *BINS[code], "sim" if code in OPEN_BINS else "não", OPEN_BINS.get(code), STORE_AS.get(code, "unidades"))
           for code in ex["bins"]], {2: 36, 11: 22})
    skus = ex["skus"](rng)
    cond = any(len(r) > 10 for r in skus)  # condição de armazenagem (só nos exemplos com refrigerados)
    ranges = ex.get("ranges")  # faixa de armazenagem por SKU (temperatura, umidade, luz, classe de risco)
    extra = ex.get("sku_extra")  # Guardar em, Unitização do SKU, Embalagens diferentes por bin
    pack_cols = not ex.get("sku_packs")  # com a aba Embalagens dos SKUs, as colunas de embalagem da aba SKUs ficam fora
    sheet(wb.create_sheet("SKUs"),
          ["SKU", "Produto", "Material", "Altura (cm)", "Largura (cm)", "Comprimento (cm)", "Peso (kg)", "Saldo",
           "Min level", "Max level"] + (["Condição de armazenagem"] if cond else []) + (RANGE_COLS if ranges else [])
          + (PACK_COLS if pack_cols else []) + (EXTRA_COLS if extra else []),
          [tuple(r[:10]) + ((tuple(r[10:11]) or (None,)) if cond else ()) + (tuple(ranges(r)) if ranges else ())
           + (_packaging(r) if pack_cols else ())
           + (tuple(extra.get(r[0], (None, None, None))) if extra else ()) for r in skus],
          {2: 36, 11: 24})
    if ex.get("fences"):
        sheet(wb.create_sheet("Cercas"), FENCE_HEAD, ex["fences"], {1: 22, 10: 24, 11: 22})
    if ex.get("sku_packs"):
        sheet(wb.create_sheet("Embalagens dos SKUs"), SKU_PACK_HEAD, ex["sku_packs"], {1: 12, 2: 12, 3: 12})
    if ex.get("orders"):
        sheet(wb.create_sheet("Pedidos"), ["Pedido", "Data", "SKU", "Quantidade", "Liberação"],
              _orders(random.Random(f"pedidos-{ex['slug']}"), [r[0] for r in skus], ex["orders"],
                      random.Random(f"liberacao-{ex['slug']}")), {1: 14, 2: 12, 5: 12})
        for c in wb["Pedidos"]["E"][1:]:
            c.number_format = "hh:mm"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


# --------------------------------------------------------------------------- #
# Prévia da planta (antes de otimizar): zonas, avenidas, obstáculos e fileiras disponíveis
# --------------------------------------------------------------------------- #
def building_of(ex: dict):
    from services.site_planner import Building, Obstacle, SectorSpec, StructureSpec, ZoneSpec

    bd = ex["building"]
    b = Building(**{k: float(bd[k]) for k in ("length_m", "width_m", "clear_height_m", "aisle_m", "wall_gap_m",
                                               "front_reserved_m", "back_reserved_m", "cross_aisle_m", "avenue_m")},
                 cross_aisles=int(bd["cross_aisles"]), end_caps=bd["end_caps"] == "sim",
                 cap_align="edge" if bd["cap_align"] == "borda" else "row")
    ids = {code: i + 1 for i, code in enumerate(STRUCTURES)}
    structs = []
    for code, (mode, *_r) in ex["structures"].items():
        if mode == "Não usar":
            continue
        name, _kind, w, d, h, lv, vh, load, cost = STRUCTURES[code]
        gf, gt = GOLDEN.get(code, (None, None))
        structs.append(StructureSpec(ids[code], code, name, w, d, h, lv, vh, load, cost, golden_from=gf, golden_to=gt))
    for name, x, y, ln, wd, ori, aisle, cross, codes in ex["zones"]:
        sids = {ids[c.strip()] for c in (codes or "").split(",") if c.strip()} or None
        b.zones.append(ZoneSpec(ln, "across" if ori.startswith("perp") else "along", aisle, int(cross or 0), sids, name,
                                x_m=x, y_m=y, width_m=wd))
    b.obstacles = [Obstacle(*o) for o in ex["obstacles"]]
    places = {"docas": "front", "fundo": "back", "lateral": "side", "automático": "auto"}
    places["fixa"] = "fixed"
    b.sectors = [SectorSpec(n, a or 0.0, s or 2.0, places.get(p, "auto"), *xy) for n, a, s, p, *xy in ex.get("sectors") or []]
    return b, structs


@lru_cache(maxsize=None)
def preview_svg(slug: str, width_px: int = 520) -> str:
    from services.site_planner import SitePlan, StructLine, build_layout, floor_svg

    ex = BY_SLUG[slug]
    b, structs = building_of(ex)
    plan = SitePlan(building=b, floor=build_layout(b, structs), structs=[StructLine(struct=s) for s in structs])
    return floor_svg(plan, width_px).replace('style="max-height:70vh"', 'style="max-height:260px"')


def write_all() -> list[Path]:
    return [write_workbook(ex) for ex in EXAMPLES]


def refresh_example_orders(db) -> list[str]:
    """Projetos (e históricos de filiais criadas a partir deles) feitos de um exemplo antes da data ou do horário de
    liberação por pedido: reimporta a aba Pedidos do exemplo (com a data e a liberação de cada pedido, para a
    simulação de um dia inteiro e com o horário). O exemplo de cada projeto é reconhecido pelos pedidos
    da amostra guardada (mesmo pedido com os mesmos SKUs). Só mexe no histórico de pedidos; o resto do projeto fica
    como está. Roda ao iniciar e não faz nada nos projetos já atualizados. Retorna os nomes dos projetos atualizados."""
    import copy

    from sqlalchemy import select

    from models import SiteProject
    from services.site_import import ORDER_COLS, _map, _orders, read_sheets

    from models import PickHistory

    def orders_of(obj) -> dict:  # projeto: config["orders"]; histórico da filial: data
        return ((obj.config or {}).get("orders") or {}) if isinstance(obj, SiteProject) else (obj.data or {})

    todo = []
    # projetos e históricos de filiais (a filial criada a partir de um projeto de exemplo copia os pedidos dele)
    for pr in [*db.scalars(select(SiteProject)), *db.scalars(select(PickHistory))]:
        sample = orders_of(pr).get("sample") or []
        if sample and (not any(len(e) > 3 and e[3] for e in sample) or not any(len(e) > 4 for e in sample)):
            todo.append((pr, {(e[0], tuple(sorted(e[1]))) for e in sample}))
    skus_mine = {id(pr): {x for e in orders_of(pr).get("sample") or [] for x in e[1]} for pr, _m in todo}
    # filtro barato antes de abrir as planilhas: só históricos com os SKUs de algum exemplo (os do usuário, que não
    # têm a coluna, não custam nada a cada início)
    codes = [example_skus(ex) for ex in EXAMPLES if ex.get("orders")]
    todo = [(pr, m) for pr, m in todo
            if any(len(skus_mine[id(pr)] & c) >= 0.95 * max(1, len(skus_mine[id(pr)])) for c in codes)]
    if not todo:
        return []
    done = []
    for ex in EXAMPLES:
        if not ex.get("orders") or not todo:
            continue
        path = path_of(ex["slug"])
        if not path.exists():
            write_workbook(ex, path)
        sheets = read_sheets(path)
        rows = next((r for n, r in sheets.items() if n.lower() == "pedidos"), None)
        if not rows or len(rows) < 2:
            continue
        cm = _map(rows[0], ORDER_COLS)
        skus_of: dict[str, set] = {}
        for r in rows[1:]:
            o, s = (r[cm["order"]] or "").strip(), (r[cm["sku"]] or "").strip()
            if o and s:
                skus_of.setdefault(o, set()).add(s)
        sig = {(o, tuple(sorted(ss))) for o, ss in skus_of.items()}
        ex_skus = {x for ss in skus_of.values() for x in ss}
        res = None
        for pr, mine in list(todo):
            # o mesmo exemplo: os mesmos pedidos ou, se veio de uma versão anterior da planilha do exemplo, os
            # mesmos SKUs (códigos próprios de cada exemplo: GM…, CD…); senão é outro exemplo ou um arquivo do usuário
            mine_skus = skus_mine[id(pr)]
            same_orders = len(mine & sig) >= 0.9 * len(mine)
            same_skus = len(mine_skus) >= 10 and len(mine_skus & ex_skus) >= 0.95 * len(mine_skus)
            if not (same_orders or same_skus):
                continue
            if res is None:
                res = _orders(rows, cm, True)
                if res.get("error"):
                    break
                res["sheet"] = "Pedidos"
            if isinstance(pr, SiteProject):
                cfg = copy.deepcopy(pr.config)
                cfg["orders"] = copy.deepcopy(res)
                pr.config = cfg
                done.append(pr.name)
            else:  # histórico de saídas da filial
                pr.data = {**copy.deepcopy(res), "kind": "orders"}
                done.append(f"histórico da filial {pr.branch_id}")
            todo.remove((pr, mine))
    if done:
        db.commit()
    return done
