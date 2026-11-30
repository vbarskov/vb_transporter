import unittest

from transporter.cli import intake
from transporter.inputs import validate_listing


class ListingChecks(unittest.TestCase):
    def test_keywords_use_byte_limit_and_ignore_missing_optional_strings(self):
        validate_listing('apple', {'locales': {'ru': {'name': None, 'keywords': ['с' * 50]}}})
        with self.assertRaisesRegex(ValueError, 'ru.keywords'):
            validate_listing('apple', {'locales': {'ru': {'keywords': 'с' * 51}}})

    def test_wrong_field_type_rejected_before_writes(self):
        with self.assertRaisesRegex(ValueError, 'fullDescription'):
            validate_listing('google', {'locales': {'en-US': {'fullDescription': 12}}})

    def test_missing_materials_can_be_completed_independently(self):
        result = intake('google', {'packageName':'example.orchard', 'locales':{'de-DE':{}}}, {'product':{}})
        self.assertIn('artifact', result['unconfirmedReleaseInputs'])
        self.assertIn('de-DE.screenshots', result['unconfirmedReleaseInputs'])
        self.assertFalse(result['storeRecordChecked'])
