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


class TagRegexInline(admin.StackedInline):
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


class EntryAdmin(admin.ModelAdmin):
    search_fields = ("what", "when")
    list_filter = ("who", "account", "when", TagListFilter)
    list_display = (
        "__str__",
        "asset",
    )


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


class TagRegexAdmin(admin.ModelAdmin):
    list_display = ("regex", "tag", "book", "account")
    list_select_related = ("book", "account")
    list_filter = ("book", "account", "asset", "tag")
    search_fields = ("regex",)


admin.site.register(Account, AccountAdmin)
admin.site.register(Asset, AssetAdmin)
admin.site.register(Book, BookAdmin)
admin.site.register(Entry, EntryAdmin)
admin.site.register(EntryHistory, EntryHistoryAdmin)
admin.site.register(ParserConfig, ParserConfigAdmin)
admin.site.register(TagRegex, TagRegexAdmin)
