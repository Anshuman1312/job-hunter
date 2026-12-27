"""Offline tests for WhatsApp channel post parsing (no browser needed)."""

from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from config_loader import AppConfig  # noqa: E402
from whatsapp_channels import (  # noqa: E402
    _build_job,
    _experience_from_text,
    _is_skippable,
    _title_from_text,
    _unwrap_link,
)


class WhatsAppParsingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = AppConfig.load(PROJECT_ROOT / "config.json")
        cls.channel = cls.config.whatsapp.channels[0]

    def test_labelled_post_builds_job(self) -> None:
        message = "\n".join(
            [
                "🚀 Hiring Alert 🚀",
                "Role: Python Developer",
                "Company: Acme Technologies",
                "Location: Bangalore",
                "Experience: 2-4 years",
                "Skills: Python, Django, FastAPI, AWS",
            ]
        )
        job = _build_job("https://forms.gle/abc123", message, {}, self.channel, self.config)
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.title, "Python Developer")
        self.assertEqual(job.company, "Acme Technologies")
        self.assertEqual(job.location, "Bangalore")
        self.assertEqual(job.experience_range, "2-4 years")
        self.assertEqual(job.site, "whatsapp")
        self.assertIn("whatsapp:", job.id)

    def test_unlabelled_post_uses_role_line(self) -> None:
        message = "We are hiring!\nData Engineer (Python/Airflow) - Remote\nApply: https://x.co/1"
        job = _build_job("https://x.co/1", message, {}, self.channel, self.config)
        self.assertIsNotNone(job)
        assert job is not None
        self.assertIn("Data Engineer", job.title)
        self.assertTrue(job.is_remote)
        self.assertEqual(job.location, "Remote")

    def test_metadata_fills_missing_fields(self) -> None:
        job = _build_job(
            "https://careers.example.com/jobs/42",
            "Opening soon",
            {"title": "Backend Python Engineer", "site_name": "Example Corp"},
            self.channel,
            self.config,
        )
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.title, "Backend Python Engineer")
        self.assertEqual(job.company, "Example Corp")

    def test_whatsapp_shortener_is_unwrapped(self) -> None:
        target = "https://example.com/jobs/42?utm_source=wa"
        encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
        wrapped = f"https://l.wl.co/l?u={encoded}"
        self.assertEqual(_unwrap_link(wrapped), target)

    def test_non_job_links_are_skipped(self) -> None:
        self.assertTrue(_is_skippable("https://www.whatsapp.com/channel/abc"))
        self.assertTrue(_is_skippable("https://www.linkedin.com/in/someone"))
        self.assertFalse(_is_skippable("https://www.linkedin.com/jobs/view/123"))
        self.assertFalse(_is_skippable("https://forms.gle/abc123"))

    def test_experience_patterns(self) -> None:
        self.assertEqual(_experience_from_text("2-4 years experience"), "2-4 years")
        self.assertEqual(_experience_from_text("3+ yrs of exp"), "3+ years")
        self.assertEqual(_experience_from_text("freshers welcome"), "0-1 years")
        self.assertIsNone(_experience_from_text("great team"))

    def test_generic_lines_are_not_titles(self) -> None:
        self.assertEqual(
            _title_from_text("Hiring Alert\nWe are hiring\nPython Developer"),
            "Python Developer",
        )

    def test_link_preview_size_line_is_ignored(self) -> None:
        message = "\n".join(
            [
                "82 kB",
                "Job Alert",
                "Role / Title: Data Engineer",
                "Company: Nagarro",
                "Location: Gurgaon & Pune, India",
                "Experience: 3-6 years",
            ]
        )
        job = _build_job("https://example.com/jobs/1", message, {}, self.channel, self.config)
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.title, "Data Engineer")
        self.assertEqual(job.company, "Nagarro")
        self.assertEqual(job.experience_range, "3-6 years")

    def test_hiring_prefix_is_removed_from_title(self) -> None:
        job = _build_job(
            "https://example.com/jobs/2",
            "Apple is Hiring | Junior Backend Engineer – ETS\nLocation: Hyderabad",
            {},
            self.channel,
            self.config,
        )
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.title, "Junior Backend Engineer – ETS")

    def test_degree_hosts_are_skipped(self) -> None:
        self.assertTrue(_is_skippable("http://b.tech/"))
        self.assertTrue(_is_skippable("http://b.sc/"))

    def test_unicode_dash_experience_range(self) -> None:
        self.assertEqual(_experience_from_text("3\u201012 year experience"), "3-12 years")
        self.assertEqual(_experience_from_text("2.5\u20136 Years Experience"), "2.5-6 years")

    def test_short_role_hints_use_word_boundaries(self) -> None:
        message = "\n".join(
            [
                "Capital Markets Analyst",
                "Python Developer",
                "Location: Pune",
            ]
        )
        self.assertEqual(_title_from_text(message), "Python Developer")

    def test_experience_falls_back_to_body(self) -> None:
        message = "\n".join(
            [
                "Role: Backend Developer",
                "Experience: Freshers / Experienced",
                "Location: Bengaluru",
                "We need 2-4 years of Python and Django experience.",
            ]
        )
        job = _build_job("https://example.com/jobs/3", message, {}, self.channel, self.config)
        self.assertIsNotNone(job)
        assert job is not None
        self.assertEqual(job.experience_range, "2-4 years")


if __name__ == "__main__":
    unittest.main()
