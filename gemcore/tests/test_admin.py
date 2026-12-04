from django.contrib import admin
from django.test import SimpleTestCase

from gemcore.admin import ParserConfigAdmin
from gemcore.models import ParserConfig


class ParserConfigAdminTestCase(SimpleTestCase):
    def test_separators_show_thousands_before_decimal_point(self):
        model_admin = ParserConfigAdmin(ParserConfig, admin.site)
        for decimal_point, thousands_sep, expected in (
            (",", ".", "100.000,00"),
            (".", ",", "100,000.00"),
        ):
            with self.subTest(decimal_point=decimal_point):
                config = ParserConfig(
                    decimal_point=decimal_point,
                    thousands_sep=thousands_sep,
                )
                self.assertEqual(model_admin.separators(config), expected)
