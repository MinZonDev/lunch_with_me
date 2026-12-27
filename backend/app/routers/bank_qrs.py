"""Saved bank accounts (VietQR) that admin can put into the debt reminder emails."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException

from app.core.auth import get_current_admin
from app.database import _next_id, get_db
from app.schemas import BankQRCreate, BankQRResponse, BankQRSelection
from app.services import bank_qr

logger = logging.getLogger("lwm.bank_qr")

router = APIRouter(prefix="/api/bank-qrs", tags=["bank-qrs"])


@router.get("", response_model=list[BankQRResponse])
def list_bank_qrs(db=Depends(get_db), _=Depends(get_current_admin)):
    """Tài khoản mặc định (id 0) + các mã QR đã lưu, kèm cờ đang được gửi trong mail nhắc nợ."""
    return bank_qr.with_selection(db)


def _reject_duplicate(db, data: BankQRCreate, ignore_id: int | None = None) -> None:
    key = (data.bank_code.upper(), data.account_number.upper())
    if any((a["bank_code"].upper(), a["account_number"].upper()) == key
           for a in bank_qr.list_accounts(db) if a["id"] != ignore_id):
        raise HTTPException(status_code=400, detail="Tài khoản này đã được lưu")


@router.post("", response_model=list[BankQRResponse], status_code=201)
def create_bank_qr(data: BankQRCreate, db=Depends(get_db), current_user=Depends(get_current_admin)):
    _reject_duplicate(db, data)
    new_id = _next_id(db, bank_qr.COLLECTION)
    db.collection(bank_qr.COLLECTION).document(str(new_id)).set({
        "id": new_id,
        **data.model_dump(),
        "created_by": current_user.id,
        "created_at": datetime.now(timezone.utc),
    })
    logger.info("Admin %s saved bank QR %d", current_user.id, new_id)
    return bank_qr.with_selection(db)


@router.put("/selected", response_model=list[BankQRResponse])
def select_bank_qr(data: BankQRSelection, db=Depends(get_db), current_user=Depends(get_current_admin)):
    """Chọn 1 mã QR gửi trong mail nhắc nợ (tự động hằng tuần lẫn gửi tay)."""
    if data.id not in {a["id"] for a in bank_qr.list_accounts(db)}:
        raise HTTPException(status_code=404, detail="Mã QR không tồn tại")
    bank_qr.save_selection(db, data.id)
    logger.info("Admin %s selected bank QR %d for reminders", current_user.id, data.id)
    return bank_qr.with_selection(db)


@router.put("/{qr_id}", response_model=list[BankQRResponse])
def update_bank_qr(qr_id: int, data: BankQRCreate, db=Depends(get_db), current_user=Depends(get_current_admin)):
    """Sửa thông tin mã QR đã lưu. Mã đang được gửi trong mail vẫn giữ nguyên lựa chọn."""
    ref = db.collection(bank_qr.COLLECTION).document(str(qr_id))
    if not ref.get().exists:
        raise HTTPException(status_code=404, detail="Mã QR không tồn tại")
    _reject_duplicate(db, data, ignore_id=qr_id)
    ref.update(data.model_dump())
    logger.info("Admin %s updated bank QR %d", current_user.id, qr_id)
    return bank_qr.with_selection(db)


@router.delete("/{qr_id}", response_model=list[BankQRResponse])
def delete_bank_qr(qr_id: int, db=Depends(get_db), current_user=Depends(get_current_admin)):
    ref = db.collection(bank_qr.COLLECTION).document(str(qr_id))
    if not ref.get().exists:
        raise HTTPException(status_code=404, detail="Mã QR không tồn tại")
    ref.delete()
    logger.info("Admin %s deleted bank QR %d", current_user.id, qr_id)
    return bank_qr.with_selection(db)
