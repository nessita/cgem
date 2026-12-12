from datetime import timedelta

from django.conf import settings
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse

from gemcore.constants import TAGS
from gemcore.models import Asset, Entry, TagRegex
from gemcore.tests.helpers import BaseTestCase


class EntryRetaggingTestCase(BaseTestCase):
    def make_retagging_context(self):
        user = self.factory.make_user()
        book = self.factory.make_book(users=[user])
        account = self.factory.make_account(users=[user])
        entry = self.factory.make_entry(
            book=book,
            account=account,
            who=user,
            what="Coffee shop",
            tags=[settings.ENTRY_TAGS["default"]],
        )
        self.client.force_login(user)
        return book, account, entry

    def test_book_tagregexes_apply_and_edits_require_a_fresh_preview(self):
        book, account, entry = self.make_retagging_context()
        choices = [tag for tag in TAGS if tag != entry.tags[0]]
        rule = TagRegex.objects.create(
            book=book, regex=r"^Coffee", tag=choices[0]
        )
        preview = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        self.assertEqual(preview.context["changes"][0]["tags"], [choices[0]])
        rule.tag = choices[1]
        rule.save(update_fields=["tag"])
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": preview.context["preview"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["preview_changed"], True)
        self.assertEqual(response.context["changes"][0]["tags"], [choices[1]])
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [choices[1]])

    def test_book_tagregex_queries_do_not_grow_with_selected_accounts(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        TagRegex.objects.create(book=book, regex=r"^Coffee", tag=tag)
        ids = [entry.pk]

        def make_more():
            for index in range(3):
                extra = self.factory.make_entry(
                    book=book, what=f"Coffee {index}"
                )
                ids.append(extra.pk)

        with self.assertQueryCountUnchanged(
            execute=lambda: self.client.post(
                reverse("entries", args=[book.slug]),
                {"entry": ids, "retag-selected": ""},
            ),
            make_more=make_more,
        ) as comparison:
            for response, count in (
                (comparison.before, 1),
                (comparison.after, 4),
            ):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.context["changes"]), count)
                self.assertEqual(
                    [row["tags"] for row in response.context["changes"]],
                    [[tag]] * count,
                )
            for queries in (
                comparison.before_queries,
                comparison.after_queries,
            ):
                self.assertEqual(
                    sum(
                        'FROM "gemcore_tagregex"' in row["sql"]
                        for row in queries
                    ),
                    2,
                )

    def test_book_tagregex_apply_queries_do_not_grow_with_accounts(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        TagRegex.objects.create(book=book, regex=r"^Coffee", tag=tag)
        ids = [entry.pk]

        def execute():
            preview = self.client.post(
                reverse("entries", args=[book.slug]),
                {"entry": ids, "retag-selected": ""},
            )
            return self.client.post(
                reverse("retag-entries", args=[book.slug]),
                {"preview": preview.context["preview"]},
            )

        def make_more():
            for index in range(3):
                extra = self.factory.make_entry(
                    book=book, what=f"Coffee {index}"
                )
                ids.append(extra.pk)

        with self.assertQueryCountUnchanged(
            execute=execute,
            make_more=make_more,
        ) as comparison:
            self.assertEqual(comparison.before.status_code, 302)
            self.assertEqual(comparison.after.status_code, 302)
            for queries in (
                comparison.before_queries,
                comparison.after_queries,
            ):
                self.assertEqual(
                    sum(
                        'FROM "gemcore_tagregex"' in row["sql"]
                        for row in queries
                    ),
                    4,
                )
                self.assertEqual(
                    sum(
                        row["sql"].startswith("UPDATE")
                        and Entry._meta.db_table in row["sql"]
                        for row in queries
                    ),
                    1,
                )
            self.assertEqual(
                list(
                    book.entry_set.order_by("pk").values_list(
                        "tags", flat=True
                    )
                ),
                [[tag]] * len(ids),
            )

    def test_preview_and_apply_only_change_selected_tags_and_assets(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        other = self.factory.make_entry(
            book=book, account=account, what="Coffee shop", amount=20
        )
        asset = Asset.objects.create(name="Rule asset", since=entry.when)
        asset.users.set(book.users.all())
        rule = self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        rule.asset = asset
        rule.save()
        before = Entry.objects.filter(pk=entry.pk).values().get()
        url = reverse("entries", args=[book.slug]) + "?q=Coffee"
        response = self.client.post(
            url, {"entry": [entry.pk], "retag-selected": ""}
        )
        self.assertTemplateUsed(response, "gemcore/retag-entries.html")
        self.assertEqual(response.context["changed_count"], 1)
        self.assertEqual(response.context["changes"][0]["tags"], [tag])
        self.assertEqual(response.context["changes"][0]["asset"], asset)
        self.assertEqual(
            response.context["changes"][0]["tag_change"], "classified"
        )
        self.assertEqual(
            response.context["changes"][0]["asset_change"], "assigned"
        )
        self.assertIs(response.context["changes"][0]["is_upgrade"], True)
        self.assertContains(response, "Rule asset")
        self.assertContains(response, "Metadata upgrade")
        entry.refresh_from_db()
        self.assertEqual(entry.tags, before["tags"])
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]) + "?q=Coffee",
            {"preview": response.context["preview"], "apply": ""},
        )
        self.assertRedirects(response, url, fetch_redirect_response=False)
        entry.refresh_from_db()
        after = Entry.objects.filter(pk=entry.pk).values().get()
        self.assertEqual(
            after, {**before, "tags": [tag], "asset_id": asset.pk}
        )
        other.refresh_from_db()
        self.assertEqual(other.tags, [settings.ENTRY_TAGS["default"]])
        self.assertEqual(book.entry_set.count(), 2)

    def test_preview_descriptions_include_signed_money(self):
        book, account, entry = self.make_retagging_context()
        entry.amount = "12.50"
        entry.save(update_fields=["amount"])
        income = self.factory.make_entry(
            book=book,
            account=account,
            what="Refund",
            amount="8.75",
            is_income=True,
        )
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk, income.pk], "retag-selected": ""},
        )
        self.assertContains(response, "USD -12.50")
        self.assertContains(response, "USD +8.75")

    def test_transfer_regexes_skip_entries_without_stopping_the_batch(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        asset = Asset.objects.create(name="Proposed asset", since=entry.when)
        asset.users.set(book.users.all())
        rule = self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        rule.asset = asset
        rule.save()
        transfer_account = self.factory.make_account()
        skipped = self.factory.make_entry(
            book=book, account=account, what="Cash withdrawal", asset=asset
        )
        transfer_rule = self.factory.make_tag_regex(
            r"^Cash", tag, account=account
        )
        transfer_rule.transfer = transfer_account
        transfer_rule.save()
        before = Entry.objects.filter(pk=skipped.pk).values().get()
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk, skipped.pk], "retag-selected": ""},
        )
        self.assertEqual(response.context["changed_count"], 1)
        self.assertEqual(response.context["transfer_count"], 1)
        self.assertContains(response, "skipped without changes")
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [tag])
        self.assertEqual(entry.asset, asset)
        self.assertEqual(
            Entry.objects.filter(pk=skipped.pk).values().get(), before
        )
        self.assertIs(
            Entry.objects.filter(account=transfer_account).exists(), False
        )
        self.assertEqual(book.entry_set.count(), 2)
        self.assertIn(
            "Skipped 1 entries with transfer tag regexes.",
            [str(m) for m in get_messages(response.wsgi_request)],
        )

    def test_tag_regex_can_clear_an_asset_without_changing_the_tag(self):
        book, account, entry = self.make_retagging_context()
        entry.asset = Asset.objects.create(name="Old asset", since=entry.when)
        entry.save(update_fields=["asset"])
        self.factory.make_tag_regex(r"^Coffee", entry.tags[0], account=account)
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        self.assertEqual(response.context["changed_count"], 1)
        self.assertIsNone(response.context["changes"][0]["asset"])
        self.assertEqual(
            response.context["changes"][0]["asset_change"], "removed"
        )
        self.assertIs(response.context["changes"][0]["removes_metadata"], True)
        self.assertIs(response.context["changes"][0]["is_upgrade"], False)
        self.assertNotContains(response, "Will remove")
        self.assertContains(response, "Review changes")
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertIsNone(entry.asset_id)

    @override_settings(
        ENTRY_TAGS={
            "choices": [
                ("UNCLASSIFIED", "Unclassified"),
                ("MEAL", "Food"),
                ("OLD", "Other"),
                ("MOVE", "Change"),
            ],
            "default": "UNCLASSIFIED",
            "transfer": "MOVE",
            "planning": None,
        }
    )
    def test_preview_uses_configured_default_to_describe_tag_changes(self):
        book, account, entry = self.make_retagging_context()
        self.factory.make_tag_regex(r"^Coffee", "MEAL", account=account)
        self.factory.make_tag_regex(r"^Reset", "UNCLASSIFIED", account=account)
        cases = [(entry, "classified", True)]
        for what, tag, kind in (
            ("Coffee replacement", "OLD", "replaced"),
            ("Coffee unchanged", "MEAL", "unchanged"),
            ("Reset classification", "MEAL", "reset"),
        ):
            extra = self.factory.make_entry(
                book=book, account=account, what=what, tags=[tag]
            )
            cases.append((extra, kind, False))
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {
                "entry": [item.pk for item, kind, upgrade in cases],
                "retag-selected": "",
            },
        )
        self.assertEqual(response.context["default_tag"], "UNCLASSIFIED")
        changes = {row["entry"].pk: row for row in response.context["changes"]}
        for item, kind, upgrade in cases:
            with self.subTest(kind=kind):
                self.assertEqual(changes[item.pk]["tag_change"], kind)
                self.assertIs(changes[item.pk]["is_upgrade"], upgrade)
                item.refresh_from_db()
                self.assertEqual(item.tags, changes[item.pk]["entry"].tags)
        self.assertContains(response, "Already correct")
        for label in ("Asset assigned", "Will replace", "Reset to default"):
            self.assertNotContains(response, label)
        self.assertNotContains(response, "Classification added")

    def test_ineligible_assets_skip_the_entry_without_stopping_the_batch(self):
        for reason in ("foreign", "inactive"):
            with self.subTest(reason=reason):
                book, account, entry = self.make_retagging_context()
                tag = next(tag for tag in TAGS if tag != entry.tags[0])
                old_asset = Asset.objects.create(
                    name=f"Current asset {reason}", since=entry.when
                )
                old_asset.users.set(book.users.all())
                entry.asset = old_asset
                entry.save(update_fields=["asset"])
                asset = Asset.objects.create(
                    name=f"Ineligible asset {reason}",
                    since=entry.when - timedelta(days=2),
                    until=(
                        entry.when - timedelta(days=1)
                        if reason == "inactive"
                        else None
                    ),
                )
                if reason == "foreign":
                    asset.users.add(self.factory.make_user())
                else:
                    asset.users.set(book.users.all())
                rule = self.factory.make_tag_regex(
                    r"^Coffee", tag, account=account
                )
                rule.asset = asset
                rule.save(update_fields=["asset"])
                before = Entry.objects.filter(pk=entry.pk).values().get()
                with self.assertRaisesMessage(
                    ValidationError,
                    "The matching asset is not active or available",
                ):
                    entry.preview_tag_regexes()
                valid = self.factory.make_entry(
                    book=book, account=account, what="Valid purchase"
                )
                self.factory.make_tag_regex(r"^Valid", tag, account=account)
                response = self.client.post(
                    reverse("entries", args=[book.slug]),
                    {"entry": [entry.pk, valid.pk], "retag-selected": ""},
                )
                self.assertEqual(response.context["error_count"], 1)
                self.assertEqual(response.context["changed_count"], 1)
                self.assertContains(
                    response, "The matching asset is not active or available"
                )
                response = self.client.post(
                    reverse("retag-entries", args=[book.slug]),
                    {"preview": response.context["preview"]},
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    Entry.objects.filter(pk=entry.pk).values().get(), before
                )
                valid.refresh_from_db()
                self.assertEqual(valid.tags, [tag])
                self.assertEqual(book.entry_set.count(), 2)

    def test_confirmation_rejects_entry_moved_to_another_book(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        other_book = self.factory.make_book(users=list(book.users.all()))
        Entry.objects.filter(pk=entry.pk).update(book=other_book)
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 400)
        entry.refresh_from_db()
        self.assertEqual(entry.book_id, other_book.pk)
        self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])
        self.assertIsNone(entry.asset_id)

    def test_asset_eligibility_is_checked_again_on_confirmation(self):
        for reason in ("foreign", "inactive"):
            with self.subTest(reason=reason):
                book, account, entry = self.make_retagging_context()
                tag = next(tag for tag in TAGS if tag != entry.tags[0])
                asset = Asset.objects.create(
                    name=f"Initially eligible {reason}", since=entry.when
                )
                asset.users.set(book.users.all())
                rule = self.factory.make_tag_regex(
                    r"^Coffee", tag, account=account
                )
                rule.asset = asset
                rule.save(update_fields=["asset"])
                response = self.client.post(
                    reverse("entries", args=[book.slug]),
                    {"entry": [entry.pk], "retag-selected": ""},
                )
                self.assertEqual(response.context["changed_count"], 1)
                if reason == "foreign":
                    asset.users.clear()
                else:
                    asset.until = entry.when
                    asset.save(update_fields=["until"])
                response = self.client.post(
                    reverse("retag-entries", args=[book.slug]),
                    {"preview": response.context["preview"]},
                )
                self.assertEqual(response.status_code, 200)
                self.assertIs(response.context["preview_changed"], True)
                self.assertEqual(response.context["error_count"], 1)
                self.assertEqual(response.context["changed_count"], 0)
                entry.refresh_from_db()
                self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])
                self.assertIsNone(entry.asset_id)

    def test_unmatched_conflicting_and_invalid_regexes_keep_current_tags(self):
        book, account, entry = self.make_retagging_context()
        for pattern, tag in ((r"^Coffee", TAGS[0]), (r".*shop$", TAGS[1])):
            self.factory.make_tag_regex(pattern, tag, account=account)
        unmatched = self.factory.make_entry(
            book=book, account=account, what="Unmatched"
        )
        invalid = self.factory.make_entry(
            book=book, account=account, what="Broken rule"
        )
        self.factory.make_tag_regex(
            r"^Broken", "not-a-configured-tag", account=account
        )
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {
                "entry": [entry.pk, unmatched.pk, invalid.pk],
                "retag-selected": "",
            },
        )
        self.assertEqual(response.context["changed_count"], 0)
        self.assertEqual(response.context["unmatched_count"], 1)
        self.assertEqual(response.context["error_count"], 2)
        self.assertContains(response, "Choose exactly one tag.")
        self.assertContains(response, "No change")
        self.assertNotContains(response, "Skipped: no matching tag regexes")
        self.assertNotContains(response, 'name="apply"')
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            list(book.entry_set.values_list("tags", flat=True)),
            [[settings.ENTRY_TAGS["default"]]] * 3,
        )

    def test_matching_regexes_with_the_same_tag_are_allowed(self):
        book, account, entry = self.make_retagging_context()
        for pattern in (r"^Coffee", r".*shop$"):
            self.factory.make_tag_regex(pattern, TAGS[0], account=account)
        self.assertEqual(entry.preview_tag_regexes()["tags"], [TAGS[0]])

    def test_each_entry_uses_only_its_own_account_tag_regexes(self):
        book, account, entry = self.make_retagging_context()
        other_account = self.factory.make_account()
        other = self.factory.make_entry(
            book=book, account=other_account, what=entry.what
        )
        for target, tag in ((account, TAGS[0]), (other_account, TAGS[1])):
            self.factory.make_tag_regex(r"^Coffee", tag, account=target)
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk, other.pk], "retag-selected": ""},
        )
        self.assertEqual(response.context["error_count"], 0)
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(entry.tags, [TAGS[0]])
        self.assertEqual(other.tags, [TAGS[1]])

    def test_invalid_regex_is_reported_without_changing_the_entry(self):
        book, account, entry = self.make_retagging_context()
        self.factory.make_tag_regex("[", TAGS[0], account=account)
        with self.assertRaisesMessage(ValidationError, "Invalid tag regex"):
            entry.preview_tag_regexes()

    def test_changed_tag_regexes_require_reviewing_a_fresh_preview(self):
        book, account, entry = self.make_retagging_context()
        tags = [tag for tag in TAGS if tag != entry.tags[0]]
        rule = self.factory.make_tag_regex(
            r"^Coffee", tags[0], account=account
        )
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        rule.tag = tags[1]
        rule.save()
        url = reverse("retag-entries", args=[book.slug])
        response = self.client.post(
            url, {"preview": response.context["preview"]}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["preview_changed"], True)
        self.assertEqual(response.context["changes"][0]["tags"], [tags[1]])
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])
        response = self.client.post(
            url, {"preview": response.context["preview"]}
        )
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [tags[1]])

    def test_changed_entry_requires_reviewing_a_fresh_preview(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        entry.what = "Another shop"
        entry.save(update_fields=["what"])
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["preview_changed"], True)
        self.assertEqual(response.context["unmatched_count"], 1)
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])

    def test_asset_rule_changes_require_a_fresh_preview(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        rule = self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        asset = Asset.objects.create(name="New rule asset", since=entry.when)
        asset.users.set(book.users.all())
        rule.asset = asset
        rule.save(update_fields=["asset"])
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["preview_changed"], True)
        self.assertEqual(response.context["changes"][0]["asset"], asset)
        entry.refresh_from_db()
        self.assertIsNone(entry.asset_id)
        self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])

    def test_transfer_added_after_preview_prevents_applying_changes(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        rule = self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        rule.transfer = self.factory.make_account()
        rule.save(update_fields=["transfer"])
        response = self.client.post(
            reverse("retag-entries", args=[book.slug]),
            {"preview": response.context["preview"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["preview_changed"], True)
        self.assertEqual(response.context["transfer_count"], 1)
        self.assertEqual(response.context["changed_count"], 0)
        entry.refresh_from_db()
        self.assertEqual(entry.tags, [settings.ENTRY_TAGS["default"]])
        self.assertEqual(book.entry_set.count(), 1)

    def test_confirmation_requires_a_preview_for_this_book_and_user(self):
        book, account, entry = self.make_retagging_context()
        response = self.client.post(
            reverse("entries", args=[book.slug]),
            {"entry": [entry.pk], "retag-selected": ""},
        )
        token = response.context["preview"]
        url = reverse("retag-entries", args=[book.slug])
        for invalid in ("", token + "tampered"):
            with self.subTest(preview=invalid):
                response = self.client.post(url, {"preview": invalid})
                self.assertEqual(response.status_code, 400)
        other_book = self.factory.make_book(users=list(book.users.all()))
        response = self.client.post(
            reverse("retag-entries", args=[other_book.slug]),
            {"preview": token},
        )
        self.assertEqual(response.status_code, 400)
        other_user = self.factory.make_user()
        book.users.add(other_user)
        self.client.force_login(other_user)
        response = self.client.post(url, {"preview": token})
        self.assertEqual(response.status_code, 400)
        book.users.remove(other_user)
        response = self.client.post(url, {"preview": token})
        self.assertEqual(response.status_code, 404)

    def test_preview_rejects_foreign_empty_and_invalid_selections(self):
        book, account, entry = self.make_retagging_context()
        foreign = self.factory.make_entry()
        url = reverse("entries", args=[book.slug])
        for ids in ([], [foreign.pk], [entry.pk, foreign.pk]):
            with self.subTest(ids=ids):
                response = self.client.post(
                    url, {"entry": ids, "retag-selected": ""}
                )
                self.assertRedirects(
                    response, url, fetch_redirect_response=False
                )
        response = self.client.post(
            url, {"entry": ["invalid"], "retag-selected": ""}
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.get(reverse("retag-entries", args=[book.slug]))
        self.assertEqual(response.status_code, 405)

    def test_regexes_are_prefetched_when_the_selection_grows(self):
        book, account, entry = self.make_retagging_context()
        entry.asset = Asset.objects.create(
            name="Current asset", since=entry.when
        )
        entry.save(update_fields=["asset"])
        self.factory.make_tag_regex(r"^Coffee", TAGS[0], account=account)
        ids = [entry.pk]
        url = reverse("entries", args=[book.slug])

        def make_more():
            for index in range(3):
                extra_account = self.factory.make_account()
                self.factory.make_tag_regex(
                    r"^Coffee", TAGS[0], account=extra_account
                )
                extra = self.factory.make_entry(
                    book=book,
                    account=extra_account,
                    what=f"Coffee {index}",
                    asset=Asset.objects.create(
                        name=f"Asset {index}", since=entry.when
                    ),
                )
                ids.append(extra.pk)

        with self.assertQueryCountUnchanged(
            execute=lambda: self.client.post(
                url, {"entry": ids, "retag-selected": ""}
            ),
            make_more=make_more,
        ) as comparison:
            self.assertEqual(comparison.before.status_code, 200)
            self.assertEqual(comparison.after.status_code, 200)

    def test_bulk_apply_query_count_does_not_grow_with_the_selection(self):
        book, account, entry = self.make_retagging_context()
        tag = next(tag for tag in TAGS if tag != entry.tags[0])
        asset = Asset.objects.create(name="Rule asset", since=entry.when)
        asset.users.set(book.users.all())
        entry.asset = asset
        entry.save(update_fields=["asset"])
        rule = self.factory.make_tag_regex(r"^Coffee", tag, account=account)
        rule.asset = asset
        rule.save(update_fields=["asset"])
        ids = [entry.pk]

        def execute():
            preview = self.client.post(
                reverse("entries", args=[book.slug]),
                {"entry": ids, "retag-selected": ""},
            )
            return self.client.post(
                reverse("retag-entries", args=[book.slug]),
                {"preview": preview.context["preview"]},
            )

        def make_more():
            for index in range(3):
                extra = self.factory.make_entry(
                    book=book, account=account, what=f"Coffee {index}"
                )
                ids.append(extra.pk)

        with self.assertQueryCountUnchanged(
            execute=execute, make_more=make_more
        ) as comparison:
            self.assertEqual(comparison.before.status_code, 302)
            self.assertEqual(comparison.after.status_code, 302)
            for queries in (
                comparison.before_queries,
                comparison.after_queries,
            ):
                updates = [
                    query
                    for query in queries
                    if query["sql"].startswith("UPDATE")
                    and Entry._meta.db_table in query["sql"]
                ]
                self.assertEqual(len(updates), 1)
