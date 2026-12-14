"""
Importações com "analisar caso a caso" (endereço genérico junto com os sub-endereços dele): as linhas que só
esbarram na hierarquia não são gravadas na hora — ficam guardadas (cabeçalho, linhas originais, mapeamento e
opções) num arquivo em /uploads e aparecem numa tabela no fim da importação. Para cada linha (ou várias de uma
vez) o usuário decide: Permitir (a linha é importada de novo com a opção "permitir") ou Não permitir (descartada).
O arquivo some quando não sobra nenhuma linha, ou com a limpeza dos uploads (24 h).
"""
from __future__ import annotations

import csv
import json
import re
import uuid
from pathlib import Path
from typing import Optional

from services.file_reader import UPLOAD_DIR
from services.i18n import _

_ID_RE = re.compile(r"^[a-f0-9]{32}$")


def _path(pid: str) -> Path:
    if not pid or not _ID_RE.match(pid):
        raise ValueError(_("Pendências não encontradas (expiradas). Importe o arquivo de novo."))
    return UPLOAD_DIR / f"{pid}.pending.json"


def save(kind: str, company: Optional[int], filename: str, headers: list[str], mapping: dict, qty_cols: list[int],
         opts: dict, pending: list[dict]) -> str:
    pid = uuid.uuid4().hex
    rows = [{"line": p["line"], "address": p["address"], "msg": p["msg"], "row": [str(c) for c in p["row"]]}
            for p in pending]
    data = {"kind": kind, "company": company, "filename": filename, "headers": [str(h) for h in headers],
            "mapping": mapping, "qty_cols": qty_cols, "opts": opts, "rows": rows}
    _path(pid).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return pid


def load(pid: str, kind: str, company: Optional[int]) -> dict:
    p = _path(pid)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(_("Pendências não encontradas (expiradas). Importe o arquivo de novo."))
    if data.get("kind") != kind or data.get("company") != company:
        raise ValueError(_("Pendências não encontradas (expiradas). Importe o arquivo de novo."))
    return data


def store(pid: str, data: dict) -> None:
    """Grava o que sobrou; sem linhas, apaga o arquivo."""
    p = _path(pid)
    if data["rows"]:
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    else:
        p.unlink(missing_ok=True)


def write_csv(data: dict, rows: list[dict]) -> Path:
    """CSV temporário (com o cabeçalho original) só com as linhas escolhidas, para reimportar."""
    path = UPLOAD_DIR / f"{uuid.uuid4().hex}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";", quoting=csv.QUOTE_ALL)
        w.writerow(data["headers"])
        for r in rows:
            w.writerow(r["row"])
    return path


def remap_lines(result, lines: list[int]) -> None:
    """As linhas do CSV temporário (2, 3, …) voltam a ser as linhas do arquivo original."""
    def orig(n: int) -> int:
        return lines[n - 2] if 2 <= n < len(lines) + 2 else n

    result.errors = [(orig(n), m) for n, m in result.errors]
    if hasattr(result, "warnings"):
        result.warnings = [(orig(n), m) for n, m in result.warnings]
