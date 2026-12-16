import json

from tools.account_probe import network_record, sanitize_file, sanitize_sample


def test_sanitize_nested_account_response_keeps_public_numeric_fields():
    sample = {
        "customer": {"phoneNumber": "+380501234512", "first_name": "Тестове Ім’я", "surname": "Тестовий",
                     "deliveryAddress": {"city": "Київ", "street": "Тестова"}, "cardNumber": 1234567891234},
        "receipts": [{"fiscalNumber": "FN-12345", "items": [{"ean": "4821234567890", "price": 42.5}]}],
        "oauth": {"accessToken": "invented-access", "refresh_token": "invented-refresh", "expires_in": 3600},
        "headers": {"Authorization": "Bearer invented", "Set-Cookie": "session=invented; HttpOnly"},
    }
    assert sanitize_sample(sample) == {
        "customer": {"phoneNumber": "[masked]", "first_name": "[masked]", "surname": "[masked]",
                     "deliveryAddress": {"city": "[masked]", "street": "[masked]"}, "cardNumber": 0},
        "receipts": [{"fiscalNumber": "[masked]", "items": [{"ean": "4821234567890", "price": 42.5}]}],
        "oauth": {"accessToken": "[masked]", "refresh_token": "[masked]", "expires_in": 3600},
        "headers": {"Authorization": "[masked]", "Set-Cookie": "[masked]"},
    }


def test_sanitize_jsonl_masks_dynamic_keys_opaque_text_and_url_parts(tmp_path):
    source = tmp_path / "private.jsonl"
    target = tmp_path / "fixture.jsonl"
    records = [
        {"url": "https://user:pw@example.test/cabinet/%2B380501234512?code=secret#private",
         "note": "Замовлення тестового покупця на тестову адресу"},
        {"cards": {"1234567891234": {"balance": 5}}, "message": "Bearer invented"},
    ]
    source.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    sanitize_file(source, target)
    assert [json.loads(row) for row in target.read_text(encoding="utf-8").splitlines()] == [
        {"url": "https://example.test/cabinet/:masked", "note": "[masked]"},
        {"cards": {"[masked]": {"balance": 5}}, "message": "[masked]"},
    ]


def test_network_response_records_only_safe_metadata_from_oauth_redirect():
    url = "http://localhost:8097/oauth/silpo/callback?code=invented&state=private#redirect"
    response = {"url": url, "status": 302, "mime": "text/html", "headers": {
        "Content-Type": "text/html; charset=utf-8", "Set-Cookie": "session=invented; HttpOnly",
        "Location": "https://example.test/?token=invented",
    }, "body": {"code": "invented"}}
    assert network_record("GET", response) == {
        "method": "GET", "url": "http://localhost:8097/oauth/silpo/callback", "status": 302,
        "content_type": "text/html", "json_shape": None,
    }
