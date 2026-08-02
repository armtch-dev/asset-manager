"""Cache-Control on /static responses (CachedStaticFiles in app/main.py).

Static assets (app.css, htmx.min.js, alpine.min.js, the Inter woff2 fonts)
only change between image builds, so they should carry a day-long
Cache-Control header instead of forcing a revalidation round trip on every
page navigation. API responses must not pick up the same header.
"""


def test_static_asset_has_cache_control(client):
    response = client.get("/static/js/htmx.min.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=86400"


def test_api_response_has_no_static_cache_control(client):
    response = client.get("/api/v1/healthz")
    assert response.status_code == 200
    assert response.headers.get("cache-control") != "public, max-age=86400"
