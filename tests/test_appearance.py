from app.models import User
from app.services.auth import hash_password


def test_appearance_preferences_available_to_viewers(client, db):
    db.add(User(email='appearance@example.test', password_hash=hash_password('viewer-password'),
                role='viewer'))
    db.commit()
    client.post('/login', data={'email': 'appearance@example.test', 'password': 'viewer-password'})
    response = client.get('/account')
    assert response.status_code == 200
    assert 'appearancePreferences()' in response.text
    assert 'Compact table rows' in response.text
    assert 'Slate sidebar' in response.text
    assert '/static/js/appearance.js' in response.text
