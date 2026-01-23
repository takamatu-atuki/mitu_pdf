import sys
import asyncio

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


import os
import threading
from fastapi import HTTPException

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.templating import Jinja2Templates

from app.services.estimate_builder import build_estimate_data
from app.services.pdf_renderer import render_pdf_from_url
from app.services.estimate_builder import DEFAULT_HEADER, build_header_override
from app.services.estimate_builder import DEFAULT_HEADER, HEADER_FIELDS


from fastapi.responses import RedirectResponse

from fastapi import UploadFile, File
from app.services.estimate_builder import parse_csv, build_estimate_data_from_rows


from fastapi.responses import HTMLResponse

import uuid

from fastapi.responses import Response
from datetime import date


from datetime import datetime
from zoneinfo import ZoneInfo
import threading

from fastapi import HTTPException, Query
from app.services.estimate_builder import has_fix_recommendation
from fastapi.responses import JSONResponse

from starlette.background import BackgroundTask
import tempfile



app = FastAPI()
templates = Jinja2Templates(directory="app/templates")
UPLOAD_STORE = {}  # {upload_id: {"data": data, "warnings": warnings, "header": header}}


PDF_LOCKS: dict[str, threading.Lock] = {}
PDF_LOCKS_GUARD = threading.Lock()

def _get_pdf_lock(upload_id: str) -> threading.Lock:
    with PDF_LOCKS_GUARD:
        lock = PDF_LOCKS.get(upload_id)
        if lock is None:
            lock = threading.Lock()
            PDF_LOCKS[upload_id] = lock
        return lock



@app.get("/")
def root():
    return RedirectResponse(url="/preview")

@app.get("/preview")
def preview(request: Request):
    data = build_estimate_data()
    return templates.TemplateResponse(
        "estimate.html",
        {
            "request": request,
            "header": data["header"],
            "items": data["items"],
            "totals": data["totals"],
            "footer": data["footer"],
            "warnings": [],
            "upload_id": None,
            "is_pdf": False,
        },
    )


@app.get("/preview/{upload_id}")
def preview_uploaded(request: Request, upload_id: str):
    cleanup_upload_store()

    saved = UPLOAD_STORE.get(upload_id)
    if not saved:
        return HTMLResponse("Not found", status_code=404)

    data = saved["data"]
    warnings = saved.get("warnings", [])
    ui_warnings = saved.get("ui_warnings", [])
    form_data = saved.get("form_data", {})

    is_pdf = request.query_params.get("pdf") == "1"

    return templates.TemplateResponse(
    "estimate.html",
    {
        "request": request,
        "header": data["header"],
        "items": data["items"],
        "totals": data["totals"],
        "footer": data["footer"],
        "warnings": warnings,
        "ui_warnings": ui_warnings,
        "form_data": form_data,
        "upload_id": upload_id,
        "is_pdf": is_pdf,

        "defaults": DEFAULT_HEADER,   # ★追加
        "fields": HEADER_FIELDS,      # ★追加
    },
)




@app.post("/update/{upload_id}")
async def update_preview(request: Request, upload_id: str):
    cleanup_upload_store()

    saved = UPLOAD_STORE.get(upload_id)
    if not saved:
        return HTMLResponse("Not found", status_code=404)

    form = await request.form()

    # 入力保持（fileは無い想定だけど、念のため同じ形式で）
    form_data = {}
    for k, v in form.items():
        form_data[k] = (str(v) if v is not None else "").strip()

    # 既存の見積番号は維持（編集のたびに増えないように）
    existing_estimate_no = (saved.get("data", {}).get("header", {}) or {}).get("estimate_no", "")

    # ヘッダ override（空は無視＝勝手に補完しない方針）
    header_override = {
        "to_name": (form.get("to_name") or "").strip(),
        "to_honorific": (form.get("to_honorific") or "").strip(),
        "subject": (form.get("subject") or "").strip(),
        "issue_date": (form.get("issue_date") or "").strip(),
        "valid_until": (form.get("valid_until") or "").strip(),
        "from_name": (form.get("from_name") or "").strip(),
        "from_address": (form.get("from_address") or "").strip(),
        "from_email": (form.get("from_email") or "").strip(),
        "from_phone": (form.get("from_phone") or "").strip(),
        "payment_terms": (form.get("payment_terms") or "").strip(),
        "from_dept": (form.get("from_dept") or "").strip(),
        "from_staff": (form.get("from_staff") or "").strip(),
        "other_notes": (form.get("other_notes") or "").strip(),
    }
    header_override = {k: v for k, v in header_override.items() if v}

    # ★見積番号は「既存があればそれを使う」＝編集で増えない
    if existing_estimate_no:
        header_override["estimate_no"] = existing_estimate_no
    else:
        header_override["estimate_no"] = next_estimate_no()  # 今の暫定採番

    footer_override = {"notes": (form.get("notes") or "").strip()}
    footer_override = {k: v for k, v in footer_override.items() if v}

    # ui_warnings（ゆるく：空でも止めない）
    ui_warnings = []
    if not (form.get("to_name") or "").strip():
        ui_warnings.append("宛名（to_name）が未入力です。")
    if not (form.get("subject") or "").strip():
        ui_warnings.append("件名（subject）が未入力です。")

    # 元rowsで再ビルド
    rows = saved.get("rows", [])
    data = build_estimate_data_from_rows(
        rows,
        header_override=header_override,
        footer_override=footer_override,
        tax_rate=10,
    )

    # 保存し直す（warningsはCSV由来なのでそのまま保持）
    saved["data"] = data
    saved["form_data"] = form_data
    saved["ui_warnings"] = ui_warnings

    return RedirectResponse(url=f"/preview/{upload_id}", status_code=303)



@app.get("/pdf/{upload_id}")
def pdf_uploaded(request: Request, upload_id: str, force: int = Query(0)):
    if upload_id not in UPLOAD_STORE:
        return HTMLResponse("Not found", status_code=404)

    saved = UPLOAD_STORE.get(upload_id, {})
    warnings = saved.get("warnings", [])

    # ★ サーバ側ガード：修正推奨があるなら force=1 以外は止める
    if has_fix_recommendation(warnings) and force != 1:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PDF_BLOCKED_FIX_RECOMMENDED",
                "message": "修正推奨の警告があるため、強制出力（force=1）なしではPDFを生成できません。",
                "fix_warnings": [w for w in warnings if w.startswith("[修正推奨]")]
            }
        )

    lock = _get_pdf_lock(upload_id)

    # ★生成中なら弾く（待たない）
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail={
                "code": "PDF_GENERATING",
                "message": "PDFを生成中です。少し待ってから再度お試しください。",
            },
        )

    try:
        preview_url = str(request.base_url).rstrip("/") + f"/preview/{upload_id}?pdf=1"
        os.makedirs("tmp", exist_ok=True)

        fd, out = tempfile.mkstemp(prefix=f"estimate_{upload_id}_", suffix=".pdf", dir="tmp")
        os.close(fd)

        try:
            render_pdf_from_url(preview_url, out)
        except Exception:
            try:
                os.remove(out)
            except Exception:
                pass
            raise

        return FileResponse(
            out,
            media_type="application/pdf",
            filename="estimate.pdf",
            background=BackgroundTask(os.remove, out),
        )
    finally:
        lock.release()





@app.get("/pdf_check/{upload_id}")
def pdf_check(upload_id: str):
    saved = UPLOAD_STORE.get(upload_id)
    if not saved:
        raise HTTPException(status_code=404, detail="upload_id not found")

    warnings = saved.get("warnings", [])
    blocked = has_fix_recommendation(warnings)

    return {
        "ok": not blocked,
        "blocked": blocked,
        "code": "PDF_BLOCKED_FIX_RECOMMENDED" if blocked else None,
        "fix_warnings": [w for w in warnings if w.startswith("[修正推奨]")]
    }


@app.get("/pdf")
def pdf(request: Request):
    preview_url = str(request.base_url).rstrip("/") + "/preview"
    os.makedirs("tmp", exist_ok=True)

    fd, out = tempfile.mkstemp(prefix="estimate_", suffix=".pdf", dir="tmp")
    os.close(fd)

    try:
        render_pdf_from_url(preview_url, out)
    except Exception:
        try:
            os.remove(out)
        except Exception:
            pass
        raise

    return FileResponse(
        out,
        media_type="application/pdf",
        filename="estimate.pdf",
        background=BackgroundTask(os.remove, out),
    )



@app.get("/upload", response_class=HTMLResponse)
async def upload_form(request: Request):
    return templates.TemplateResponse(
        "upload.html",
        {
            "request": request,
            # ✅ デフォルト値（フォームのvalueに使う）
            "defaults": DEFAULT_HEADER,
            # ✅ フィールド一覧（AIが生成したテンプレをループで作る場合に使える）
            "fields": HEADER_FIELDS,
            # ✅ 入力保持（初回は空）
            "form_data": {},
            # ✅ 画面用の警告（初回は空）
            "ui_warnings": [],
        },
    )





@app.get("/template/items.csv")
def download_items_template():
    rows = [
        ["item_name", "quantity", "unit_price", "unit", "note"],
        ["作業費", "1", "10000", "式", "現地対応"],
    ]
    csv_text = "\n".join([",".join(r) for r in rows]) + "\n"

    # Excelで文字化けする環境があるならBOM推奨
    csv_with_bom = "\ufeff" + csv_text

    filename = f"estimate_items_template_{date.today().isoformat()}.csv"
    return Response(
        content=csv_with_bom,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/_routes")
def show_routes():
    return [r.path for r in app.routes]


@app.get("/debug/uploads")
def debug_uploads():
    return {
        "count": len(UPLOAD_STORE),
        "items": [
            {
                "upload_id": k,
                "created_at": v.get("created_at").isoformat() if v.get("created_at") else None,
            }
            for k, v in UPLOAD_STORE.items()
        ]
    }


def extract_fix_warnings(warnings: list[str]) -> list[str]:
    return [w for w in (warnings or []) if w.startswith("[修正推奨]")]




@app.post("/upload/continue/{upload_id}")
async def upload_continue(upload_id: str):
    if upload_id not in UPLOAD_STORE:
        return HTMLResponse("Not found", status_code=404)
    return RedirectResponse(url=f"/preview/{upload_id}", status_code=303)



@app.post("/upload")
async def upload_csv(request: Request, file: UploadFile = File(None)):
    form = await request.form()
    is_ajax = request.query_params.get("ajax") == "1"


    # --- 入力保持用（そのままテンプレに返す） ---
    from starlette.datastructures import UploadFile as StarletteUploadFile

    form_data = {}
    for k, v in form.items():
        # form に混ざる file(UploadFile) を除外（または filename だけ保持）
        if isinstance(v, StarletteUploadFile):
            continue  # もしくは: form_data[k] = v.filename or ""
        form_data[k] = (str(v) if v is not None else "").strip()


    ui_warnings = []

    # --- サーバ側 必須チェック ---
    if not file or not file.filename:
        ui_warnings.append("明細CSVファイルが選択されていません。")

    if not (form.get("to_name") or "").strip():
        ui_warnings.append("宛名（to_name）が未入力です。")

    if not (form.get("subject") or "").strip():
        ui_warnings.append("件名（subject）が未入力です。")

    has_csv = bool(file and file.filename)

    if not has_csv:
        if is_ajax:
            return JSONResponse(
                {"ok": False, "type": "NO_CSV", "ui_warnings": ui_warnings},
                status_code=400,
            )

        return templates.TemplateResponse(
            "upload.html",
            {
            "request": request,
            "defaults": DEFAULT_HEADER,
            "fields": HEADER_FIELDS,
            "form_data": form_data,
            "ui_warnings": ui_warnings,
        },
        status_code=400,
    )



    # ===============================
    # ここから先は「安全に進める」
    # ===============================

    # --- header override ---
    header_override = {
        "to_name": (form.get("to_name") or "").strip(),
        "to_honorific": (form.get("to_honorific") or "").strip(),
        "subject": (form.get("subject") or "").strip(),
        "issue_date": (form.get("issue_date") or "").strip(),
        "valid_until": (form.get("valid_until") or "").strip(),
        "from_name": (form.get("from_name") or "").strip(),
        "from_address": (form.get("from_address") or "").strip(),
        "from_email": (form.get("from_email") or "").strip(),
        "from_phone": (form.get("from_phone") or "").strip(),
        "payment_terms": (form.get("payment_terms") or "").strip(),
        "from_dept": (form.get("from_dept") or "").strip(),
        "from_staff": (form.get("from_staff") or "").strip(),
        "other_notes": (form.get("other_notes") or "").strip(),
    }
    header_override = {k: v for k, v in header_override.items() if v}

    if not header_override.get("estimate_no"):
        header_override["estimate_no"] = next_estimate_no()


    footer_override = {
        "notes": (form.get("notes") or "").strip(),
    }
    footer_override = {k: v for k, v in footer_override.items() if v}

    # --- CSV parse ---
    csv_bytes = await file.read()
    parse_result = parse_csv(csv_bytes)

    data = build_estimate_data_from_rows(
        parse_result.rows,
        header_override=header_override,
        footer_override=footer_override,
        tax_rate=10,
    )

    cleanup_upload_store()

    upload_id = str(uuid.uuid4())
    UPLOAD_STORE[upload_id] = {
        "data": data,
        "rows": parse_result.rows,          # ★追加：再ビルド用
        "warnings": parse_result.warnings,
        "ui_warnings": ui_warnings,
        "form_data": form_data,
        "created_at": datetime.now(),
    }

   
    # ★修正推奨があれば upload 画面で止めて、モーダル表示させる
    fix_warnings = extract_fix_warnings(parse_result.warnings)

    if fix_warnings:
        if is_ajax:
            return JSONResponse(
                {
                    "ok": True,
                    "type": "FIX_RECOMMENDED",
                    "pending_upload_id": upload_id,
                    "fix_warnings": fix_warnings[:5],
                    "warnings": parse_result.warnings,     # ★追加
                },
                status_code=200,
            )

        return templates.TemplateResponse(
            "upload.html",
            {
                "request": request,
                "defaults": DEFAULT_HEADER,
                "fields": HEADER_FIELDS,
                "form_data": form_data,
                "ui_warnings": ui_warnings,
                "warnings": parse_result.warnings,
                "fix_warnings": fix_warnings,
                "pending_upload_id": upload_id,
            },
            status_code=200,
        )

    # ✅ 修正推奨がない = OK
    if is_ajax:
        return JSONResponse(
            {"ok": True, "type": "OK", "upload_id": upload_id,"warnings": parse_result.warnings,},
            status_code=200,
        )

    return RedirectResponse(url=f"/preview/{upload_id}", status_code=303)





# 1日ごとの連番をプロセス内で管理（MVP用）
ESTIMATE_SEQ = {}  # { "YYYYMMDD": int }
ESTIMATE_SEQ_LOCK = threading.Lock()

def next_estimate_no(prefix: str = "EST") -> str:
    """EST-YYYYMMDD-0001 の形式で採番する（JST基準）"""
    day = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y%m%d")
    with ESTIMATE_SEQ_LOCK:
        n = ESTIMATE_SEQ.get(day, 0) + 1
        ESTIMATE_SEQ[day] = n
    return f"{prefix}-{day}-{n:04d}"


from datetime import datetime, timedelta

UPLOAD_TTL = timedelta(minutes=30)

MAX_UPLOAD_STORE = 200


def cleanup_upload_store():
    now = datetime.now()

    # ① TTLで削除
    expired = []
    for upload_id, payload in list(UPLOAD_STORE.items()):
        created_at = payload.get("created_at")
        if created_at and created_at + UPLOAD_TTL < now:
            expired.append(upload_id)
    for upload_id in expired:
        del UPLOAD_STORE[upload_id]

    # ② 件数上限で削除（古い順）
    if len(UPLOAD_STORE) > MAX_UPLOAD_STORE:
        # created_at が無いものは最古扱いにして消す
        def sort_key(kv):
            created = kv[1].get("created_at")
            return created if created else datetime.min

        items_sorted = sorted(UPLOAD_STORE.items(), key=sort_key)  # 古い→新しい
        over = len(UPLOAD_STORE) - MAX_UPLOAD_STORE
        for i in range(over):
            del UPLOAD_STORE[items_sorted[i][0]]


    # ★ ロックも掃除
    with PDF_LOCKS_GUARD:
        for upload_id in expired:
            PDF_LOCKS.pop(upload_id, None)