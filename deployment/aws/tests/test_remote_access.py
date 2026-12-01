import contextlib
import io
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import remote_install
import remote_set_password


class RemoteInstallTests(unittest.TestCase):
    def test_trading_window_is_blocked(self):
        tz = ZoneInfo("Asia/Kolkata")
        for hour, minute, blocked in ((7, 59, False), (8, 0, True), (16, 29, True), (16, 30, False)):
            with self.subTest(hour=hour, minute=minute):
                now = datetime(2026, 12, 1, hour, minute, tzinfo=tz)
                if blocked:
                    with self.assertRaises(RuntimeError):
                        remote_install.ensure_off_hours(now)
                else:
                    remote_install.ensure_off_hours(now)
        remote_install.ensure_off_hours(datetime(2026, 12, 5, 10, 0, tzinfo=tz))

    def test_windows_console_handles_unicode_installer_output(self):
        data = io.BytesIO()
        stream = io.TextIOWrapper(data, encoding="cp1252")
        remote_install.print_output("download \u2588", stream)
        stream.flush()
        self.assertIn(b"\\u2588", data.getvalue())


class OwnerSetupTests(unittest.TestCase):
    def setup_session(self, existing=False):
        class UserNotFound(Exception):
            pass

        cognito = Mock()
        cognito.exceptions.UserNotFoundException = UserNotFound
        if not existing:
            cognito.admin_get_user.side_effect = UserNotFound()
        cloudformation = Mock()
        cloudformation.describe_stacks.return_value = {
            "Stacks": [{"Outputs": [{"OutputKey": "UserPoolId", "OutputValue": "pool"}]}]
        }
        session = Mock()
        session.client.side_effect = {"cognito-idp": cognito, "cloudformation": cloudformation}.__getitem__
        return session, cognito

    def test_creates_owner_without_printing_password(self):
        session, cognito = self.setup_session()
        secret = "Example-only-Password-123!"
        out = io.StringIO()
        with (
            patch.object(sys, "argv", ["remote_set_password.py"]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stderr, "isatty", return_value=True),
            patch.object(remote_set_password.boto3, "Session", return_value=session),
            patch.object(remote_set_password.getpass, "getpass", side_effect=[secret, secret]),
            contextlib.redirect_stdout(out),
        ):
            remote_set_password.main()
        self.assertNotIn(secret, out.getvalue())
        cognito.admin_create_user.assert_called_once_with(
            UserPoolId="pool", Username="owner", TemporaryPassword=secret, MessageAction="SUPPRESS"
        )
        cognito.admin_add_user_to_group.assert_called_once()
        cognito.admin_set_user_password.assert_called_once_with(
            UserPoolId="pool", Username="owner", Password=secret, Permanent=True
        )

    def test_existing_owner_cannot_be_overwritten(self):
        session, cognito = self.setup_session(existing=True)
        with (
            patch.object(sys, "argv", ["remote_set_password.py"]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stderr, "isatty", return_value=True),
            patch.object(remote_set_password.boto3, "Session", return_value=session),
            patch.object(remote_set_password.getpass, "getpass") as prompt,
            self.assertRaises(SystemExit),
        ):
            remote_set_password.main()
        prompt.assert_not_called()
        cognito.admin_set_user_password.assert_not_called()

    def test_refuses_noninteractive_password_input(self):
        with (
            patch.object(sys, "argv", ["remote_set_password.py"]),
            patch.object(sys.stdin, "isatty", return_value=False),
            patch.object(remote_set_password.boto3, "Session") as session,
            self.assertRaises(SystemExit),
        ):
            remote_set_password.main()
        session.assert_not_called()

    def test_removes_new_owner_if_setup_fails(self):
        session, cognito = self.setup_session()
        cognito.admin_add_user_to_group.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException"}}, "AdminAddUserToGroup"
        )
        with (
            patch.object(sys, "argv", ["remote_set_password.py"]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stderr, "isatty", return_value=True),
            patch.object(remote_set_password.boto3, "Session", return_value=session),
            patch.object(remote_set_password.getpass, "getpass", side_effect=["Example-Password-123!"] * 2),
            self.assertRaisesRegex(SystemExit, "AccessDeniedException"),
        ):
            remote_set_password.main()
        cognito.admin_delete_user.assert_called_once_with(UserPoolId="pool", Username="owner")
        cognito.admin_set_user_password.assert_not_called()

    def test_reports_incomplete_owner_if_cleanup_fails(self):
        session, cognito = self.setup_session()
        error = ClientError({"Error": {"Code": "AccessDeniedException"}}, "AdminAddUserToGroup")
        cognito.admin_add_user_to_group.side_effect = error
        cognito.admin_delete_user.side_effect = error
        with (
            patch.object(sys, "argv", ["remote_set_password.py"]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stderr, "isatty", return_value=True),
            patch.object(remote_set_password.boto3, "Session", return_value=session),
            patch.object(remote_set_password.getpass, "getpass", side_effect=["Example-Password-123!"] * 2),
            self.assertRaisesRegex(SystemExit, "incomplete owner could not be removed"),
        ):
            remote_set_password.main()


if __name__ == "__main__":
    unittest.main()
