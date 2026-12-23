from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q

from utils import security_log


@security_log.quiet
def _log_accepted(user) -> None:
    """The sign-in form turns an unconfirmed account away after this check.
    gqlauth reads the same row there, so it is loaded once."""
    status = getattr(user, "status", None)
    confirmed = bool(status is not None and status.verified)
    security_log.sign_in("password", confirmed, user=user, reason="not_verified")


class CustomAuthenticationBackend(ModelBackend):
    """
    Authenticate with case-insensitive username/email matching.

    This backend keeps Django's default password check and active-user rules.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        user_model = get_user_model()
        if username is None:
            username = kwargs.get(user_model.USERNAME_FIELD)

        if username is None or password is None:
            return None
        username = str(username).strip()
        password = str(password).strip()
        if not username:
            return None

        query = Q(**{f"{user_model.USERNAME_FIELD}__iexact": username})
        if hasattr(user_model, "email"):
            query |= Q(email__iexact=username)

        try:
            user = user_model._default_manager.get(query)
        except user_model.DoesNotExist:
            # Run the hasher once to reduce timing differences with unknown users.
            user_model().set_password(password)
            security_log.sign_in("password", False, who=username, reason="unknown_account")
            return None
        except user_model.MultipleObjectsReturned:
            user = user_model._default_manager.filter(query).order_by("pk").first()
            if user is None:
                return None

        if not user.check_password(password):
            reason = "wrong_password"
        elif not self.user_can_authenticate(user):
            reason = "turned_off"
        else:
            _log_accepted(user)
            return user
        security_log.sign_in("password", False, user=user, who=username, reason=reason)
        return None
