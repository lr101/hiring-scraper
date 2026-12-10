"""Application facts are validated and retained independently of profile labels."""
import unittest
from sqlalchemy.orm import Session
from hiring_scraper.app import models
from tests import pg


class ProfileApplicationDetailsTests(unittest.TestCase):
    def test_application_details_reject_invalid_answers(self):
        from pydantic import ValidationError
        from hiring_scraper.app.profiles import ProfileRequest
        for details in [
            {'email': 'invalid'}, {'website': 'javascript:alert(1)'},
            {'preferences': {'salary_amount': '75,000'}},
            {'preferences': {'salary_currency': 'eur'}},
            {'preferences': {'salary_period': 'weekly'}},
            {'preferences': {'weekly_hours': '200'}},
            {'preferences': {'available_from': '2026-02-30'}},
        ]:
            with self.subTest(details=details), self.assertRaises(ValidationError):
                ProfileRequest(name='Developer', application_details=details)

    def test_profile_saves_application_details_without_confusing_profile_label_with_name(self):
        from hiring_scraper.app.profiles import ProfileRequest, create_profile, update_profile
        engine = pg.engine(self); models.Base.metadata.create_all(engine)
        with Session(engine) as session:
            result = create_profile(ProfileRequest(name='Developer', application_details={
                'first_name': 'Alex', 'last_name': 'Example',
                'preferences': {'salary_amount': '75000', 'salary_currency': 'EUR', 'salary_period': 'year'}
            }), session=session)
            self.assertEqual(result['application_details']['first_name'], 'Alex')
            result = update_profile(result['id'], ProfileRequest(name='Senior developer'), session=session)
            self.assertEqual(result['application_details']['preferences']['salary_amount'], '75000')
        engine.dispose()
