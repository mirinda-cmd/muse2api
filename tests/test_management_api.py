"""Exercise the new authenticated admin routes with synthetic records only."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from asgi_client import request


def main():
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home, MUSE2API_KEY="fixture-only")
        import app
        from engine import MuseProxyError

        def call(method, path, payload=None, expected=200, key="fixture-only", target=None):
            result = request(target or app.app, method, path, payload, key=key)
            assert result.status == expected, (method, path, result.status, result.text)
            return result.json()

        call("GET", "/admin/proxies", expected=401, key="invalid-key")
        account = app.store.add_account({"hatch_sess": "synthetic-account"}, "Fixture")
        aid = account["id"]
        added = call("POST", "/admin/proxies", {"proxies": [
            {"server": "socks5h://fixture:synthetic-secret@proxy.example:1080"},
            {"server": "http://second.example:8080"},
        ]})
        assert added["count"] == 2
        assert "synthetic-secret" not in str(added)
        pid, unused = [row["id"] for row in added["proxies"]]
        path = "/admin/proxies/" + pid
        binding = {"account_ids": [aid]}
        call("POST", path + "/assign", binding, expected=409)
        with patch("proxy_pool._probe", return_value=(True, 12, "")):
            assert call("POST", path + "/test")["status"] == "healthy"
        app.ACCOUNT_POOL.busy_accounts.add(aid)
        try:
            call("POST", path + "/assign", binding, expected=409)
            assert not app.store.get_account(aid).get("proxy")
        finally:
            app.ACCOUNT_POOL.busy_accounts.discard(aid)
        assert call("POST", path + "/assign", binding)["changed"] == 1
        assert call("POST", path + "/assign", binding)["changed"] == 0
        assert app.store.get_account(aid)["proxy"]["password"] == "synthetic-secret"
        listing = call("GET", "/admin/proxies")["proxies"]
        assert listing[0]["account_count"] == 1
        assert "synthetic-secret" not in str(listing)
        call("DELETE", path, expected=409)
        assert call("DELETE", "/admin/proxies/" + unused)["deleted"] is True
        assert call("PATCH", path, {"name": "Office proxy"})["name"] == "Office proxy"
        assert call("PATCH", path, {"enabled": False})["status"] == "disabled"
        accounts = call("GET", "/admin/accounts")["accounts"]
        assert accounts[0]["inventory_proxy_status"] == "disabled"
        try:
            app.ACCOUNT_POOL.acquire(account_id=aid, timeout=1)
        except MuseProxyError:
            pass
        else:
            raise AssertionError("disabled route was leased")
        assert aid not in app.ACCOUNT_POOL.busy_accounts
        call("POST", path + "/test", expected=409)
        assert call("PATCH", path, {"enabled": True})["status"] == "unchecked"
        with patch("proxy_pool._probe", return_value=(True, 8, "")):
            call("POST", path + "/test")
        print("PASS: proxy inventory auth, redaction, verification, bindings, busy lease and disabled route")

        imported = call("POST", "/admin/proxies", {"proxies": [
            {"server": "http://192.0.2.7:29999:fixture:pa:ss@1"},
            {"server": "socks5h://192.0.2.7:29999:fixture:pa:ss@1"},
            {"server": "http://192.0.2.8:8080"},
        ]})
        assert imported["count"] == 3
        assert [row["proxy"]["server"] for row in imported["proxies"]] == [
            "http://192.0.2.7:29999", "socks5h://192.0.2.7:29999", "http://192.0.2.8:8080",
        ]
        assert "pa:ss@1" not in str(imported)
        for row in imported["proxies"][:2]:
            assert app.PROXY_POOL.get(row["id"])["proxy"] == {
                "server": row["proxy"]["server"], "username": "fixture", "password": "pa:ss@1",
            }
            assert row["status"] == "unchecked"
        print("PASS: seller-format HTTP and SOCKS5 imports preserve credentials and redact public results")

        # The existing in-process ASGI client has a non-local hostname. Adapt
        # its scope for the local-only launch endpoint without opening a browser.
        async def local_app(scope, receive, send):
            scope = dict(scope, server=("localhost", 80))
            scope["headers"] = [(k, b"localhost" if k == b"host" else v) for k, v in scope["headers"]]
            await app.app(scope, receive, send)

        session = {"session_id": "synthetic-window", "label": "Fixture", "status": "browser_open"}
        start_path = "/admin/guided-login/start"
        with patch.object(app.GUIDED_LOGIN, "start", return_value=session) as launch:
            call("POST", start_path, {"account_id": aid}, expected=403)
            launch.assert_not_called()
            assert call("POST", start_path, {"account_id": aid}, target=local_app) == session
            launch.assert_called_once_with("Fixture", aid, app.store.get_account(aid)["proxy"])
        with patch.object(app.GUIDED_LOGIN, "status", return_value=session):
            assert call("GET", "/admin/guided-login/status/synthetic-window", target=local_app) == session
        closed = {**session, "status": "cancelled"}
        with patch.object(app.GUIDED_LOGIN, "cancel", return_value=closed):
            assert call("POST", "/admin/guided-login/cancel/synthetic-window", target=local_app) == closed
        print("PASS: guided login local-only guard, selected route, status and cancel wiring")

        save = "/admin/guided-login/save/synthetic-window"
        def window(label, account_id, cookies):
            state = {**session, "label": label, "account_id": account_id}
            return patch.multiple(app.GUIDED_LOGIN, status=lambda _id: state, read_cookies=lambda _id: (cookies, {}),
                                  finish=lambda _id, saved: {**state, "account_id": saved, "status": "saved"})
        with window("New", None, {"hatch_sess": "fresh-login"}):
            call("POST", save, expected=403)
        count = len(app.store.accounts)
        with window("New", None, {"datr": "visitor"}):
            assert "尚未检测到登录" in call("POST", save, expected=409, target=local_app)["detail"]
        assert len(app.store.accounts) == count
        with window("New", None, {"hatch_sess": "fresh-login"}):
            saved = call("POST", save, target=local_app)
            assert saved["created"] and saved["label"] == "New" and saved["session"]["status"] == "saved"
            again = call("POST", save, target=local_app)
        assert again["account_id"] == saved["account_id"] and not again["created"]
        assert "fresh-login" not in str(saved)
        with window("Fixture", aid, {"hatch_sess": "fresh-login"}):      # signed in to another account's Muse login
            call("POST", save, expected=409, target=local_app)
        assert app.store.get_account(aid)["cookies"]["hatch_sess"] == "synthetic-account"
        with window("Fixture", aid, {"hatch_sess": "renewed-login"}):
            assert not call("POST", save, target=local_app)["created"]
        assert app.store.get_account(aid)["cookies"]["hatch_sess"] == "renewed-login"
        print("PASS: guided login is stored only after sign-in, in the right account")

        # One account behind a dead proxy must not fail requests other accounts can serve.
        other = saved["account_id"]
        with patch("proxy_pool._probe", return_value=(False, 5, "offline")):
            assert call("POST", path + "/test")["status"] == "quarantined"
        for kind in (None, "video"):
            for _ in range(3):
                lease = app.ACCOUNT_POOL.acquire(timeout=1, kind=kind)
                app.ACCOUNT_POOL.release(lease["id"])
                assert lease["id"] == other
        app.store.update_account(other, enabled=False)
        for kind in (None, "video"):
            try:
                app.ACCOUNT_POOL.acquire(timeout=1, kind=kind)
            except MuseProxyError:
                pass
            else:
                raise AssertionError("quarantined route was leased")
        print("PASS: quarantined proxies are skipped and reported only when nothing else is left")


if __name__ == "__main__":
    main()
