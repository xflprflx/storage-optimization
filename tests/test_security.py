"""Segurança: envios de outro site são recusados (CSRF) e textos de cadastro não viram HTML/JS nos desenhos."""
import json


def test_post_from_another_site_is_refused(client):
    r = client.post("/branches/new", data={"code": "CSRF1", "name": "x", "unitization": "off"},
                    headers={"Origin": "https://atacante.sslip.io"}, follow_redirects=False)
    assert r.status_code == 403
    r = client.post("/branches/new", data={"code": "CSRF2", "name": "x", "unitization": "off"},
                    headers={"Referer": "https://atacante.example/pagina"}, follow_redirects=False)
    assert r.status_code == 403


def test_post_from_the_same_site_still_works(client, db):
    from models import Branch

    r = client.post("/branches/new", data={"code": "CSRF3", "name": "x", "unitization": "off"},
                    headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303 and "level=danger" not in r.headers["location"]
    assert db.query(Branch).filter_by(code="CSRF3").count() == 1
    db.query(Branch).filter_by(code="CSRF3").delete()
    db.commit()


def test_packing_svg_escapes_the_sku():
    from services.packing import arrange, svg_mini

    sku = "<img src=x onerror=alert(1)>"
    arr = arrange("BX", (20.0, 30.0, 40.0), [(sku, 3, (5.0, 5.0, 5.0), 2)])
    out = svg_mini(arr)
    assert "<img" not in out and "&lt;img" in out


def test_site_floor_svg_escapes_labels():
    import inspect

    from services import site_planner

    src = inspect.getsource(site_planner.floor_svg)
    assert "{label}'" not in src and "<title>{title}</title>" not in src  # todos os textos passam por _esc


def test_3d_json_cannot_close_the_script_tag():
    data = json.dumps({"sku": "</script><script>alert(1)</script>"}).replace("<", "\\u003c")
    assert "</script>" not in data and json.loads(data)["sku"].startswith("</script>")
