# estimate_builder.py
from __future__ import annotations

import csv
from datetime import date
from io import StringIO

import io
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from typing import Any, Dict, List, Tuple

# アプリ側で最終的に欲しいキー（あなたのPDF生成が期待する形に合わせて調整してOK）
CANONICAL_FIELDS = ["item_name", "quantity", "unit_price", "unit", "note"]

# ヘッダの表記ゆれ対応（必要に応じて増やしてOK）
HEADER_SYNONYMS = {
    "item_name": {"item_name", "name", "item", "品名", "品目", "名称", "内容", "作業内容"},
    "quantity": {"quantity", "qty", "count", "数量", "個数", "数"},
    "unit_price": {"unit_price", "price", "unitprice", "単価", "金額", "単価(円)"},
    "unit": {"unit", "uom", "単位"},
    "note": {"note", "remarks", "memo", "備考", "メモ"},
}


@dataclass
class ParseResult:
    rows: List[Dict[str, Any]]
    warnings: List[str]

@dataclass(frozen=True)
class HeaderDefaults:
    # 宛先・見積基本
    to_name: str = ""
    to_honorific: str = "御中" 
    subject: str = "御見積"
    issue_date: str = ""         # 空なら「今日」を使う運用なら空でOK
    valid_until: str = ""        # 任意
    estimate_no: str = ""        # 任意（将来自動採番するなら空でOK）

    # 発行元
    from_name: str = "株式会社サンプル"
    from_address: str = "〒000-0000 東京都◯◯区◯◯ 1-2-3"
    from_email: str = "info@example.com"
    from_phone: str = "03-0000-0000"
    from_dept: str = ""
    from_staff: str = ""

    # 条件・備考
    payment_terms: str = "月末締め翌月末払い"
    other_notes: str = ""


# フォームで扱う項目はここだけを編集すればOK（AIデザインしても name が一致すれば動く）
HEADER_FIELDS: List[str] = [
    "to_name",
    "to_honorific",
    "subject",
    "issue_date",
    "valid_until",
    "estimate_no",
    "from_name",
    "from_address",
    "from_email",
    "from_phone",
    "from_dept",
    "from_staff",
    "payment_terms",
    "other_notes",
]

DEFAULT_HEADER = HeaderDefaults()


def has_fix_recommendation(warnings: list[str]) -> bool:
    """
    warnings: ["[情報] ...", "[確認推奨] ...", "[修正推奨] ..."] のような文字列配列
    """
    if not warnings:
        return False
    return any(w.startswith("[修正推奨]") for w in warnings)



def _normalize_text(s: str) -> str:
    # 改行は残しつつ前後だけ整形
    return s.strip()


def _validate_minimal(overrides: Dict[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """CSV warningsとは別枠の、画面向けゆるバリデーション（厳しくしない）"""
    warns: List[str] = []

    email = overrides.get("from_email", "")
    if email and "@" not in email:
        warns.append("[確認推奨] メールアドレスの形式が不自然です。")

    phone = overrides.get("from_phone", "")
    if phone and not re.fullmatch(r"[0-9+\-() ]{6,30}", phone):
        warns.append("[確認推奨] 電話番号の形式が不自然です。")

    # 長文は暴走防止だけ（必要なら調整）
    for k in ["other_notes", "from_address"]:
        if overrides.get(k, "") and len(overrides[k]) > 2000:
            warns.append(f"[修正推奨] {k} が長すぎます（2000文字超）。2000文字に切り詰めました。")
            overrides[k] = overrides[k][:2000]

    return overrides, warns


def build_header_override(form: Any, defaults: HeaderDefaults = DEFAULT_HEADER) -> Tuple[Dict[str, str], Dict[str, str], List[str]]:
    """
    returns:
      header_override: デフォルトを「空でない入力」で上書きした最終ヘッダ
      form_data: 入力保持用（空含む）
      ui_warnings: 画面表示用のゆる警告（CSV warningsとは別）
    """
    form_data: Dict[str, str] = {}
    header_override: Dict[str, str] = {}

    for key in HEADER_FIELDS:
        raw = form.get(key, "")
        raw = "" if raw is None else str(raw)
        value = _normalize_text(raw)

        form_data[key] = value

        default_val = getattr(defaults, key, "")
        header_override[key] = value if value != "" else default_val

    header_override, ui_warnings = _validate_minimal(header_override)
    return header_override, form_data, ui_warnings


def _safe_int(v: Any) -> int:
    """
    数字っぽい文字列を int にする。
    "", None, "¥1,200", "1,200円", " 300 " などをある程度吸収。
    """
    if v is None:
        return 0
    s = str(v).strip()
    if s == "":
        return 0

    # よくある表記ゆれ除去
    s = s.replace(",", "")
    s = s.replace("¥", "").replace("￥", "").replace("円", "")

    try:
        # "3.0" みたいなのも来たら int化
        return int(float(s))
    except Exception:
        return 0


def parse_csv(csv_bytes: bytes) -> ParseResult:
    """
    雑なCSVでも items(list[dict]) に落とし込むためのパーサ。
    - UTF-8 BOM / 改行コード混在に対応
    - 区切り文字がカンマ/タブ/セミコロンでも対応（sniff + fallback）
    - 1セルCSV（1列しかないが中身が "a,b,c" みたいなやつ）を救う
    - ヘッダ有無を推定し、無ければ CANONICAL_FIELDS に位置対応
    """
    warnings: List[str] = []
    text = _decode_bytes(csv_bytes)

    # 空っぽ対策
    if not text.strip():
        return ParseResult(rows=[], warnings=["CSVが空です。"])

    # Windows系の謎文字対策：タブが混ざる・全角スペースなど
    text = text.replace("\u3000", " ")

    # まずは “行として読む” （csvモジュールに任せる前に、Snifferのため）
    sample = text[:5000]

    delimiter = _detect_delimiter(sample)

    # csv.reader で素直に読む
    rows_raw = _read_csv_rows(text, delimiter)

    # 空行を除去
    rows_raw = [r for r in rows_raw if any((c or "").strip() for c in r)]

    if not rows_raw:
        return ParseResult(rows=[], warnings=["CSVに有効な行が見つかりませんでした。"])

    # 1セルCSV救済：全行が1列で、その中に delimiter候補が含まれるなら “再分割”
    # 例: ["item_name,quantity,unit_price,unit,note"] だけで渡ってくるケース
    if _looks_like_single_cell_csv(rows_raw):
        rescued = _resplit_single_cell_rows(rows_raw)
        if rescued:
            warnings.append("[情報] 1セルCSVとして検出したため、カンマ等で再分割して読み込みました。")
            rows_raw = rescued

    # ヘッダ判定
    header_row = rows_raw[0]
    has_header, header_map = _infer_header(header_row)

    if has_header:
        unknown_cols = []
        for i, col in enumerate(header_row):
            col_norm = (col or "").strip().lower()
            # header_map に入ってない = テンプレ外として無視される列
            if i not in header_map and col_norm:
                unknown_cols.append(col.strip())

        if unknown_cols:
            warnings.append(f"[確認推奨] テンプレ外の列が含まれていたため無視しました（{', '.join(unknown_cols)}）。")


    if has_header:
        data_rows = rows_raw[1:]
        normalized = _normalize_with_header(data_rows, header_map, warnings)
    else:
        data_rows = rows_raw
        warnings.append("[確認推奨] ヘッダ行が見つからなかったため、列順で読み込みました。")
        normalized = _normalize_without_header(data_rows, warnings)

    # 最後の掃除（型変換・空行落とし）
    start_row_no = 2 if has_header else 1

    summary = {
        "bad_unit_price": [],
        "bad_quantity": [],
        "empty_item_name": [],
    }

    cleaned = []
    for idx, r in enumerate(normalized, start=start_row_no):
        r2 = _postprocess_row(r, warnings, row_no=idx, summary=summary)
        if r2 and any(str(v).strip() for v in r2.values() if v is not None):
            cleaned.append(r2)


    def _fmt_rows(nums):
        return ", ".join(map(str, nums))

    if len(summary["bad_unit_price"]) >= 2:
        warnings.append(
            f"[修正推奨] 単価が数値として解釈できない行が{len(summary['bad_unit_price'])}件ありました（{_fmt_rows(summary['bad_unit_price'])}行目）。"
        )
    if len(summary["bad_quantity"]) >= 2:
        warnings.append(
            f"[修正推奨] 数量が数値として解釈できない行が{len(summary['bad_quantity'])}件ありました（{_fmt_rows(summary['bad_quantity'])}行目）。"
        )
    if len(summary["empty_item_name"]) >= 2:
        warnings.append(
            f"[修正推奨] 品目が空の行が{len(summary['empty_item_name'])}件ありました（{_fmt_rows(summary['empty_item_name'])}行目）。"
        )

    return ParseResult(rows=cleaned, warnings=warnings)

# -----------------------
# helpers
# -----------------------

def _decode_bytes(b: bytes) -> str:
    # UTF-8 BOM付きのCSVに強い
    try:
        return b.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Shift-JIS系も一応救う（環境によってはcp932が多い）
        try:
            return b.decode("cp932")
        except UnicodeDecodeError:
            # 最後の手段
            return b.decode("utf-8", errors="replace")


def _detect_delimiter(sample: str) -> str:
    # Snifferがコケるケースがあるのでフォールバック付き
    candidates = [",", "\t", ";", "|"]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=candidates)
        return dialect.delimiter
    except Exception:
        # 行内の出現回数で雑に決める
        counts = {d: sample.count(d) for d in candidates}
        return max(counts, key=counts.get) if max(counts.values()) > 0 else ","


def _read_csv_rows(text: str, delimiter: str) -> List[List[str]]:
    f = io.StringIO(text)
    reader = csv.reader(f, delimiter=delimiter)
    return [list(map(lambda x: x.strip(), row)) for row in reader]


def _looks_like_single_cell_csv(rows_raw: List[List[str]]) -> bool:
    # 全行1列かつ、その1列に「カンマ or タブ or セミコロン」がそこそこ含まれる
    if not rows_raw:
        return False
    if not all(len(r) == 1 for r in rows_raw):
        return False
    blob = "\n".join(r[0] for r in rows_raw if r and r[0] is not None)
    # “区切られてそう” 判定
    return any(blob.count(d) >= 2 for d in [",", "\t", ";", "|"])


def _resplit_single_cell_rows(rows_raw: List[List[str]]) -> Optional[List[List[str]]]:
    # まず改行区切りで行はある前提。各行の1セルを再分割する。
    # デリミタは行全体の傾向で決める
    blob = "\n".join(r[0] for r in rows_raw)
    delimiter = _detect_delimiter(blob[:5000])

    new_rows: List[List[str]] = []
    for r in rows_raw:
        cell = (r[0] or "").strip()
        if not cell:
            continue
        # クォートで囲まれた中にカンマがあるケースは完全対応は難しいが、
        # 1セルCSVは大抵 “クォート無しのカンマ区切り” なので split で救う
        parts = [p.strip() for p in cell.split(delimiter)]
        new_rows.append(parts)

    # それっぽい列数が2以上になっていれば救済成功
    if new_rows and max(len(r) for r in new_rows) >= 2:
        return new_rows
    return None


def _canon_key_from_header(h: str) -> Optional[str]:
    h_norm = _normalize_header_text(h)
    for canon, synonyms in HEADER_SYNONYMS.items():
        if h_norm in {_normalize_header_text(x) for x in synonyms}:
            return canon
    return None


def _normalize_header_text(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", "", s)
    s = s.replace("-", "_")
    return s


def _infer_header(header_row: List[str]) -> Tuple[bool, Dict[int, str]]:
    """
    返り値:
      has_header: bool
      header_map: {col_index: canonical_key}
    """
    header_map: Dict[int, str] = {}
    hits = 0
    for i, h in enumerate(header_row):
        ck = _canon_key_from_header(h)
        if ck:
            header_map[i] = ck
            hits += 1

    # “2つ以上マッチしたらヘッダ扱い” くらいが安定（1つだけだと誤判定しやすい）
    has_header = hits >= 2
    return has_header, header_map


def _normalize_with_header(
    data_rows: List[List[str]],
    header_map: Dict[int, str],
    warnings: List[str],
) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for r in data_rows:
        out: Dict[str, Any] = {k: "" for k in CANONICAL_FIELDS}
        for i, val in enumerate(r):
            if i in header_map:
                out[header_map[i]] = val
        normalized.append(out)
    return normalized


def _normalize_without_header(
    data_rows: List[List[str]],
    warnings: List[str],
    row_offset: int = 1,   # CSV上の行番号の開始（1始まり）
) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []

    for idx, r in enumerate(data_rows, start=row_offset):
        out: Dict[str, Any] = {k: "" for k in CANONICAL_FIELDS}

        for i, key in enumerate(CANONICAL_FIELDS):
            if i < len(r):
                out[key] = r[i]

        if len(r) > len(CANONICAL_FIELDS):
            extra = " / ".join(x for x in r[len(CANONICAL_FIELDS):] if x.strip())
            if extra:
                out["note"] = (out.get("note", "") + " / " + extra).strip(" /")
                warnings.append(f"[補正] {idx}行目：列数が多かったため、余った列を備考(note)に連結しました。（確認推奨）")

        normalized.append(out)

    return normalized



def _postprocess_row(row, warnings, row_no=None, summary=None):
    prefix = f"{row_no}行目：" if row_no is not None else ""

    q_before = str(row.get("quantity", "") or "").strip()
    p_before = str(row.get("unit_price", "") or "").strip()

    q_after = _to_number_like(q_before)
    p_after = _to_number_like(p_before)

    row["quantity"] = q_after
    row["unit_price"] = p_after

    # 整形（情報）
    if q_before and q_after != q_before:
        warnings.append(f"[情報] {prefix}数量を整形しました（カンマ/¥除去など）。")
    if p_before and p_after != p_before:
        warnings.append(f"[情報] {prefix}単価を整形しました（カンマ/¥除去など）。")

    # 解釈不可（修正推奨）
    if q_after and not re.fullmatch(r"-?\d+(\.\d+)?", q_after):
        warnings.append(f"[修正推奨] {prefix}数量が数値として解釈できません（入力: {q_after}）。0扱いの可能性があります。")
        if summary is not None and row_no is not None:
            summary["bad_quantity"].append(row_no)

    if p_after and not re.fullmatch(r"-?\d+(\.\d+)?", p_after):
        warnings.append(f"[修正推奨] {prefix}単価が数値として解釈できません（入力: {p_after}）。0扱いの可能性があります。")
        if summary is not None and row_no is not None:
            summary["bad_unit_price"].append(row_no)

    # 品目空（修正推奨）
    if not str(row.get("item_name", "")).strip():
        warnings.append(f"[修正推奨] {prefix}品目(item_name)が空のため、この行は明細に含めませんでした（合計に反映されません）。")
        if summary is not None and row_no is not None:
            summary["empty_item_name"].append(row_no)

    return row





def _to_number_like(s: Any) -> str:
    """
    "1,000" "¥1200" " 3 " -> "1000" "1200" "3"
    数字以外しか無いなら元の文字列をtrimして返す。
    """
    t = str(s or "").strip()
    if not t:
        return ""
    # 通貨・カンマ・スペース除去
    u = t.replace(",", "")
    u = re.sub(r"[¥￥円\s]", "", u)
    # 数字/小数/負号だけなら採用
    if re.fullmatch(r"-?\d+(\.\d+)?", u):
        return u
    return t


def yen(n: int) -> str:
    return f"¥{n:,}"

from datetime import date

def build_estimate_data_from_rows(
    rows,
    header_override=None,
    tax_rate=10,
    footer_override=None,
):
    # ★ 空ベース（未入力は空のまま）
    header = {
        "estimate_no": "",       # upload側で自動採番 or 入力値が入る
        "issue_date": "",        # 自動で今日を入れない
        "valid_until": "",

        "to_name": "",
        "to_honorific": "御中",  # ここは好み。空にしたければ "" にする
        "subject": "",

        "from_name": "",
        "from_address": "",
        "from_email": "",
        "from_phone": "",

        "payment_terms": "",
        "from_dept": "",
        "from_staff": "",
        "other_notes": "",
    }

    # override があれば上書き（空文字は upload側で除外している前提）
    if header_override:
        header.update(header_override)

    items = []
    subtotal = 0

    for r in rows:
        name = (r.get("item_name") or "").strip()
        if not name:
            continue

        qty = _safe_int(r.get("quantity"))
        unit_price = _safe_int(r.get("unit_price"))

        unit = (r.get("unit") or "").strip()
        note = (r.get("note") or "").strip()

        amount = qty * unit_price
        subtotal += amount

        items.append({
            "item_name": name,
            "quantity": qty,
            "unit": unit,
            "unit_price_fmt": yen(unit_price),
            "amount_fmt": yen(amount),
            "note": note,
        })

    tax_rate_i = _safe_int(tax_rate) or 10
    tax = int(subtotal * tax_rate_i / 100)
    total = subtotal + tax

    totals = {
        "tax_rate": tax_rate_i,
        "subtotal_fmt": yen(subtotal),
        "tax_fmt": yen(tax),
        "total_fmt": yen(total),
    }

    # ★ footer も空ベース（未入力は空）
    footer = {"notes": ""}
    if footer_override:
        footer.update(footer_override)

    return {"header": header, "items": items, "totals": totals, "footer": footer}





def build_estimate_data_from_csv_text(csv_text: str, **kwargs):
    f = StringIO(csv_text)
    reader = csv.DictReader(f)
    return build_estimate_data_from_rows(list(reader), **kwargs)


from datetime import date

def build_estimate_data():
    header = {
        "estimate_no": "",
        "issue_date": "",
        "valid_until": "",
        "to_name": "",
        "to_honorific": "御中",
        "subject": "",
        "from_name": "",
        "from_address": "",
        "from_email": "",
        "from_phone": "",
        "payment_terms": "",
        "from_dept": "",
        "from_staff": "",
        "other_notes": "",
    }

    items = []
    totals = {
        "tax_rate": 10,
        "subtotal_fmt": yen(0),
        "tax_fmt": yen(0),
        "total_fmt": yen(0),
    }

    footer = {"notes": ""}

    return {"header": header, "items": items, "totals": totals, "footer": footer}


