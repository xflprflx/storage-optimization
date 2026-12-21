"""3D da planta: malha instanciada sem itens não pode deixar a instância 0 com a matriz identidade (cubo de 1 m)."""
import re
from pathlib import Path


def test_instanced_meshes_with_max1_set_their_real_count():
    """Cada InstancedMesh criada com Math.max(1, n) precisa de count = n (ou count definido depois): sem isso, uma
    planta sem bins, sem saldos ou sem caixas nos paletes desenha um cubo branco de 1 m no canto (0, 0)."""
    src = (Path(__file__).resolve().parent.parent / "templates" / "site" / "view3d.html").read_text(encoding="utf-8")
    made = re.findall(r"const (\w+) = new THREE\.InstancedMesh\([^;]*Math\.max\(1,", src)
    assert {"bins", "loads", "stockMesh", "binsPick", "divs", "gold"} <= set(made)
    for name in made:
        assert re.search(rf"\b{name}\.count = ", src), f"{name} sem count: a instância 0 vira um cubo de 1 m"
