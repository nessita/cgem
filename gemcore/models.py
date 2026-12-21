import logging
import operator
import re
from collections import OrderedDict, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from functools import partial, reduce

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import (
    MaxLengthValidator,
    MinLengthValidator,
    MinValueValidator,
)
from django.db import connection, models, transaction
from django.db.models.functions import TruncMonth, TruncYear
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils.log import log_message
from django.utils.text import slugify
from django.utils.timezone import now

from gemcore.constants import ChoicesMixin, get_tag_choices

logger = logging.getLogger(__name__)


def validate_tagregex(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except (re.error, OverflowError, RecursionError) as error:
        log_message(
            logger,
            "Invalid tag regex: %s",
            str(error),
            level="warning",
        )
        raise ValidationError(
            "Invalid tag regex at position %(position)r.",
            code="invalid_regex",
            params={"position": getattr(error, "pos", None)},
        ) from None


def _tagregexes_prefetch():
    return models.Prefetch(
        "tagregex_set",
        queryset=TagRegex.objects.select_related("asset", "transfer"),
        to_attr="prefetched_tagregexes",
    )


class DryRunError(Exception):
    """Dry run requested."""


def utc_today():
    """Use the same calendar day regardless of server or active timezone."""
    return now().date()


def month_year_iter(start, end):
    # Adapted from:
    # http://stackoverflow.com/questions/5734438/how-to-create-a-month-iterator
    ym_start = 12 * start.year + start.month - 1
    ym_end = 12 * end.year + end.month
    for ym in range(ym_start, ym_end):
        y, m = divmod(ym, 12)
        yield date(y, m + 1, 1)


class AmountTransform(models.TextChoices):
    SIGNED = "signed", "Preserve sign"
    REVERSED = "reversed", "Reverse sign"
    LEGACY_DEBIT = "legacy_debit", "Legacy debit"

    def apply(self, value):
        result = value
        if self == AmountTransform.REVERSED:
            result = -value
        elif self == AmountTransform.LEGACY_DEBIT:
            result = -abs(value)
        return result


class ParserConfig(models.Model):
    name = models.TextField(unique=True)
    country = models.CharField(
        max_length=2, choices=ChoicesMixin.COUNTRY_CHOICES
    )
    delimiter = models.CharField(max_length=10, default=",")
    date_format = models.CharField(max_length=128, default="%Y-%m-%d")
    decimal_point = models.CharField(max_length=1, default=".")
    thousands_sep = models.CharField(max_length=1, default=",")
    ignore_rows = models.PositiveSmallIntegerField(default=0)

    when = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        help_text="Indexes start at 0, comma separated list of naturals.",
    )
    what = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        help_text="Indexes start at 0, comma separated list of naturals.",
    )
    amount = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        size=2,
        help_text="Indexes start at 0, comma separated list of naturals.",
    )
    amount_transform = ArrayField(
        base_field=models.CharField(
            max_length=12, choices=AmountTransform.choices
        ),
        size=2,
        default=list,
        blank=True,
        help_text=(
            "Comma-separated transforms matching the amount indexes: signed "
            "preserves the sign; reversed reverses it; legacy_debit uses the "
            "negative absolute value. Leave blank for the original behavior."
        ),
    )
    notes = ArrayField(
        base_field=models.PositiveSmallIntegerField(),
        default=list,
        blank=True,
        help_text="Indexes start at 0, comma separated list of naturals.",
    )
    defer_processing = ArrayField(
        base_field=models.CharField(max_length=256),
        default=list,
        blank=True,
        help_text="Indexes start at 0, comma separated list of strings.",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__len__gte=1, amount__len__lte=2),
                name="parserconfig_amount_count",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(amount_transform=[])
                    | models.Q(amount_transform__len=models.F("amount__len"))
                ),
                name="parserconfig_transform_count",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    amount_transform__contained_by=AmountTransform.values
                ),
                name="parserconfig_transform_choices",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}
        if self.amount:
            if any(
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                for index in self.amount
            ):
                errors["amount"] = (
                    "Amount indexes must be nonnegative integers."
                )
            elif len(set(self.amount)) != len(self.amount):
                errors["amount"] = "Amount indexes must not be repeated."
        if self.amount_transform and len(self.amount_transform) != len(
            self.amount or []
        ):
            errors["amount_transform"] = (
                "Provide one transform for each amount index."
            )
        if errors:
            raise ValidationError(errors)

    @property
    def amount_columns(self):
        if self.amount_transform:
            transforms = [
                AmountTransform(value) for value in self.amount_transform
            ]
        elif len(self.amount) == 1:
            transforms = [AmountTransform.SIGNED]
        else:
            transforms = [
                AmountTransform.LEGACY_DEBIT,
                AmountTransform.SIGNED,
            ]
        return tuple(zip(self.amount, transforms, strict=True))


class Book(models.Model):
    name = models.CharField(max_length=256)
    slug = models.SlugField(unique=True)
    users = models.ManyToManyField(User)
    default = models.BooleanField(default=False)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        return super(Book, self).save(*args, **kwargs)

    def prefetch_tagregexes(self, *, refresh=False):
        if refresh:
            self.__dict__.pop("prefetched_tagregexes", None)
        models.prefetch_related_objects([self], _tagregexes_prefetch())
        return self

    def by_text(self, text):
        return self.entry_set.filter(
            models.Q(what__icontains=text) | models.Q(notes__icontains=text)
        )

    def accounts(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()

        return (
            entries.order_by("account")
            .values_list("account__slug", flat=True)
            .distinct()
        )

    def countries(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()

        if not entries:
            return {}

        entries = ", ".join(str(e.id) for e in entries)
        cursor = connection.cursor()
        cursor.execute(
            "SELECT gemcore_entry.country, COUNT(*) FROM gemcore_entry "
            "WHERE gemcore_entry.book_id = %s "
            "AND gemcore_entry.id IN (%s) "
            "GROUP BY gemcore_entry.country "
            "ORDER BY gemcore_entry.country ASC;" % (self.id, entries)
        )
        result = OrderedDict(cursor.fetchall())
        return result

    def currencies(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()

        result = defaultdict(int)
        for d in entries.values_list("account__currency", flat=True):
            result[d] += 1
        return dict(result)

    def assets(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()

        return [
            ((item["asset__slug"]), (item["asset__name"], item["count"]))
            for item in entries.filter(asset__isnull=False)
            .values("asset__slug", "asset__name")
            .annotate(count=models.Count("id"))
            .order_by("asset__name")
        ]

    def month_breakdown(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()
        # Truncate to month and add to select list
        entries = entries.annotate(month=TruncMonth("when")).values("month")
        # Group By month and select the count of the grouping
        entries = entries.annotate(
            count=models.Count("id"), total=models.Sum("amount")
        )
        return entries

    def months(self, entries=None):
        breakdown = self.month_breakdown(entries)

        result = defaultdict(int)
        for i in breakdown:
            result[date(1900, i["month"].month, 1)] += i["count"]

        return dict(result)

    def year_breakdown(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()
        # Truncate to year and add to select list
        entries = entries.annotate(year=TruncYear("when")).values("year")
        # Group By year and select the count of the grouping
        entries = entries.annotate(
            count=models.Count("id"), total=models.Sum("amount")
        )
        return entries

    def years(self, entries=None):
        breakdown = self.year_breakdown(entries)

        result = defaultdict(int)
        for i in breakdown:
            result[i["year"].year] += i["count"]

        return dict(result)

    def tags(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()

        if not entries:
            return {}

        result = OrderedDict()
        for tag, label in ChoicesMixin.TAG_CHOICES:
            tag_count = entries.filter(tags__contains=[tag]).count()
            if tag_count:
                result[tag] = (label, tag_count)

        return result

    def who(self, entries=None):
        if entries is None:
            entries = self.entry_set.all()
        result = defaultdict(int)
        for d in entries.values_list("who__username", flat=True):
            result[d] += 1
        return dict(result)

    def calculate_balance(self, entries=None, start=None, end=None):
        if entries is None:
            entries = self.entry_set.all()

        if entries.count() == 0:
            return

        if not start:
            start = entries.earliest("when").when
        if not end:
            end = entries.latest("when").when

        # Range test (inclusive).
        assert start <= end
        entries = entries.filter(when__range=(start, end))
        totals = entries.values("is_income").annotate(models.Sum("amount"))

        assert len(totals) <= 2, totals

        result = {
            "start": start,
            "end": end,
            "result": Decimal(0),
            "income": Decimal(0),
            "expense": Decimal(0),
        }
        for t in totals:
            key = "income" if t["is_income"] else "expense"
            value = t["amount__sum"]
            # grand-local result per type of entry
            result[key] += value

        result["result"] = result["income"] - result["expense"]
        return result

    def balance(self, entries=None, start=None, end=None):
        result = self.calculate_balance(entries, start, end)
        if not result:
            return

        def add_to_acc(month_balance, months):
            if months:
                month_balance["acc"] = (
                    months[-1]["acc"] + month_balance["result"]
                )
            else:
                month_balance["acc"] = month_balance["result"]

        months = []
        last_month = None
        for next_month in month_year_iter(result["start"], result["end"]):
            if last_month is not None:
                end_of_month = next_month - timedelta(days=1)
                month_balance = self.calculate_balance(
                    entries, start=last_month, end=end_of_month
                )
                add_to_acc(month_balance, months)
                months.append(month_balance)
            last_month = next_month

        month_balance = self.calculate_balance(entries, last_month, end)
        add_to_acc(month_balance, months)
        months.append(month_balance)
        # cross check totals
        assert months[-1]["acc"] == result["result"]

        return {"complete": result, "months": months}

    def breakdown(self, entries=None, start=None, end=None):
        result = self.calculate_balance(entries, start, end)
        return result

    def merge_entries(
        self, *entries, dry_run=False, when=None, who=None, what=None
    ):
        # validate some minimal consistency on entries
        if len(entries) < 2:
            raise ValueError(
                "Need at least 2 entries to merge (got %s)." % len(entries)
            )

        books = {e.book for e in entries}
        if len(books) != 1 or books.pop() != self:
            raise ValueError(
                "Can not merge entries outside this book (got %s)."
                % ", ".join(sorted(b.slug for b in books))
            )

        accounts = {e.account for e in entries}
        if len(accounts) != 1:
            raise ValueError(
                "Can not merge entries for different accounts (got %s)."
                % ", ".join(sorted(a.slug for a in accounts))
            )

        countries = {e.country for e in entries}
        if len(countries) != 1:
            raise ValueError(
                "Can not merge entries for different countries (got %s)."
                % ", ".join(sorted(countries))
            )

        tags = list(set(reduce(operator.add, [e.tags for e in entries])))
        if len(tags) > 1:
            raise ValueError(
                f"Can not merge entries for different tags (got {tags})."
            )

        # prepare data for new Entry
        master = entries[0]
        who = who if who is not None else master.who
        when = when if when is not None else master.when
        if what is None:
            what = " | ".join(
                sorted(
                    set(
                        "%s %s$%s"
                        % (e.what, "+" if e.is_income else "-", e.amount)
                        for e in entries
                    )
                )
            )
        amount = sum(e.money for e in entries)
        notes = "\n".join(str(e) for e in entries)
        kwargs = dict(
            book=self,
            who=who,
            when=when,
            what=what,
            account=accounts.pop(),
            amount=abs(amount),
            is_income=amount > 0,
            tags=tags,
            country=countries.pop(),
            notes=notes,
        )

        try:
            with transaction.atomic():
                result = Entry.objects.create(**kwargs)
                Entry.objects.filter(
                    id__in=[e.id for e in entries]
                ).prefetch_related("book", "who", "account").delete()
                if dry_run:
                    raise DryRunError()
        except DryRunError:
            pass

        return result


class AccountQuerySet(models.QuerySet):
    def by_book(self, book, **kwargs):
        return self.filter(users__book=book, active=True, **kwargs).distinct()

    def prefetch_tagregexes(self):
        return self.prefetch_related(_tagregexes_prefetch())


class Account(models.Model):
    name = models.CharField(max_length=256)
    slug = models.SlugField(unique=True)
    users = models.ManyToManyField(User)
    currency = models.CharField(
        max_length=3, choices=ChoicesMixin.CURRENCY_CHOICES
    )
    parser_config = models.ForeignKey(
        ParserConfig, null=True, blank=True, on_delete=models.CASCADE
    )
    active = models.BooleanField(default=True)

    objects = AccountQuerySet.as_manager()

    class Meta:
        ordering = ("currency", "name")

    def __str__(self):
        result = "%s %s" % (self.currency, self.name)
        users = list(self.users.all())
        if len(users) == 1:
            result += " %s" % users[0].username
        return result

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        return super(Account, self).save(*args, **kwargs)

    def tags_for(self, value, *, book=None):
        tags = {}
        for tagregex in self.matching_tag_regexes(value, book=book):
            tags[tagregex.tag] = (tagregex.transfer, tagregex.asset)
        return tags

    def matching_tag_regexes(self, value, *, book=None):
        tagregexes = getattr(self, "prefetched_tagregexes", None)
        if tagregexes is None:
            tagregexes = self.tagregex_set.select_related("transfer", "asset")
        matched = [
            tagregex
            for tagregex in tagregexes
            if validate_tagregex(re.match, tagregex.regex, value)
        ]
        if not matched and book is not None:
            book.prefetch_tagregexes()
            matched = [
                tagregex
                for tagregex in book.prefetched_tagregexes
                if validate_tagregex(re.match, tagregex.regex, value)
            ]
        yield from matched

    def prefetch_tagregexes(self):
        models.prefetch_related_objects([self], _tagregexes_prefetch())
        return self

    def resolve_entry_tagregexes(self, *, book, **data):
        """Require account prefetching to avoid queries per entry."""
        if not hasattr(self, "prefetched_tagregexes"):
            raise ValueError(
                "Call prefetch_tagregexes() before resolving tag regexes."
            )
        tagregexes = list(self.matching_tag_regexes(data["what"], book=book))
        if "tags" not in data:
            data["tags"] = list(
                dict.fromkeys(tagregex.tag for tagregex in tagregexes)
            ) or [settings.ENTRY_TAGS["default"]]
        if len(data["tags"]) != 1:
            raise ValidationError({"tags": "Choose exactly one tag."})

        if "asset" not in data:
            assets = {
                tagregex.asset_id: tagregex.asset
                for tagregex in tagregexes
                if tagregex.asset_id
            }
            if len(assets) > 1:
                msg = "Matched tag regexes specify multiple assets."
                raise ValidationError({"asset": msg})

            data["asset"] = next(iter(assets.values()), None)

        transfers = {
            tagregex.transfer_id: tagregex.transfer
            for tagregex in tagregexes
            if tagregex.transfer_id
        }
        if len(transfers) > 1:
            msg = "Matched tag regexes specify multiple transfer accounts."
            raise ValidationError({"account": msg})

        transfer = next(iter(transfers.values()), None)
        if transfer == self:
            msg = "A transfer must use a different account."
            raise ValidationError({"account": msg})

        return {"book": book, **data}, transfer


class AssetManager(models.Manager):

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .annotate(
                active=models.Case(
                    models.When(until=None, then=models.Value(True)),
                    models.When(
                        until__gt=utc_today(), then=models.Value(True)
                    ),
                    default=models.Value(False),
                ),
            )
        )

    def by_book(self, book, **kwargs):
        return self.filter(users__book=book, active=True, **kwargs).distinct()


class Asset(models.Model):
    name = models.CharField(max_length=4096)
    slug = models.SlugField(unique=True)
    since = models.DateField()
    until = models.DateField(null=True, blank=True)
    category = models.CharField(
        max_length=256,
        choices=ChoicesMixin.ASSET_CHOICES,
        default="",
        blank=True,
    )
    users = models.ManyToManyField(User)
    notes = models.TextField(blank=True)

    objects = AssetManager()

    class Meta:
        ordering = ("since", "name")

    def __str__(self):
        until = self.until if self.until else "present"
        return f"{self.name} ({self.since} - {until})"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        return super(Asset, self).save(*args, **kwargs)


class TagRegex(models.Model):
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text="Select an account, or a book for a generic tag regex.",
    )
    book = models.ForeignKey(
        Book,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text=(
            "Applies to every account in this book when no account-specific "
            "tag regex matches. Leave blank for account-specific tag regexes."
        ),
    )
    asset = models.ForeignKey(
        Asset, on_delete=models.CASCADE, null=True, blank=True
    )
    regex = models.TextField(
        validators=[partial(validate_tagregex, re.compile)]
    )
    tag = models.CharField(max_length=256, choices=get_tag_choices)
    transfer = models.ForeignKey(
        Account,
        related_name="transfers",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )

    class Meta:
        unique_together = ("account", "regex", "tag")
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(account__isnull=False, book__isnull=True)
                    | models.Q(
                        account__isnull=True,
                        book__isnull=False,
                        asset__isnull=True,
                        transfer__isnull=True,
                    )
                ),
                name="tagregex_scope",
            ),
            models.UniqueConstraint(
                fields=["book", "regex", "tag"],
                name="tagregex_book_regex_tag_unique",
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        has_account = (
            self.account_id is not None
            or self._state.fields_cache.get("account") is not None
        )
        has_book = (
            self.book_id is not None
            or self._state.fields_cache.get("book") is not None
        )
        if has_account == has_book:
            errors["account"] = "Select either an account or a book."
        if has_book:
            if self.asset_id:
                errors["asset"] = (
                    "Book-wide tag regexes cannot assign an asset."
                )
            if self.transfer_id:
                errors["transfer"] = (
                    "Book-wide tag regexes cannot specify a transfer account."
                )
        if errors:
            raise ValidationError(errors)


class Entry(models.Model):
    book = models.ForeignKey(Book, on_delete=models.CASCADE)
    who = models.ForeignKey(User, on_delete=models.CASCADE)
    when = models.DateField(default=utc_today)
    what = models.TextField()
    account = models.ForeignKey(Account, on_delete=models.CASCADE)
    asset = models.ForeignKey(
        Asset, null=True, blank=True, on_delete=models.SET_NULL
    )
    amount = models.DecimalField(
        decimal_places=2,
        max_digits=12,
        validators=[MinValueValidator(Decimal("0"))],
    )
    is_income = models.BooleanField(default=False, verbose_name="Income?")
    tags = ArrayField(
        base_field=models.CharField(choices=get_tag_choices, max_length=256),
        default=list,
        validators=[MinLengthValidator(1), MaxLengthValidator(1)],
    )
    country = models.CharField(
        max_length=2, choices=ChoicesMixin.COUNTRY_CHOICES
    )
    notes = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(tags__len=1),
                name="entry_exactly_one_tag",
            )
        ]
        unique_together = (
            "book",
            "account",
            "when",
            "what",
            "amount",
            "is_income",
        )
        verbose_name_plural = "Entries"

    def __str__(self):
        return "%s: %s %s%.2f %s%s" % (
            self.when.strftime("%Y-%m-%d"),
            self.what,
            "+" if self.is_income else "-",
            self.amount,
            self.account,
            " | " + self.notes if self.notes else "",
        )

    @property
    def money(self):
        return self.amount if self.is_income else -self.amount

    def preview_tag_regexes(self, *, available_asset_ids=None, book=None):
        book = self.book if book is None else book
        account = self.account.prefetch_tagregexes()
        values = None
        if any(account.matching_tag_regexes(self.what, book=book)):
            values, transfer = account.resolve_entry_tagregexes(
                book=book,
                what=self.what,
            )
            if transfer is not None:
                raise ValidationError(
                    "Matching tag regexes specify a transfer account; "
                    "this entry will be skipped without changes.",
                    code="transfer",
                )
            self._meta.get_field("tags").base_field.clean(
                values["tags"][0], self
            )
            asset = values["asset"]
            if asset is not None:
                if available_asset_ids is None:
                    available = (
                        Asset.objects.by_book(self.book_id)
                        .filter(pk=asset.pk)
                        .exists()
                    )
                else:
                    available = asset.pk in available_asset_ids
                if not available:
                    raise ValidationError(
                        "The matching asset is not active or available "
                        "for this book; this entry will be skipped "
                        "without changes.",
                        code="asset",
                    )
        return values


class EntryHistory(models.Model):
    DELETE = "delete"
    MERGE = "merge"

    book_slug = models.TextField()
    who_username = models.TextField()
    when = models.TextField()
    what = models.TextField()
    account_slug = models.TextField()
    amount = models.TextField()
    is_income = models.BooleanField()
    tags = models.TextField()
    country_code = models.CharField(
        max_length=2, choices=ChoicesMixin.COUNTRY_CHOICES
    )
    notes = models.TextField(blank=True)

    creation_date = models.DateTimeField(default=now)
    reason = models.CharField(
        max_length=256, choices=((i, i) for i in (DELETE, MERGE))
    )

    def __str__(self):
        return "%s: %s (%s%s %s, by %s on %s, %s)" % (
            self.book_slug,
            self.what,
            "+" if self.is_income else "-",
            self.amount,
            self.account_slug,
            self.who_username,
            self.when,
            self.tags,
        )


@receiver(pre_delete, sender=Entry)
def record_entry_history(sender, instance, **kwargs):
    EntryHistory.objects.create(
        book_slug=instance.book.slug,
        who_username=instance.who.username,
        when=instance.when.isoformat(),
        what=instance.what,
        account_slug=instance.account.slug,
        amount=str(instance.amount),
        is_income=instance.is_income,
        tags=", ".join(instance.tags),
        country_code=instance.country,
        notes=instance.notes,
        reason=EntryHistory.DELETE,
    )
