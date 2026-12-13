from fastapi.testclient import TestClient

TEST_API_KEY = "test-key"


def authed_client(app) -> TestClient:
    """A client that sends the dashboard key. Plain ``TestClient(app)`` sends none."""
    return TestClient(app, headers={"X-API-Key": TEST_API_KEY})
