import asyncio
import json
import time
import uuid
from fastapi.testclient import TestClient
from app.main import app
from app.seed import DEFAULT_API_KEY, DEFAULT_DEVICE_TOKEN
from app.models.sms_task import SmsStatus


def test_suite():
    print("=== Running Production SMS Gateway Backend Integration Tests ===")
    
    with TestClient(app) as client:
        # 1. Health check & Metrics
        res = client.get("/health")
        assert res.status_code == 200, f"Health check failed: {res.text}"
        data = res.json()
        print(f"✓ Health check: {data}")

        res = client.get("/metrics")
        assert res.status_code == 200
        assert "sms_processed_total" in res.text
        print("✓ Prometheus /metrics endpoint accessible")

        # 2. Unauthorized send attempt
        res = client.post("/api/v1/sms/send", json={"phone_number": "+79991112233", "message": "Test code 1234"})
        assert res.status_code == 401, f"Expected 401 Unauthorized, got: {res.status_code}"
        print("✓ Unauthorized request properly rejected (401)")

        headers = {"X-API-Key": DEFAULT_API_KEY}

        # 3. Non-RU / Abkhazia / Foreign phone rejection test
        print("✓ Testing Non-RU & Abkhazia phone rejection (balance protection)...")
        # Abkhazia +7940...
        res_abkhazia = client.post("/api/v1/sms/send", json={"phone_number": "+79407123456", "message": "Code 1111", "allow_queue": True}, headers=headers)
        assert res_abkhazia.status_code == 422
        assert "Абхазии" in res_abkhazia.json()["detail"]

        # Kazakhstan +777...
        res_kz = client.post("/api/v1/sms/send", json={"phone_number": "+77777777777", "message": "Code 2222", "allow_queue": True}, headers=headers)
        assert res_kz.status_code == 422
        assert "не является мобильным номером РФ" in res_kz.json()["detail"]

        # Foreign +1...
        res_usa = client.post("/api/v1/sms/send", json={"phone_number": "+12025550123", "message": "Code 3333", "allow_queue": True}, headers=headers)
        assert res_usa.status_code == 422
        assert "не является мобильным номером РФ" in res_usa.json()["detail"]
        print("✓ Foreign and Abkhazia numbers properly rejected with 422!")

        # 4. Offline Device Rejection Test (503 Service Unavailable)
        res_offline = client.post("/api/v1/sms/send", json={"phone_number": "+79991112233", "message": "Test code"}, headers=headers)
        assert res_offline.status_code == 503
        assert "SMS-шлюз сейчас недоступен" in res_offline.json()["detail"]
        print("✓ Offline phone check verified: returns 503 Service Unavailable when device is offline")

        # 5. Idempotency Key Test with allow_queue=True
        idemp_key = f"test_order_uniq_{uuid.uuid4().hex[:8]}"
        payload_1 = {
            "phone_number": "+7 999 111-22-33",
            "message": "Код для входа: 4421",
            "idempotency_key": idemp_key,
            "ttl_seconds": 300,
            "allow_queue": True
        }
        res_1 = client.post("/api/v1/sms/send", json=payload_1, headers=headers)
        assert res_1.status_code == 201
        data_1 = res_1.json()
        task_id_1 = data_1["task_id"]
        assert data_1["is_duplicate"] is False
        print(f"✓ Primary SMS created: Task ID = {task_id_1}")

        # Send second request with identical idempotency_key
        res_2 = client.post("/api/v1/sms/send", json=payload_1, headers=headers)
        assert res_2.status_code == 201
        data_2 = res_2.json()
        assert data_2["task_id"] == task_id_1
        assert data_2["is_duplicate"] is True
        print("✓ Idempotency verified: duplicate request returned existing task with is_duplicate=True")

        # 5. TTL / Expired Verification Code Test
        payload_expired = {
            "phone_number": "+7 999 888-77-66",
            "message": "Срочный код: 9999",
            "ttl_seconds": 1,  # Expires in 1 second!
            "allow_queue": True
        }
        res_exp = client.post("/api/v1/sms/send", json=payload_expired, headers=headers)
        assert res_exp.status_code == 201
        expired_task_id = res_exp.json()["task_id"]
        print(f"✓ Created short-TTL task: {expired_task_id}")

        print("  Waiting 1.5 seconds for TTL expiration...")
        time.sleep(1.5)

        # 5. WebSocket Device connection and processing
        print("✓ Testing WebSocket connection as Android Device...")
        with client.websocket_connect(f"/ws/device?token={DEFAULT_DEVICE_TOKEN}") as ws:
            # When connected, device receives pending task_1, but NOT expired_task!
            msg_raw = ws.receive_text()
            msg = json.loads(msg_raw)
            active_task_id = msg["task_id"]
            print(f"✓ Android received active task via WebSocket: {active_task_id}")
            assert msg["type"] == "send_sms"
            assert "sim_slot" in msg

            # Android sends heartbeat with battery status
            ws.send_text(json.dumps({"type": "heartbeat", "battery_level": 94, "is_charging": True}))
            while True:
                ack = json.loads(ws.receive_text())
                if ack.get("type") == "heartbeat_ack":
                    break
            print("✓ Heartbeat sent and acknowledged")

            # Android reports SMS as SENT
            ws.send_text(json.dumps({
                "type": "status",
                "task_id": active_task_id,
                "status": "SENT"
            }))
            time.sleep(0.3)

            # Android reports SMS as DELIVERED
            ws.send_text(json.dumps({
                "type": "status",
                "task_id": active_task_id,
                "status": "DELIVERED"
            }))
            time.sleep(0.3)

            # Test live code-only send while phone is online (should succeed with 201)
            res_auto = client.post(
                "/api/v1/sms/send",
                json={"phone_number": "+79993332211", "code": "6541", "idempotency_key": f"auto_{uuid.uuid4().hex[:6]}"},
                headers=headers
            )
            assert res_auto.status_code == 201
            auto_data = res_auto.json()
            assert "6541" in auto_data["message"]
            print(f"✓ Code-only auto-template generated while online: '{auto_data['message']}'")

        # 6. Verify active task is DELIVERED and expired task is EXPIRED
        res_check_1 = client.get(f"/api/v1/sms/{active_task_id}", headers=headers)
        assert res_check_1.status_code == 200
        assert res_check_1.json()["status"] == "DELIVERED"
        print(f"✓ Active task status in DB: {res_check_1.json()['status']}")

        res_check_exp = client.get(f"/api/v1/sms/{expired_task_id}", headers=headers)
        assert res_check_exp.status_code == 200
        assert res_check_exp.json()["status"] == "EXPIRED"
        print(f"✓ Expired task status in DB correctly marked: {res_check_exp.json()['status']}")

        # 7. Test Anti-Fraud Spintax & Template Rotation Preview
        print("✓ Testing Anti-Fraud Template Generation & Rotation...")
        res_prev = client.get("/api/v1/templates/preview?code=9911&count=5", headers=headers)
        assert res_prev.status_code == 200
        variations = res_prev.json()["variations"]
        assert len(variations) == 5
        print(f"  Generated {len(variations)} sample variations:")
        for v in variations[:3]:
            print(f"    -> {v}")

        # 8. Check Admin panel
        res = client.get("/admin/login")
        assert res.status_code == 200
        print("✓ SQLAdmin login interface accessible (200 OK)")

        # 8b. Loyalty templates: {service} substituted, missing service rejected, no "никому" on redeem
        print("✓ Testing loyalty template categories...")
        for cat, must in (("loyalty_auth", "код"), ("loyalty_redeem", "кассир")):
            for i in range(6):
                r = client.post("/api/v1/sms/send", headers=headers, json={
                    "phone_number": f"+7928{cat == 'loyalty_auth' and 5 or 6}{i:06d}", "code": "4821",
                    "template_category": cat, "variables": {"service": "Кофейня «Зерно|{x}»"},
                    "use_homoglyphs": False, "allow_queue": True})
                assert r.status_code == 201, r.text
                msg = r.json()["message"]
                assert "Кофейня «Зерно|{x}»" in msg and "4821" in msg and "{" not in msg.replace("{x}", ""), msg
                assert must in msg.lower(), msg
                if cat == "loyalty_redeem":
                    assert "никому" not in msg.lower(), msg
            print(f"    {cat} -> {msg}")
        r = client.post("/api/v1/sms/send", headers=headers, json={
            "phone_number": "+79287770000", "code": "1111", "template_category": "loyalty_redeem", "allow_queue": True})
        assert r.status_code == 422 and "service" in r.text, r.text
        r = client.get("/api/v1/templates", headers=headers)
        cats = {t["category"] for t in r.json()}
        assert {"auth", "action", "recovery", "loyalty_auth", "loyalty_redeem"} <= cats, cats
        print("✓ Loyalty templates OK (missing 'service' → 422)")

        # 8c. Client-owned templates: private to the API key, used by id or by own category
        print("✓ Testing client-owned templates...")
        import sqlite3, secrets as _secrets
        from app.config import settings as _settings
        other_key = f"sms_ak_{_secrets.token_hex(16)}"
        _db = sqlite3.connect(_settings.DATABASE_URL.split("///", 1)[1])
        _db.execute("INSERT INTO api_keys (key, name, is_active, created_at) VALUES (?, 'Other', 1, '2026-01-01 00:00:00')", (other_key,))
        _db.commit(); _db.close()
        other = {"X-API-Key": other_key}
        global_ids = {t["id"] for t in client.get("/api/v1/templates", headers=headers).json()}

        bad = client.post("/api/v1/templates", headers=headers, json={"name": "bad", "category": "promo", "template_text": "Привет {имя}"})
        assert bad.status_code == 422, bad.text
        bad = client.post("/api/v1/templates", headers=headers, json={"name": "bad", "category": "promo", "template_text": "Код {code"})
        assert bad.status_code == 422, bad.text

        r = client.post("/api/v1/templates", headers=headers, json={
            "name": "Welcome", "category": "promo_welcome",
            "template_text": "{Привет|Здравствуйте}, {name}! {service} дарит {bonus} баллов."})
        assert r.status_code == 201, r.text
        own = r.json()
        assert own["scope"] == "own" and own["variables"] == ["name", "service", "bonus"], own
        # Own auth template overrides global auth rotation for this client only
        r = client.post("/api/v1/templates", headers=headers, json={
            "name": "My auth", "category": "auth", "template_text": "MYAPP: {code}"})
        own_auth = r.json()

        listed = client.get("/api/v1/templates?scope=own", headers=headers).json()
        assert {t["id"] for t in listed} == {own["id"], own_auth["id"]}, listed
        all_t = client.get("/api/v1/templates", headers=headers).json()
        assert all(t["scope"] == "global" for t in all_t if t["id"] in global_ids)

        # Send by id without code (template has no {code})
        r = client.post("/api/v1/sms/send", headers=headers, json={
            "phone_number": "+79281110001", "template_id": own["id"], "use_homoglyphs": False, "allow_queue": True,
            "variables": {"name": "Анна", "service": "Зерно", "bonus": 100}})
        assert r.status_code == 201, r.text
        assert "Анна" in r.json()["message"] and "100 баллов" in r.json()["message"], r.json()
        # Send by own category
        r = client.post("/api/v1/sms/send", headers=headers, json={
            "phone_number": "+79281110002", "template_category": "promo_welcome", "use_homoglyphs": False,
            "allow_queue": True, "variables": {"name": "Иван", "service": "Зерно", "bonus": 5}})
        assert r.status_code == 201 and "Иван" in r.json()["message"], r.text
        # Missing variable → 422
        r = client.post("/api/v1/sms/send", headers=headers, json={
            "phone_number": "+79281110003", "template_id": own["id"], "allow_queue": True, "variables": {"name": "X"}})
        assert r.status_code == 422 and "service" in r.text, r.text
        # Own auth replaces global auth rotation for this client
        r = client.post("/api/v1/sms/send", headers=headers, json={
            "phone_number": "+79281110004", "code": "7777", "use_homoglyphs": False, "allow_queue": True})
        assert r.status_code == 201 and r.json()["message"].startswith("MYAPP: 7777"), r.text

        # Other client: can't see, read, edit, delete or use it; its auth rotation is still global
        assert own["id"] not in {t["id"] for t in client.get("/api/v1/templates", headers=other).json()}
        assert client.get(f"/api/v1/templates/{own['id']}", headers=other).status_code == 404
        assert client.patch(f"/api/v1/templates/{own['id']}", headers=other, json={"name": "x"}).status_code == 404
        assert client.delete(f"/api/v1/templates/{own['id']}", headers=other).status_code == 404
        assert client.post("/api/v1/templates/preview", headers=other, json={"template_id": own["id"]}).status_code == 404
        r = client.post("/api/v1/sms/send", headers=other, json={
            "phone_number": "+79281110005", "code": "8888", "use_homoglyphs": False, "allow_queue": True})
        assert r.status_code == 201 and "MYAPP" not in r.json()["message"], r.text
        r = client.post("/api/v1/sms/send", headers=other, json={
            "phone_number": "+79281110006", "template_id": own["id"], "code": "9999", "use_homoglyphs": False,
            "allow_queue": True, "variables": {"name": "Z", "service": "Z", "bonus": 1}})
        assert r.status_code == 201 and "Z!" not in r.json()["message"] and "9999" in r.json()["message"], r.text
        # Other client's category without its own templates and without code → 422 (not a literal {code})
        r = client.post("/api/v1/sms/send", headers=other, json={
            "phone_number": "+79281110007", "template_category": "promo_welcome", "allow_queue": True})
        assert r.status_code == 422, r.text

        # Global templates are read-only
        gid = next(iter(global_ids))
        assert client.patch(f"/api/v1/templates/{gid}", headers=headers, json={"name": "x"}).status_code == 403
        assert client.delete(f"/api/v1/templates/{gid}", headers=headers).status_code == 403

        # Preview, PATCH, DELETE own
        pv = client.post("/api/v1/templates/preview", headers=headers, json={
            "template_text": "{A|B} {service}", "variables": {}, "count": 3}).json()
        assert pv["missing_variables"] == ["service"] and len(pv["variations"]) == 3, pv
        r = client.patch(f"/api/v1/templates/{own['id']}", headers=headers, json={"is_active": False})
        assert r.status_code == 200 and r.json()["is_active"] is False and r.json()["updated_at"]
        assert client.delete(f"/api/v1/templates/{own_auth['id']}", headers=headers).status_code == 204
        assert client.get(f"/api/v1/templates/{own_auth['id']}", headers=headers).status_code == 404
        r = client.post("/api/v1/sms/send", headers=headers, json={
            "phone_number": "+79281110008", "code": "1212", "use_homoglyphs": False, "allow_queue": True})
        assert r.status_code == 201 and "MYAPP" not in r.json()["message"], r.text
        print("✓ Client templates are private, usable by id/category, editable only by owner")

        # 9. Zero-touch provisioning: admin creates a QR code, phone enrolls itself
        print("✓ Testing phone provisioning (QR / code / .exe enrollment)...")
        res = client.post("/admin/login", data={"username": "admin", "password": "admin123"}, follow_redirects=False)
        assert res.status_code in (302, 303)
        res = client.post("/admin/provisioning/codes", data={"source": "qr", "ttl_minutes": "60", "max_uses": "1", "name_prefix": "Test"}, follow_redirects=False)
        assert res.status_code == 303
        page = client.get(res.headers["location"]).text
        import re as _re
        code = _re.search(r'data-copy="([A-Z0-9]{4}-[A-Z0-9]{4})"', page).group(1)
        assert "smsgw://enroll?" in page and "<svg" in page

        hw = f"hw-{uuid.uuid4().hex[:8]}"
        res = client.post("/api/v1/provision/enroll", json={"code": code.lower().replace("-", ""), "hardware_id": hw, "model": "Pixel", "sim_count": 2})
        assert res.status_code == 200, res.text
        enrolled = res.json()
        assert enrolled["is_new"] and enrolled["token"].startswith("sms_dev_") and enrolled["name"] == "Test 1"

        # Same phone again → same device/token even though the code is used up
        res = client.post("/api/v1/provision/enroll", json={"code": code, "hardware_id": hw})
        assert res.status_code == 200 and res.json()["token"] == enrolled["token"] and not res.json()["is_new"]
        # Another phone → rejected (max_uses=1)
        res = client.post("/api/v1/provision/enroll", json={"code": code, "hardware_id": hw + "x"})
        assert res.status_code == 410
        # Unknown code
        assert client.post("/api/v1/provision/enroll", json={"code": "ZZZZ-ZZZZ"}).status_code == 404

        # Enrolled device can connect over WebSocket with the issued token
        with client.websocket_connect(f"/ws/device?token={enrolled['token']}") as ws2:
            ws2.send_text(json.dumps({"type": "heartbeat", "battery_level": 50}))
            assert json.loads(ws2.receive_text())["type"] == "heartbeat_ack"
        print(f"✓ Phone enrolled with code {code} as '{enrolled['name']}' and connected via WebSocket")

    print("\n🎉 ALL PRODUCTION BACKEND TESTS PASSED SUCCESSFULLY! 🎉\n")


if __name__ == "__main__":
    test_suite()
