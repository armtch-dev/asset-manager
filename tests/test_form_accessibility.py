"""Accessible names and validation feedback must survive HTMX replacements."""

import re

import pytest

from tests.helpers import create_asset

INVALID_CONTROLS = re.compile(r'<(?:input|select|textarea)\b[^>]*aria-invalid="true"')


def assert_invalid(html, field, error_id):
    control = re.search(rf'<(?:input|select|textarea) id="{field}"[^>]*>', html)
    assert control and 'aria-invalid="true"' in control[0]
    assert error_id in re.search(r'aria-describedby="([^"]+)"', control[0])[1].split()
    assert html.count(f'id="{error_id}"') == 1
    assert f'<label for="{field}"' in html


@pytest.mark.parametrize("path, fields", [
    ("/account", ["profile-name", "profile-email", "current_password", "new_password",
                  "confirm_password"]),
    ("/admin/tabs/users", ["new-user-email", "new-user-password", "new-role"]),
    ("/admin/tabs/tokens", ["token-name", "new-role"]),
    ("/admin/tabs/lookups?kind=vendors", ["lookup-name", "lookup-url"]),
])
def test_form_labels(admin_client, path, fields):
    response = admin_client.get(path)
    assert response.status_code == 200
    assert not INVALID_CONTROLS.search(response.text)
    for field in fields:
        assert f'<label for="{field}"' in response.text
        assert response.text.count(f'id="{field}"') == 1


@pytest.mark.parametrize("path, data, field, error_id", [
    ("/assets/new", {"name": "Test", "category_id": "bad"}, "category_id", "category_id-error"),
    ("/people/new", {"full_name": "Ada", "email": "bad"}, "email", "email-error"),
    ("/admin/users", {"email": "bad"}, "new-user-email", "user-error"),
    ("/admin/users", {"email": "ada@example.org"}, "new-user-password", "user-error"),
    ("/admin/tokens", {"name": "  "}, "token-name", "token-error"),
    ("/admin/lookups/vendors", {"name": "  "}, "lookup-name", "lookup-error"),
    ("/account/password", {"new_password": "short"}, "new_password", "password-error"),
    ("/account/password", {"new_password": "a longer password"}, "confirm_password",
     "password-error"),
])
def test_invalid_field_describes_its_own_error(admin_client, path, data, field, error_id):
    response = admin_client.post(path, data=data)
    assert response.status_code == 422
    assert_invalid(response.text, field, error_id)
    assert len(INVALID_CONTROLS.findall(response.text)) == 1


def test_upload_error_keeps_file_hint_and_label(admin_client):
    asset = create_asset(admin_client)
    response = admin_client.post(
        f"/assets/{asset['id']}/attachments", files={"file": ("bad.pdf", b"invalid")}
    )
    assert response.status_code == 415
    assert_invalid(response.text, "attachment-file", "attachment-error")
    assert 'aria-describedby="attachment-error attachment-hint"' in response.text
    assert '<label for="attachment-type"' in response.text
    assert '<select id="attachment-type"' in response.text
