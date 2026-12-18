"""Issue #13: token read endpoints must never echo the bearer secret."""
from tests.test_user_accounts import Harness, run


def test_admin_token_read_endpoints_only_expose_masked_key():
    async def scenario():
        async with Harness() as h:
            created = await h.client.post('/api/admin/tokens/generate', params={'name': 'secret-key'})
            assert created.status_code == 201, created.text
            full_key = created.json()['key']
            token_id = created.json()['id']
            assert full_key.startswith('sk-')

            listed = await h.client.get('/api/admin/tokens')
            assert listed.status_code == 200, listed.text
            assert full_key not in listed.text
            item = next(t for t in listed.json() if t['id'] == token_id)
            assert 'key' not in item
            assert item['key_hint'].endswith(full_key[-4:])

            detail = await h.client.get(f'/api/admin/tokens/{token_id}')
            assert detail.status_code == 200, detail.text
            assert full_key not in detail.text
            assert 'key' not in detail.json()
            assert detail.json()['key_hint'] == item['key_hint']

            for method, path, payload in [
                ('PUT', f'/api/admin/tokens/{token_id}', {'name': 'renamed'}),
                ('POST', f'/api/admin/tokens/{token_id}/disable', None),
                ('POST', f'/api/admin/tokens/{token_id}/enable', None),
                ('POST', f'/api/admin/tokens/{token_id}/reset-quota', None),
            ]:
                response = await h.client.request(method, path, json=payload)
                assert response.status_code == 200, response.text
                assert full_key not in response.text
                assert 'key' not in response.json()

            explicit = await h.client.post('/api/admin/tokens', json={'key': 'sk-explicit-caller-key', 'name': 'explicit'})
            assert explicit.status_code == 201, explicit.text
            assert explicit.json()['key'] == 'sk-explicit-caller-key'
            explicit_id = explicit.json()['id']
            assert 'sk-explicit-caller-key' not in (await h.client.get(f'/api/admin/tokens/{explicit_id}')).text

    run(scenario())


def test_personal_token_read_endpoints_only_expose_masked_key():
    async def scenario():
        async with Harness() as h:
            await h.create_user('carol')
            await h.use_user('carol')
            created = await h.client.post('/api/me/tokens', json={'name': 'second'})
            assert created.status_code == 201, created.text
            full_key = created.json()['key']
            token_id = created.json()['id']

            listed = await h.client.get('/api/me/tokens')
            assert listed.status_code == 200, listed.text
            assert full_key not in listed.text
            assert all('key' not in item for item in listed.json())
            listed_item = next(t for t in listed.json() if t['id'] == token_id)
            assert listed_item['key_hint'].endswith(full_key[-4:])

            renamed = await h.client.patch(f'/api/me/tokens/{token_id}', json={'name': 'renamed'})
            assert renamed.status_code == 200, renamed.text
            assert full_key not in renamed.text and 'key' not in renamed.json()

            defaulted = await h.client.post(f'/api/me/tokens/{token_id}/default')
            assert defaulted.status_code == 200, defaulted.text
            assert full_key not in defaulted.text and 'key' not in defaulted.json()

            rotated = await h.client.post(f'/api/me/tokens/{token_id}/rotate')
            assert rotated.status_code == 200, rotated.text
            rotated_key = rotated.json()['key']
            assert rotated_key != full_key

            after_rotation = await h.client.get('/api/me/tokens')
            assert rotated_key not in after_rotation.text
            assert full_key not in after_rotation.text

    run(scenario())


def test_read_schemas_do_not_declare_a_full_key_field():
    from rotor.schemas.token import TokenListItem, TokenPublic, TokenResponse

    assert 'key' not in TokenPublic.model_fields
    assert 'key_hint' in TokenPublic.model_fields
    assert 'key' not in TokenListItem.model_fields
    assert 'key_hint' in TokenListItem.model_fields
    # Creation is the only schema that carries the full secret.
    assert 'key' in TokenResponse.model_fields


def test_token_schemas_normalize_expire_time_to_utc():
    from datetime import datetime, timezone
    from rotor.schemas.token import TokenCreate, TokenUpdate

    created = TokenCreate(
        key='sk-timezone-create-key',
        name='tz-create',
        expire_time='2030-05-01T20:30:00+08:00',
    )
    assert created.expire_time == datetime(2030, 5, 1, 12, 30, tzinfo=timezone.utc)

    updated = TokenUpdate(expire_time='2030-05-01T07:30:00-05:00')
    assert updated.expire_time == datetime(2030, 5, 1, 12, 30, tzinfo=timezone.utc)

    naive = TokenUpdate(expire_time=datetime(2030, 5, 1, 12, 30))
    assert naive.expire_time == datetime(2030, 5, 1, 12, 30, tzinfo=timezone.utc)

    cleared = TokenUpdate(expire_time=None)
    assert cleared.expire_time is None


def test_admin_token_api_persists_utc_expire_time_in_sqlite():
    from datetime import datetime
    from rotor.models.token import Token

    async def scenario():
        async with Harness() as h:
            created = await h.client.post(
                '/api/admin/tokens',
                json={
                    'key': 'sk-admin-tz-persist-key',
                    'name': 'tz-token',
                    'expire_time': '2030-05-01T20:30:00+08:00',
                },
            )
            assert created.status_code == 201, created.text
            token_id = created.json()['id']

            async with h.sessions() as db:
                stored = await db.get(Token, token_id)
                assert stored.expire_time == datetime(2030, 5, 1, 12, 30)

            updated = await h.client.put(
                f'/api/admin/tokens/{token_id}',
                json={'expire_time': '2030-06-01T02:15:00+08:00'},
            )
            assert updated.status_code == 200, updated.text

            async with h.sessions() as db:
                stored = await db.get(Token, token_id)
                assert stored.expire_time == datetime(2030, 5, 31, 18, 15)

            generated = await h.client.post(
                '/api/admin/tokens/generate',
                params={'name': 'tz-generated', 'expire_time': '2030-07-01T01:45:00+08:00'},
            )
            assert generated.status_code == 201, generated.text
            gen_id = generated.json()['id']

            async with h.sessions() as db:
                stored = await db.get(Token, gen_id)
                assert stored.expire_time == datetime(2030, 6, 30, 17, 45)

    run(scenario())
