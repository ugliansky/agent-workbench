import unittest

from approval_report import rejected_action_details


class ApprovalReportTests(unittest.TestCase):
    def test_command_reason_and_network_destination_are_reported(self):
        report = rejected_action_details("command", {
            "command": "git ls-remote https://example.test/fixture.git",
            "reason": "Network access required",
            "networkApprovalContext": {"host": "example.test", "protocol": "https"},
            "private": "SYNTHETIC PRIVATE FIELD",
        })
        self.assertIn("git ls-remote https://example.test/fixture.git", report)
        self.assertIn("Network access required", report)
        self.assertIn("example.test (https)", report)
        self.assertNotIn("SYNTHETIC PRIVATE FIELD", report)

    def test_common_credentials_are_hidden(self):
        report = rejected_action_details("command", {
            "command": 'API_TOKEN="synthetic-test-secret" git clone https://dummy-user:dummy-pass@example.test/repo.git',
            "reason": "Authorization: Bearer synthetic-auth-secret",
        })
        for value in ("synthetic-test-secret", "dummy-user", "dummy-pass", "synthetic-auth-secret"):
            self.assertNotIn(value, report)
        self.assertIn("https://[скрыто]@example.test/repo.git", report)


if __name__ == "__main__":
    unittest.main()
