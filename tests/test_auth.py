async def test_register_login_me(client, auth_headers):
    r = await client.get("/api/v1/users/me", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["email"] == "runner@example.com"
    assert "hashed_password" not in r.json()


async def test_duplicate_email_rejected(client, auth_headers):
    r = await client.post(
        "/api/v1/auth/register", json={"email": "Runner@Example.com", "password": "anotherpass1"}
    )
    assert r.status_code == 409


async def test_bad_password(client, auth_headers):
    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": "wrong-pass"}
    )
    assert r.status_code == 401


async def test_refresh_flow(client, auth_headers):
    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": "hunter2hunter2"}
    )
    tokens = r.json()
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 200
    assert r.json()["access_token"]


async def test_access_token_cannot_be_used_as_refresh(client, auth_headers):
    access = auth_headers["Authorization"].removeprefix("Bearer ")
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": access})
    assert r.status_code == 401


async def test_requires_auth(client):
    r = await client.get("/api/v1/users/me")
    assert r.status_code == 401
    r = await client.get("/api/v1/users/me", headers={"Authorization": "Bearer nonsense"})
    assert r.status_code == 401
