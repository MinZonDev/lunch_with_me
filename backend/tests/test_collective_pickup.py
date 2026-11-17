import random
from datetime import datetime, timedelta, timezone

import pytest
from app.services import collective_pickup as service, pickup
from tests.conftest import auth_headers, seed_member, seed_user


@pytest.fixture
def clock(monkeypatch):
    current = datetime(2026, 7, 10, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(service, 'now', lambda: current)

    def advance(delta=service.SPIN_DURATION):
        nonlocal current
        current += delta

    return advance


@pytest.fixture
def session_order(db, admin, clock):
    db.collection('daily_orders').document('90').set({
        'id': 90, 'pickup_count': 2, 'order_date': '2026-07-10',
        'order_deadline': datetime(2026, 7, 10, 3, tzinfo=timezone.utc)})
    for mid in (2, 3, 4):
        seed_member(db, mid, f'Person {mid}')
        seed_user(db, mid, f'user{mid}', member_id=mid)
        db.collection('order_items').document(str(mid)).set({
            'member_id': mid, 'daily_order_id': 90, 'is_eating': True})
    return service.open_session(db, 90, 1)


def _complete_turn(db, sid, mid, clock, action='spin', rng=None):
    turn = service.transition(db, 90, sid, action, mid, mid, rng=rng)
    clock()
    return service.transition(db, 90, sid, 'finish_spin', mid, mid, rng=rng, spin_id=turn['spin_id'])


def test_one_turn_retry_and_auto_finalize(db, session_order, clock):
    sid = session_order['id']
    turn = service.transition(db, 90, sid, 'spin', 2, 2, random.Random(4))
    clock()
    first = service.transition(db, 90, sid, 'finish_spin', 2, 2, spin_id=turn['spin_id'])
    retry = service.transition(db, 90, sid, 'finish_spin', 2, 2, spin_id=turn['spin_id'])
    assert retry['votes'] == first['votes']
    assert len(retry['votes']) == 1
    assert service.transition(db, 90, sid, 'skip', 2, 2) == {'winner_id': first['votes']['2'], 'spin_id': None}
    skipped = _complete_turn(db, sid, 3, clock, 'skip')
    assert skipped['votes']['3'] == 3
    assert skipped['skipped'] == []
    assert service.transition(db, 90, sid, 'spin', 3, 3) == {'winner_id': 3, 'spin_id': None}
    result = _complete_turn(db, sid, 4, clock)
    assert result['status'] == 'finalized'
    assert result['finalized_by'] is None
    assert len(result['selected_ids']) == 2
    assert sum(result['scores'].values()) == 3
    order = db.collection('daily_orders').document('90').get().to_dict()
    assert order['pickup_member_ids'] == result['selected_ids']


def test_all_self_picks_auto_finalize(db, session_order, clock):
    sid = session_order['id']
    _complete_turn(db, sid, 2, clock, 'skip')
    _complete_turn(db, sid, 3, clock, 'skip')
    result = _complete_turn(db, sid, 4, clock, 'skip', random.Random(3))
    assert result['status'] == 'finalized'
    assert result['votes'] == {'2': 2, '3': 3, '4': 4}
    assert result['scores'] == {'2': 1, '3': 1, '4': 1}
    assert result['skipped'] == []
    assert len(result['selected_ids']) == 2
    assert set(result['selected_ids']).issubset({2, 3, 4})


def test_last_turn_queues_result_email(client, db, session_order, clock, monkeypatch):
    sid = session_order['id']
    calls = []
    monkeypatch.setattr(service, 'notify', lambda *args: calls.append(args))
    base = f'/api/orders/90/collective-pickup/{sid}'
    _complete_turn(db, sid, 2, clock)
    _complete_turn(db, sid, 3, clock, 'skip')
    turn = client.post(base + '/skip', headers=auth_headers(4)).json()
    assert calls == []
    clock()
    response = client.post(base + '/finish-spin', headers=auth_headers(4), json={'spin_id': turn['spin_id']})
    assert response.status_code == 200
    assert response.json()['status'] == 'finalized'
    assert response.json()['votes']['4'] == 4
    progress = client.get('/api/orders/90/collective-pickup', headers=auth_headers(2)).json()['session']
    assert progress['votes']['4'] == 4
    assert progress['scores']['4'] >= 1
    assert progress['skipped'] == []
    assert calls == [(db, sid, 'result')]


@pytest.mark.parametrize('action', ['spin', 'skip'])
def test_turn_hidden_from_other_members_until_finished(client, session_order, clock, action):
    base = '/api/orders/90/collective-pickup'
    endpoint = f"{base}/{session_order['id']}"
    player, observer = auth_headers(2), auth_headers(3)
    turn = client.post(f'{endpoint}/{action}', headers=player).json()
    payload = {'spin_id': turn['spin_id']}
    if action == 'skip':
        assert turn['winner_id'] == 2

    assert client.post(f'{endpoint}/finish-spin', headers=player, json=payload).status_code == 409
    assert client.post(f'{endpoint}/finish-spin', headers=observer, json=payload).status_code == 409
    progress = client.get(base, headers=observer).json()['session']
    history = client.get(f'{base}/history', headers=observer).json()
    for session in [progress, *history]:
        assert session['votes'] == {}
        assert session['scores'] == {'2': 0, '3': 0, '4': 0}
        assert 'pending_spins' not in session

    clock()
    response = client.post(f'{endpoint}/finish-spin', headers=player, json=payload)
    assert response.status_code == 200
    progress = client.get(base, headers=observer).json()['session']
    assert progress['votes'] == {'2': turn['winner_id']}
    assert progress['scores'][str(turn['winner_id'])] == 1


def test_abandoned_spin_does_not_count_and_can_be_restarted(db, session_order, clock):
    sid = session_order['id']
    abandoned = service.transition(db, 90, sid, 'spin', 2, 2)
    clock(service.SPIN_EXPIRY + timedelta(seconds=1))
    assert service.get(db, 90)['session']['votes'] == {}
    with pytest.raises(Exception) as expired:
        service.transition(db, 90, sid, 'finish_spin', 2, 2, spin_id=abandoned['spin_id'])
    assert expired.value.status_code == 409

    active = service.transition(db, 90, sid, 'spin', 2, 2)
    clock()
    with pytest.raises(Exception) as replaced:
        service.transition(db, 90, sid, 'finish_spin', 2, 2, spin_id=abandoned['spin_id'])
    assert replaced.value.status_code == 409
    result = service.transition(db, 90, sid, 'finish_spin', 2, 2, spin_id=active['spin_id'])
    assert result['votes'] == {'2': active['winner_id']}


def test_get_reconciles_completed_ready_session(client, db, session_order, monkeypatch):
    sid = session_order['id']
    ref = service.session_ref(db, sid)
    state = ref.get().to_dict()
    state.update(votes={'2': 3, '3': 3, '4': 2}, status='ready')
    ref.set(state)
    calls = []
    monkeypatch.setattr(service, 'notify', lambda *args: calls.append(args))

    response = client.get('/api/orders/90/collective-pickup', headers=auth_headers(2))

    assert response.status_code == 200
    assert response.json()['session']['status'] == 'finalized'
    assert len(response.json()['session']['selected_ids']) == 2
    assert calls == [(db, sid, 'result')]
    order = db.collection('daily_orders').document('90').get().to_dict()
    assert order['pickup_member_ids'] == response.json()['session']['selected_ids']


def test_permissions_and_legacy_guard(client, db, session_order):
    sid = session_order['id']
    base = f'/api/orders/90/collective-pickup/{sid}'
    assert client.post(base + '/finalize', headers=auth_headers(2)).status_code == 403
    assert client.post(base + '/spin', headers=auth_headers(1)).status_code == 403
    assert client.post(base + '/skip', headers=auth_headers(1)).status_code == 403
    assert client.post('/api/orders/90/collective-pickup', headers=auth_headers(2)).status_code == 403
    assert pickup.pick(db, db.collection('daily_orders').document('90'), reroll=True) is None
    assert pickup.run_due(db, datetime(2026, 7, 10, 5, tzinfo=timezone.utc)) == 0
    assert 'notifications' not in client.get('/api/orders/90/collective-pickup', headers=auth_headers(2)).json()['session']


def test_finalize_with_two_unspun_and_no_turns_after_close(db, session_order, clock):
    sid = session_order['id']
    result = _complete_turn(db, sid, 2, clock, rng=random.Random(1))
    assert result['votes'] == {'2': 2}
    pending = service.transition(db, 90, sid, 'spin', 3, 3)
    final = service.transition(db, 90, sid, 'finalize', 1)
    assert set(final['selected_ids']) == {3, 4}
    assert service.transition(db, 90, sid, 'finalize', 1)['selected_ids'] == final['selected_ids']
    with pytest.raises(Exception):
        service.transition(db, 90, sid, 'spin', 3, 3)
    clock()
    with pytest.raises(Exception) as closed:
        service.transition(db, 90, sid, 'finish_spin', 3, 3, spin_id=pending['spin_id'])
    assert closed.value.status_code == 409
    assert db.collection('daily_orders').document('90').get().to_dict()['pickup_member_ids'] == final['selected_ids']


def test_finalize_draws_two_from_three_unspun_without_any_votes(client, db, admin, session_order, monkeypatch):
    sid = session_order['id']
    ref = service.session_ref(db, sid)
    monkeypatch.setattr(service, 'notify', lambda *args: None)
    response = client.post(f'/api/orders/90/collective-pickup/{sid}/finalize', headers=admin['headers'])
    assert response.status_code == 200
    assert len(set(response.json()['selected_ids'])) == 2

    selections = set()
    for seed in range(10):
        ref.set(session_order)
        result = service.transition(db, 90, sid, 'finalize', 1, rng=random.Random(seed))
        selected = result['selected_ids']
        assert len(selected) == 2 and len(set(selected)) == 2
        assert set(selected) <= {2, 3, 4}
        selections.add(frozenset(selected))
    assert len(selections) == 3


def test_finalize_with_one_unspun_and_highest_remaining_score(db, session_order):
    sid = session_order['id']
    ref = service.session_ref(db, sid)
    ref.update({'votes': {'2': 3}, 'skipped': [3]})

    result = service.transition(db, 90, sid, 'finalize', 1)

    assert result['selected_ids'] == [4, 3]
    assert result['scores'] == {'2': 0, '3': 1, '4': 0}
    assert db.collection('daily_orders').document('90').get().to_dict()['pickup_names'] == ['Person 4', 'Person 3']


def test_cancel_history_new_session_and_return_to_legacy(db, session_order, clock):
    sid = session_order['id']
    _complete_turn(db, sid, 2, clock)
    with pytest.raises(Exception):
        service.open_session(db, 90, 1)
    service.transition(db, 90, sid, 'cancel', 1)
    assert service.session_ref(db, sid).get().to_dict()['votes']
    new = service.open_session(db, 90, 1)
    assert new['id'] != sid and new['votes'] == {}
    with pytest.raises(Exception):
        service.transition(db, 90, sid, 'spin', 3, 3)
    service.transition(db, 90, new['id'], 'legacy', 1)
    assert service.get(db, 90)['method'] == 'legacy'
    assert pickup.pick(db, db.collection('daily_orders').document('90'), reroll=True)


def test_fixed_participants_and_self_pick(db, session_order, clock):
    class SelfPicker:
        def choice(self, ids):
            return 2
    db.collection('order_items').document('4').delete()
    result = _complete_turn(db, session_order['id'], 2, clock, rng=SelfPicker())
    assert len(result['participants']) == 3
    assert result['votes']['2'] == 2


def test_uniform_tie_breaks_and_caps_count(db, session_order):
    ref = service.session_ref(db, session_order['id'])
    original = ref.get().to_dict()
    original.update(votes={'2': 2, '3': 3, '4': 4}, status='ready')
    db.collection('daily_orders').document('90').update({'pickup_count': 1})
    winners = set()
    for seed in range(30):
        ref.set(original)
        result = service.transition(db, 90, original['id'], 'finalize', 1, rng=random.Random(seed))
        winners.update(result['selected_ids'])
    assert winners == {2, 3, 4}
    ref.set(original)
    db.collection('daily_orders').document('90').update({'pickup_count': 10})
    assert len(service.transition(db, 90, original['id'], 'finalize', 1)['selected_ids']) == 3


def test_email_failure_retry_and_success_not_repeated(db, session_order, monkeypatch):
    from app.services import email_service
    monkeypatch.setattr(email_service.settings, 'smtp_user', 'test')
    monkeypatch.setattr(email_service.settings, 'smtp_password', 'test')
    calls = []
    monkeypatch.setattr(email_service, '_send', lambda *args: calls.append(args) or False)
    service.notify(db, session_order['id'], 'invite')
    assert len(calls) == 3
    monkeypatch.setattr(email_service, '_send', lambda *args: calls.append(args) or True)
    service.notify(db, session_order['id'], 'invite')
    service.notify(db, session_order['id'], 'invite')
    assert len(calls) == 6


def test_pickup_session_emails_use_shared_order_design(db, session_order, monkeypatch):
    from app.services import email_service

    monkeypatch.setattr(email_service.settings, 'smtp_user', 'test')
    monkeypatch.setattr(email_service.settings, 'smtp_password', 'test')
    monkeypatch.setattr(email_service.settings, 'frontend_url', 'https://lunch.example/')
    calls = []
    monkeypatch.setattr(email_service, '_send', lambda *args: calls.append(args) or True)
    db.collection('daily_orders').document('90').update({'name': 'Cơm & Canh'})
    db.collection('users').document('2').update({'full_name': 'An <A>'})
    sid = session_order['id']

    service.notify(db, sid, 'invite')
    invite = next((subject, body) for email, subject, body in calls if email == 'user2@test.local')
    assert invite[0] == '🎡 Mời quay người lấy cơm (Cơm & Canh) - 10/07/2026'
    assert 'Xin chào <strong>An &lt;A&gt;</strong>' in invite[1]
    assert 'Vòng quay chọn người lấy cơm đã mở.' in invite[1]

    calls.clear()
    result = service.transition(db, 90, sid, 'finalize', 1, rng=random.Random(0))
    service.notify(db, sid, 'result')
    assert len(calls) == 3
    for email, subject, body in calls:
        mid = int(email.removeprefix('user').split('@')[0])
        picked = mid in result['selected_ids']
        assert ('Hôm nay bạn đi lấy cơm' in subject) == picked
        assert ('Bạn đã được chọn' in body) == picked
        assert 'color:#ffe66d' in body
        for member_id in result['selected_ids']:
            assert f'Person {member_id}' in body
    result_bodies = [body for _, _, body in calls]

    calls.clear()
    service.transition(db, 90, sid, 'cancel', 1)
    service.notify(db, sid, 'cancel')
    assert len(calls) == 3
    assert all('đã bị hủy' in body for _, _, body in calls)
    for body in [invite[1], *result_bodies, *(body for _, _, body in calls)]:
        assert '🍱 Lunch With Me' in body
        assert 'background:#1a1a2e' in body
        assert 'background:#ff8c42' in body
        assert 'href="https://lunch.example/order/90"' in body
        assert 'Cơm &amp; Canh' in body


def test_api_lifecycle_history_and_notification_permissions(client, db, admin, session_order, clock, monkeypatch):
    from app.services import email_service
    monkeypatch.setattr(email_service, '_send', lambda *args: True)
    base = '/api/orders/90/collective-pickup'
    sid = session_order['id']
    first = client.post(f'{base}/{sid}/spin', headers=auth_headers(2))
    assert first.status_code == 200
    clock()
    payload = {'spin_id': first.json()['spin_id']}
    finished = client.post(f'{base}/{sid}/finish-spin', headers=auth_headers(2), json=payload)
    assert finished.status_code == 200
    assert finished.json()['votes'] == client.post(
        f'{base}/{sid}/finish-spin', headers=auth_headers(2), json=payload).json()['votes']
    assert client.post(f'{base}/{sid}/finalize', headers=admin['headers']).status_code == 200
    assert client.post(f'{base}/{sid}/notifications/result', headers=auth_headers(2)).status_code == 403
    assert client.post(f'{base}/{sid}/notifications/invite', headers=admin['headers']).status_code == 409
    assert client.post(f'{base}/{sid}/cancel', headers=admin['headers']).status_code == 200
    new = client.post(base, headers=admin['headers'])
    assert new.status_code == 200
    assert new.json()['id'] != sid
    history = client.get(base + '/history', headers=auth_headers(2)).json()
    assert len(history) == 2
    assert any(s['status'] == 'cancelled' and s['votes'] for s in history)
    assert all('notifications' not in s for s in history)
