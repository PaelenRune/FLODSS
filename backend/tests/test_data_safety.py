"""Regression tests for cross-account data safety, input handling and resource limits."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.api.routes import benchmarks, layouts
from app.core.config import settings
from app.core.security import JobConcurrencyManager
from app.db.database import db_manager
from app.main import app
from app.services.auth_service import AuthService


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Client using real authentication on its own empty database."""
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'safety.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    app.dependency_overrides.pop(get_current_user, None)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _guest(client):
    token = client.post('/api/auth/demo-login').json()['session_token']
    client.cookies.clear()
    headers = {'Authorization': f'Bearer {token}'}
    return headers, client.get('/api/projects', headers=headers).json()[0]['id']


def _names(client, headers, project_id):
    return [p['name'] for p in client.get(f'/api/projects/{project_id}/problems', headers=headers).json()]


def test_same_problem_id_never_overwrites_another_project(client):
    (a, project_a), (b, project_b) = _guest(client), _guest(client)

    def save(headers, project_id, name):
        response = client.post(
            f'/api/projects/{project_id}/problems', json={'id': 'SHARED_ID', 'name': name}, headers=headers
        )
        assert response.status_code == 201, response.text
        return response.json()

    first_a = save(a, project_a, 'A1')
    first_b = save(b, project_b, 'B1')
    assert first_a['id'] == 'SHARED_ID' != first_b['id']
    assert _names(client, a, project_a) == ['A1']
    assert _names(client, b, project_b) == ['B1']

    # Saving again updates each project's own record and keeps its creation time.
    second_a, second_b = save(a, project_a, 'A2'), save(b, project_b, 'B2')
    assert (second_a['id'], second_a['created_at']) == (first_a['id'], first_a['created_at'])
    assert (second_b['id'], second_b['created_at']) == (first_b['id'], first_b['created_at'])
    assert _names(client, a, project_a) == ['A2']
    assert _names(client, b, project_b) == ['B2']

    # The derived record stays in use even after the original id becomes free.
    with db_manager.get_connection() as conn:
        conn.execute("DELETE FROM facility_problems WHERE id = 'SHARED_ID'")
    assert save(b, project_b, 'B3')['id'] == first_b['id']
    assert _names(client, b, project_b) == ['B3']


@pytest.mark.parametrize('payload', [
    {'id': 5, 'name': 'x'},
    {'name': 5},
    {'name': 'x', 'facility_data': 'text'},
    {'name': 'x', 'facility_data': [1]},
])
def test_malformed_problem_payload_is_rejected(client, payload):
    headers, project_id = _guest(client)
    assert client.post(f'/api/projects/{project_id}/problems', json=payload, headers=headers).status_code == 422


def test_blank_project_name_is_rejected(client):
    headers, _ = _guest(client)
    assert client.post('/api/projects', json={'name': '    '}, headers=headers).status_code == 422
    assert client.post('/api/projects', json={'name': '  Plan A '}, headers=headers).json()['name'] == 'Plan A'


@pytest.mark.parametrize('endpoint', [
    'strategy/analyze', 'strategy/solve', 'ai/explain-local', 'ai/preview-payload',
])
def test_problem_id_is_never_opened_as_a_path(client, tmp_path, endpoint):
    headers, _ = _guest(client)
    secret = tmp_path / 'outside.json'
    secret.write_text(json.dumps({'marker': 'TOP_SECRET_MARKER'}), encoding='utf-8')
    response = client.post(f'/api/{endpoint}', json={'problem_id': str(secret)}, headers=headers)
    assert response.status_code == 404
    assert 'TOP_SECRET_MARKER' not in response.text


def test_non_problem_example_file_is_reported_as_missing(client):
    headers, _ = _guest(client)
    for endpoint in ('evaluation/evaluate', 'layouts/validate'):
        response = client.post(
            f'/api/{endpoint}', json={'problem_id': 'sample_layout', 'layout': {}}, headers=headers
        )
        assert response.status_code == 404


def test_catalog_does_not_expose_server_paths(client):
    headers, _ = _guest(client)
    for item in client.get('/api/problems/examples', headers=headers).json():
        assert '/' not in item['file_path'] and '\\' not in item['file_path']


def test_grid_conversion_honours_and_bounds_cell_size(client):
    headers, _ = _guest(client)

    def convert(cell_size):
        return client.post(
            '/api/layouts/convert/continuous-to-grid',
            json={
                'layout': {'facility_width': 100, 'facility_height': 50, 'placements': {}},
                'cell_size': cell_size,
            },
            headers=headers,
        )

    grid = convert(10).json()['representation']
    assert (grid['cell_size'], grid['rows'], grid['columns']) == (10, 5, 10)
    too_fine = convert(0.001)
    assert too_fine.status_code == 400
    assert str(layouts.MAX_GRID_CELLS) in too_fine.json()['detail']


def test_streamed_body_over_limit_is_rejected(client):
    headers, _ = _guest(client)

    def send(megabytes):
        def chunks():
            for _ in range(megabytes):
                yield b' ' * (1024 * 1024)
            yield b'{}'
        return client.post(
            '/api/problems/validate', content=chunks(), headers={**headers, 'Content-Type': 'application/json'}
        )

    assert send(2).status_code == 200
    rejected = send(11)
    assert rejected.status_code == 413
    assert rejected.headers['X-Content-Type-Options'] == 'nosniff'


def _admin(client):
    login = client.post(
        '/api/auth/login',
        json={'email': settings.DEFAULT_ADMIN_EMAIL, 'password': settings.DEFAULT_ADMIN_PASSWORD},
    ).json()
    client.cookies.clear()
    return {'Authorization': f"Bearer {login['session_token']}"}, login['user']['id']


@pytest.mark.parametrize('change', [{'is_active': False}, {'role': 'VIEWER'}])
def test_last_active_admin_cannot_be_removed(client, change):
    headers, admin_id = _admin(client)
    url = f'/api/auth/users/{admin_id}/status'
    assert client.patch(url, json=change, headers=headers).status_code == 409
    assert client.get('/api/auth/users', headers=headers).status_code == 200

    # Allowed once another active administrator exists.
    with db_manager.get_connection() as conn:
        guest_id = AuthService.login_guest_user(conn)['user'].id
    promoted = client.patch(f'/api/auth/users/{guest_id}/status', json={'role': 'ADMIN'}, headers=headers)
    assert promoted.status_code == 200
    assert client.patch(url, json=change, headers=headers).status_code == 200


def test_gemini_endpoint_enforces_account_permission(client):
    headers, _ = _guest(client)
    body = {'problem_id': 'FLP_ACADEMIC_4', 'payload_hash': 'x', 'consent_token': 'x', 'client_session_id': 'x'}
    # Permitted accounts get past the permission check and fail on the hash instead.
    assert client.post('/api/ai/explain-gemini', json=body, headers=headers).status_code == 400
    with db_manager.get_connection() as conn:
        conn.execute('UPDATE users SET allow_gemini = 0')
    denied = client.post('/api/ai/explain-gemini', json=body, headers=headers)
    assert denied.status_code == 403
    assert 'Gemini access' in denied.json()['detail']


def test_job_slots_are_never_oversubscribed():
    for _ in range(20):
        manager = JobConcurrencyManager()
        barrier = Barrier(16)

        def grab(index):
            barrier.wait(timeout=10)
            return manager.acquire(f'user-{index % 8}', max_concurrent=1, max_total=4)

        with ThreadPoolExecutor(max_workers=16) as pool:
            assert sum(pool.map(grab, range(16))) == 4


def test_benchmark_tests_do_not_write_to_tracked_results():
    assert 'experiments' not in benchmarks.RESULTS_DIR.parts
