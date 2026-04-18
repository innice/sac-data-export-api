import csv
import json
import os
import requests

from flask import Flask, request, jsonify


app = Flask(__name__)

client_id = os.environ["SAC_CLIENT_ID"]
client_secret = os.environ["SAC_CLIENT_SECRET"]

token_url = os.environ.get("SAC_TOKEN_URL", "https://prev-analyticscoe.authentication.eu10.hana.ondemand.com/oauth/token")
sac_base_url = os.environ.get("SAC_BASE_URL", "https://prev-analyticscoe.eu10.hcs.cloud.sap")

_token_store = {}


def _get_access_token():
    """Fetch a token via client credentials, caching it until it expires."""
    token = _token_store.get("current")
    if token:
        return token["access_token"]

    resp = requests.post(
        token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    resp.raise_for_status()
    _token_store["current"] = resp.json()
    return _token_store["current"]["access_token"]


def _fetch_all_pages(url, headers):
    """Fetch all pages from a paginated SAC Data Export endpoint."""
    all_rows = []
    while url:
        resp = requests.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        rows = data.get("value", data.get("data", []))
        all_rows.extend(rows if isinstance(rows, list) else [rows])
        url = data.get("@odata.nextLink") or data.get("nextLink")
    return all_rows


@app.route("/token-clear", methods=["GET"])
def token_clear():
    """Clear the cached token so a fresh one is fetched on next request."""
    _token_store.clear()
    return jsonify({"status": "token cache cleared"})


@app.route("/token-info", methods=["GET"])
def token_info():
    """Decode and display the current access token claims (scopes, expiry, client)."""
    try:
        access_token = _get_access_token()
    except requests.HTTPError as e:
        return jsonify({"error": "Failed to obtain access token", "detail": e.response.text}), 401

    # Decode JWT payload without verification to inspect scopes and claims
    try:
        import base64
        payload_b64 = access_token.split(".")[1]
        padding = 4 - len(payload_b64) % 4
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * padding))
        return jsonify({
            "client_id": payload.get("client_id") or payload.get("cid"),
            "scopes": payload.get("scope", []),
            "authorities": payload.get("authorities", []),
            "expires_at": payload.get("exp"),
            "issued_for": payload.get("azp"),
            "zone": payload.get("zid"),
        })
    except Exception as e:
        return jsonify({"error": "Could not decode token", "detail": str(e)}), 500


@app.route("/model-sizes", methods=["GET"])
def model_sizes():
    """
    Get row count for all models in parallel and save top 10 to CSV.

    Query params:
      output - output filename (optional, defaults to model_sizes.csv)
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    output_file = request.args.get("output", "model_sizes.csv")

    try:
        access_token = _get_access_token()
    except requests.HTTPError as e:
        return jsonify({"error": "Failed to obtain access token", "detail": e.response.text}), 401

    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

    # Fetch all providers
    try:
        resp = requests.get(
            f"{sac_base_url}/api/v1/dataexport/administration/Namespaces(NamespaceID='sac')/Providers",
            headers=headers,
        )
        resp.raise_for_status()
        providers = resp.json().get("value", [])
    except requests.HTTPError as e:
        return jsonify({"error": f"SAC API error: {e.response.status_code}", "detail": e.response.text}), 502

    def get_count(p):
        model_id = p.get("ProviderName", "")
        service_url = p.get("ServiceURL", "")
        try:
            r = requests.get(service_url + "FactData/$count", headers=headers, timeout=10)
            count = int(r.text.strip()) if r.ok and r.text.strip().isdigit() else 0
        except Exception:
            count = 0
        return {"model": model_id, "row_count": count, "provider_id": p.get("ProviderID", "")}

    results = []
    with ThreadPoolExecutor(max_workers=20) as executor:
        futures = {executor.submit(get_count, p): p for p in providers}
        for future in as_completed(futures):
            results.append(future.result())

    results.sort(key=lambda x: x["row_count"], reverse=True)
    top10 = results[:10]

    output_path = os.path.join(os.path.dirname(__file__), output_file)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["model", "row_count", "provider_id"])
        writer.writeheader()
        writer.writerows(top10)

    return jsonify({
        "status": "success",
        "models_checked": len(results),
        "file": output_path,
        "top10": top10,
    })


@app.route("/models", methods=["GET"])
def list_models():
    """List all available models from the SAC Data Export API."""
    try:
        access_token = _get_access_token()
    except requests.HTTPError as e:
        return jsonify({"error": "Failed to obtain access token", "detail": e.response.text}), 401

    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

    try:
        resp = requests.get(f"{sac_base_url}/api/v1/dataexport/administration/Namespaces(NamespaceID='sac')/Providers", headers=headers)
        resp.raise_for_status()
        data = resp.json()
    except requests.HTTPError as e:
        return jsonify({"error": f"SAC API error: {e.response.status_code}", "detail": e.response.text}), 502

    providers = data.get("value", data.get("data", data))
    models = [
        {
            "id": p.get("ProviderName", p.get("providerName", p.get("id"))),
            "provider_id": p.get("ProviderID", ""),
            "description": p.get("Description", p.get("ProviderDescription", p.get("description", ""))),
            "service_url": p.get("ServiceURL", ""),
        }
        for p in (providers if isinstance(providers, list) else [providers])
    ]
    return jsonify({"models": models, "count": len(models)})


@app.route("/export", methods=["GET"])
def export_model_facts():
    """
    Export fact data from a SAC planning model and save to a CSV file.

    Query params:
      model  - SAC model ID (required)
      output - output filename (optional, defaults to <model>.csv)
    """
    model_id = request.args.get("model")
    if not model_id:
        return jsonify({"error": "Missing required query param: model. Call /models to list available model IDs."}), 400

    output_file = request.args.get("output", f"{model_id}.csv")

    try:
        access_token = _get_access_token()
    except requests.HTTPError as e:
        return jsonify({"error": "Failed to obtain access token", "detail": e.response.text}), 401

    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

    # Look up the provider's ServiceURL by ProviderName
    try:
        resp = requests.get(
            f"{sac_base_url}/api/v1/dataexport/administration/Namespaces(NamespaceID='sac')/Providers",
            headers=headers,
        )
        resp.raise_for_status()
        providers = resp.json().get("value", [])
        provider = next((p for p in providers if p.get("ProviderName") == model_id), None)
        if not provider:
            return jsonify({"error": f"Model '{model_id}' not found. Call /models to list available models."}), 404
        facts_url = provider["ServiceURL"] + "FactData"
    except requests.HTTPError as e:
        return jsonify({"error": f"SAC API error: {e.response.status_code}", "detail": e.response.text}), 502

    try:
        rows = _fetch_all_pages(facts_url, headers)
    except requests.HTTPError as e:
        return jsonify({"error": f"SAC API error: {e.response.status_code}", "detail": e.response.text}), 502

    if not rows:
        return jsonify({"status": "success", "rows_exported": 0, "file": output_file})

    output_path = os.path.join(os.path.dirname(__file__), output_file)
    fieldnames = list(rows[0].keys()) if isinstance(rows[0], dict) else []
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        if fieldnames:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        else:
            f.write(json.dumps(rows, indent=2))

    return jsonify({
        "status": "success",
        "rows_exported": len(rows),
        "file": output_path,
    })


if __name__ == "__main__":
    app.run()
