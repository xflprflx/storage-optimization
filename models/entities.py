"""
Modelos de dados do Slotta (SQLAlchemy 2.x, estilo declarativo tipado).

Relacionamentos:
    Branch  N <-> N  Warehouse                (tabela associativa branch_warehouse)
    StorageLocation  N -> 1 Branch (obrigatório)
    StorageLocation  N -> 1 Warehouse (opcional)
    Product          N -> 1 StorageLocation (default_location, opcional)
    StockItem        saldo físico de 1 Product em 1 StorageLocation
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, composite, mapped_column, relationship

from database import Base, DecimalType
from services import tenancy

# --------------------------------------------------------------------------- #
# Associação Many-to-Many Filial <-> Armazém
# --------------------------------------------------------------------------- #
branch_warehouse = Table(
    "branch_warehouse",
    Base.metadata,
    Column("branch_id", ForeignKey("branches.id", ondelete="CASCADE"), primary_key=True),
    Column("warehouse_id", ForeignKey("warehouses.id", ondelete="CASCADE"), primary_key=True),
)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )


class TenantMixin:
    """Dado de uma empresa: `company_id` é preenchido com a empresa ativa e toda consulta ORM é filtrada por ela
    (services/tenancy.py)."""

    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True,
                                            default=tenancy.for_insert)


# --------------------------------------------------------------------------- #
# Empresas (multiempresa): cada empresa vê só os próprios dados
# --------------------------------------------------------------------------- #
class Company(TimestampMixin, Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")


class UserCompany(TimestampMixin, Base):
    """Acesso de um usuário a uma empresa; `is_admin` = administra a empresa (usuários e configurações dela)."""

    __tablename__ = "user_companies"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True, index=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # filiais que o usuário acessa nesta empresa (lista de ids); None = todas. O admin da empresa vê sempre todas.
    branch_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    company: Mapped["Company"] = relationship()


# --------------------------------------------------------------------------- #
# Filial
# --------------------------------------------------------------------------- #
class Branch(TenantMixin, TimestampMixin, Base):
    __tablename__ = "branches"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    # unitização na filial: "off" (desligada: tudo em unidades soltas) | "cases" (só caixas) | "full" (caixas e paletes)
    unitization: Mapped[str] = mapped_column(String(10), nullable=False, default="off", server_default="off")
    # parâmetros do Plano de ocupação e da média da saída por dia (services/plan_params.py); None = os padrões
    plan_params: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)

    warehouses: Mapped[list["Warehouse"]] = relationship(
        secondary=branch_warehouse, back_populates="branches", order_by="Warehouse.code"
    )
    locations: Mapped[list["StorageLocation"]] = relationship(back_populates="branch", passive_deletes=True)

    @property
    def label(self) -> str:
        return f"{self.code} - {self.name}"

    def __repr__(self) -> str:
        return f"<Branch {self.code}>"


# --------------------------------------------------------------------------- #
# Armazém / Depósito
# --------------------------------------------------------------------------- #
class Warehouse(TenantMixin, TimestampMixin, Base):
    __tablename__ = "warehouses"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)

    branches: Mapped[list[Branch]] = relationship(
        secondary=branch_warehouse, back_populates="warehouses", order_by="Branch.code"
    )
    locations: Mapped[list["StorageLocation"]] = relationship(back_populates="warehouse", passive_deletes=True)

    @property
    def label(self) -> str:
        return f"{self.code} - {self.name}"

    def __repr__(self) -> str:
        return f"<Warehouse {self.code}>"


# --------------------------------------------------------------------------- #
# Endereço / Local de armazenamento
# --------------------------------------------------------------------------- #
class StorageLocation(TenantMixin, TimestampMixin, Base):
    """Endereço físico. Hierarquia estrita: Aisle -> Bay -> Level -> Position -> Compartment.

    `compartment` vazio ("") representa uma posição GENÉRICA (sem compartimento).
    Usamos string vazia em vez de NULL para que o índice único funcione no SQLite
    (NULLs nunca colidem em índices únicos).
    """

    __tablename__ = "storage_locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(
        ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    warehouse_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    aisle: Mapped[str] = mapped_column(String(20), nullable=False)
    bay: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    position: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    compartment: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    address: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    is_occupied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # endereço GENÉRICO: não usa o próprio nível — as bins ficam no nível escolhido em cada linha ou ocupam os níveis
    # da estante de baixo para cima (o código pode ter qualquer granularidade)
    is_generic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # nível direto na estrutura (sem bin): assinatura do saldo quando a pessoa marcou "arranjado" no ajuste do arranjo
    # (vale enquanto o saldo do endereço continuar o mesmo)
    arranged_sig: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # nível direto na estrutura: os outros níveis da estante (ids de shelf_levels, na ordem de uso) que o endereço também
    # ocupa — o que não cabe no nível dele vai para o 1º, depois para o 2º… (services/direct_store.py)
    direct_levels: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    branch: Mapped[Branch] = relationship(back_populates="locations")
    warehouse: Mapped[Optional[Warehouse]] = relationship(back_populates="locations")
    stock_items: Mapped[list["StockItem"]] = relationship(
        back_populates="location", cascade="all, delete-orphan", passive_deletes=True
    )
    bins: Mapped[list["LocationBin"]] = relationship(
        back_populates="location", cascade="all, delete-orphan", passive_deletes=True,
        order_by="LocationBin.id",
    )

    @property
    def prefix(self) -> str:
        from services.addressing import build_address

        return build_address(self.aisle, self.bay, self.level, self.position, "")

    @property
    def scope_label(self) -> str:
        wh = self.warehouse.code if self.warehouse else "—"
        return f"{self.branch.code} / {wh}"

    @property
    def full_label(self) -> str:
        return f"{self.scope_label} / {self.address}"

    def __repr__(self) -> str:
        return f"<StorageLocation {self.address}>"


# Unicidade física: (filial, armazém, corredor, estante, nível, posição, compartimento).
# COALESCE(warehouse_id, 0) garante unicidade também para endereços sem armazém.
Index(
    "uq_storage_location_physical",
    StorageLocation.branch_id,
    func.coalesce(StorageLocation.warehouse_id, 0),
    StorageLocation.aisle,
    StorageLocation.bay,
    StorageLocation.level,
    StorageLocation.position,
    StorageLocation.compartment,
    unique=True,
)
Index("ix_storage_location_scope_address", StorageLocation.branch_id, StorageLocation.warehouse_id, StorageLocation.address)


# --------------------------------------------------------------------------- #
# Tipos de Bin e bins atribuídas a endereços
# --------------------------------------------------------------------------- #
class BinType(TenantMixin, TimestampMixin, Base):
    """Tipo de bin/caixa/contentor: dimensões internas (cm) e capacidade (peso em kg, volume em litros)."""

    __tablename__ = "bin_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    height: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    width: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    length: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # medidas EXTERNAS (cm): o espaço que a bin ocupa na prateleira e o desenho no 3D; vazio = a interna (height,
    # width, length são as internas, o espaço útil para o conteúdo)
    ext_height: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    ext_width: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    ext_length: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    max_weight: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # capacidade de peso (kg)
    # Capacidade de volume (litros). Se vazio, usa altura × largura × comprimento (cm) / 1000.
    max_volume: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # Custo de compra de uma bin (R$). Compartimento sem custo próprio: rateio do custo da bin pai.
    cost: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # Fração de uma bin inteira (compartimento): a bin pai é dividida numa grade de div_w colunas (na largura,
    # lado a lado) × div_l fileiras (no comprimento, da frente para o fundo); cada compartimento é uma célula.
    # Ex.: "1/2 P" = 2×1; 6 compartimentos = 2×3. As dimensões podem vir da bin pai (dims_auto) ou ser informadas.
    div_w: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    div_l: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # espessura das divisórias (cm), nos dois sentidos: nas dimensões automáticas, o espaço de cada compartimento
    # desconta as divisórias entre eles (largura: colunas − 1 divisórias; comprimento: fileiras − 1)
    div_thick: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    parent_id: Mapped[Optional[int]] = mapped_column(ForeignKey("bin_types.id", ondelete="RESTRICT"), nullable=True)
    fraction_num: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    fraction_den: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    split_axis: Mapped[str] = mapped_column(String(10), nullable=False, default="width", server_default="width")
    dims_auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # compartimento: a otimização (bins existentes) pode fracionar bins pai sobrando nestes compartimentos
    # (1 bin pai = per_parent compartimentos; colocar a divisória)
    allow_split: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # o que a bin guarda: "units" (unidades soltas), "cases" (caixas do produto), "both" (caixas inteiras + o resto
    # solto, ou unidades para quem não tem caixa) ou "pallet" (palete fechado: caixas por camada × camadas)
    store_as: Mapped[str] = mapped_column(String(10), nullable=False, default="units", server_default="units")
    # bin aberta em cima (palete, bandeja, caixa sem tampa): a carga pode passar da borda, até o vão do nível
    # (menos a folga para pegar) ou até `over_cm` acima da borda, o que for menor
    open_top: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    over_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # aparência no 3D (services/appearance): "" = automática, "simple", modelo da biblioteca ou "custom" (código colado)
    look_model: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    appearance: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    location_bins: Mapped[list["LocationBin"]] = relationship(back_populates="bin_type", passive_deletes=True)
    parent: Mapped[Optional["BinType"]] = relationship(remote_side="BinType.id", foreign_keys=[parent_id])

    @property
    def grid(self) -> tuple[int, int]:
        """(colunas na largura, fileiras no comprimento) da divisão da bin pai."""
        return (max(1, self.div_w or 1), max(1, self.div_l or 1))

    @property
    def is_fraction(self) -> bool:
        return self.parent_id is not None and self.grid[0] * self.grid[1] > 1

    @property
    def per_parent(self) -> int:
        """Quantos compartimentos deste tipo cabem numa bin pai (grade 2×3 -> 6)."""
        return self.grid[0] * self.grid[1] if self.is_fraction else 1

    @property
    def fraction(self) -> Optional[float]:
        return 1.0 / self.per_parent if self.is_fraction else None

    @property
    def fraction_label(self) -> str:
        return f"1/{self.per_parent}" if self.is_fraction else ""

    @property
    def grid_label(self) -> str:
        """Ex.: '2×3' (2 na largura × 3 no comprimento)."""
        return f"{self.grid[0]}×{self.grid[1]}" if self.is_fraction else ""

    def _outer(self, own: Optional[Decimal], inner: Optional[Decimal], axis: int) -> Optional[Decimal]:
        if own is not None:
            return own
        p = self.parent if self.is_fraction else None
        if p is not None and not (self.ext_height or self.ext_width or self.ext_length):
            # compartimento: ocupa uma célula da bin pai por fora (pai ÷ colunas na largura, ÷ fileiras no comprimento)
            po = (p.out_height, p.out_width, p.out_length)[axis]
            if po is not None and (p.ext_height or p.ext_width or p.ext_length):
                return po if axis == 0 else (po / Decimal((1, self.grid[0], self.grid[1])[axis])).quantize(Decimal("0.0001"))
        return inner

    @property
    def out_height(self) -> Optional[Decimal]:
        """Altura externa (cm): a informada ou, vazia, a interna."""
        return self._outer(self.ext_height, self.height, 0)

    @property
    def out_width(self) -> Optional[Decimal]:
        """Largura externa (cm): ao longo da frente da estante."""
        return self._outer(self.ext_width, self.width, 1)

    @property
    def out_length(self) -> Optional[Decimal]:
        """Comprimento externo (cm): da frente para o fundo da estante."""
        return self._outer(self.ext_length, self.length, 2)

    @property
    def computed_volume(self) -> Optional[Decimal]:
        if self.height is None or self.width is None or self.length is None:
            return None
        return (self.height * self.width * self.length / Decimal(1000)).quantize(Decimal("0.0001"))

    @property
    def volume(self) -> Optional[Decimal]:
        """Capacidade de volume efetiva (litros): informada ou calculada pelas dimensões."""
        return self.max_volume if self.max_volume is not None else self.computed_volume

    @property
    def label(self) -> str:
        return f"{self.code} - {self.name}"


class ShelfLevel(TenantMixin, TimestampMixin, Base):
    """Nível físico de uma estante (Corredor + Estante + Nível) dentro de um depósito.

    Existe independentemente dos endereços: um nível pode ter endereços próprios ou ser
    apenas um espaço RESERVADO para receber bins de endereços de outros níveis da mesma estante.
    """

    __tablename__ = "shelf_levels"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("warehouses.id", ondelete="CASCADE"), nullable=True, index=True
    )
    aisle: Mapped[str] = mapped_column(String(20), nullable=False)
    bay: Mapped[str] = mapped_column(String(20), nullable=False)
    level: Mapped[str] = mapped_column(String(20), nullable=False)
    # Distância entre este nível e o de cima (altura útil do vão, cm). Em porta-paletes costuma ser
    # igual em toda a estrutura. Define a altura do nível no mapa e a altura máxima das bins nele.
    height_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    notes: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # nível sem bins: os produtos ficam direto na estrutura, cada um num endereço do nível, lado a lado; o espaço
    # (frente útil × profundidade × vão) é o contêiner (services/direct_store.py)
    direct: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # espaço dos endereços do nível direto: "fixed" = todos com o mesmo espaço (nichos/vagas com divisória: a frente
    # ÷ os endereços); "free" = cada SKU ocupa a faixa da frente de que precisa, lado a lado (prateleira sem divisória)
    direct_space: Mapped[str] = mapped_column(String(10), nullable=False, default="fixed", server_default="fixed")

    branch: Mapped[Branch] = relationship()
    warehouse: Mapped[Optional[Warehouse]] = relationship()
    capacities: Mapped[list["LevelCapacity"]] = relationship(
        back_populates="shelf_level", cascade="all, delete-orphan", passive_deletes=True
    )

    @property
    def code(self) -> str:
        return f"{self.aisle}-{self.bay}-{self.level}"


Index(
    "uq_shelf_level_physical",
    ShelfLevel.branch_id,
    func.coalesce(ShelfLevel.warehouse_id, 0),
    ShelfLevel.aisle,
    ShelfLevel.bay,
    ShelfLevel.level,
    unique=True,
)


class LevelCapacity(TenantMixin, TimestampMixin, Base):
    """Quantas bins de um tipo cabem no nível (ex.: 6× CX-P).

    Vários tipos no mesmo nível são ALTERNATIVAS: o uso do nível é a soma das frações
    Σ (bins do tipo ÷ capacidade do tipo); 100% = nível cheio.

    `max_bins` é a capacidade que vale (lida por todo o sistema). Ela sai de duas fontes:
    - `calc_bins`: calculada pela estrutura da estante (vão do nível, frente, profundidade e medidas da bin),
      recalculada sozinha quando a estrutura, o vão ou o tipo de bin mudam (structure_service.recalc_capacities);
    - `manual_bins`: limite informado pelo usuário (tela ou importação).
    Vale o menor dos dois; estante sem estrutura usa só o limite manual.
    """

    __tablename__ = "level_capacities"
    __table_args__ = (UniqueConstraint("shelf_level_id", "bin_type_id", name="uq_level_capacity_type"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    shelf_level_id: Mapped[int] = mapped_column(
        ForeignKey("shelf_levels.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bin_type_id: Mapped[int] = mapped_column(ForeignKey("bin_types.id", ondelete="CASCADE"), nullable=False, index=True)
    max_bins: Mapped[int] = mapped_column(Integer, nullable=False)
    calc_bins: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    manual_bins: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    shelf_level: Mapped[ShelfLevel] = relationship(back_populates="capacities")
    bin_type: Mapped[BinType] = relationship()


class LocationBin(TenantMixin, TimestampMixin, Base):
    """Bins de um tipo pertencentes a um endereço (ex.: 2× Caixa P).

    `shelf_level_id` indica ONDE as bins estão fisicamente:
      - NULL  -> no próprio nível do endereço (caso normal);
      - id    -> em outro nível da MESMA estante (nível extra, usado quando o material
                 do endereço não cabe no nível dele).
    O mesmo tipo pode aparecer em mais de uma linha, uma por nível.
    """

    __tablename__ = "location_bins"

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(
        ForeignKey("storage_locations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bin_type_id: Mapped[int] = mapped_column(
        ForeignKey("bin_types.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    shelf_level_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("shelf_levels.id", ondelete="RESTRICT"), nullable=True, index=True
    )

    location: Mapped["StorageLocation"] = relationship(back_populates="bins")
    bin_type: Mapped[BinType] = relationship(back_populates="location_bins")
    shelf_level: Mapped[Optional[ShelfLevel]] = relationship()


Index(
    "uq_location_bin_type_level",
    LocationBin.location_id,
    LocationBin.bin_type_id,
    func.coalesce(LocationBin.shelf_level_id, 0),
    unique=True,
)


# --------------------------------------------------------------------------- #
# Produto (com dimensões embutidas via composite)
# --------------------------------------------------------------------------- #
@dataclass
class Dimensions:
    height: Optional[Decimal]
    width: Optional[Decimal]
    length: Optional[Decimal]
    weight: Optional[Decimal]

    @property
    def volume(self) -> Optional[Decimal]:
        if self.height is None or self.width is None or self.length is None:
            return None
        return self.height * self.width * self.length

    @property
    def is_empty(self) -> bool:
        return all(v is None for v in (self.height, self.width, self.length, self.weight))


class PackagingModel(TenantMixin, TimestampMixin, Base):
    """Modelo de embalagem (caixa padrão usada por vários produtos): só as medidas e a tara. Cada produto que usa o
    modelo informa quantas unidades vão nele (ProductPackaging.inner_qty)."""

    __tablename__ = "packaging_models"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    height: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    width: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    length: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    tare: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # peso da caixa vazia (kg)
    # medidas internas (opcionais): o espaço para o conteúdo, usado para calcular quantas peças ou caixas cabem.
    # Vazias = as externas (sem descontar a parede). A arrumação nas bins e nos paletes usa sempre as externas.
    in_height: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    in_width: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    in_length: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    notes: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    # aparência 3D da embalagem no arranjo das bins (services/appearance.py, kind "pack"): modelo da biblioteca ou
    # código colado de uma IA ("" = automático pelo nome; sem combinar, caixa de papelão)
    look_model: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    appearance: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # hierarquia entre modelos (independe dos produtos): a lista do que o modelo pode conter, na ordem de preferência
    # (ex.: o MASTER contém 4 CX-P ou 2 CX-M). Ao aplicar este modelo num produto, vale o 1º conteúdo que o produto já
    # tem; se não tiver nenhum, o 1º da lista é criado nele.
    contents: Mapped[list["PackagingModelContent"]] = relationship(
        foreign_keys="PackagingModelContent.model_id", back_populates="model", cascade="all, delete-orphan",
        passive_deletes=True, order_by="(PackagingModelContent.sort, PackagingModelContent.id)")
    # em que modelos este vai dentro (só leitura): os SKUs que usam este modelo herdam os de fora
    used_in: Mapped[list["PackagingModelContent"]] = relationship(
        foreign_keys="PackagingModelContent.inner_model_id", viewonly=True, order_by="PackagingModelContent.id")

    @property
    def contents_label(self) -> str:
        return " · ".join(f"{c.qty or '?'} × {c.inner_model.code}" for c in self.contents if c.inner_model is not None)


class PackagingModelContent(TenantMixin, Base):
    """Um item do "contém" do modelo de embalagem: `qty` do modelo `inner_model` (vazio = quantos cabem)."""

    __tablename__ = "packaging_model_contents"

    id: Mapped[int] = mapped_column(primary_key=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("packaging_models.id", ondelete="CASCADE"), nullable=False,
                                          index=True)
    inner_model_id: Mapped[int] = mapped_column(ForeignKey("packaging_models.id", ondelete="CASCADE"), nullable=False)
    qty: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    model: Mapped[PackagingModel] = relationship(foreign_keys=[model_id], back_populates="contents")
    inner_model: Mapped[PackagingModel] = relationship(foreign_keys=[inner_model_id])


product_packaging_skips = Table(  # exceções da herança: modelos de fora que o SKU não usa ("Não usar neste SKU")
    "product_packaging_skips",
    Base.metadata,
    Column("product_id", ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
    Column("model_id", ForeignKey("packaging_models.id", ondelete="CASCADE"), primary_key=True),
)


class Product(TenantMixin, TimestampMixin, Base):
    """Cadastro ÚNICO do produto, compartilhado por todas as filiais: o que é do produto em si (SKU, nome, material,
    dimensões e peso). O que muda de filial para filial (endereço padrão, min e max level) fica na política de
    estoque (StockPolicy: produto × filial)."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(60), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Tipo de material geral (ex.: Eletrônico, Químico, Embalagem). Vazio = não informado. A filial pode ter outro
    # (StockPolicy.material_type).
    material_type: Mapped[str] = mapped_column(String(60), nullable=False, default="", server_default="", index=True)
    # condição de armazenagem que o produto exige ("" = ambiente; refrigerado, congelado, controlado)
    storage_condition: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    # faixa que o produto exige (conformidade com as cercas da planta, services/climate): temperatura (°C), umidade
    # máxima (%), proteção da luz e classe de risco. Vazios = sem exigência
    temp_min: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    temp_max: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    rh_max: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    light_protect: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    hazard_class: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    # acondicionamento: "any" (bin ou direto na estrutura), "bin" (exige bin), "direct" (só direto na estrutura, num
    # nível marcado "direto na estrutura": o vão do nível é o contêiner)
    handling: Mapped[str] = mapped_column(String(10), nullable=False, default="any", server_default="any")
    height: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    width: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    length: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    weight: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # unitização do SKU: "branch" (conforme a filial / a rodada) | "never" (sempre unidades soltas)
    unitization: Mapped[str] = mapped_column(String(10), nullable=False, default="branch", server_default="branch")
    # embalagens diferentes por bin: False = sempre a embalagem padrão; True = outra embalagem onde a padrão não serve
    mixed_packs: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # como guardar nas bins que aceitam unidades e caixas: "auto" (caixas inteiras + o resto solto), "units", "cases"
    store_pref: Mapped[str] = mapped_column(String(10), nullable=False, default="auto", server_default="auto")

    packagings: Mapped[list["ProductPackaging"]] = relationship(
        back_populates="product", cascade="all, delete-orphan", passive_deletes=True,
        order_by="(ProductPackaging.sort, ProductPackaging.id)")
    skip_models: Mapped[list[PackagingModel]] = relationship(secondary=product_packaging_skips, passive_deletes=True)

    dimensions: Mapped[Dimensions] = composite("height", "width", "length", "weight")

    policies: Mapped[list["StockPolicy"]] = relationship(
        back_populates="product", cascade="all, delete-orphan", passive_deletes=True
    )
    stock_items: Mapped[list["StockItem"]] = relationship(
        back_populates="product", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:
        return f"<Product {self.sku}>"


packaging_branches = Table(  # filiais em que a embalagem do produto está habilitada (entra na otimização)
    "packaging_branches",
    Base.metadata,
    Column("packaging_id", ForeignKey("product_packagings.id", ondelete="CASCADE"), primary_key=True),
    Column("branch_id", ForeignKey("branches.id", ondelete="CASCADE"), primary_key=True),
)


class ProductPackaging(TenantMixin, TimestampMixin, Base):
    """Embalagem do produto: um modelo de embalagem (as medidas e a tara vêm dele) + quantas unidades vão nele. Um
    produto tem uma lista delas, em hierarquia opcional (a quantidade pode ser de outra embalagem do produto: display
    de 6 un. → caixa com 4 displays → master com 2 caixas). Cada uma é habilitada por filial: só as habilitadas na
    filial entram na otimização dela, na ordem do cadastro (`sort`)."""

    __tablename__ = "product_packagings"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(40), nullable=False, default="", server_default="")  # = código do modelo
    inner_id: Mapped[Optional[int]] = mapped_column(ForeignKey("product_packagings.id", ondelete="SET NULL"),
                                                    nullable=True)
    inner_qty: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    model_id: Mapped[Optional[int]] = mapped_column(ForeignKey("packaging_models.id", ondelete="RESTRICT"),
                                                    nullable=True, index=True)
    weight: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # embalagem cheia (kg), opcional
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    product: Mapped["Product"] = relationship(back_populates="packagings")
    inner: Mapped[Optional["ProductPackaging"]] = relationship(remote_side="ProductPackaging.id")
    model: Mapped[Optional[PackagingModel]] = relationship()
    pallets: Mapped[list["PackagingPallet"]] = relationship(
        back_populates="packaging", cascade="all, delete-orphan", passive_deletes=True,
        order_by="PackagingPallet.id")
    branches: Mapped[list[Branch]] = relationship(secondary=packaging_branches, order_by="Branch.code")

    @property
    def label(self) -> str:
        m = self.model
        return f"{m.code} — {m.name}" if m is not None and m.name and m.name != m.code else (m.code if m else self.name)

    @property
    def branch_ids(self) -> set[int]:
        return {b.id for b in self.branches}

    def units(self, _depth: int = 0) -> Optional[int]:
        """Unidades do produto numa embalagem cheia (multiplica a hierarquia)."""
        if not self.inner_qty or _depth > 10:
            return None
        if self.inner is None:
            return int(self.inner_qty)
        inner = self.inner.units(_depth + 1)
        return int(self.inner_qty) * inner if inner else None


class PackagingPallet(TenantMixin, TimestampMixin, Base):
    """Paletização da embalagem num tipo de palete (tipo de bin com Armazena em = palete): caixas por camada (lastro)
    × camadas. Várias por embalagem (paletes diferentes, ou o mesmo palete baixo e alto)."""

    __tablename__ = "packaging_pallets"

    id: Mapped[int] = mapped_column(primary_key=True)
    packaging_id: Mapped[int] = mapped_column(ForeignKey("product_packagings.id", ondelete="CASCADE"), nullable=False,
                                              index=True)
    pallet_type_id: Mapped[int] = mapped_column(ForeignKey("bin_types.id", ondelete="CASCADE"), nullable=False)
    layer: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    layers: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    packaging: Mapped[ProductPackaging] = relationship(back_populates="pallets")
    pallet_type: Mapped["BinType"] = relationship()


class StockPolicy(TenantMixin, TimestampMixin, Base):
    """Política de estoque do produto NA FILIAL: endereço padrão (onde o produto normalmente fica nessa filial) e
    níveis de estoque (min e max level, em unidades). Um registro por (filial, produto); o cadastro do produto é o
    mesmo para todas as filiais."""

    __tablename__ = "stock_policies"
    __table_args__ = (UniqueConstraint("branch_id", "product_id", name="uq_policy_branch_product"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    default_location_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("storage_locations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    min_level: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    max_level: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # Tipo de material do produto NESTA filial. Vazio = o tipo geral do produto (Product.material_type).
    material_type: Mapped[str] = mapped_column(String(60), nullable=False, default="", server_default="")

    product: Mapped["Product"] = relationship(back_populates="policies")
    branch: Mapped[Branch] = relationship()
    default_location: Mapped[Optional[StorageLocation]] = relationship()


# --------------------------------------------------------------------------- #
# Saldo físico
# --------------------------------------------------------------------------- #
class StockItem(TenantMixin, TimestampMixin, Base):
    __tablename__ = "stock_items"
    __table_args__ = (UniqueConstraint("product_id", "location_id", name="uq_stock_product_location"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    location_id: Mapped[int] = mapped_column(
        ForeignKey("storage_locations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    quantity: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False, default=Decimal("0"))

    product: Mapped[Product] = relationship(back_populates="stock_items")
    location: Mapped[StorageLocation] = relationship(back_populates="stock_items")


class UnaddressedStock(TenantMixin, TimestampMixin, Base):
    """Saldo que ficou SEM ENDEREÇO: o endereço foi excluído com o saldo dentro (confirmado pelo usuário). Fica aqui,
    com o código do endereço antigo, até ser endereçado de novo (vira saldo num endereço) ou descartado — tela Saldos
    sem endereço e Pendências de cadastro no Painel."""

    __tablename__ = "unaddressed_stock"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(ForeignKey("warehouses.id", ondelete="SET NULL"), nullable=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False, default=Decimal("0"))
    former_address: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    note: Mapped[str] = mapped_column(String(200), nullable=False, default="")

    product: Mapped[Product] = relationship()
    branch: Mapped[Branch] = relationship()
    warehouse: Mapped[Optional[Warehouse]] = relationship()


# --------------------------------------------------------------------------- #
# Conteúdo de cada bin física
# --------------------------------------------------------------------------- #
class BinContent(TenantMixin, TimestampMixin, Base):
    """O que está dentro de cada bin física de um endereço.

    Uma bin física é identificada por (endereço, tipo, nº): a 2ª CX-M do endereço = (loc, CX-M, 2).
    A numeração segue a ordem das bins do endereço (primeiro as do nível do próprio endereço, depois as de
    níveis extras). O saldo do endereço continua em StockItem; aqui fica a divisão desse saldo pelas bins.
    `presumed` = distribuição calculada automaticamente pelo sistema (o usuário não informou);
    False = informada pelo usuário, pela importação ou por um plano aplicado.
    """

    __tablename__ = "bin_contents"
    __table_args__ = (UniqueConstraint("location_id", "bin_type_id", "seq", "product_id", name="uq_bin_content"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("storage_locations.id", ondelete="CASCADE"), nullable=False, index=True)
    bin_type_id: Mapped[int] = mapped_column(ForeignKey("bin_types.id", ondelete="CASCADE"), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False, default=Decimal("0"))
    presumed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    product: Mapped["Product"] = relationship()
    bin_type: Mapped[BinType] = relationship()



# --------------------------------------------------------------------------- #
# Projeto de filial nova (greenfield): modelos de estrutura e projetos
# --------------------------------------------------------------------------- #
class StructurePiece(TenantMixin, TimestampMixin, Base):
    """Peça de estrutura (montante, longarina, prateleira, braço…): o que se compra, desmonta e remonta. A mesma
    peça pode entrar na composição de vários tipos de estrutura (peças compartilhadas)."""

    __tablename__ = "structure_pieces"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    cost: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # custo por peça (R$, opcional)
    notes: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")

    @property
    def label(self) -> str:
        return f"{self.code} - {self.name}"


class StructureKind(TenantMixin, TimestampMixin, Base):
    """Tipo de estrutura (Estante, Porta-palete, Palete no chão…), cadastrado pelo usuário: a composição de peças
    (por módulo e por nível), o passo da furação dos montantes e a espessura do nível (opcionais, usados na
    recomposição dos níveis) e a aparência no 3D (modelo da biblioteca ou código gerado por IA)."""

    __tablename__ = "structure_kinds"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), nullable=False)
    floor: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")  # paletes no piso
    pitch_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # passo da furação (cm)
    # módulos vizinhos (encostados, do mesmo tipo e profundidade) compartilham a lateral (colunas / quadro de
    # montantes): N módulos seguidos usam N + 1 laterais em vez de 2N (peças "por lateral" da composição)
    shared_sides: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # módulos por equipamento (freezer de 3 portas = 3): no 3D, N módulos vizinhos do tipo formam um equipamento só,
    # com as peças "each_unit" desenhadas uma vez sobre o conjunto; vazio = cada módulo é uma estrutura (só o desenho)
    unit_modules: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    beam_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # espessura do nível (cm)
    # largura da coluna / montante (cm), por fora da frente útil; vazio = a das laterais do desenho 3D
    column_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    look_model: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    appearance: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    notes: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    # condição de armazenagem ("" = ambiente; refrigerado, congelado, controlado): só recebe SKUs da mesma condição
    condition: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    # porta na frente do módulo: "" = sem porta | "swing" (de giro: precisa de espaço para abrir) | "sliding" (de correr)
    door_type: Mapped[str] = mapped_column(String(10), nullable=False, default="", server_default="")
    door_leaves: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")  # 1 ou 2 folhas
    door_hinge: Mapped[str] = mapped_column(String(5), nullable=False, default="left", server_default="left")
    door_angle: Mapped[int] = mapped_column(Integer, nullable=False, default=90, server_default="90")  # 90 ou 180°
    door_time_s: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # abrir + fechar (s)

    pieces: Mapped[list["StructureKindPiece"]] = relationship(back_populates="kind", cascade="all, delete-orphan",
                                                              order_by="StructureKindPiece.id")


class StructureKindPiece(TenantMixin, Base):
    """Peça na composição de um tipo de estrutura: `qty` por módulo (montantes) ou por nível (longarinas)."""

    __tablename__ = "structure_kind_pieces"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind_id: Mapped[int] = mapped_column(ForeignKey("structure_kinds.id", ondelete="CASCADE"), nullable=False, index=True)
    piece_id: Mapped[int] = mapped_column(ForeignKey("structure_pieces.id", ondelete="RESTRICT"), nullable=False, index=True)
    qty: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)
    per: Mapped[str] = mapped_column(String(10), nullable=False, default="module", server_default="module")
    color: Mapped[Optional[str]] = mapped_column(String(7), nullable=True)  # cor da peça no 3D (#rrggbb)

    kind: Mapped["StructureKind"] = relationship(back_populates="pieces")
    piece: Mapped["StructurePiece"] = relationship()


class StructureType(TenantMixin, TimestampMixin, Base):
    """Modelo de estrutura (estante, porta-palete, flow rack...): a especificação de um MÓDULO com frente,
    profundidade, altura total, nº de níveis e vão útil por nível (cm). Usada no projeto de filial nova."""

    __tablename__ = "structure_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False, default="", server_default="")  # nome do tipo
    kind_id: Mapped[Optional[int]] = mapped_column(ForeignKey("structure_kinds.id", ondelete="RESTRICT"), nullable=True,
                                                   index=True)
    width: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)  # frente do módulo (cm, útil)
    depth: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)  # profundidade (cm)
    height: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)  # altura total (cm)
    levels: Mapped[int] = mapped_column(Integer, nullable=False)
    level_height: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)  # vão útil de cada nível (cm)
    max_load: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # carga máx. por nível (kg)
    cost: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)  # custo por módulo (R$)
    # zona de ouro (opcional): faixa de altura, a partir do piso, mais ergonômica para pegar itens (cm)
    golden_from: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    golden_to: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # altura da base do 1º nível a partir do piso (cm; 0 = no chão) e vão de cada nível, de baixo para cima (cm;
    # vazio = o mesmo vão útil em todos)
    first_level_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    level_heights: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    notes: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    # aparência no 3D: agora no tipo de estrutura (colunas antigas, migradas para o tipo na inicialização)
    look_model: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    appearance: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    kind_ref: Mapped[Optional["StructureKind"]] = relationship(foreign_keys=[kind_id])

    def vaos(self) -> list[float]:
        """Vão de cada nível (cm), de baixo para cima."""
        hs = [float(v) for v in (self.level_heights or []) if v]
        return [hs[i] if i < len(hs) else float(self.level_height) for i in range(int(self.levels))]

    @property
    def label(self) -> str:
        return f"{self.code} - {self.name}"


class RecompositionLog(TenantMixin, TimestampMixin, Base):
    """Recomposição das estruturas aplicada a um depósito (services/recompose): o estado anterior das estantes
    alteradas (estrutura, vão e capacidades de cada nível) e os níveis criados, para desfazer."""

    __tablename__ = "recomposition_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(ForeignKey("warehouses.id", ondelete="CASCADE"), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    undone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")


class SiteProject(TenantMixin, TimestampMixin, Base):
    """Projeto de uma filial nova: dimensões do imóvel, estruturas candidatas, demanda e parâmetros.
    Tudo fica em `config` (JSON) para o projeto poder evoluir sem migrações."""

    __tablename__ = "site_projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class BayStructure(TenantMixin, TimestampMixin, Base):
    """Modelo de estrutura de uma estante (Corredor + Estante) de um depósito existente: a estante é um
    módulo daquele tipo (frente, profundidade, nº de níveis e vão). Usada para preencher a capacidade e o vão
    dos níveis, desenhar o mapa e projetar filiais novas."""

    __tablename__ = "bay_structures"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("warehouses.id", ondelete="CASCADE"), nullable=True, index=True
    )
    aisle: Mapped[str] = mapped_column(String(20), nullable=False)
    bay: Mapped[str] = mapped_column(String(20), nullable=False)
    structure_type_id: Mapped[int] = mapped_column(
        ForeignKey("structure_types.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # altura do 1º nível nesta estante (cm), quando ela foi montada diferente da estrutura (vazio = a da estrutura)
    first_level_cm: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    # folgas usadas no cálculo da capacidade dos níveis: {"top_gap": cm, "side_gap": cm, "fill": 0–1}
    # (vazio = 5 cm acima da bin, sem folga lateral, frente inteira)
    cap_params: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # palete no chão: paletes lado a lado na frente da estante (a frente útil é a do modelo × esta quantidade) e
    # camadas de paletes empilhados (vazio = os níveis do modelo)
    pallets_wide: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    pallet_layers: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    structure_type: Mapped[StructureType] = relationship()


Index(
    "uq_bay_structure_physical",
    BayStructure.branch_id,
    func.coalesce(BayStructure.warehouse_id, 0),
    BayStructure.aisle,
    BayStructure.bay,
    unique=True,
)


class LockReason(TenantMixin, TimestampMixin, Base):
    """Motivo de uma estante travada (posição fixa ou não recompor): "cravada no chão", "câmara com tomadas"…"""

    __tablename__ = "lock_reasons"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    notes: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")


class MaterialTypeRule(TenantMixin, TimestampMixin, Base):
    """Regra de um tipo de material (o texto do tipo no produto ou na filial; "" = sem tipo). Tipo sem regra
    gravada permite aumentar o max level (services.material_service.blocked_materials)."""

    __tablename__ = "material_type_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False, default="", server_default="")
    allow_increase: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class StandardMeasure(TenantMixin, TimestampMixin, Base):
    """Medida padrão da empresa (A x L x C da unidade e, se quiser, o peso): as medidas que se repetem nos SKUs. Viram
    botões na coleta de medidas e atalhos nas medidas em lote. `uses` é o contador antigo de aplicações na coleta (não é
    mais mostrado): a coluna Usos da tela é a contagem real dos SKUs com a medida (services.standard_measures.usage)."""

    __tablename__ = "standard_measures"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, default="", server_default="")
    height: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)
    width: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)
    length: Mapped[Decimal] = mapped_column(DecimalType(4), nullable=False)
    weight: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    uses: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class BayLock(TenantMixin, TimestampMixin, Base):
    """Estante (Corredor + Estante) travada: `fixed_position` = não sai do lugar (rearranjo, editor da planta, planta
    gerada); `no_recompose` = a recomposição das estruturas não mexe nela (níveis e estrutura)."""

    __tablename__ = "bay_locks"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("warehouses.id", ondelete="CASCADE"), nullable=True, index=True
    )
    aisle: Mapped[str] = mapped_column(String(20), nullable=False)
    bay: Mapped[str] = mapped_column(String(20), nullable=False)
    fixed_position: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    no_recompose: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    reason_id: Mapped[Optional[int]] = mapped_column(ForeignKey("lock_reasons.id", ondelete="RESTRICT"), nullable=True,
                                                     index=True)

    reason: Mapped[Optional[LockReason]] = relationship()


Index(
    "uq_bay_lock_physical",
    BayLock.branch_id,
    func.coalesce(BayLock.warehouse_id, 0),
    BayLock.aisle,
    BayLock.bay,
    unique=True,
)


class BranchLayout(TenantMixin, TimestampMixin, Base):
    """Planta desenhada de um depósito existente (filial + armazém): o imóvel, as fileiras de estantes (cada uma com
    um corredor/rua e o lado dos números — ímpares, pares ou todos), os obstáculos e o ponto de referência da
    separação. Guardada em `data` (JSON, cm); a geometria é montada em services/branch_layout.py e usada na caminhada
    da posição pela saída, no simulador de trajeto e no 3D da filial."""

    __tablename__ = "branch_layouts"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("warehouses.id", ondelete="CASCADE"), nullable=True, index=True
    )
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


Index("uq_branch_layout_scope", BranchLayout.branch_id, func.coalesce(BranchLayout.warehouse_id, 0), unique=True)


class PickHistory(TenantMixin, TimestampMixin, Base):
    """Histórico de saídas de uma filial existente (resumo de uma planilha de pedidos ou da coluna Saída), usado na
    posição dos SKUs (slotting) dos modos Por endereço e Pool. Guarda só o resumo em `data` (JSON): linhas de pedido e
    unidades por SKU e os pares de SKUs que saem juntos (o arquivo bruto não fica no sistema)."""

    __tablename__ = "pick_histories"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, unique=True,
                                           index=True)
    filename: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # saídas por dia de cada SKU (services/demand_rate.py), para a média da cobertura; None = histórico sem data ou
    # salvo antes de elas serem guardadas. Só é lida quando usada: pode ser bem maior que `data`
    flow: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True, deferred=True)


class OptimizationRun(TenantMixin, TimestampMixin, Base):
    """Resultado de uma otimização guardado para consulta e comparação: modo ("address" | "pool" | "site"), os
    parâmetros usados, os indicadores e os detalhes (linhas da tabela, limitadas). Gravado automaticamente a cada
    execução; a mesma execução (mesmos parâmetros e mesmos dados, `key`) não é duplicada."""

    __tablename__ = "optimization_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    branch_id: Mapped[Optional[int]] = mapped_column(ForeignKey("branches.id", ondelete="SET NULL"), nullable=True, index=True)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("site_projects.id", ondelete="SET NULL"), nullable=True,
                                                      index=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    url: Mapped[str] = mapped_column(String(2000), nullable=False, default="")  # para reabrir com os mesmos parâmetros
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    branch: Mapped[Optional[Branch]] = relationship()



class OptimizationApply(TenantMixin, TimestampMixin, Base):
    """Uma aplicação da Otimização por endereço ou do Pool (services/apply_log): indicadores medidos no cadastro antes
    e depois de gravar, os previstos pela rodada e, para desfazer, o estado anterior (e o gravado) só dos endereços,
    produtos e níveis que a aplicação mudou."""

    __tablename__ = "optimization_applies"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id: Mapped[Optional[int]] = mapped_column(ForeignKey("optimization_runs.id", ondelete="SET NULL"), nullable=True,
                                                  index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    user_name: Mapped[str] = mapped_column(String(150), nullable=False, default="", server_default="")
    n_scope: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    n_locations: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    n_products: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    snap_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    planned: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # indicadores previstos pela rodada
    measured: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)  # {"before": {...}, "after": {...}}
    changes: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)  # None = cópia descartada
    undone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    undone_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    undone_by: Mapped[str] = mapped_column(String(150), nullable=False, default="", server_default="")

    branch: Mapped[Branch] = relationship()


class PlanExecution(TenantMixin, TimestampMixin, Base):
    """Execução de um plano, passo a passo (services/plan_exec): o Aplicar das otimizações só cria a lista de passos, e cada
    passo apontado como feito grava a parte dele no cadastro. Ao terminar, vira uma aplicação (OptimizationApply) ou
    uma recomposição (RecompositionLog), que é o que se desfaz de uma vez."""

    __tablename__ = "plan_executions"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)  # plan_exec.KINDS
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open", server_default="open", index=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_id: Mapped[Optional[int]] = mapped_column(ForeignKey("warehouses.id", ondelete="CASCADE"), nullable=True)
    run_id: Mapped[Optional[int]] = mapped_column(ForeignKey("optimization_runs.id", ondelete="SET NULL"), nullable=True)
    apply_id: Mapped[Optional[int]] = mapped_column(ForeignKey("optimization_applies.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    user_name: Mapped[str] = mapped_column(String(150), nullable=False, default="", server_default="")
    touches: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # o que ela pode mudar: "L<endereço>"…
    bins: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)  # bins de cada endereço agora (plan_exec)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    branch: Mapped[Branch] = relationship()


class PlanStep(TenantMixin, TimestampMixin, Base):
    """Um passo da execução de um plano: o que mostrar, o que ele grava (`ops`), de quais passos depende (`after`), quem está
    com ele agora e, depois de feito, o que mudou no cadastro (`changes`), para desfazer."""

    __tablename__ = "plan_steps"
    __table_args__ = (UniqueConstraint("execution_id", "n", name="uq_plan_steps_execution_n"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_id: Mapped[int] = mapped_column(ForeignKey("plan_executions.id", ondelete="CASCADE"), nullable=False, index=True)
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    view: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)  # ação, origem, destino, SKU, quantidade, textos
    ops: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    after: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # nº dos passos que precisam vir antes
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending", server_default="pending")
    reason: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    found_qty: Mapped[Optional[Decimal]] = mapped_column(DecimalType(4), nullable=True)
    claim_key: Mapped[str] = mapped_column(String(40), nullable=False, default="", server_default="")  # aparelho
    claim_name: Mapped[str] = mapped_column(String(150), nullable=False, default="", server_default="")
    claim_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    done_key: Mapped[str] = mapped_column(String(40), nullable=False, default="", server_default="")
    done_by: Mapped[str] = mapped_column(String(150), nullable=False, default="", server_default="")
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    order_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")  # ordem em que foi feito
    changes: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)


class AppSetting(TenantMixin, TimestampMixin, Base):
    """Configuração do sistema (chave -> valor em JSON), ex.: ordenação dos códigos de endereço."""

    __tablename__ = "app_settings"

    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True,
                                            default=tenancy.for_insert)
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, nullable=True)


# --------------------------------------------------------------------------- #
# Usuários e sessões (autenticação)
# --------------------------------------------------------------------------- #
class User(TimestampMixin, Base):
    """Usuário do sistema. A senha fica só como hash (PBKDF2-SHA256, ver services/auth.py). `tour_seen` guarda os
    tours do guia já vistos ({id do tour: "done" | "seen"}) e `prefs` as preferências do usuário (ex.: convite do
    guia escondido)."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(60), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False, default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # antigo: admin passou para UserCompany
    is_superadmin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")  # cria empresas
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    tour_seen: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    prefs: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)


class UserSession(TimestampMixin, Base):
    """Sessão de login: o navegador guarda o token no cookie; o banco guarda só o hash dele (SHA-256)."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # empresa escolhida nesta sessão (seletor do menu do usuário)
    company_id: Mapped[Optional[int]] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), nullable=True)


# códigos únicos por empresa (duas empresas podem ter o mesmo SKU, filial, armazém...)
Index("uq_branches_company_code", Branch.company_id, Branch.code, unique=True)
Index("uq_warehouses_company_code", Warehouse.company_id, Warehouse.code, unique=True)
Index("uq_bin_types_company_code", BinType.company_id, BinType.code, unique=True)
Index("uq_packaging_models_company_code", PackagingModel.company_id, PackagingModel.code, unique=True)
Index("uq_products_company_sku", Product.company_id, Product.sku, unique=True)
Index("uq_structure_pieces_company_code", StructurePiece.company_id, StructurePiece.code, unique=True)
Index("uq_structure_types_company_code", StructureType.company_id, StructureType.code, unique=True)
Index("uq_structure_kinds_company_name", StructureKind.company_id, StructureKind.name, unique=True)
Index("uq_lock_reasons_company_name", LockReason.company_id, LockReason.name, unique=True)
