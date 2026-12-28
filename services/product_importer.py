"""
Importação de Produtos via CSV/XLSX.

- Apenas SKU é obrigatório; demais colunas são mapeadas dinamicamente (índice ou nome).
- Filial e Armazém (opcionais) indicam o depósito do endereço padrão; são criados
  automaticamente a partir dos códigos quando não existirem.
- O endereço informado é ligado ao produto como endereço padrão.
- Processamento em lotes (chunking): cada lote é commitado e a sessão é limpa
  (expunge_all), mantendo o uso de memória constante para arquivos grandes.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from sqlalchemy import select

from services.policy_service import get_policy
from sqlalchemy.orm import Session

from models import BinType, Product, StockItem, StockPolicy, StorageLocation
from services.addressing import LocationResolver, normalize_code
from services.file_reader import chunked, get_cell, iter_rows, parse_decimal
from services.branch_scope import used_elsewhere
from services.material_service import MaterialResolver, own_material
from services.stock_service import MasterDataCache, refresh_occupancy, resolve_skus
from services.i18n import N_, _

CHUNK_SIZE = 500

# campo -> (rótulo, obrigatório, sinônimos para auto-mapeamento)
PRODUCT_FIELDS: dict[str, tuple[str, bool, tuple[str, ...]]] = {
    "sku": ("SKU", True, ("sku", "codigo", "código", "cod", "codproduto", "codigoproduto", "referencia", "item")),
    "name": (N_("Nome / Descrição"), False, ("nome", "name", "descricao", "descrição", "produto", "description")),
    "material_type": (N_("Tipo de material"), False, ("tipodematerial", "tipomaterial", "tipo material", "tipo de material",
                                                   "material", "materialtype", "tpmaterial", "tipomat", "classematerial")),
    "height": (N_("Altura"), False, ("altura", "height", "alt")),
    "width": (N_("Largura"), False, ("largura", "width", "larg")),
    "length": (N_("Comprimento"), False, ("comprimento", "length", "profundidade", "comp")),
    "weight": (N_("Peso"), False, ("peso", "weight", "pesobruto", "pesoliquido")),
    "min_level": (N_("Nível mínimo (min level)"), False, ("minlevel", "min level", "nivelminimo", "nível mínimo", "estoqueminimo",
                                                     "estoque minimo", "estoque mínimo", "minimo", "mínimo", "min", "estmin")),
    "max_level": (N_("Nível máximo (max level)"), False, ("maxlevel", "max level", "nivelmaximo", "nível máximo", "estoquemaximo",
                                                     "estoque maximo", "estoque máximo", "maximo", "máximo", "max", "estmax")),
    "branch_code": (N_("Código da Filial"), False, ("filial", "codfilial", "codigofilial", "branch", "loja", "empresa")),
    "warehouse_code": (
        N_("Código do Armazém"),
        False,
        ("armazem", "armazém", "deposito", "depósito", "codarmazem", "warehouse", "local estoque"),
    ),
    "location": (N_("Endereço padrão"), False, ("endereco", "endereço", "posicao", "posição", "location", "localizacao")),
    # embalagem (unitização) — opcionais
    "case_qty": (N_("Unidades por caixa"), False, ("unidadesporcaixa", "unporcaixa", "qtdcaixa", "qtdporcaixa", "embalagem",
                                                  "caseqty", "unitspercase", "multiplo", "múltiplo")),
    "case_model": (N_("Modelo de embalagem"), False, ("modelodeembalagem", "modeloembalagem", "caixapadrao", "casemodel")),
    "case_height": (N_("Altura da caixa"), False, ("alturadacaixa", "alturacaixa", "caseheight")),
    "case_width": (N_("Largura da caixa"), False, ("larguradacaixa", "larguracaixa", "casewidth")),
    "case_length": (N_("Comprimento da caixa"), False, ("comprimentodacaixa", "comprimentocaixa", "caselength")),
    "case_weight": (N_("Peso da caixa cheia"), False, ("pesodacaixa", "pesocaixa", "pesodacaixacheia", "caseweight")),
    "pallet_type": (N_("Palete (tipo de bin)"), False, ("palete", "tipodepalete", "pallet", "pallettype")),
    "pallet_layer": (N_("Caixas por camada"), False, ("caixasporcamada", "lastro", "casesperlayer", "ti")),
    "pallet_layers": (N_("Camadas"), False, ("camadas", "layers", "hi", "alturadopalete")),
    "store_pref": (N_("Guardar em (automático/unidades/caixa)"), False, ("guardarem", "storepref", "guardar")),
    "handling": (N_("Acondicionamento (bin/estrutura/qualquer)"), False, ("acondicionamento", "handling", "acondicionar")),
    "unitization": (N_("Unitização do SKU (conforme a filial/nunca)"), False, ("unitizacaodosku", "unitizacao", "unitization")),
    "mixed_packs": (N_("Embalagens diferentes por bin (sim/não)"), False, ("embalagensdiferentesporbin", "embalagensdiferentes",
                                                                           "mixedpacks")),
    # faixa exigida (conformidade com as cercas de condição da planta)
    "temp_min": (N_("Temperatura mínima (°C)"), False, ("temperaturaminima", "tempmin", "temperaturamin", "tmin")),
    "temp_max": (N_("Temperatura máxima (°C)"), False, ("temperaturamaxima", "tempmax", "temperaturamax", "tmax")),
    "rh_max": (N_("Umidade máxima (%)"), False, ("umidademaxima", "umidademax", "rhmax", "umidade")),
    "light_protect": (N_("Proteger da luz (sim/não)"), False, ("protegerdaluz", "protegidodaluz", "fotossensivel", "lightprotect")),
    "hazard_class": (N_("Classe de risco"), False, ("classederisco", "classerisco", "risco", "hazardclass", "onu")),
}
DECIMAL_FIELDS = ("height", "width", "length", "weight", "min_level", "max_level", "case_height", "case_width",
                  "case_length", "case_weight")
PRODUCT_DECIMALS = ("height", "width", "length", "weight")
INT_FIELDS = ("case_qty", "pallet_layer", "pallet_layers")
PREF_WORDS = {"units": ("unidade", "unit", "solta", "un"), "cases": ("caixa", "case", "box", "caja"),
              "auto": ("auto", "automatico", "automático")}
# acondicionamento: "exige bin", "só direto na estrutura", "qualquer"
HANDLING_WORDS = {"bin": ("bin", "exige", "caixa plast"), "direct": ("estrutura", "direto", "sem bin", "structure", "direct"),
                  "any": ("qualquer", "ambos", "any", "both", "tanto")}
POLICY_DECIMALS = ("min_level", "max_level")  # política de estoque do produto na filial


@dataclass
class ImportOptions:
    has_header: bool = True
    default_branch_code: str = ""
    default_warehouse_code: str = ""
    update_existing: bool = True
    create_locations: bool = True
    update_default_location: bool = True  # endereço da planilha substitui o endereço padrão atual
    sync: bool = False  # excluir os produtos que não estão no arquivo (só os sem saldo)


@dataclass
class ImportResult:
    rows_read: int = 0
    rows_ok: int = 0
    products_created: int = 0
    products_updated: int = 0
    branches_created: int = 0
    warehouses_created: int = 0
    branch_warehouse_links_created: int = 0
    locations_created: int = 0
    stock_items_written: int = 0
    stock_items_zeroed: int = 0
    chunks: int = 0
    errors: list[tuple[int, str]] = field(default_factory=list)
    error_count: int = 0
    warnings: list[tuple[int, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # associações automáticas (códigos/SKUs equivalentes)
    default_locations_set: int = 0
    bin_contents_set: int = 0
    products_deleted: int = 0
    elapsed_ms: int = 0
    freed_ids: set[int] = field(default_factory=set)  # endereços que estavam ocupados e ficaram livres (saldos)
    touched_pairs: set[tuple[int, int]] = field(default_factory=set)  # (produto, endereço) que vieram no arquivo (saldos)
    scopes: set[tuple] = field(default_factory=set)  # (filial, armazém) do arquivo (saldos)
    pending: list[dict] = field(default_factory=list)  # linhas aguardando decisão (endereço genérico + sub-endereços)

    MAX_LISTED = 500

    def error(self, line: int, msg: str) -> None:
        self.error_count += 1
        if len(self.errors) < self.MAX_LISTED:
            self.errors.append((line, msg))

    def warn(self, line: int, msg: str) -> None:
        if len(self.warnings) < self.MAX_LISTED:
            self.warnings.append((line, msg))


def _parse_row(line: int, row: list[str], mapping: dict[str, Optional[int]], opts: ImportOptions) -> dict:
    sku = normalize_code(get_cell(row, mapping.get("sku")))
    if not sku:
        raise ValueError(_("SKU vazio"))
    if len(sku) > 60:
        raise ValueError(_("SKU excede 60 caracteres"))
    data: dict = {"line": line, "sku": sku, "name": get_cell(row, mapping.get("name"))[:255],
                  "material_type": get_cell(row, mapping.get("material_type"))}
    for f in DECIMAL_FIELDS:
        raw = get_cell(row, mapping.get(f))
        try:
            val = parse_decimal(raw)
        except ValueError:
            raise ValueError(_("{v} inválido(a): {raw}", v=PRODUCT_FIELDS[f][0], raw=f"{raw!r}"))
        if val is not None and val < 0:
            raise ValueError(_("{v} não pode ser negativo(a)", v=PRODUCT_FIELDS[f][0]))
        data[f] = val
    data["branch_code"] = normalize_code(get_cell(row, mapping.get("branch_code"))) or normalize_code(
        opts.default_branch_code
    )
    data["warehouse_code"] = normalize_code(get_cell(row, mapping.get("warehouse_code"))) or normalize_code(
        opts.default_warehouse_code
    )
    data["location"] = normalize_code(get_cell(row, mapping.get("location")))
    for f in INT_FIELDS:  # embalagem: inteiros
        raw = get_cell(row, mapping.get(f)).strip()
        try:
            v = parse_decimal(raw) if raw else None
        except ValueError:
            raise ValueError(_("{v} inválido(a): {raw}", v=PRODUCT_FIELDS[f][0], raw=f"{raw!r}"))
        if v is not None and (v <= 0 or v != int(v)):
            raise ValueError(_("{v}: número inteiro maior que zero", v=PRODUCT_FIELDS[f][0]))
        data[f] = int(v) if v is not None else None
    data["case_model"] = normalize_code(get_cell(row, mapping.get("case_model")))
    data["pallet_type"] = normalize_code(get_cell(row, mapping.get("pallet_type")))
    pref = get_cell(row, mapping.get("store_pref")).strip().casefold()
    data["store_pref"] = next((k for k, ws in PREF_WORDS.items() if any(pref.startswith(w) for w in ws)), None) if pref else None
    if pref and data["store_pref"] is None:
        raise ValueError(_("Guardar em inválido: {raw} (use automático, unidades ou caixa)", raw=pref))
    hd = get_cell(row, mapping.get("handling")).strip().casefold()
    data["handling"] = next((k for k, ws in HANDLING_WORDS.items() if any(hd.startswith(w) for w in ws)), None) if hd else None
    if hd and data["handling"] is None:
        raise ValueError(_("Acondicionamento inválido: {raw} (use bin, estrutura ou qualquer)", raw=hd))
    un = get_cell(row, mapping.get("unitization")).strip().casefold()
    data["unitization"] = ("never" if un.startswith(("nunca", "never", "nao", "não", "no")) else "branch") if un else None
    mx = get_cell(row, mapping.get("mixed_packs")).strip().casefold()
    data["mixed_packs"] = (mx in {"s", "sim", "1", "x", "true", "yes", "y", "si", "oui", "ja", "是"}) if mx else None
    for f in ("temp_min", "temp_max", "rh_max"):  # temperatura pode ser negativa
        raw = get_cell(row, mapping.get(f))
        try:
            data[f] = parse_decimal(raw)
        except ValueError:
            raise ValueError(_("{v} inválido(a): {raw}", v=PRODUCT_FIELDS[f][0], raw=f"{raw!r}"))
    if data["temp_min"] is not None and data["temp_max"] is not None and data["temp_min"] > data["temp_max"]:
        raise ValueError(_("Temperatura: a máxima deve ser maior ou igual à mínima."))
    if data["rh_max"] is not None and not (0 <= data["rh_max"] <= 100):
        raise ValueError(_("Umidade máxima: de 0 a 100%."))
    lp = get_cell(row, mapping.get("light_protect")).strip().casefold()
    data["light_protect"] = (lp in {"s", "sim", "1", "x", "true", "yes", "y", "si", "oui", "ja", "是"}) if lp else None
    data["hazard_class"] = get_cell(row, mapping.get("hazard_class")).strip().upper()[:20]
    return data


def import_products(
    db: Session, path: Path, mapping: dict[str, Optional[int]], opts: ImportOptions
) -> ImportResult:
    t0 = time.perf_counter()
    if mapping.get("sku") is None:
        raise ValueError(_("A coluna SKU é obrigatória no mapeamento."))
    result = ImportResult()
    master = MasterDataCache(db)
    resolver = LocationResolver(db)
    touched_products: set[int] = set()
    resized: set[int] = set()  # produtos existentes com medidas ou embalagem mudadas: o conteúdo das bins é refeito

    for chunk in chunked(iter_rows(path, opts.has_header), CHUNK_SIZE):
        result.chunks += 1
        result.rows_read += len(chunk)
        parsed: list[dict] = []
        for line, row in chunk:
            try:
                parsed.append(_parse_row(line, row, mapping, opts))
            except ValueError as exc:
                result.error(line, str(exc))
        if not parsed:
            continue

        snap = master.snapshot()
        counters = (result.products_created, result.products_updated, result.locations_created, result.rows_ok,
                    result.default_locations_set)
        try:
            _process_chunk(db, parsed, master, resolver, opts, result, touched_products, resized)
            db.commit()
        except Exception as exc:  # falha inesperada: descarta somente este lote
            db.rollback()
            master.restore(snap)
            resolver.reset()
            (result.products_created, result.products_updated, result.locations_created, result.rows_ok,
             result.default_locations_set) = counters
            for item in parsed:
                result.error(item["line"], _("Lote descartado por erro inesperado: {exc}", exc=exc))
        finally:
            db.expunge_all()  # libera memória do identity map

    if touched_products:
        # Endereço padrão = onde o produto está: quem já tem saldo lançado fica no endereço do saldo
        from services.stock_service import sync_default_locations

        sync_default_locations(db, touched_products)
        # Endereços padrão mudaram: endereço com item atrelado fica ocupado
        refresh_occupancy(db, None)
        # embalagens sem quantidade: com as medidas importadas, calcula
        from services.packaging import refill_missing

        notes, filled = refill_missing(db, touched_products)
        result.notes += notes[:20]
        from services.bin_content_service import refresh_products

        refresh_products(db, resized | filled)
        db.commit()

    if opts.sync:
        from services.import_sync import blocked_reason, sync_products

        why = blocked_reason(result.error_count, result.rows_ok)
        if why:
            result.notes.append(why)
        else:
            result.products_deleted, notes = sync_products(db, touched_products)
            result.notes += notes
            db.commit()
    result.notes = list(dict.fromkeys(master.notes + result.notes))
    result.branches_created = master.created_branches
    result.warehouses_created = master.created_warehouses
    result.branch_warehouse_links_created = master.created_links
    result.elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return result


def _process_chunk(
    db: Session,
    parsed: list[dict],
    master: MasterDataCache,
    resolver: LocationResolver,
    opts: ImportOptions,
    result: ImportResult,
    touched_products: set[int],
    resized: set[int],
) -> None:
    # 1) Filiais e armazéns (criação automática apenas por código)
    master.ensure_branches(p["branch_code"] for p in parsed)
    master.ensure_warehouses(p["warehouse_code"] for p in parsed)
    master.ensure_links(
        (master.branches[p["branch_code"]], master.warehouses[p["warehouse_code"]])
        for p in parsed
        if p["branch_code"] and p["warehouse_code"]
    )

    # 2) Produtos (upsert por SKU). Linhas repetidas no lote: última informação não vazia prevalece.
    skus = {p["sku"] for p in parsed}
    materials = MaterialResolver(db)
    sku_ids, sku_notes = resolve_skus(db, skus)  # inclui SKUs numéricos equivalentes ('123' -> '00123')
    result.notes.extend(sku_notes)
    by_id = {prod.id: prod for prod in db.scalars(select(Product).where(Product.id.in_(set(sku_ids.values()))))}
    products: dict[str, Product] = {sku: by_id[pid] for sku, pid in sku_ids.items() if pid in by_id}
    existing_skus = set(products.keys())
    updated_skus: set[str] = set()
    size = lambda prod: tuple(getattr(prod, f) for f in ("height", "width", "length", "weight"))  # noqa: E731
    before = {sku: size(prod) for sku, prod in products.items()}
    from services.packaging import apply_item_pack, catalogs

    pk_models, pk_pallets = catalogs(db)
    all_types = {b.code for b in db.scalars(select(BinType))}

    def pack(prod, p):  # embalagem padrão + unitização do SKU: só os campos preenchidos
        if p.get("unitization"):
            prod.unitization = p["unitization"]
        if p.get("mixed_packs") is not None:
            prod.mixed_packs = p["mixed_packs"]
        for f in ("temp_min", "temp_max", "rh_max", "light_protect"):  # faixa exigida: só os campos preenchidos
            if p.get(f) is not None:
                setattr(prod, f, p[f])
        if p.get("hazard_class"):
            prod.hazard_class = p["hazard_class"]
        if p.get("handling"):
            prod.handling = p["handling"]
        if p.get("case_model") and p["case_model"] not in pk_models:
            result.warn(p["line"], _("Modelo de embalagem {code} não cadastrado (ignorado).", code=p["case_model"]))
        if p.get("pallet_type") and p["pallet_type"] not in pk_pallets:
            result.warn(p["line"], _("Palete {code} não cadastrado nos tipos de bin (ignorado).", code=p["pallet_type"])
                        if p["pallet_type"] not in all_types else
                        _("Palete {code}: o tipo de bin não é palete fechado (Armazena em) — ignorado.", code=p["pallet_type"]))
        it = {"case_qty": p.get("case_qty"), "case_model": p.get("case_model"), "case_h": p.get("case_height"),
              "case_w": p.get("case_width"), "case_l": p.get("case_length"), "case_wt": p.get("case_weight"),
              "pallet": p.get("pallet_type"), "pallet_layer": p.get("pallet_layer"),
              "pallet_layers": p.get("pallet_layers"), "store_pref": p.get("store_pref")}
        apply_item_pack(db, prod, it, pk_models, pk_pallets)
    for p in parsed:
        prod = products.get(p["sku"])
        if prod is None:
            prod = Product(sku=p["sku"], name=p["name"] or p["sku"])
            for f in PRODUCT_DECIMALS:
                setattr(prod, f, p[f])
            pack(prod, p)
            db.add(prod)
            products[p["sku"]] = prod
            result.products_created += 1
        elif p["sku"] in existing_skus and opts.update_existing:
            if p["name"]:
                prod.name = p["name"]
            for f in PRODUCT_DECIMALS:
                if p[f] is not None:
                    setattr(prod, f, p[f])
            pack(prod, p)
            if p["sku"] not in updated_skus:
                updated_skus.add(p["sku"])
                result.products_updated += 1
        elif p["sku"] not in existing_skus:
            # SKU repetido no mesmo lote (criado acima): complementa dados
            if p["name"]:
                prod.name = p["name"]
            for f in PRODUCT_DECIMALS:
                if p[f] is not None:
                    setattr(prod, f, p[f])
            pack(prod, p)
    db.flush()
    # embalagens: o que dá para calcular pelas medidas (quantidade, paletizações) e os avisos
    from services.packaging import check, fill

    lines = {p["sku"]: p["line"] for p in parsed}
    packed = {p["sku"] for p in parsed if any(p.get(f) not in (None, "") for f in (
        "case_qty", "case_model", "case_height", "case_width", "case_length", "case_weight", "pallet_type",
        "pallet_layer", "pallet_layers"))}
    for sku, prod in products.items():
        if sku not in packed:
            continue
        for k in prod.packagings:
            for n_ in fill(k, prod) + check(k, prod):
                result.warn(lines[sku], f"{sku}: {n_}")

    refit = packed | {p["sku"] for p in parsed if p.get("store_pref") or p.get("unitization") or p.get("mixed_packs") is not None}
    resized |= {products[sku].id for sku in before if sku in refit or size(products[sku]) != before[sku]}

    # filiais em que cada produto já está (saldo ou política): decide se o tipo da linha é o geral ou só da filial
    in_branches: dict[int, set] = {}
    ids = [prod.id for prod in products.values()]
    for stmt in (select(StockPolicy.product_id, StockPolicy.branch_id),
                 select(StockItem.product_id, StorageLocation.branch_id).join(
                     StorageLocation, StorageLocation.id == StockItem.location_id).distinct()):
        for pid, bid in db.execute(stmt.where(stmt.selected_columns[0].in_(ids))):
            in_branches.setdefault(pid, set()).add(bid)
    for pid in used_elsewhere(db, ids):  # filiais que o usuário não acessa também contam
        in_branches.setdefault(pid, set()).add(None)

    def set_material(prod, branch_id, value: str) -> None:
        """Linha sem filial: o tipo geral. Com filial: o tipo dela; só vira o geral se o produto não está em outra."""
        if not branch_id:
            prod.material_type = value
            return
        pol = get_policy(db, branch_id, prod.id, create=True)
        seen = in_branches.setdefault(prod.id, set())
        if not seen - {branch_id}:
            prod.material_type = value
        pol.material_type = own_material(value, prod.material_type)
        seen.add(branch_id)

    # 3) Endereço padrão (filial/armazém, se informados, indicam o depósito do endereço)
    for p in parsed:
        prod = products[p["sku"]]
        touched_products.add(prod.id)
        b_code, w_code = p["branch_code"], p["warehouse_code"]
        branch_id = master.branches.get(b_code) if b_code else None
        warehouse_id = master.warehouses.get(w_code) if w_code else None
        if p["location"]:
            ref, created, err, note = resolver.resolve(
                branch_id, warehouse_id if branch_id else None, p["location"],
                create=opts.create_locations and branch_id is not None,
            )
            if err:
                result.warn(p["line"], _("Endereço não vinculado: {err}", err=err))
            else:
                if created:
                    result.locations_created += 1
                if note:
                    result.warn(p["line"], note)
                pol = get_policy(db, ref.branch_id, prod.id, create=True)
                if pol.default_location_id is None or (
                    opts.update_default_location and pol.default_location_id != ref.id
                ):
                    pol.default_location_id = ref.id
                    result.default_locations_set += 1
                branch_id = ref.branch_id
        elif w_code and not b_code:
            result.warn(p["line"], _("Armazém informado sem filial e sem endereço: nada a vincular ao produto."))
        material = materials(p["material_type"])
        if material and (opts.update_existing or p["sku"] not in existing_skus):
            set_material(prod, branch_id, material)
        # min/max level: política de estoque do produto na filial da linha (ou do endereço)
        if any(p[f] is not None for f in POLICY_DECIMALS):
            if branch_id:
                pol = get_policy(db, branch_id, prod.id, create=True)
                for f in POLICY_DECIMALS:
                    if p[f] is not None:
                        setattr(pol, f, p[f])
            else:
                result.warn(p["line"], _("Min/max level sem filial: informe a filial (coluna ou filial padrão da "
                                       "importação) — os níveis de estoque são por filial."))
        result.rows_ok += 1
    db.flush()
