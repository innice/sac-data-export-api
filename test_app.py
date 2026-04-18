import json
import os
import pytest
from unittest.mock import patch, MagicMock
import app as flask_app


@pytest.fixture
def client():
    flask_app.app.config["TESTING"] = True
    flask_app._token_store.clear()
    with flask_app.app.test_client() as client:
        yield client


def test_export_requires_model_param(client):
    """/export without ?model= should return 400."""
    response = client.get("/export")
    assert response.status_code == 400
    assert b"model" in response.data


def test_export_token_fetch_failure(client):
    """/export should return 401 if client credentials token request fails."""
    import requests as req
    mock_resp = MagicMock()
    mock_resp.text = "unauthorized"
    with patch("app.requests.post") as mock_post:
        mock_post.return_value = mock_resp
        mock_resp.raise_for_status.side_effect = req.HTTPError(response=mock_resp)

        response = client.get("/export?model=MY_MODEL")

    assert response.status_code == 401


def test_export_saves_csv(client, tmp_path):
    """/export should fetch all pages and save a CSV file."""
    mock_rows = [
        {"Account": "A1", "Amount": "100"},
        {"Account": "A2", "Amount": "200"},
    ]
    output_file = str(tmp_path / "test_model.csv")

    with patch("app._get_access_token", return_value="fake-token"), \
         patch("app._fetch_all_pages", return_value=mock_rows):

        response = client.get(f"/export?model=MY_MODEL&output={output_file}")

    assert response.status_code == 200
    data = json.loads(response.data)
    assert data["rows_exported"] == 2
    assert os.path.exists(output_file)
    with open(output_file) as f:
        content = f.read()
    assert "Account" in content
    assert "A1" in content


def test_export_empty_model(client):
    """/export should return success with 0 rows when model has no data."""
    with patch("app._get_access_token", return_value="fake-token"), \
         patch("app._fetch_all_pages", return_value=[]):

        response = client.get("/export?model=EMPTY_MODEL")

    assert response.status_code == 200
    data = json.loads(response.data)
    assert data["rows_exported"] == 0


def test_export_sac_api_error(client):
    """/export should return 502 if the SAC Data Export API returns an error."""
    import requests as req
    mock_resp = MagicMock()
    mock_resp.status_code = 403
    mock_resp.text = "Forbidden"

    with patch("app._get_access_token", return_value="fake-token"), \
         patch("app._fetch_all_pages") as mock_fetch:

        mock_fetch.side_effect = req.HTTPError(response=mock_resp)
        response = client.get("/export?model=MY_MODEL")

    assert response.status_code == 502


def test_list_models(client):
    """/models should return a list of available model IDs and descriptions."""
    mock_response = {
        "value": [
            {"providerName": "MODEL_001", "providerDescription": "Sales Planning"},
            {"providerName": "MODEL_002", "providerDescription": "Cost Planning"},
        ]
    }

    with patch("app._get_access_token", return_value="fake-token"), \
         patch("app.requests.get") as mock_get:

        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_response
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        response = client.get("/models")

    assert response.status_code == 200
    data = json.loads(response.data)
    assert data["count"] == 2
    assert data["models"][0]["id"] == "MODEL_001"
    assert data["models"][0]["description"] == "Sales Planning"


def test_export_error_hints_models(client):
    """/export without ?model= error message should mention /models."""
    response = client.get("/export")
    assert response.status_code == 400
    assert b"/models" in response.data



    """_get_access_token should reuse a cached token without re-calling the token endpoint."""
    flask_app._token_store["current"] = {"access_token": "cached-token"}

    with patch("app.requests.post") as mock_post:
        token = flask_app._get_access_token()
        mock_post.assert_not_called()

    assert token == "cached-token"
