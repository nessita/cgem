from datetime import date

from django.contrib import admin
from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase
from django.urls import reverse

from gemcore.admin import ParserConfigAdmin
from gemcore.constants import TAGS
from gemcore.models import Asset, ParserConfig, TagRegex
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


class AdminDisplayQueryTestCase(BaseTestCase):
    def make_display_objects(self, user, book):
        config = self.factory.make_parser_config(
            country="US", when=[0], what=[1], amount=[2]
        )
        account = self.factory.make_account(users=[user], parser_config=config)
        asset = Asset.objects.create(
            name=self.factory.make_slug("Asset"), since=date(2020, 1, 1)
        )
        asset.users.add(user)
        self.factory.make_entry(
            book=book, who=user, account=account, asset=asset
        )
        TagRegex.objects.create(account=account, regex="Market", tag=TAGS[0])
        return account

    def test_admin_lists_do_not_add_queries_per_row_or_account_filter(self):
        for model in ("account", "asset", "entry", "tagregex"):
            with self.subTest(model=model):
                user = self.factory.make_user(is_staff=True, is_superuser=True)
                book = self.factory.make_book(users=[user])
                account = self.make_display_objects(user, book)
                self.client.force_login(user)
                url = reverse(f"admin:gemcore_{model}_changelist")

                def make_more():
                    for _ in range(4):
                        self.make_display_objects(user, book)

                with self.assertQueryCountUnchanged(
                    execute=lambda: self.client.get(url), make_more=make_more
                ) as comparison:
                    for response in (comparison.before, comparison.after):
                        self.assertEqual(response.status_code, 200)
                        if model != "asset":
                            self.assertContains(response, account.name)
                    self.assertEqual(
                        comparison.after.context["cl"].result_count,
                        comparison.before.context["cl"].result_count + 4,
                    )

    def test_admin_account_choices_do_not_add_queries_per_account(self):
        user = self.factory.make_user(is_staff=True, is_superuser=True)
        book = self.factory.make_book(users=[user])
        self.make_display_objects(user, book)
        self.client.force_login(user)

        def make_more():
            for _ in range(4):
                self.make_display_objects(user, book)

        for model in ("entry", "tagregex"):
            with self.subTest(model=model):
                url = reverse(f"admin:gemcore_{model}_add")

                def execute():
                    # Measure both requests with an empty content-type cache.
                    ContentType.objects.clear_cache()
                    return self.client.get(url)

                with self.assertQueryCountUnchanged(
                    execute=execute, make_more=make_more
                ) as comparison:
                    self.assertEqual(comparison.before.status_code, 200)
                    self.assertEqual(comparison.after.status_code, 200)
