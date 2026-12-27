'use client';

import { useState, useEffect } from 'react';
import { bankQRsAPI } from '@/lib/api';
import { vietQRUrl } from '@/components/BankQR';
import { FALLBACK_BANKS, loadBanks } from '@/components/Withdrawals';

const EMPTY = { bank_code: '', account_number: '', account_name: '' };

// Admin: save bank QRs and pick the one that goes into the debt reminder emails.
export default function BankQRManager({ accounts, onChange, addToast }) {
  const [banks, setBanks] = useState(FALLBACK_BANKS);
  const [form, setForm] = useState(EMPTY);
  const [busy, setBusy] = useState(false);

  useEffect(() => { loadBanks().then(setBanks); }, []);

  // Every endpoint returns the full, updated list
  const run = async (request, message) => {
    setBusy(true);
    try {
      onChange(await request());
      addToast(message);
      return true;
    } catch (err) {
      addToast(err.message, 'error');
      return false;
    } finally {
      setBusy(false);
    }
  };

  const select = (a) => run(() => bankQRsAPI.select(a.id), `Mail nhắc nợ sẽ gửi QR của ${a.account_name}`);

  const remove = (a) => {
    const fallback = a.selected ? ' Mail nhắc nợ sẽ quay về dùng QR mặc định.' : '';
    if (!confirm(`Xoá mã QR của ${a.account_name}?${fallback}`)) return;
    run(() => bankQRsAPI.delete(a.id), 'Đã xoá mã QR');
  };

  const add = async (e) => {
    e.preventDefault();
    if (busy) return;
    if (!form.bank_code) { addToast('Chọn ngân hàng!', 'error'); return; }
    if (!/^[0-9A-Za-z]{4,30}$/.test(form.account_number)) { addToast('Số tài khoản không hợp lệ!', 'error'); return; }
    if (!form.account_name.trim()) { addToast('Nhập tên chủ tài khoản!', 'error'); return; }
    const ok = await run(() => bankQRsAPI.create({
      ...form,
      account_name: form.account_name.trim(),
      bank_name: banks.find(b => b.code === form.bank_code)?.shortName || form.bank_code,
    }), 'Đã lưu mã QR! Bấm "Gửi trong mail" để dùng.');
    if (ok) setForm(EMPTY);
  };

  return (
    <div>
      <div className="card mb-16">
        <div className="card-title" style={{ marginBottom: 6 }}>💳 Mã QR Đã Lưu</div>
        <p style={{ color: 'var(--text-muted)', fontSize: '0.85rem', margin: '0 0 16px', lineHeight: 1.6 }}>
          QR đang chọn sẽ có trong mail nhắc nợ, cả gửi tự động lẫn gửi tay. Số tiền nợ và nội dung chuyển khoản
          được điền sẵn theo từng người. Mỗi lần chỉ dùng 1 QR, chọn QR khác sẽ thay QR đang gửi.
        </p>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(210px, 1fr))', gap: 16 }}>
          {accounts.map(a => (
            <div key={a.id} style={{
              border: `2px solid ${a.selected ? '#06d6a0' : 'var(--border-medium)'}`, borderRadius: 12, padding: 14,
              display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6, fontSize: '0.85rem', textAlign: 'center',
            }}>
              <img src={vietQRUrl(0, '', { id: a.bank_code, account: a.account_number, name: a.account_name })}
                alt={`QR của ${a.account_name}`}
                style={{ width: 150, height: 150, borderRadius: 10, background: '#fff', objectFit: 'contain' }} />
              <strong style={{ overflowWrap: 'anywhere' }}>{a.account_name}</strong>
              <span style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>{a.bank_name} · {a.account_number}</span>
              {a.id === 0 && <span style={{ color: 'var(--text-muted)', fontSize: '0.75rem' }}>QR mặc định</span>}
              <div className="flex gap-6" style={{ marginTop: 'auto', paddingTop: 6 }}>
                <button className={`btn btn-sm ${a.selected ? 'btn-primary' : 'btn-secondary'}`}
                  aria-pressed={a.selected} disabled={busy || a.selected} onClick={() => select(a)}>
                  {a.selected ? '✅ Đang gửi' : 'Gửi trong mail'}
                </button>
                {a.id !== 0 && (
                  <button className="btn btn-ghost btn-sm" style={{ color: '#ff6b6b' }}
                    disabled={busy} onClick={() => remove(a)}>Xoá</button>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>

      <form className="card" style={{ maxWidth: 480 }} onSubmit={add}>
        <div className="card-title" style={{ marginBottom: 16 }}>➕ Thêm Mã QR</div>
        <div className="form-group">
          <label className="form-label" htmlFor="qr-bank">Ngân hàng</label>
          <select id="qr-bank" className="form-select" value={form.bank_code}
            onChange={e => setForm(f => ({ ...f, bank_code: e.target.value }))}>
            <option value="">— Chọn ngân hàng —</option>
            {banks.map(b => <option key={b.code} value={b.code}>{b.shortName}</option>)}
          </select>
        </div>
        <div className="form-group">
          <label className="form-label" htmlFor="qr-account">Số tài khoản</label>
          <input id="qr-account" type="text" className="form-input" value={form.account_number}
            onChange={e => setForm(f => ({ ...f, account_number: e.target.value.replace(/\s/g, '') }))} />
        </div>
        <div className="form-group">
          <label className="form-label" htmlFor="qr-name">Tên chủ tài khoản</label>
          <input id="qr-name" type="text" className="form-input" placeholder="VD: NGUYEN VAN A" maxLength={100}
            value={form.account_name}
            onChange={e => setForm(f => ({ ...f, account_name: e.target.value.toUpperCase() }))} />
        </div>
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? '⏳ Đang lưu...' : '💾 Lưu Mã QR'}
        </button>
      </form>
    </div>
  );
}
