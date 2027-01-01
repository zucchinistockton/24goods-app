"""ADR-084: one confirmation for one sensitive request (#225), the mail server (#223)."""

from __future__ import annotations

import inspect
import re

import pytest
from fastapi import APIRouter
from sqlalchemy import text

from app.core import secretbox
from tests.authenticator import SoftKey, proof_header
from tests.test_passkeys_224 import add_first, audits, confirmed
from tests.test_twofactor import code, enrol

API = "/api/v1"
ADMIN = f"{API}/admin"
TOKEN = {"name": "bot", "scopes": ["stats"], "allowed_ips": ["203.0.113.7"]}


@pytest.fixture
def strict(env, monkeypatch):
    monkeypatch.setattr(env.res.settings, "confirm_sensitive", True)
    return env


async def ask(c, method: str, url: str, body: dict) -> dict:
    r = await c.request(method, url, json=body)
    assert r.status_code == 428 and r.json()["error"]["code"] == "confirmation_required", r.text
    return r.json()["error"]["confirmation"]


async def tokens(env) -> int:
    return await env.scalar("SELECT count(*) FROM api_tokens")


async def test_passkey_confirms_exactly_one_request(strict):
    env = strict
    c, _ = await env.login("admin")
    key = SoftKey()
    await add_first(c, key)
    conf = await ask(c, "POST", f"{ADMIN}/api-tokens", TOKEN)
    assert conf["action"] == "api_token.create" and conf["expires_in"] == 120
    assert {"field": "allowed_ips", "old": None, "new": "203.0.113.7/32"} in conf["lines"]
    assert await tokens(env) == 0  # nothing happened yet
    # another body with the same confirmation: refused, and the confirmation is spent
    head = proof_header(conf, passkey=key.get(conf["options"]))
    r = await c.post(
        f"{ADMIN}/api-tokens", json={**TOKEN, "allowed_ips": ["198.51.100.1"]}, headers=head
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "confirmation_mismatch"
    r = await c.post(f"{ADMIN}/api-tokens", json=TOKEN, headers=head)
    assert r.status_code == 409
    assert await tokens(env) == 0
    # the honest way, then a replay
    conf = await ask(c, "POST", f"{ADMIN}/api-tokens", TOKEN)
    head = proof_header(conf, passkey=key.get(conf["options"]))
    assert (await c.post(f"{ADMIN}/api-tokens", json=TOKEN, headers=head)).status_code == 201
    assert (await c.post(f"{ADMIN}/api-tokens", json=TOKEN, headers=head)).status_code == 409
    assert await tokens(env) == 1 and await audits(env, "security.confirmed") == 1


async def test_other_session_and_other_user_cannot_use_it(strict):
    env = strict
    c, u = await env.login("admin")
    key = SoftKey()
    await add_first(c, key)
    for other_user in (False, True):
        conf = await ask(c, "POST", f"{ADMIN}/api-tokens", TOKEN)
        head = proof_header(conf, passkey=key.get(conf["options"]))
        if other_user:
            c2, _ = await env.login("admin")
        else:
            c2 = env.client()
            c2.cookies.set("sid", await env.res.sessions.create(u.id, u.tenant_id, u.role))
        r = await c2.post(f"{ADMIN}/api-tokens", json=TOKEN, headers=head)
        assert r.status_code == 409, r.text
    assert await tokens(env) == 0


async def test_wrong_key_or_code_is_refused_when_a_passkey_exists(strict):
    env = strict
    c, _u, secret, _ = await enrol(env, role="admin")
    key = SoftKey()
    await add_first(c, key, code=code(secret, 1))
    for proof in (lambda o: {"passkey": SoftKey().get(o)}, lambda _o: {"code": code(secret, 1)}):
        conf = await ask(c, "POST", f"{ADMIN}/api-tokens", TOKEN)
        r = await c.post(
            f"{ADMIN}/api-tokens", json=TOKEN, headers=proof_header(conf, **proof(conf["options"]))
        )
        assert r.status_code == 422 and r.json()["error"]["code"] == "passkey_invalid"
    assert await tokens(env) == 0


async def test_code_confirms_until_a_passkey_exists(strict):
    env = strict
    c, _u, secret, _ = await enrol(env, role="admin")
    conf = await ask(c, "POST", f"{ADMIN}/api-tokens", TOKEN)
    assert conf["method"] == "totp" and conf["options"] is None
    r = await c.post(f"{ADMIN}/api-tokens", json=TOKEN, headers=proof_header(conf, code="000000"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "two_factor_invalid"
    conf = await ask(c, "POST", f"{ADMIN}/api-tokens", TOKEN)
    good = proof_header(conf, code=code(secret, 1))
    assert (await c.post(f"{ADMIN}/api-tokens", json=TOKEN, headers=good)).status_code == 201


async def test_without_any_second_factor_nothing_can_be_confirmed(strict):
    c, _ = await strict.login("admin")
    r = await c.post(f"{ADMIN}/api-tokens", json=TOKEN)
    assert r.status_code == 403 and r.json()["error"]["code"] == "second_factor_needed"


async def test_garbage_headers(strict):
    c, _ = await strict.login("admin")
    await add_first(c, SoftKey())
    for bad in ("x", "x.y", ".", "a.e30", "ü.é".encode()):
        r = await c.post(f"{ADMIN}/api-tokens", json=TOKEN, headers={"X-Confirmation": bad})
        assert r.status_code == 409, bad


# ------------------------------------------------------------------ mail server (#223)
MAIL = {"host": "smtp.good.example", "port": 587, "username": "shop", "security": "starttls"}


async def _mail(env, c) -> None:
    assert (await c.put(f"{ADMIN}/site", json={"email": MAIL})).status_code == 200
    r = await c.put(f"{ADMIN}/site/secrets", json={"name": "smtp_password", "value": "hunter2222"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    "change", [{"host": "evil.example"}, {"port": 25}, {"username": "x"}, {"security": "none"}]
)
async def test_new_mail_server_never_gets_the_old_password(env, change):
    c, _ = await env.login("admin")
    await _mail(env, c)
    r = await c.put(f"{ADMIN}/site", json={"email": {"from_name": "Shop"}})  # not the route
    assert r.json()["secrets"]["smtp_password"]["configured"] is True
    r = await c.put(f"{ADMIN}/site", json={"email": change})
    assert r.status_code == 200 and r.json()["secrets"]["smtp_password"]["configured"] is False
    async with env.api_session() as db:
        got = await secretbox.get_secret(db, env.res.settings, env.tenant_id, "smtp_password")
        assert got is None


async def test_unencrypted_mail_is_refused_in_production(env, monkeypatch):
    c, _u, secret, _ = await enrol(env, role="admin")
    monkeypatch.setattr(env.res.settings, "env", "prod")
    body = {"email": {**MAIL, "security": "none"}}
    conf = await ask(c, "PUT", f"{ADMIN}/site", body)  # production always asks
    r = await c.put(f"{ADMIN}/site", json=body, headers=proof_header(conf, code=code(secret, 1)))
    assert r.status_code == 422 and r.json()["error"]["code"] == "mail_no_tls"


async def test_site_settings_ask_only_for_sensitive_changes(strict):
    env = strict
    c, _ = await env.login("admin")
    key = SoftKey()
    await add_first(c, key)
    assert (await c.put(f"{ADMIN}/site", json={"email": {"from_name": "Shop"}})).status_code == 200
    conf = await ask(c, "PUT", f"{ADMIN}/site", {"email": MAIL})
    assert {"field": "email.host", "old": "", "new": "smtp.good.example"} in conf["lines"]
    r = await confirmed(c, key, "PUT", f"{ADMIN}/site", {"email": MAIL})
    assert r.status_code == 200
    # saving the same page again changes nothing sensitive
    assert (await c.put(f"{ADMIN}/site", json={"email": MAIL})).status_code == 200
    conf = await ask(c, "PUT", f"{ADMIN}/site", {"security": {"staff_ip_allowlist": ["192.0.2.1"]}})
    assert conf["lines"][0]["field"] == "security.staff_ip_allowlist"
    conf = await ask(
        c, "PUT", f"{ADMIN}/site", {"payments": {"channels": {"zpay_alipay": {"enabled": False}}}}
    )
    assert conf["lines"][0]["field"] == "channel.zpay_alipay"


async def test_password_and_email_of_staff_need_it_buyers_do_not(strict):
    env = strict
    c, _ = await env.login("admin")
    await add_first(c, SoftKey())
    body = {"current_password": "correct horse battery", "new_password": "another long pass 1"}
    await ask(c, "POST", f"{API}/me/credentials", body)
    b, _ = await env.login("buyer")
    assert (await b.post(f"{API}/me/credentials", json=body)).status_code == 200


# ------------------------------------------------------------------ nothing forgotten
# Every admin change that does NOT ask, by module and handler. A new route fails this test until
# somebody decides: ask for a confirmation, or add it here.
FREE = {
    "announcements": "admin_create admin_delete admin_patch put_settings",
    "blocking": "add_blocked delete_blocked suspend unsuspend",
    "categories": "create_category delete_category patch_category",
    "downloads": "create_download remove_download update_download add_version remove_version "
    "promote_version",
    "importer": "import_image_fetch import_fetch import_parse",
    "ordering": "put_catalog_settings reorder_categories pin_category reorder_products pin_product",
    "payment_gateways": "set_order",  # only the order of gateways that were confirmed one by one
    "payment_ops": "test_bepusdt test_gateway create_test_payment",
    "procurement_cards": "reset_failed put_rule",
    "procurement_jobs": "mark_failed fulfil_manually new_attempt requery retry switch_source "
    "void_job",
    "procurement_options": "generate_variants diagnose_half_check decide_half_check put_options",
    "procurement_pricing": "apply put_settings put_target",
    "procurement_redeem": "cdk_set lookup put_settings",
    "procurement_sources": "add_source sort_sources set_routing update_source check_source",
    "settings": "email_test telegram_test",
    "sms": "put_config",
    "suppliers": "probe_supplier reset_breaker",
    "staff_orders": "check_account",  # free of charge at the supplier
    "supply": "make_main",  # only the order of sources that are already enabled, like sort_sources
    "tokens": "revoke_token",
    "v3": "create_article delete_article patch_article find_cards void_cards replace_card",
    "router": "put_agent_status upload_content_image assign close send_message unpin_conversation "
    "pin_conversation create_quote mark_read typing cancel deliver change_price release_hold "
    "update_delivery after_sales_period "
    "requeue_delivery admin_resolve_signup create_product bulk_products delete_product "
    "patch_product assign_cards_to_variant import_cards upload_product_image restore_product "
    "create_variant delete_variant patch_variant admin_create admin_patch withdraw_quote "
    "create_reply_template delete_reply_template update_reply_template admin_remove_domain "
    "create update activate renew",
}
MUST = {
    ("POST", "/admin/api-tokens"),
    ("PUT", "/admin/site"),
    ("PUT", "/admin/site/secrets"),
    ("PUT", "/admin/procurement/funding"),
    ("POST", "/admin/suppliers"),
    ("PATCH", "/admin/suppliers/{supplier_id}"),
    ("POST", "/admin/orders/{order_id}/refund"),
    ("POST", "/admin/orders/{order_id}/support-session/reveal"),
    ("POST", "/admin/users/{user_id}/2fa/reset"),
    ("POST", "/admin/after-sales/{ticket_id}/action"),
    ("POST", "/admin/payouts/{payout_id}/decide"),
}


def _admin_routes():
    """Every state-changing route of the routers the app mounts: (method, path, handler)."""
    import app.main as main

    routers = {id(v): v for v in vars(main).values() if isinstance(v, APIRouter)}
    for router in routers.values():
        for r in router.routes:
            path = getattr(r, "path", "")
            if path.startswith("/admin"):
                for m in sorted(r.methods - {"GET", "HEAD", "OPTIONS"}):
                    yield m, path, r.endpoint


def test_every_admin_change_asks_or_is_listed():
    assert len(list(_admin_routes())) > 80  # the walk itself works
    asks, unlisted = set(), []
    for method, path, fn in _admin_routes():
        if "confirm.require(" in inspect.getsource(fn):
            asks.add((method, path))
        elif fn.__name__ not in FREE.get(fn.__module__.rpartition(".")[2], "").split():
            unlisted.append(f"{method} {path} {fn.__module__}.{fn.__name__}")
    assert not unlisted, unlisted
    # path parameters may be renamed; the routes themselves may not lose their question
    norm = lambda s: {(m, re.sub(r"\{[^}]+\}", "{}", p)) for m, p in s}  # noqa: E731
    assert norm(MUST) <= norm(asks), norm(MUST) - norm(asks)
    money = {p for _, p in asks}
    for part in ("wallets", "payment-gateways", "payment-attempts"):
        assert any(part in p for p in money), part


# ------------------------------------------------------------------ API tokens (#226)
async def test_token_works_only_from_its_addresses(env):
    from tests.test_api_tokens_v52 import bearer

    c, _ = await env.login("admin")
    r = await c.post(f"{ADMIN}/api-tokens", json={"name": "x", "scopes": ["stats"]})
    assert r.status_code == 422  # a new token needs a list
    t = (await c.post(f"{ADMIN}/api-tokens", json=TOKEN)).json()
    assert t["allowed_ips"] == ["203.0.113.7/32"]
    b = bearer(env, t["token"])
    for _ in range(2):
        assert (await b.get(f"{ADMIN}/stats")).status_code == 401
    assert await audits(env, "api_token.refused_address") == 1
    good = bearer(env, t["token"], **{"X-Forwarded-For": "203.0.113.7"})
    assert (await good.get(f"{ADMIN}/stats")).status_code == 200


async def test_tokens_for_buyers_data_are_short_lived(env):
    c, _ = await env.login("admin")
    body = {**TOKEN, "scopes": ["chat"]}
    r = await c.post(f"{ADMIN}/api-tokens", json={**body, "expires_in_days": 31})
    assert r.status_code == 422
    assert (await c.post(f"{ADMIN}/api-tokens", json=body)).status_code == 201
    days = "SELECT extract(day FROM expires_at - now()) FROM api_tokens"
    assert 28 <= await env.scalar(days) <= 30


async def test_old_token_without_a_list_keeps_working(env):
    from tests.test_api_tokens_v52 import bearer

    c, _ = await env.login("admin")
    t = (await c.post(f"{ADMIN}/api-tokens", json=TOKEN)).json()
    async with env.owner_session() as db:
        await db.execute(text("UPDATE api_tokens SET allowed_ips = '{}'"))
        await db.commit()
    assert (await bearer(env, t["token"]).get(f"{ADMIN}/stats")).status_code == 200
