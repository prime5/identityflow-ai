from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.models import CustomerRequest

CUSTOMER = {"full_name": "Ada Lovelace", "email": "ada@example.com", "country": "GB"}


def test_create_onboarding() -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 201
    body = response.json()
    assert UUID(body["workflow_id"]).version == 4
    assert body["status"] == "pending"


def test_customer_request_trims_name_and_email() -> None:
    customer = CustomerRequest(full_name="  Ada Lovelace  ", email="  ada  ", country="GB")

    assert customer.full_name == "Ada Lovelace"
    assert customer.email == "ada"


@pytest.mark.parametrize("field", ["full_name", "email", "country"])
def test_create_onboarding_requires_customer_fields(field: str) -> None:
    payload = CUSTOMER.copy()
    del payload[field]

    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=payload)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("full_name", ""),
        ("full_name", " \t "),
        ("email", ""),
        ("email", " \t "),
        ("country", "gb"),
        ("country", "G"),
        ("country", "GBR"),
        ("country", "G1"),
        ("country", "GÉ"),
        ("country", " GB "),
    ],
)
def test_create_onboarding_rejects_invalid_customer_fields(field: str, value: str) -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json={**CUSTOMER, field: value})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
