from django.contrib import admin

from gemcore.models import (
    Account,
    Asset,
    Book,
    Entry,
    EntryHistory,
    ParserConfig,
    TagRegex,
)


class AccountChoicesMixin:
    account_choice_fields = ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if field is not None and db_field.name in self.account_choice_fields:
            field.queryset = field.queryset.prefetch_related("users")
        return field


class TagRegexInline(AccountChoicesMixin, admin.StackedInline):
    account_choice_fields = ("transfer",)
    model = TagRegex
    extra = 1
    fk_name = "account"
    exclude = ("book",)


class BookTagRegexInline(admin.StackedInline):
    model = TagRegex
    extra = 1
    fk_name = "book"
    fields = ("regex", "tag")


class AccountAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "slug",
        "currency",
        "active",
        "people",
        "parser_config",
    )
    list_filter = (
        "active",
        "currency",
    )
    prepopulated_fields = {"slug": ("name",)}
    inlines = (TagRegexInline,)
    list_select_related = ("parser_config",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("users")

    def people(self, instance):
        return ", ".join(u.username for u in instance.users.all())


class AssetAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "slug",
        "people",
        "category",
        "active",
    )
    list_filter = ("category",)
    prepopulated_fields = {"slug": ("name",)}

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("users")

    def people(self, instance):
        return ", ".join(u.username for u in instance.users.all())

    @admin.display(boolean=True)
    def active(self, obj):
        return obj.active


class BookAdmin(admin.ModelAdmin):
    prepopulated_fields = {"slug": ("name",)}
    inlines = (BookTagRegexInline,)


class TagListFilter(admin.SimpleListFilter):
    """List filter based on the values from a model's ArrayField."""

    title = "Tags"
    parameter_name = "tag"

    def lookups(self, request, model_admin):
        tags = Entry.objects.values_list("tags", flat=True)
        return sorted({(tag, tag) for item in tags for tag in item if tag})

    def queryset(self, request, queryset):
        lookup_value = self.value()
        if lookup_value:
            queryset = queryset.filter(tags__contains=[lookup_value])
        return queryset


class AccountListFilter(admin.RelatedFieldListFilter):
    def field_choices(self, field, request, model_admin):
        return [
            (account.pk, str(account))
            for account in Account.objects.prefetch_related("users")
        ]


class EntryAdmin(AccountChoicesMixin, admin.ModelAdmin):
    account_choice_fields = ("account",)
    search_fields = ("what", "when")
    list_filter = (
        "who",
        ("account", AccountListFilter),
        "when",
        TagListFilter,
    )
    list_display = (
        "__str__",
        "asset",
    )
    list_select_related = ("account", "asset")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("account__users")


class EntryHistoryAdmin(admin.ModelAdmin):
    pass


class ParserConfigAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "date_format",
        "separators",
        "when",
        "what",
        "amount",
        "amount_transform",
        "notes",
        "ignore_rows",
        "country",
    )

    def separators(self, instance):
        return f"100{instance.thousands_sep}000{instance.decimal_point}00"


class TagRegexAdmin(AccountChoicesMixin, admin.ModelAdmin):
    account_choice_fields = ("account", "transfer")
    list_display = ("regex", "tag", "book", "account")
    list_select_related = ("book", "account")
    list_filter = ("book", ("account", AccountListFilter), "asset", "tag")
    search_fields = ("regex",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("account__users")


admin.site.register(Account, AccountAdmin)
admin.site.register(Asset, AssetAdmin)
admin.site.register(Book, BookAdmin)
admin.site.register(Entry, EntryAdmin)
admin.site.register(EntryHistory, EntryHistoryAdmin)
admin.site.register(ParserConfig, ParserConfigAdmin)
admin.site.register(TagRegex, TagRegexAdmin)
