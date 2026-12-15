import pytest

from app.config import settings
from tests import TEST_API_KEY, TEST_OPERATOR_KEY

# Clients are NOT authenticated implicitly: use tests.authed_client(app) for
# dashboard routes, so a plain TestClient really proves the unauthenticated path.
settings.api_secret_key = TEST_API_KEY
settings.operator_api_key = TEST_OPERATOR_KEY
# Suites make hundreds of calls from one client; tests that check the limits
# turn them back on.
settings.rate_limit_enabled = False
# Tests run the scheduler explicitly; a background pass would race them.
settings.scheduler_interval_seconds = 0


@pytest.fixture(autouse=True)
def _isolate_recommendation_cache():
    """Give every test a cold advisory cache.

    The cache is deliberately shared across recommender instances in
    production — that is what lets both A/B arms reason from identical advice.
    In a test suite the same sharing means one test's mocked success is served
    to the next test's mocked failure, so each test starts clean.
    """
    from app.recommendation.engine import _SHARED_CACHE

    _SHARED_CACHE.clear()
    yield
    _SHARED_CACHE.clear()
