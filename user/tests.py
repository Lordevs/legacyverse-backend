# Family tree tests live in family/tests.py.
from django.test import TestCase

from .models import User


class GoogleSignInInvitedTests(TestCase):
    """An invited placeholder who signs in with Google becomes a real, verified member."""

    def sign_in(self, email, name="Whoever"):
        from unittest import mock

        from rest_framework.test import APIClient

        info = {"email": email, "name": name}
        with mock.patch("google.oauth2.id_token.verify_oauth2_token", return_value=info):
            return APIClient().post("/api/user/auth/google/", {"id_token": "x"}, format="json")

    def test_invited_account_is_claimed(self):
        u = User.objects.create_user(email="inv@example.com", password=None, fullname="Invited Person", is_invited=True)
        res = self.sign_in("inv@example.com", "Google Name")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(res.data["created"])
        u.refresh_from_db()
        self.assertFalse(u.is_invited)
        self.assertTrue(u.is_verified)
        self.assertEqual(u.fullname, "Invited Person")  # the name already used in the tree is kept

    def test_new_google_user_is_verified(self):
        self.sign_in("new@example.com", "New Person")
        u = User.objects.get(email="new@example.com")
        self.assertTrue(u.is_verified)
        self.assertFalse(u.is_invited)
