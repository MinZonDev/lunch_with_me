"""Free collective pickup sessions. All state transitions share the order lock."""
import random
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from firebase_admin import firestore

from app.services.pickup import _eater_ids

SPIN_DURATION = timedelta(seconds=10)
SPIN_EXPIRY = timedelta(minutes=5)


def now():
    return datetime.now(timezone.utc)


def session_ref(db, sid):
    return db.collection('pickup_sessions').document(sid)


def require_order(db, oid):
    ref = db.collection('daily_orders').document(str(oid))
    order = ref.get().to_dict()
    if not order:
        raise HTTPException(404, 'Order not found')
    return ref, order


def view(session):
    if not session:
        return None
    points = Counter(session['votes'].values())
    public = {key: value for key, value in session.items() if key != 'pending_spins'}
    return {**public, 'scores': {str(p['id']): points.get(p['id'], 0)
                               for p in session['participants']}}


def get(db, oid):
    _, order = require_order(db, oid)
    sid = order.get('pickup_session_id')
    state = session_ref(db, sid).get().to_dict() if sid else None
    auto_finalized = False
    if state and state['status'] in ('random', 'ready'):
        completed = len(state['votes']) + len(state['skipped'])
        if completed == len(state['participants']):
            state = transition(db, oid, sid, 'auto_finalize', None)
            auto_finalized = state.pop('_auto_finalized', False)
    return {'method': order.get('pickup_method', 'legacy'),
            'session': view(state), '_auto_finalized': auto_finalized}


def open_session(db, oid, actor):
    ref, _ = require_order(db, oid)
    ids = _eater_ids(db, oid)
    if not ids:
        raise HTTPException(400, 'Chưa có người đăng ký ăn')
    participants = []
    for mid in ids:
        member = db.collection('members').document(str(mid)).get().to_dict() or {}
        participants.append({'id': mid, 'name': member.get('name', str(mid))})
    sid = uuid4().hex
    new = {'id': sid, 'order_id': oid, 'participants': participants,
           'votes': {}, 'skipped': [], 'status': 'random', 'selected_ids': [],
           'created_by': actor, 'created_at': now(), 'notifications': {}}

    @firestore.transactional
    def claim(tx):
        order = ref.get(transaction=tx).to_dict()
        if not order:
            raise HTTPException(404, 'Order not found')
        previous = order.get('pickup_session_id')
        if previous:
            old = session_ref(db, previous).get(transaction=tx).to_dict()
            if old and old['status'] != 'cancelled':
                raise HTTPException(409, 'Hãy hủy phiên hiện tại trước khi mở phiên mới')
        tx.set(session_ref(db, sid), new)
        tx.update(ref, {'pickup_method': 'collective', 'pickup_session_id': sid,
                        'pickup_member_ids': [], 'pickup_names': [], 'pickup_picked_at': None})
    claim(db.transaction())
    return view(new)


def transition(db, oid, sid, action, actor, member_id=None, rng=None, *, spin_id=None):
    ref, _ = require_order(db, oid)
    sref = session_ref(db, sid)
    rng = rng or random.SystemRandom()

    @firestore.transactional
    def apply(tx):
        did_auto_finalize = False
        order = ref.get(transaction=tx).to_dict()
        if not order:
            raise HTTPException(404, 'Order not found')
        state = sref.get(transaction=tx).to_dict()
        if not state or state['order_id'] != oid:
            raise HTTPException(404, 'Không tìm thấy phiên')
        if order.get('pickup_session_id') != sid:
            raise HTTPException(409, 'Phiên đã được thay thế')
        if state['status'] == 'cancelled' and action not in ('cancel', 'legacy'):
            raise HTTPException(409, 'Phiên đã hủy')
        votes = dict(state['votes'])
        skipped = set(state['skipped'])
        ids = [p['id'] for p in state['participants']]
        key = str(member_id)

        def finalize(finalized_by):
            points = Counter(votes.values())
            unspun = []
            groups = {}
            for mid in ids:
                if str(mid) not in votes and mid not in skipped:
                    unspun.append(mid)
                else:
                    groups.setdefault(points[mid], []).append(mid)
            rng.shuffle(unspun)
            ranked = list(unspun)
            audit = [{'reason': 'unspun', 'random_order': unspun}] if unspun else []
            for score in sorted(groups, reverse=True):
                group = groups[score][:]
                rng.shuffle(group)
                ranked.extend(group)
                audit.append({'score': score, 'random_order': group})
            chosen = ranked[:min(max(order.get('pickup_count') or 1, 1), len(ids))]
            names = {p['id']: p['name'] for p in state['participants']}
            state.update(status='finalized', selected_ids=chosen, ranking=audit, pending_spins={},
                         finalized_at=now(), finalized_by=finalized_by)
            tx.update(ref, {'pickup_member_ids': chosen,
                            'pickup_names': [names[mid] for mid in chosen],
                            'pickup_picked_at': state['finalized_at']})

        if action in ('spin', 'skip', 'finish_spin'):
            if member_id not in ids:
                raise HTTPException(403, 'Bạn không thuộc danh sách tham gia phiên')
            if key in votes:
                if action == 'finish_spin':
                    return view(state)
                return {'winner_id': votes[key], 'spin_id': None}
            if state['status'] != 'random':
                raise HTTPException(409, 'Phiên không còn nhận lượt quay')
            if member_id in skipped:
                raise HTTPException(409, 'Bạn đã bỏ lượt')
            pending = dict(state.get('pending_spins', {}))
            current_time = now()
            if action != 'finish_spin':
                winner = member_id if action == 'skip' else rng.choice(ids)
                turn = {'spin_id': uuid4().hex, 'winner_id': winner, 'started_at': current_time}
                pending[key] = turn
                tx.update(sref, {'pending_spins': pending})
                return {'winner_id': winner, 'spin_id': turn['spin_id']}
            turn = pending.get(key)
            if not turn or turn['spin_id'] != spin_id or current_time >= turn['started_at'] + SPIN_EXPIRY:
                raise HTTPException(409, 'Lượt quay đã hết hạn hoặc được bắt đầu lại')
            if current_time < turn['started_at'] + SPIN_DURATION:
                raise HTTPException(409, 'Vòng quay chưa kết thúc')
            votes[key] = pending.pop(key)['winner_id']
            state.update(votes=votes, pending_spins=pending)
            if len(votes) + len(skipped) == len(ids):
                # The final participant completes the session. Finalize in this
                # transaction so a concurrent turn cannot slip in afterwards.
                finalize(None)
        elif action == 'auto_finalize':
            if state['status'] == 'finalized':
                return view(state)
            completed = len(votes) + len(skipped)
            if state['status'] not in ('random', 'ready') or completed != len(ids):
                raise HTTPException(409, 'Phiên chưa hoàn tất tất cả lượt')
            finalize(None)
            did_auto_finalize = True
        elif action == 'finalize':
            if state['status'] == 'finalized':
                return view(state)
            if state['status'] not in ('random', 'ready'):
                raise HTTPException(409, 'Phiên không thể chốt kết quả')
            finalize(actor)
        elif action in ('cancel', 'legacy'):
            state.update(status='cancelled', cancelled_at=now(), cancelled_by=actor, pending_spins={})
            tx.update(ref, {'pickup_method': 'legacy' if action == 'legacy' else 'collective',
                            'pickup_member_ids': [], 'pickup_names': [], 'pickup_picked_at': None})
        else:
            raise HTTPException(400, 'Thao tác không hợp lệ')
        tx.set(sref, state)
        result = view(state)
        if did_auto_finalize:
            result['_auto_finalized'] = True
        return result
    return apply(db.transaction())


def notify(db, sid, event):
    """Persist per-recipient delivery state; retry failures without resending successes."""
    import logging
    from app.core.config import settings
    from app.services.email_service import send_pickup_announcement, send_pickup_session_update

    ref = session_ref(db, sid)
    state = ref.get().to_dict()
    oid = state['order_id']
    order = db.collection('daily_orders').document(str(oid)).get().to_dict() or {}
    try:
        order_date = date.fromisoformat(str(order.get('order_date'))).strftime('%d/%m/%Y')
    except ValueError:
        order_date = ''
    order_name = order.get('name')
    order_url = f"{settings.frontend_url.rstrip('/')}/order/{oid}"
    participants = {p['id']: p['name'] for p in state['participants']}
    selected_ids = set(state['selected_ids'])
    picker_names = [name for mid, name in participants.items() if mid in selected_ids]
    users = [s.to_dict() for s in db.collection('users').where('is_active', '==', True).stream()]
    for user in users:
        mid = user.get('member_id')
        if mid not in participants or not user.get('email'):
            continue
        key = f"{event}_{user['id']}"

        @firestore.transactional
        def claim(tx):
            current = ref.get(transaction=tx).to_dict()
            expected = {'invite': ('random', 'ready'), 'result': ('finalized',), 'cancel': ('cancelled',)}
            if current['status'] not in expected.get(event, ()):
                return False
            notifications = dict(current.get('notifications', {}))
            prior = notifications.get(key, {})
            if prior.get('status') in ('sent', 'skipped'):
                return False
            started = prior.get('started_at')
            if prior.get('status') == 'sending' and started and (now() - started).total_seconds() < 120:
                return False
            notifications[key] = {'status': 'sending', 'started_at': now()}
            tx.update(ref, {'notifications': notifications})
            return True
        if not claim(db.transaction()):
            continue
        try:
            full_name = user.get('full_name') or participants[mid]
            if not settings.smtp_user or not settings.smtp_password:
                status = 'skipped'
            elif event == 'result':
                sent = send_pickup_announcement(user['email'], full_name, order_date, order_name,
                                                picker_names, mid in selected_ids, order_url)
                status = 'sent' if sent else 'failed'
            else:
                sent = send_pickup_session_update(user['email'], full_name, order_date, order_name, event, order_url)
                status = 'sent' if sent else 'failed'
        except Exception:
            logging.getLogger(__name__).exception('Collective pickup email failed')
            status = 'failed'

        @firestore.transactional
        def complete(tx):
            current = ref.get(transaction=tx).to_dict()
            notifications = dict(current.get('notifications', {}))
            notifications[key] = {'status': status, 'updated_at': now()}
            tx.update(ref, {'notifications': notifications})
        complete(db.transaction())
