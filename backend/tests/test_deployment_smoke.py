"""Exercise public entry points without the suite's authentication override."""

from fastapi.testclient import TestClient

from app.main import app
from app.api.deps import get_current_user
from app.core.config import settings
from app.db.database import db_manager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from app.services import auth_service
import re
import pytest
from app.main import FRONTEND_DIST


def test_root_health_matches_api_health():
    with TestClient(app) as client:
        root = client.get('/health')
        api = client.get(f'{settings.API_V1_PREFIX}/health')
    assert root.status_code == api.status_code == 200
    assert root.json()['status'] == api.json()['status']


def test_demo_login_issues_usable_session(tmp_path, monkeypatch):
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'fresh-demo.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    app.dependency_overrides.pop(get_current_user, None)
    with TestClient(app) as client:
        for _ in range(2):
            response = client.post(f'{settings.API_V1_PREFIX}/auth/demo-login')
            assert response.status_code == 200, response.text
            assert response.json()['session_token']
            profile = client.get(f'{settings.API_V1_PREFIX}/auth/me')
            assert profile.status_code == 200
            assert re.fullmatch(r'guest-[0-9a-f]{12}@flodss\.local', profile.json()['email'])


def test_demo_logins_get_isolated_guest_accounts(tmp_path, monkeypatch):
    """Each visitor gets a private guest: no shared projects and no shared concurrency quota."""
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'isolated-demo.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    app.dependency_overrides.pop(get_current_user, None)
    with TestClient(app) as client:
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(lambda _: client.post(f'{settings.API_V1_PREFIX}/auth/demo-login'), range(3)))
        assert [r.status_code for r in responses] == [200, 200, 200]
        user_ids = {r.json()['user']['id'] for r in responses}
        assert len(user_ids) == 3
        project_ids = set()
        for r in responses:
            projects = client.get(
                f'{settings.API_V1_PREFIX}/projects',
                headers={'Authorization': f"Bearer {r.json()['session_token']}"},
            ).json()
            assert len(projects) == 1
            project_ids.add(projects[0]['id'])
        assert len(project_ids) == 3


def test_expired_guest_accounts_are_purged(tmp_path, monkeypatch):
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'purge-demo.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    with TestClient(app) as client:
        old = client.post(f'{settings.API_V1_PREFIX}/auth/demo-login').json()['user']['id']
        with db_manager.get_connection() as conn:
            conn.execute("UPDATE users SET created_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (old,))
            conn.execute("UPDATE sessions SET expires_at = '2000-01-02T00:00:00+00:00' WHERE user_id = ?", (old,))
            conn.commit()
        fresh = client.post(f'{settings.API_V1_PREFIX}/auth/demo-login').json()['user']['id']
        with db_manager.get_connection() as conn:
            assert conn.execute('SELECT COUNT(*) FROM users WHERE id = ?', (old,)).fetchone()[0] == 0
            assert conn.execute('SELECT COUNT(*) FROM research_projects WHERE owner_user_id = ?', (old,)).fetchone()[0] == 0
            assert conn.execute('SELECT COUNT(*) FROM users WHERE id = ?', (fresh,)).fetchone()[0] == 1


def test_tokenless_requests_do_not_create_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'anon.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    monkeypatch.setattr(settings, 'AUTH_ENFORCED', False)
    app.dependency_overrides.pop(get_current_user, None)
    with TestClient(app) as client:
        for _ in range(10):
            assert client.get(f'{settings.API_V1_PREFIX}/problems/examples').status_code == 200
        with db_manager.get_connection() as conn:
            assert conn.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM users WHERE email = 'guest@flodss.local'").fetchone()[0] == 1


def test_production_refuses_published_default_admin_password(tmp_path, monkeypatch):
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'prod-admin.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    monkeypatch.setattr(settings, 'ENVIRONMENT', 'production')
    monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', 'FlodssAdmin2026!')
    with TestClient(app) as client:
        response = client.post(
            f'{settings.API_V1_PREFIX}/auth/login',
            json={'email': settings.DEFAULT_ADMIN_EMAIL, 'password': 'FlodssAdmin2026!'},
        )
        assert response.status_code == 401


def test_production_rotates_existing_default_admin_to_configured_password(tmp_path, monkeypatch):
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'prod-rotate.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', 'FlodssAdmin2026!')
    with TestClient(app):
        pass  # development start seeds the admin with the published default
    monkeypatch.setattr(settings, 'ENVIRONMENT', 'production')
    monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', 'A-strong-unique-Passw0rd!')
    with TestClient(app) as client:
        login = lambda pw: client.post(
            f'{settings.API_V1_PREFIX}/auth/login',
            json={'email': settings.DEFAULT_ADMIN_EMAIL, 'password': pw},
        )
        assert login('FlodssAdmin2026!').status_code == 401
        assert login('A-strong-unique-Passw0rd!').status_code == 200


@pytest.mark.parametrize('seeded_in_production', [True, False])
def test_locked_production_admin_unlocks_once_password_is_configured(tmp_path, monkeypatch, seeded_in_production):
    """On a persistent database, setting DEFAULT_ADMIN_PASSWORD later must unlock a locked admin."""
    monkeypatch.setattr(db_manager, '_custom_db_path', str(tmp_path / 'prod-unlock.db'))
    monkeypatch.setattr(db_manager, '_migrated', False)
    published, strong = 'FlodssAdmin2026!', 'A-strong-unique-Passw0rd!'

    def login_status(password):
        # A real restart clears the in-memory login limiter; each call here simulates one.
        auth_service.rate_limiter.reset_all()
        with TestClient(app) as client:
            return client.post(
                f'{settings.API_V1_PREFIX}/auth/login',
                json={'email': settings.DEFAULT_ADMIN_EMAIL, 'password': password},
            ).status_code

    monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', published)
    if not seeded_in_production:
        assert login_status(published) == 200
    monkeypatch.setattr(settings, 'ENVIRONMENT', 'production')
    assert login_status(published) == 401
    # Still locked (and still able to start) while the password is unset, blank or too short.
    for unusable in (published, '', '        ', 'short'):
        monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', unusable)
        assert login_status(published) == 401

    monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', strong)
    assert login_status(strong) == 200
    assert login_status(published) == 401

    # A password already in use is not overwritten by later configuration changes.
    monkeypatch.setattr(settings, 'DEFAULT_ADMIN_PASSWORD', 'Another-unique-Passw0rd!')
    assert login_status(strong) == 200


@pytest.mark.skipif(not (FRONTEND_DIST / 'index.html').exists(), reason='Build frontend before production SPA smoke test')
def test_production_spa_and_built_assets():
    with TestClient(app) as client:
        index = client.get('/', headers={'Accept': 'text/html'})
        assert index.status_code == 200
        assert 'text/html' in index.headers['content-type']
        assets = re.findall(r'(?:src|href)="(/assets/[^\"]+)"', index.text)
        assert assets
        for asset in assets:
            assert client.get(asset).status_code == 200
        assert client.get('/workspace/layout', headers={'Accept': 'text/html'}).text == index.text
        assert client.get(f'{settings.API_V1_PREFIX}/not-a-route', headers={'Accept': 'text/html'}).status_code == 404
