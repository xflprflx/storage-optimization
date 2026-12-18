"""Botão "Copiar JSON": o script entra em todas as telas e os textos dele estão no catálogo de tradução."""
import json
from pathlib import Path


def test_copy_json_script_is_loaded(client):
    for url in ("/products", "/branches", "/bin-types/new", "/settings"):
        r = client.get(url)
        assert r.status_code == 200 and "/static/copy_json.js" in r.text, url
    js = Path("static/copy_json.js").read_text(encoding="utf-8")
    assert "nkCopyJson" in js and "navigator.clipboard" in js
    msgs = json.loads(Path("locales/messages.json").read_text(encoding="utf-8"))
    for s in ("Copiar JSON", "Copiado!", "Não foi possível copiar"):
        assert s in msgs
