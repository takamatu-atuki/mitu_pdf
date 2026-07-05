from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo
import random
import string

from google.cloud import firestore
from google.api_core.exceptions import AlreadyExists

_JST = ZoneInfo("Asia/Tokyo")

# 見積番号の予約保存用コレクション
ESTIMATE_NO_COLLECTION = "estimate_numbers"


def _day_key() -> str:
    return datetime.now(_JST).strftime("%Y%m%d")


def _random_suffix(length: int = 6) -> str:
    chars = string.ascii_uppercase + string.digits
    return "".join(random.choices(chars, k=length))


def next_estimate_no(prefix: str = "EST", max_retry: int = 20) -> str:
    """
    EST-YYYYMMDD-XXXXXX の形式で見積番号を生成する。
    Firestoreに document_id=見積番号 で予約保存し、一意性を担保する。
    """
    day = _day_key()
    db = firestore.Client()

    for _ in range(max_retry):
        suffix = _random_suffix(6)
        estimate_no = f"{prefix}-{day}-{suffix}"

        doc_ref = db.collection(ESTIMATE_NO_COLLECTION).document(estimate_no)

        try:
            # create は既存ドキュメントがあると失敗する
            doc_ref.create({
                "estimate_no": estimate_no,
                "created_at": firestore.SERVER_TIMESTAMP,
                "date_key": day,
            })
            return estimate_no

        except AlreadyExists:
            # 重複したら作り直す
            continue

    raise RuntimeError("見積番号の生成に失敗しました。")