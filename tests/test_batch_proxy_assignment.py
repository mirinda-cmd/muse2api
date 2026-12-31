"""Batch session import and route assignment with synthetic accounts."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="fixture-only")
    import app
    from test_async_images import Client

    proxies = [{"server": "socks5h://fixture:synthetic-secret@proxy.example:1080"},
               {"server": "http://proxy.example:8080"}]
    servers = ["socks5h://proxy.example:1080", "http://proxy.example:8080"]

    async def check():
        async with Client(app.app, {"Authorization": "Bearer fixture-only"}) as client:
            payload = {"batch": "a | hatch_sess=synthetic-a\nb | hatch_sess=synthetic-b\nc | hatch_sess=synthetic-c",
                       "proxies": proxies}
            response = await client.post("/admin/accounts", json=payload)
            assert response.status_code == 200, response.body
            data = response.json()
            ids = [account["id"] for account in data["added"]]
            assert len(set(ids)) == 3
            assert [account["proxy"]["server"] for account in data["added"]] == [servers[0], servers[1], servers[0]]
            assert "synthetic-secret" not in json.dumps(data)
            assert app.store.get_account(ids[0])["proxy"]["password"] == "synthetic-secret"

            duplicate = await client.post("/admin/accounts", json=payload)
            assert duplicate.status_code == 200, duplicate.body
            assert [a["id"] for a in duplicate.json()["added"]] == ids
            assert len(app.store.accounts) == 3

            request = {"account_ids": ids, "proxies": proxies, "mode": "rotate"}
            app.store.update_account(ids[0], ok=True, proxy_status={"ok": True}, video_cooldown_until=9999999999)
            before = Path(app.CFG.accounts_file).read_bytes()
            app.ACCOUNT_POOL.busy_accounts.add(ids[1])
            try:
                blocked = await client.post("/admin/accounts/proxies/assign", json=request)
                assert blocked.status_code == 409, blocked.body
                assert Path(app.CFG.accounts_file).read_bytes() == before
            finally:
                app.ACCOUNT_POOL.release(ids[1])

            rotated = await client.post("/admin/accounts/proxies/assign", json=request)
            assert rotated.status_code == 200, rotated.body
            assert rotated.json()["changed"] == 3
            assert [a["proxy"]["server"] for a in rotated.json()["accounts"]] == [servers[1], servers[0], servers[1]]
            assert "synthetic-secret" not in json.dumps(rotated.json())
            assert app.store.get_account(ids[0])["proxy_status"] == {}
            assert app.store.get_account(ids[0])["video_cooldown_until"] == 9999999999
            before = Path(app.CFG.accounts_file).read_bytes()
            invalid = await client.post("/admin/accounts/proxies/assign", json={
                **request, "proxies": [proxies[0], {"server": "https://user:private-value@proxy.example:443"}]})
            assert invalid.status_code == 422, invalid.body
            assert "private-value" not in json.dumps(invalid.json())
            assert Path(app.CFG.accounts_file).read_bytes() == before

    asyncio.run(check())
    print("PASS: batch import, stable session ownership, round-robin assignment, lease protection, and secret redaction")
