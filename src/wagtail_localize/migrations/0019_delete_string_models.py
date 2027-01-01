from django.db import migrations
from django.db.models import Exists, OuterRef


def check_everything_was_converted(apps, schema_editor):
    """
    Stops before deleting anything if a text wasn't moved to the new models.
    """
    StringSegment = apps.get_model("wagtail_localize", "StringSegment")
    TranslationUnit = apps.get_model("wagtail_localize", "TranslationUnit")

    units = TranslationUnit.objects.filter(
        source_id=OuterRef("source_id"), context_id=OuterRef("context_id")
    )
    not_converted = (
        StringSegment.objects.filter(~Exists(units))
        .order_by("source_id", "context__path")
        .values_list("source_id", "source__object_repr", "context__path")
        .distinct()
    )
    if not_converted:
        texts = "\n".join(
            f"  - {path} of '{object_repr}' (translation source {source_id})"
            for source_id, object_repr, path in not_converted
        )
        raise RuntimeError(
            "The translations of these texts couldn't be converted, so the old tables "
            f"were not deleted:\n{texts}\n"
            "Sync the translations of these pages or snippets, check these texts, and "
            "run this migration again."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("wagtail_localize", "0018_convert_translations"),
    ]

    operations = [
        migrations.RunPython(check_everything_was_converted, migrations.RunPython.noop),
        migrations.DeleteModel(name="StringTranslation"),
        migrations.DeleteModel(name="StringSegment"),
        migrations.DeleteModel(name="TemplateSegment"),
        migrations.DeleteModel(name="String"),
        migrations.DeleteModel(name="Template"),
    ]
