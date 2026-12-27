import pytest

from app.config import Settings


@pytest.mark.parametrize("url", ["postgres://u:p@h/db?sslmode=require", "postgresql://u:p@h/db?sslmode=require"])
def test_hosted_postgres_urls_name_our_driver(url):
    s = Settings(database_url=url)
    assert s.sqlalchemy_url == "postgresql+psycopg2://u:p@h/db?sslmode=require" and s.database_backend == "postgresql"
