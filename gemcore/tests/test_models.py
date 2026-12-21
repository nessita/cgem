import os
import re
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase
from django.utils.timezone import now, override

from gemcore.constants import TAGS
from gemcore.models import (
    Account,
    AmountTransform,
    Asset,
    Book,
    Entry,
    ParserConfig,
    TagRegex,
    utc_today,
    validate_tagregex,
)
from gemcore.tests.helpers import BaseTestCase

MAX_ENTRIES = 50 if os.getenv("GITHUB_ACTIONS") == "true" else 10


class UTCTodayTestCase(SimpleTestCase):
    def test_utc_date_is_independent_of_active_timezone(self):
        instants = (
            datetime(2026, 12, 31, 23, 59, tzinfo=UTC),
            datetime(2027, 1, 1, 0, 1, tzinfo=UTC),
        )
        for offset in (-12, 14):
            for instant in instants:
                with (
                    self.subTest(offset=offset, instant=instant),
                    override(timezone(timedelta(hours=offset))),
                    patch("gemcore.models.now", return_value=instant),
                ):
                    result = utc_today()
                    self.assertIs(type(result), date)
                    self.assertEqual(result, instant.date())


class ParserConfigTestCase(BaseTestCase):
    def make_config(self, **kwargs):
        return ParserConfig(
            name="Parser configuration",
            country="UY",
            when=[0],
            what=[1],
            **kwargs,
        )

    def test_amount_configurations(self):
        configurations = (
            {"amount": [0]},
            {"amount": [2, 3]},
            {"amount": [2], "amount_transform": ["signed"]},
            {"amount": [2], "amount_transform": ["reversed"]},
            {
                "amount": [2, 3],
                "amount_transform": ["reversed", "signed"],
            },
        )
        for values in configurations:
            with self.subTest(values=values):
                self.make_config(**values).full_clean()

    def test_amount_indexes_are_required_and_limited_to_two(self):
        for amount in (None, [], [0, 1, 2], [-1], [True], [0, 0]):
            with self.subTest(amount=amount):
                with self.assertRaisesMessage(ValidationError, "amount"):
                    self.make_config(amount=amount).full_clean()

    def test_explicit_transforms_must_match_amount_indexes(self):
        cases = (
            ([0], ["signed", "signed"]),
            ([0, 1], ["reversed"]),
        )
        for amount, transforms in cases:
            with self.subTest(amount=amount, transforms=transforms):
                config = self.make_config(
                    amount=amount, amount_transform=transforms
                )
                with self.assertRaisesMessage(
                    ValidationError, "one transform for each amount index"
                ):
                    config.full_clean()

    def test_transform_choices(self):
        for value in AmountTransform.values:
            with self.subTest(value=value):
                config = self.make_config(amount=[2], amount_transform=[value])
                config.name = f"Parser configuration {value}"
                config.full_clean()
                config.save()
                config.refresh_from_db()
                self.assertEqual(config.amount_transform, [value])
        for value in (
            "absolute",
            "income",
            "expense",
            "unknown",
            "",
        ):
            with self.subTest(value=value):
                config = self.make_config(amount=[2], amount_transform=[value])
                with self.assertRaisesMessage(
                    ValidationError, "amount_transform"
                ):
                    config.full_clean()

    def test_default_preserves_original_transformations(self):
        single = self.make_config(amount=[2])
        self.assertEqual(single.amount_columns, ((2, AmountTransform.SIGNED),))
        double = self.make_config(amount=[2, 3])
        self.assertEqual(
            double.amount_columns,
            ((2, AmountTransform.LEGACY_DEBIT), (3, AmountTransform.SIGNED)),
        )

    def test_explicit_transforms_resolve_to_index_and_operation_pairs(self):
        config = self.make_config(
            amount=[2, 3], amount_transform=["reversed", "signed"]
        )
        self.assertEqual(
            config.amount_columns,
            ((2, AmountTransform.REVERSED), (3, AmountTransform.SIGNED)),
        )

    def test_transform_operations(self):
        for value in (Decimal(5), Decimal(-5), Decimal(0)):
            with self.subTest(value=value):
                self.assertEqual(AmountTransform.SIGNED.apply(value), value)
                self.assertEqual(AmountTransform.REVERSED.apply(value), -value)
                self.assertEqual(
                    AmountTransform.LEGACY_DEBIT.apply(value), -abs(value)
                )

    def test_default_is_saved_as_an_independent_empty_array(self):
        config = self.make_config(amount=[2])
        other = self.make_config(amount=[3])
        config.amount_transform.append("signed")
        self.assertEqual(other.amount_transform, [])
        other.full_clean()
        other.save()
        other.refresh_from_db()
        self.assertEqual(other.amount_transform, [])

    def test_database_rejects_invalid_array_configurations(self):
        config = self.make_config(amount=[2, 3])
        config.save()
        cases = (
            ({"amount": []}, "parserconfig_amount_count"),
            ({"amount": [0, 1, 2]}, "parserconfig_amount_count"),
            (
                {"amount_transform": ["signed"]},
                "parserconfig_transform_count",
            ),
            (
                {"amount_transform": ["signed", "absolute"]},
                "parserconfig_transform_choices",
            ),
        )
        for values, constraint in cases:
            with self.subTest(values=values):
                with transaction.atomic():
                    with self.assertRaisesMessage(IntegrityError, constraint):
                        ParserConfig.objects.filter(pk=config.pk).update(
                            **values
                        )


class BookTestCase(BaseTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for u in ("user1", "user2", "other"):
            setattr(cls, u, cls.factory.make_user(username=u))
        cls.book = cls.factory.make_book(
            name="Test", users=[cls.user1, cls.user2]
        )

    def test_entry_date_default_follows_utc_midnight(self):
        instants = (
            datetime(2026, 12, 31, 23, 59, tzinfo=UTC),
            datetime(2027, 1, 1, 0, 1, tzinfo=UTC),
        )
        for offset in (-12, 14):
            for instant in instants:
                with (
                    self.subTest(offset=offset, instant=instant),
                    override(timezone(timedelta(hours=offset))),
                    patch("gemcore.models.now", return_value=instant),
                ):
                    self.assertEqual(Entry().when, instant.date())

    def test_month_breakdown_empty(self):
        result = self.book.month_breakdown()
        self.assertEqual(list(result), [])

    def test_month_breakdown(self):
        expected = []
        entries = []
        account = self.factory.make_account(users=[self.user1])
        for month in range(1, 13):
            for j in range(month % 6):
                year = 2000 + j
                total = Decimal(0)
                for i in range(j):
                    is_income = True  # XXX: need to store better amounts i % 2
                    amount = Decimal(j**2)
                    if is_income:
                        total += amount
                    else:
                        total -= amount
                    entry = self.factory.make_entry(
                        book=self.book,
                        account=account,
                        who=self.user1,
                        when=date(year, month, i + 1),
                        amount=amount,
                        is_income=is_income,
                        save=False,
                    )
                    entries.append(entry)
                if j > 0:
                    expected.append(
                        {
                            "month": date(year, month, 1),
                            "count": j,
                            "total": total,
                        }
                    )

        # save all entries at once
        Entry.objects.bulk_create(entries)

        result = self.book.month_breakdown()
        self.assertCountEqual(list(result), expected)

    def test_year_breakdown_empty(self):
        result = self.book.year_breakdown()
        self.assertEqual(list(result), [])

    def test_year_breakdown(self):
        expected = []
        entries = []
        account = self.factory.make_account(users=[self.user1])
        for year_suffix in range(13):
            year = 2000 + year_suffix
            year_count = 0
            total = Decimal(0)
            for j in range(year_suffix + 1):
                month = j % 13
                for i in range(j):
                    is_income = True  # XXX: need to store better amounts i % 2
                    amount = Decimal(j**2)
                    if is_income:
                        total += amount
                    else:
                        total -= amount
                    year_count += 1
                    entry = self.factory.make_entry(
                        book=self.book,
                        account=account,
                        who=self.user1,
                        when=date(year, month, i + 1),
                        amount=amount,
                        is_income=is_income,
                        save=False,
                    )
                    entries.append(entry)
            if year_count > 0:
                expected.append(
                    {
                        "year": date(year, 1, 1),
                        "count": year_count,
                        "total": total,
                    }
                )

        # save all entries at once
        Entry.objects.bulk_create(entries)

        result = self.book.year_breakdown()
        self.assertCountEqual(list(result), expected)

    def test_balance_one_account(self, account=None):
        # no entries
        balance = self.book.balance(Entry.objects.none())
        self.assertIsNone(balance)

        if account is None:
            account = self.factory.make_account(users=[self.user1])

        # add some entries, $1 each, all but one the same day
        when = date(2020, 9, 11)
        self.factory.make_entry(
            book=self.book, account=account, who=self.user1, when=when
        )
        self.factory.make_entry(
            book=self.book, account=account, who=self.user1, when=when
        )
        self.factory.make_entry(
            book=self.book,
            account=account,
            who=self.user1,
            when=when,
            is_income=True,
        )
        other_when = when + timedelta(days=30)
        self.factory.make_entry(
            book=self.book,
            account=account,
            who=self.user1,
            when=other_when,
        )

        other_first_of_month = date(other_when.year, other_when.month, 1)
        balance = self.book.balance(
            entries=Entry.objects.filter(account=account)
        )
        expected = {
            "complete": {
                "expense": Decimal("3.00"),
                "income": Decimal("1.00"),
                "result": Decimal("-2.00"),
                "start": when,
                "end": other_when,
            },
            "months": [
                {
                    "acc": Decimal("-1.00"),
                    "expense": Decimal("2.00"),
                    "income": Decimal("1.00"),
                    "result": Decimal("-1.00"),
                    "start": date(when.year, when.month, 1),
                    "end": other_first_of_month - timedelta(days=1),
                },
                {
                    "acc": Decimal("-2.00"),
                    "expense": Decimal("1.00"),
                    "income": Decimal("0"),
                    "result": Decimal("-1.00"),
                    "start": other_first_of_month,
                    "end": other_when,
                },
            ],
        }
        self.assertEqual(balance, expected)

    def test_balance_many_accounts_for_book_request_one(self):
        account1 = self.factory.make_account(users=[self.user1])
        account2 = self.factory.make_account(users=[self.user1])
        account = self.factory.make_account(users=[self.user1])

        self.factory.make_entry(
            book=self.book, account=account1, who=self.user1
        )
        self.factory.make_entry(
            book=self.book, account=account1, who=self.user1
        )

        self.factory.make_entry(
            book=self.book, account=account2, who=self.user1
        )
        self.factory.make_entry(
            book=self.book, account=account2, who=self.user1
        )
        self.factory.make_entry(
            book=self.book, account=account2, who=self.user1
        )

        self.test_balance_one_account(account=account)

    def test_balance_many_accounts(self):
        # add some accounts with entries, $1 each, all but one the same day
        when = now().date()
        entries = []
        for i in range(1, 4):
            account = self.factory.make_account(users=[self.user1])
            for j in range(i):
                entry = self.factory.make_entry(
                    book=self.book,
                    account=account,
                    who=self.user1,
                    when=when,
                    save=False,
                )
                entries.append(entry)

        # save all entries at once
        Entry.objects.bulk_create(entries)

        balance = self.book.balance()
        expected = {
            "complete": {
                "expense": Decimal("6.00"),
                "income": Decimal("0"),
                "result": Decimal("-6.00"),
                "start": when,
                "end": when,
            },
            "months": [
                {
                    "acc": Decimal("-6.00"),
                    "expense": Decimal("6.00"),
                    "income": Decimal("0"),
                    "result": Decimal("-6.00"),
                    "start": date(when.year, when.month, 1),
                    "end": when,
                }
            ],
        }
        self.assertEqual(balance, expected)

    def assert_merge_entries_value_error(self, *entries, expected_error):
        with self.assertRaises(ValueError) as ctx:
            self.book.merge_entries(*entries)
        self.assertEqual(str(ctx.exception), expected_error)

    def test_merge_entries_validations(self):
        account1 = self.factory.make_account(users=[self.user1])
        entry1 = self.factory.make_entry(
            book=self.book, account=account1, who=self.user1
        )

        self.assert_merge_entries_value_error(
            entry1, expected_error="Need at least 2 entries to merge (got 1)."
        )

        other = self.factory.make_entry(
            book=self.factory.make_book(slug="zzz", users=[self.user1]),
            account=account1,
            who=self.user1,
        )
        assert other.book != entry1.book

        expected = "Can not merge entries outside this book (got %s, %s)."
        self.assert_merge_entries_value_error(
            entry1,
            other,
            expected_error=expected % (self.book.slug, other.book.slug),
        )

        othercountry = self.factory.make_entry(
            book=self.book, account=account1, who=self.user1, country="XX"
        )
        assert othercountry.country != entry1.country
        expected = "Can not merge entries for different countries (got %s)."
        self.assert_merge_entries_value_error(
            entry1, othercountry, expected_error=expected % "AR, XX"
        )

        account2 = self.factory.make_account(slug="zzz", users=[self.user1])
        entry2 = self.factory.make_entry(
            book=self.book, account=account2, who=self.user1
        )

        expected = "Can not merge entries for different accounts (got %s, %s)."
        self.assert_merge_entries_value_error(
            entry1,
            entry2,
            expected_error=expected % (account1.slug, account2.slug),
        )

    def test_merge_entries(self):
        who = self.user1
        account = self.factory.make_account(users=[who])

        # create many other entries to ensure nothing else is removed
        must_be_kept = (
            [
                self.factory.make_entry(
                    book=self.book,
                    account=account,
                    who=who,
                    save=False,
                )
                for i in range(2)
            ]
            + [
                self.factory.make_entry(
                    book=self.book,
                    account=account,
                    who=who,
                    save=False,
                )
                for i in range(2)
            ]
            + [
                self.factory.make_entry(
                    book=self.book,
                    account=account,
                    who=who,
                    save=False,
                )
                for i in range(2)
            ]
            + [
                self.factory.make_entry(
                    book=self.book,
                    account=account,
                    who=who,
                    save=False,
                )
                for i in range(2)
            ]
        )

        # Tags should match for merging.
        tags = [TAGS[-1]]
        entries = [
            self.factory.make_entry(
                book=self.book,
                account=account,
                who=who,
                amount=Decimal(i),
                tags=tags,
                is_income=False,
                what="Dummy",
                save=False,
            )
            for i in range(3)
        ]
        target = self.factory.make_entry(
            book=self.book,
            account=account,
            who=who,
            amount=Decimal("100.88"),
            is_income=True,
            tags=tags,
            what="A target entry",
            save=False,
        )
        # save all entries at once
        Entry.objects.bulk_create(must_be_kept + entries + [target])

        ids = [e.id for e in entries] + [target.id]

        before_count = len(must_be_kept) + len(ids)
        assert Entry.objects.all().count() == before_count

        # from_dry_run =
        self.book.merge_entries(target, *entries, dry_run=True)
        self.assertEqual(Entry.objects.all().count(), before_count)
        for e in [target] + entries + must_be_kept:
            self.assertEqual(Entry.objects.get(id=e.id), e)

        result = self.book.merge_entries(target, *entries)

        self.assertEqual(result.book, self.book)
        self.assertEqual(result.who, target.who)
        self.assertEqual(result.when, target.when)
        expected = (
            "A target entry +$100.88 | Dummy -$0 | Dummy -$1 | Dummy -$2"
        )
        self.assertEqual(result.what, expected)
        self.assertEqual(result.account, account)
        self.assertEqual(result.amount, Decimal("97.88"))
        self.assertEqual(result.is_income, True)
        self.assertEqual(result.tags, tags)
        self.assertEqual(result.country, target.country)
        self.assertEqual(Entry.objects.last(), result)
        self.assertNotIn(result.id, ids)

        self.assertEqual(Entry.objects.all().count(), len(must_be_kept) + 1)
        for e in must_be_kept:
            self.assertEqual(Entry.objects.get(id=e.id), e)

    def test_merge_entries_rejects_different_tags(self):
        who = self.user1
        account = self.factory.make_account(users=[who])
        entry1 = self.factory.make_entry(
            book=self.book,
            account=account,
            who=who,
            tags=[TAGS[0]],
        )
        entry2 = self.factory.make_entry(
            book=self.book,
            account=account,
            who=who,
            tags=[TAGS[1]],
        )

        with self.assertRaisesMessage(
            ValueError,
            "Can not merge entries for different tags",
        ):
            self.book.merge_entries(entry1, entry2)

    def test_entry_requires_exactly_one_tag(self):
        existing = self.factory.make_entry(
            book=self.book, who=self.user1, tags=[TAGS[0]]
        )
        existing.full_clean()
        for tags in ([], TAGS[:2], [TAGS[0], TAGS[0]]):
            entry = self.factory.make_entry(
                book=self.book, who=self.user1, tags=tags, save=False
            )
            with (
                self.subTest(tags=tags, operation="validation"),
                self.assertRaisesMessage(ValidationError, "tags"),
            ):
                entry.full_clean(validate_constraints=False)
            with (
                self.subTest(tags=tags, operation="save"),
                self.assertRaisesMessage(
                    IntegrityError, "entry_exactly_one_tag"
                ),
                transaction.atomic(),
            ):
                entry.save()
            with (
                self.subTest(tags=tags, operation="update"),
                self.assertRaisesMessage(
                    IntegrityError, "entry_exactly_one_tag"
                ),
                transaction.atomic(),
            ):
                Entry.objects.filter(pk=existing.pk).update(tags=tags)
        existing.refresh_from_db()
        self.assertEqual(existing.tags, [TAGS[0]])
        self.assertEqual(Entry.objects.count(), 1)

    def test_merge_entries_all_expenses(self):
        who = self.user1
        account = self.factory.make_account(users=[who])

        entries = [
            self.factory.make_entry(
                book=self.book,
                account=account,
                who=who,
                amount=Decimal(i),
                is_income=False,
                save=False,
            )
            for i in range(1, MAX_ENTRIES, 3)
        ]
        # save all entries at once
        Entry.objects.bulk_create(entries)

        result = self.book.merge_entries(*entries)

        self.assertEqual(result.account, account)
        self.assertEqual(result.amount, Decimal(sum(range(1, MAX_ENTRIES, 3))))
        self.assertEqual(result.is_income, False)

    def test_merge_entries_all_income(self):
        who = self.user1
        account = self.factory.make_account(users=[who])

        entries = [
            self.factory.make_entry(
                book=self.book,
                account=account,
                who=who,
                amount=Decimal(i),
                is_income=True,
                save=False,
            )
            for i in range(1, MAX_ENTRIES, 3)
        ]
        # save all entries at once
        Entry.objects.bulk_create(entries)

        result = self.book.merge_entries(*entries)

        self.assertEqual(result.account, account)
        self.assertEqual(result.amount, Decimal(sum(range(1, MAX_ENTRIES, 3))))
        self.assertEqual(result.is_income, True)

    def test_merge_entries_atomic(self):
        who = self.user1
        account = self.factory.make_account(users=[who])
        # create another entry that will make the creation fail
        initial = self.factory.make_entry(
            book=self.book,
            account=account,
            who=who,
            what="foo",
            amount=Decimal(10),
        )

        entries = [
            self.factory.make_entry(
                book=self.book,
                account=account,
                who=who,
                what="foo",
                amount=Decimal(i),
            )
            for i in range(5)
        ]

        with self.assertRaises(IntegrityError):
            self.book.merge_entries(*entries, what="foo")

        self.assertEqual(Entry.objects.all().count(), len(entries) + 1)
        for e in entries + [initial]:
            self.assertEqual(Entry.objects.get(id=e.id), e)

    def test_merge_entries_atomic_if_delete_fails(self):
        who = self.user1
        account = self.factory.make_account(users=[who])

        entries = [
            self.factory.make_entry(
                book=self.book,
                account=account,
                who=who,
                what="foo",
                amount=Decimal(i),
            )
            for i in range(5)
        ]

        with patch(
            "gemcore.models.Entry.objects.filter", side_effect=TypeError("foo")
        ):
            with self.assertRaises(TypeError):
                self.book.merge_entries(*entries)

        self.assertEqual(Entry.objects.all().count(), len(entries))
        for e in entries:
            self.assertEqual(Entry.objects.get(id=e.id), e)

    def test_breakdown(self):
        who = self.user1
        entries = []
        for i, t in enumerate(TAGS, start=1):
            for j in range(i):
                entry = self.factory.make_entry(
                    book=self.book,
                    who=who,
                    tags=[t],
                    save=False,
                )
                entries.append(entry)
                if j % 2:
                    entry_income = self.factory.make_entry(
                        book=self.book,
                        who=who,
                        tags=[t],
                        is_income=True,
                        save=False,
                    )
                    entries.append(entry_income)

        # save all entries at once
        Entry.objects.bulk_create(entries)

        self.book.breakdown()


class AccountTestCase(BaseTestCase):
    def test_labels_preserve_single_and_shared_owner_display(self):
        for count in (0, 1, 2):
            with self.subTest(owners=count):
                users = [self.factory.make_user() for _ in range(count)]
                account = self.factory.make_account(users=users)
                expected = f"{account.currency} {account.name}"
                if count == 1:
                    expected += f" {users[0].username}"
                fetched = Account.objects.get(pk=account.pk)
                with self.assertNumQueries(1):
                    self.assertEqual(str(fetched), expected)
                prefetched = Account.objects.prefetch_related("users").get(
                    pk=account.pk
                )
                with self.assertNumQueries(0):
                    self.assertEqual(str(prefetched), expected)

    def test_book_tagregexes_apply_to_all_accounts_only_in_that_book(self):
        book = self.factory.make_book()
        other_book = self.factory.make_book()
        generic = TagRegex.objects.create(
            book=book, regex=r"^Market", tag=TAGS[0]
        )
        book.prefetch_tagregexes()
        other_book.prefetch_tagregexes()
        accounts = [self.factory.make_account() for _ in range(2)]
        for account in accounts:
            account.prefetch_tagregexes()
            with self.assertNumQueries(0):
                matches = list(
                    account.matching_tag_regexes("Market purchase", book=book)
                )
                self.assertEqual(matches, [generic])
                self.assertEqual(
                    list(
                        account.matching_tag_regexes(
                            "Market purchase", book=other_book
                        )
                    ),
                    [],
                )
                values, _ = account.resolve_entry_tagregexes(
                    book=book,
                    what="Market purchase",
                )
                self.assertEqual(values["tags"], [TAGS[0]])

    def test_account_matches_take_precedence_over_book_matches(self):
        book = self.factory.make_book()
        account = self.factory.make_account()
        TagRegex.objects.create(book=book, regex=r"^Market", tag=TAGS[0])
        specific = TagRegex.objects.create(
            account=account, regex=r"^Market exception", tag=TAGS[1]
        )
        account.prefetch_tagregexes()
        book.prefetch_tagregexes()
        with self.assertNumQueries(0):
            values, _ = account.resolve_entry_tagregexes(
                book=book,
                what="Market exception",
            )
            self.assertEqual(values["tags"], [TAGS[1]])
            self.assertEqual(
                list(
                    account.matching_tag_regexes("Market exception", book=book)
                ),
                [specific],
            )
            values, _ = account.resolve_entry_tagregexes(
                book=book,
                what="Market regular purchase",
            )
            self.assertEqual(values["tags"], [TAGS[0]])

    def test_conflicting_book_matches_are_rejected(self):
        book = self.factory.make_book()
        account = self.factory.make_account().prefetch_tagregexes()
        for tag in TAGS[:2]:
            TagRegex.objects.create(book=book, regex=r"^Market", tag=tag)
        with self.assertRaisesMessage(ValidationError, "Choose exactly one"):
            account.resolve_entry_tagregexes(book=book, what="Market purchase")

    def test_book_tagregex_query_count_does_not_grow_with_accounts(self):
        book = self.factory.make_book()
        TagRegex.objects.create(book=book, regex=r"^Market", tag=TAGS[0])
        accounts = [self.factory.make_account().prefetch_tagregexes()]

        def execute():
            # Each measurement starts without a cached book regex list.
            fresh_book = Book.objects.get(pk=book.pk)
            return [
                account.resolve_entry_tagregexes(
                    book=fresh_book,
                    what="Market purchase",
                )[0]["tags"]
                for account in accounts
            ]

        def make_more():
            for index in range(7):
                accounts.append(
                    self.factory.make_account().prefetch_tagregexes()
                )
                TagRegex.objects.create(
                    book=book,
                    regex=r"^Market" + ".*" * (index + 1),
                    tag=TAGS[0],
                )

        with self.assertQueryCountUnchanged(
            execute=execute,
            make_more=make_more,
            query_filter=lambda query: (
                'FROM "gemcore_tagregex"' in query["sql"]
            ),
        ) as comparison:
            self.assertEqual(comparison.before_count, 1)
            self.assertEqual(comparison.after_count, 1)
            self.assertEqual(comparison.before, [[TAGS[0]]])
            self.assertEqual(comparison.after, [[TAGS[0]]] * 8)

    def test_malformed_stored_tagregexes_raise_safe_validation_errors(self):
        book = self.factory.make_book()
        for pattern, position in (("[", 0), ("a{4294967296}", None)):
            account = self.factory.make_account()
            account.tagregex_set.create(regex=pattern, tag=TAGS[0])
            prefetched = Account.objects.prefetch_tagregexes().get(
                pk=account.pk
            )
            operations = (
                (lambda: list(account.matching_tag_regexes("Entry")), 1),
                (lambda: account.tags_for("Entry"), 1),
                (
                    lambda: prefetched.resolve_entry_tagregexes(
                        book=book,
                        what="Entry",
                    ),
                    0,
                ),
            )
            for execute, count in operations:
                with (
                    self.assertNumQueries(count),
                    self.assertRaisesMessage(
                        ValidationError, "Invalid tag regex"
                    ) as error,
                ):
                    execute()
                self.assertEqual(error.exception.code, "invalid_regex")
                self.assertEqual(
                    error.exception.messages,
                    [f"Invalid tag regex at position {position!r}."],
                )
                self.assertEqual(
                    error.exception.params, {"position": position}
                )

    def test_instance_prefetch_loads_once_without_reloading_the_account(self):
        book = self.factory.make_book().prefetch_tagregexes()
        asset = Asset.objects.create(
            name="Tag regex asset", since=date(2020, 1, 1)
        )
        target = self.factory.make_account()
        for populated in (False, True):
            account = self.factory.make_account()
            if populated:
                account.tagregex_set.create(
                    regex="^Matched", tag=TAGS[0], asset=asset, transfer=target
                )
            with self.subTest(populated=populated), self.assertNumQueries(1):
                self.assertIs(account.prefetch_tagregexes(), account)
            with self.subTest(populated=populated), self.assertNumQueries(0):
                self.assertIs(account.prefetch_tagregexes(), account)
                values, transfer = account.resolve_entry_tagregexes(
                    book=book,
                    what="Matched entry",
                )
                self.assertEqual(values["asset"], asset if populated else None)
                self.assertEqual(transfer, target if populated else None)
                self.assertEqual(
                    len(account.prefetched_tagregexes), int(populated)
                )

    def test_resolution_preserves_book_without_mutating_input(self):
        book = self.factory.make_book()
        TagRegex.objects.create(book=book, regex=r"^Market", tag=TAGS[0])
        book.prefetch_tagregexes()
        account = self.factory.make_account().prefetch_tagregexes()
        data = {
            "book": book,
            "what": "Market purchase",
            "notes": "Original note",
            "amount": Decimal("12.50"),
        }
        original = data.copy()
        with self.assertNumQueries(0):
            values, transfer = account.resolve_entry_tagregexes(**data)
        self.assertIs(values["book"], book)
        self.assertEqual(values["tags"], [TAGS[0]])
        self.assertEqual(values["notes"], original["notes"])
        self.assertEqual(values["amount"], original["amount"])
        self.assertIsNone(transfer)
        self.assertEqual(data, original)
        self.assertNotIn("tags", data)
        self.assertNotIn("asset", data)

    def test_tagregex_resolution_requires_prefetching_without_queries(self):
        book = self.factory.make_book()
        account = self.factory.make_account()
        with (
            self.assertNumQueries(0),
            self.assertRaisesMessage(
                ValueError,
                "Call prefetch_tagregexes() before resolving tag regexes.",
            ),
        ):
            account.resolve_entry_tagregexes(book=book, what="Entry")

    def test_tagregex_resolution_uses_prefetched_account_without_queries(self):
        book = self.factory.make_book()
        account = self.factory.make_account()
        target = self.factory.make_account()
        asset = Asset.objects.create(
            name="Tag regex asset", since=date(2020, 1, 1)
        )
        account.tagregex_set.create(
            regex="^Matched", tag=TAGS[0], asset=asset, transfer=target
        )
        account = Account.objects.prefetch_tagregexes().get(pk=account.pk)
        data = {"what": "Matched entry"}

        def make_more():
            nonlocal account
            for index in range(1, 8):
                account.tagregex_set.create(
                    regex="^Matched" + ".*" * index,
                    tag=TAGS[0],
                    asset=asset,
                    transfer=target,
                )
            account = Account.objects.prefetch_tagregexes().get(pk=account.pk)

        with self.assertQueryCountUnchanged(
            execute=lambda: account.resolve_entry_tagregexes(
                book=book, **data
            ),
            make_more=make_more,
        ) as comparison:
            self.assertEqual(comparison.before_count, 0)
            self.assertEqual(comparison.after_count, 0)
            for values, transfer in (comparison.before, comparison.after):
                self.assertEqual(values["tags"], [TAGS[0]])
                self.assertEqual(values["asset"], asset)
                self.assertEqual(transfer, target)
            self.assertEqual(data, {"what": "Matched entry"})

    def test_prefetch_tagregexes_query_count_does_not_grow_with_accounts(self):
        user = self.factory.make_user()
        book = self.factory.make_book(users=[user])
        target = self.factory.make_account(users=[user])
        asset = Asset.objects.create(
            name="Tag regex asset", since=date(2020, 1, 1)
        )

        def make_account():
            account = self.factory.make_account(users=[user])
            account.tagregex_set.create(
                regex=".*", tag=TAGS[0], asset=asset, transfer=target
            )

        def make_more():
            for _ in range(7):
                make_account()

        def execute():
            accounts = (
                Account.objects.by_book(book)
                .exclude(pk=target.pk)
                .prefetch_tagregexes()
            )
            return [
                [
                    (tagregex.asset.name, tagregex.transfer.slug)
                    for tagregex in account.prefetched_tagregexes
                ]
                for account in accounts
            ]

        make_account()
        with self.assertQueryCountUnchanged(execute, make_more) as comparison:
            self.assertEqual(comparison.before_count, 2)
            for result, count in (
                (comparison.before, 1),
                (comparison.after, 8),
            ):
                self.assertEqual(result, [[(asset.name, target.slug)]] * count)

    def test_tags_for(self):
        account = self.factory.make_account()
        tag1, tag2, tag3, tag4 = TAGS[:4]
        self.factory.make_tag_regex(
            regex=r"\d{2}", tag="house", account=account
        )
        self.factory.make_tag_regex(
            regex=r"^[a-zA-Z ]+$", tag="food", account=account
        )
        self.factory.make_tag_regex(
            regex=r"\d{2}[a-z]", tag="fun", account=account
        )
        self.factory.make_tag_regex(
            regex="HOLA MANOLA", tag="trips", account=account
        )

        self.assertCountEqual(account.tags_for(""), [])
        self.assertCountEqual(account.tags_for("HOLA"), ["food"])
        self.assertCountEqual(account.tags_for("HOLA "), ["food"])
        self.assertCountEqual(
            account.tags_for("HOLA MANOLA"), ["food", "trips"]
        )
        self.assertCountEqual(account.tags_for("HOLA MANOLA ---"), ["trips"])
        self.assertCountEqual(account.tags_for("HOLA MAN"), ["food"])
        self.assertCountEqual(account.tags_for("foo"), ["food"])
        self.assertCountEqual(account.tags_for("12x"), ["fun", "house"])
        self.assertCountEqual(account.tags_for("y12x"), [])


class TagRegexTestCase(BaseTestCase):
    def test_tagregex_requires_exactly_one_scope(self):
        account = self.factory.make_account()
        book = self.factory.make_book()
        for fields in ({}, {"account": account, "book": book}):
            regex = TagRegex(regex=r"^Market", tag=TAGS[0], **fields)
            with self.subTest(fields=fields):
                with self.assertRaisesMessage(
                    ValidationError, "Select either an account or a book."
                ):
                    regex.full_clean()
                with (
                    transaction.atomic(),
                    self.assertRaisesMessage(IntegrityError, "tagregex_scope"),
                ):
                    regex.save()

    def test_book_tagregexes_cannot_assign_assets_or_transfers(self):
        book = self.factory.make_book()
        asset = Asset.objects.create(name="Asset", since=date(2020, 1, 1))
        account = self.factory.make_account()
        for field, value in (("asset", asset), ("transfer", account)):
            regex = TagRegex(
                book=book, regex=r"^Market", tag=TAGS[0], **{field: value}
            )
            with self.subTest(field=field):
                with self.assertRaisesMessage(
                    ValidationError, "Book-wide tag regexes cannot"
                ):
                    regex.full_clean()
                with (
                    transaction.atomic(),
                    self.assertRaisesMessage(IntegrityError, "tagregex_scope"),
                ):
                    regex.save()

    def test_book_tagregexes_are_unique_within_their_book(self):
        book = self.factory.make_book()
        TagRegex.objects.create(book=book, regex=r"^Market", tag=TAGS[0])
        with (
            transaction.atomic(),
            self.assertRaisesMessage(
                IntegrityError, "tagregex_book_regex_tag_unique"
            ),
        ):
            TagRegex.objects.create(book=book, regex=r"^Market", tag=TAGS[0])
        TagRegex.objects.create(
            book=self.factory.make_book(), regex=r"^Market", tag=TAGS[0]
        )

    def test_scope_validation_accepts_unsaved_inline_parents(self):
        for scope, parent in (("book", Book()), ("account", Account())):
            regex = TagRegex(regex=r"^Market", tag=TAGS[0], **{scope: parent})
            with self.subTest(scope=scope), self.assertNumQueries(0):
                regex.clean()

    def test_diagnostics_are_escaped_only_in_logs(self):
        patterns = (
            "[\r-\x00]",
            "[\n-\x00]",
            "[\x1b-\x00]",
            "(?P<CONFIG_SECRET_" + "\U0001f600" * 1000 + "_TRAILER_SECRET>a)",
        )
        for pattern in patterns:
            with (
                self.assertLogs("gemcore.models", level="WARNING") as logs,
                self.assertRaisesMessage(
                    ValidationError, "Invalid tag regex"
                ) as error,
            ):
                validate_tagregex(re.compile, pattern)
            self.assertEqual(len(logs.records), 1)
            record = logs.records[0]
            diagnostic = record.getMessage()
            self.assertIs(diagnostic.isascii(), True)
            self.assertNotRegex(diagnostic, r"[\x00-\x1f\x7f]")
            self.assertIsNone(record.exc_info)
            self.assertRegex(
                error.exception.messages[0],
                r"^Invalid tag regex at position \d+\.$",
            )
            self.assertNotIn("CONFIG_SECRET", error.exception.messages[0])
            self.assertIsNone(error.exception.__cause__)
            self.assertIs(error.exception.__suppress_context__, True)

    def test_model_validation_rejects_malformed_regexes(self):
        account = self.factory.make_account()
        for pattern in ("[", "(", "a{4294967296}"):
            tagregex = TagRegex(account=account, regex=pattern, tag=TAGS[0])
            with (
                self.assertRaisesMessage(
                    ValidationError, "Invalid tag regex"
                ) as error,
            ):
                tagregex.full_clean()
            self.assertEqual(set(error.exception.message_dict), {"regex"})
            self.assertEqual(
                error.exception.error_dict["regex"][0].code, "invalid_regex"
            )

    def test_model_validation_accepts_valid_regexes(self):
        account = self.factory.make_account()
        for pattern in (r"^Interest(?: payment)?$", r"(?i)^transfer\s+\d+$"):
            with self.subTest(pattern=pattern):
                tagregex = TagRegex(
                    account=account, regex=pattern, tag=TAGS[0]
                )
                tagregex.full_clean()
                self.assertEqual(tagregex.regex, pattern)
