"""Minimal unit tests for DevPlatform spirit_can_be_merged / unconditional_merge in _approved."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from scripts.t_gitlab.auto_provider_reads import _approved

SHA1 = "a" * 40


class AutoSpiritFlagsTests(unittest.TestCase):
    def test_approved_true_on_spirit_can_be_merged_with_empty_approved_by(self) -> None:
        approvals = {
            "source": "devplatform",
            "sha": SHA1,
            "approved_by": [],
            "spirit_can_be_merged": True,
            "can_be_merged": True,
            "unconditional_merge": False,
        }
        with patch("scripts.t_gitlab.auto_provider_reads.read_approvals", return_value=approvals):
            self.assertTrue(
                _approved(
                    None,
                    "gitlab.tcsbank.ru",
                    "le-credit/l-loans-ui",
                    706,
                    SHA1,
                    {"author": {"id": 42, "username": "bot"}},
                    {"id": 42, "username": "bot"},
                    True,
                )
            )

    def test_approved_true_on_unconditional_merge_with_empty_approved_by(self) -> None:
        approvals = {
            "source": "devplatform",
            "sha": SHA1,
            "approved_by": [],
            "spirit_can_be_merged": False,
            "can_be_merged": False,
            "unconditional_merge": True,
        }
        with patch("scripts.t_gitlab.auto_provider_reads.read_approvals", return_value=approvals):
            self.assertTrue(
                _approved(
                    None,
                    "gitlab.tcsbank.ru",
                    "le-credit/l-loans-ui",
                    706,
                    SHA1,
                    {"author": {"id": 42, "username": "bot"}},
                    {"id": 42, "username": "bot"},
                    True,
                )
            )

    def test_approved_false_when_merge_flags_false_and_empty_approved_by(self) -> None:
        approvals = {
            "source": "devplatform",
            "sha": SHA1,
            "approved_by": [],
            "spirit_can_be_merged": False,
            "can_be_merged": False,
            "unconditional_merge": False,
        }
        with patch("scripts.t_gitlab.auto_provider_reads.read_approvals", return_value=approvals):
            self.assertFalse(
                _approved(
                    None,
                    "gitlab.tcsbank.ru",
                    "le-credit/l-loans-ui",
                    706,
                    SHA1,
                    {"author": {"id": 42, "username": "bot"}},
                    {"id": 42, "username": "bot"},
                    True,
                )
            )


if __name__ == "__main__":
    unittest.main()
