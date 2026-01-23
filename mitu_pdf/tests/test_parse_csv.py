# tests/test_parse_csv.py
from app.services.estimate_builder import parse_csv



def test_header_csv():
    b = (
        "item_name,quantity,unit_price,unit,note\n"
        "Webサイト制作,1,300,式,備考\n"
    ).encode("utf-8")
    r = parse_csv(b)

    assert len(r.rows) == 1
    assert r.rows[0]["item_name"] == "Webサイト制作"
    assert r.rows[0]["quantity"] == "1"
    assert r.rows[0]["unit_price"] == "300"


def test_no_header_csv():
    b = "Webサイト制作,1,300,式,備考\n".encode("utf-8")
    r = parse_csv(b)

    assert len(r.rows) == 1
    assert r.rows[0]["item_name"] == "Webサイト制作"
    # ヘッダ無し警告が出ていること（文言は多少変えてOK）
    assert any("ヘッダ" in w for w in r.warnings)


def test_single_cell_csv():
    # 1列として読ませるため、行全体をダブルクォートで包む
    b = (
        '"item_name,quantity,unit_price,unit,note"\n'
        '"Webサイト制作,1,300,式,備考"\n'
    ).encode("utf-8")
    r = parse_csv(b)

    assert len(r.rows) == 1
    assert any("1セルCSV" in w for w in r.warnings)
    assert r.rows[0]["unit_price"] == "300"

def test_number_like_formatting_warning():
    b = (
        "item_name,quantity,unit_price,unit,note\n"
        '作業費,1,"¥1,200",式,\n'
    ).encode("utf-8")

    r = parse_csv(b)

    assert len(r.rows) == 1
    assert r.rows[0]["unit_price"] == "1200"
    assert any("整形" in w for w in r.warnings)



def test_number_like_unparseable_warning():
    # 数値として解釈できない入力が警告対象になること
    b = (
        "item_name,quantity,unit_price,unit,note\n"
        "作業費,1,abc,式,\n"
    ).encode("utf-8")

    r = parse_csv(b)

    assert len(r.rows) == 1
    # unit_price は最終的に safe_int で 0 になる可能性があるので、ここは rows ではなく warnings を見る
    assert any(("解釈でき" in w or "数値" in w) and ("単価" in w or "unit_price" in w) for w in r.warnings)
