"""Brand sign-up never creates an account on Ignite's own email domain."""
import pytest
from django.contrib.auth import get_user_model

from pilot.onboarding import start_or_resume_self_serve_onboarding
from tenants.models import Tenant
from utils.graphql.permissions import user_grants_ignite_admin

pytestmark = pytest.mark.django_db
User = get_user_model()


def _sign_up(email: str):
    return start_or_resume_self_serve_onboarding(
        email=email,
        password="Password123!",
        first_name="Pat",
        last_name="Example",
        brand_name="Example Beverage",
    )


@pytest.mark.parametrize(
    "email",
    [
        "new.person@igniteproductions.co",
        " New.Person@IgniteProductions.CO ",
        "new.person@igniteproductions.co.",
        "new.person@mail.igniteproductions.co",
    ],
)
def test_company_address_is_refused_and_nothing_is_created(email):
    with pytest.raises(PermissionError, match="can't be used to sign up"):
        _sign_up(email)
    assert not User.objects.filter(email__icontains="igniteproductions").exists()
    assert not Tenant.objects.filter(name="Example Beverage").exists()


def test_other_addresses_still_sign_up_and_are_not_staff():
    result = _sign_up("pat@example-beverage.test")
    assert result["tenant"].name == "Example Beverage"
    user = User.objects.get(email="pat@example-beverage.test")
    assert user_grants_ignite_admin(user) is False
