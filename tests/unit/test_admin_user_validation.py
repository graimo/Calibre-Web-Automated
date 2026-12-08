"""User validation must render the full editor without persisting partial changes."""
import re
from types import SimpleNamespace

import pytest
from flask import render_template

from cps import admin, constants, ub, usermanagement
from .test_reading_notebook import app_data  # noqa: F401

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("invalid_field", ["email", "kindle_mail"])
def test_invalid_email_renders_editor_and_rolls_back_user_and_shelves(app_data, monkeypatch, invalid_field):
    client, state = app_data
    state.get(ub.User, 1).role = constants.ROLE_ADMIN
    target = state.get(ub.User, 2)
    original = dict(email=target.email, role=target.role, view_settings=target.view_settings)
    state.add_all([
        ub.MagicShelf(id=1, name="Visible public", user_id=1, is_public=1),
        ub.MagicShelf(id=2, name="Hidden public", user_id=1, is_public=1),
    ])
    state.commit()
    state.add(ub.HiddenMagicShelfTemplate(user_id=2, shelf_id=2))
    state.commit()
    client.application.add_url_rule("/admin/user/<int:user_id>", view_func=admin.edit_user, methods=["GET", "POST"])
    config = SimpleNamespace(config_anonbrowse=True, config_kobo_sync=False, config_login_type=0,
                             get_mail_server_configured=lambda: False)
    monkeypatch.setattr(admin, "config", config)
    monkeypatch.setattr(usermanagement, "config", SimpleNamespace(config_allow_reverse_proxy_header_login=False))
    monkeypatch.setattr(admin.calibre_db, "speaking_language", lambda **kw: [])
    monkeypatch.setattr(admin, "get_available_locale", lambda: [])
    monkeypatch.setattr(admin, "get_sidebar_config", lambda: ([], []))
    monkeypatch.setattr(admin, "_", lambda value, **kw: value % kw if kw else value)
    monkeypatch.setattr(ub, "session_commit", state.commit)
    # URL generation and global layout are outside this regression; render the real editor body.
    client.application.jinja_env.globals["url_for"] = lambda *a, **kw: "/test-link"
    seen = []

    def render(template, **context):
        seen.append(context)
        return render_template(template, sidebar=[], **context)

    monkeypatch.setattr(admin, "render_title_template", render)
    path, headers = "/admin/user/2", {"X-Test-User": "1"}
    page = client.get(path, headers=headers)
    assert page.status_code == 200
    csrf_key = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    form = dict(csrf_token=csrf_key, email=target.email, kindle_mail="", auto_send_enabled="on")
    form[invalid_field] = "invalid-address"
    result = client.post(path, headers=headers, data=form)
    assert result.status_code == 200
    assert "Visible public" in result.text and "Hidden public" in result.text
    assert "system_shelf_templates" in seen[-1]
    assert [s.id for s in seen[-1]["visible_public_shelves"]] == [1]
    assert [s.id for s in seen[-1]["hidden_custom_shelves"]] == [2]
    assert (target.email, target.role, target.view_settings) == (
        original["email"], original["role"], original["view_settings"])
    assert target.auto_send_enabled is False
    assert state.query(ub.HiddenMagicShelfTemplate).filter_by(user_id=2).count() == 1
    with client.session_transaction() as session:
        flashes = session.get("_flashes", [])
    assert any(category == "error" and "Email" in text for category, text in flashes)
    assert not any(category == "success" for category, text in flashes)

    # The same page must still save valid input and reflect the updated shelf visibility.
    valid = {**form, invalid_field: target.email if invalid_field == "email" else "",
             "show_custom_shelf_1": "on"}
    result = client.post(path, headers=headers, data=valid)
    assert result.status_code == 200
    assert target.auto_send_enabled is True
    assert [s.id for s in seen[-1]["visible_public_shelves"]] == [1]
    assert [s.id for s in seen[-1]["hidden_custom_shelves"]] == [2]
