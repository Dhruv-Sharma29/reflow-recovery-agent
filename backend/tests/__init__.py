from fastapi.testclient import TestClient

TEST_API_KEY = "test-key"
TEST_OPERATOR_KEY = "test-operator-key"


def authed_client(app) -> TestClient:
    """A client with the operator key, which opens every dashboard route.

    Plain ``TestClient(app)`` sends no key; ``demo_client`` sends only the
    public demo key.
    """
    return TestClient(app, headers={"X-API-Key": TEST_OPERATOR_KEY})


def demo_client(app) -> TestClient:
    """A client with only the public demo key (the frontend's VITE_API_KEY)."""
    return TestClient(app, headers={"X-API-Key": TEST_API_KEY})
