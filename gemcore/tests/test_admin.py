from django.contrib import admin
from django.test import SimpleTestCase
from django.urls import reverse

from gemcore.admin import ParserConfigAdmin
from gemcore.constants import TAGS
from gemcore.models import ParserConfig, TagRegex
from gemcore.tests.helpers import BaseTestCase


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


class TagRegexAdminQueryTestCase(BaseTestCase):
    def test_changelist_queries_do_not_grow_with_book_tagregexes(self):
        user = self.factory.make_user(is_staff=True, is_superuser=True)
        book = self.factory.make_book(users=[user])
        self.client.force_login(user)
        TagRegex.objects.create(book=book, regex=r"^Market", tag=TAGS[0])
        url = reverse("admin:gemcore_tagregex_changelist")

        def make_more():
            for index in range(7):
                TagRegex.objects.create(
                    book=book,
                    regex=r"^Market" + ".*" * (index + 1),
                    tag=TAGS[0],
                )

        with self.assertQueryCountUnchanged(
            execute=lambda: self.client.get(url),
            make_more=make_more,
        ) as comparison:
            for response, count in (
                (comparison.before, 1),
                (comparison.after, 8),
            ):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["cl"].result_count, count)
                self.assertContains(response, book.name)
