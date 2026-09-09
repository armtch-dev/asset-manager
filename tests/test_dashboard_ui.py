"""Dashboard keeps all category drilldowns visible and uses real activity labels."""

from sqlalchemy import select

from app.models import Asset, Category
from tests.helpers import create_asset


def test_dashboard_category_bars_and_activity(admin_client, db):
    categories = db.scalars(select(Category).order_by(Category.id)).all()
    db.add_all([
        Asset(name=f"Inventory {category.name}", asset_tag=f"BAR-{category.id}",
              category_id=category.id)
        for category in categories
    ])
    db.commit()
    asset = create_asset(admin_client, name="Activity laptop")
    response = admin_client.get("/")
    assert response.status_code == 200
    body = response.text
    category_panel = body.split('id="category-heading"', 1)[1].split("</section>", 1)[0]
    assert len(categories) > 4
    for category in categories:
        assert f'href="/assets?category_id={category.id}"' in category_panel
        assert category.name in category_panel
    assert 'style="width: 100.0%"' in category_panel
    assert "stroke-dasharray" not in category_panel
    activity = body.split('id="activity-heading"', 1)[1]
    assert "Added" in activity and "Activity laptop" in activity
    assert f'href="/assets/{asset["id"]}"' in activity
    assert "5-year forecast" in body
