"""Load brands from a JSON file (ADR 0089), e.g. when setting up an instance.

The file is a list of objects with the brand fields (``label``, ``name``, ``primary_color`` …)
and optionally ``logo``: a PNG/JPEG path relative to the file. An existing brand with the same
label is updated. Brands are instance data; such files never go into the repository.
"""

from __future__ import annotations

import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError

from jeeves.documents.models import Brand
from jeeves.orchestration import office
from jeeves.orchestration.service import OfferError


class Command(BaseCommand):
    help = "Create or update brands (Erscheinungsbilder) from a JSON file."

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--user", help="Username recorded as uploader (default: superuser).")

    def handle(self, *args, path, user=None, **options):
        users = get_user_model().objects
        person = (
            users.filter(username=user).first()
            if user
            else users.filter(is_superuser=True).order_by("pk").first()
        )
        if person is None:
            raise CommandError("No such user.")
        file = Path(path)
        try:
            entries = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CommandError(f"Cannot read {path}: {exc}") from None
        if not isinstance(entries, list):
            raise CommandError("The file must hold a list of brands.")
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("label"):
                raise CommandError("Every brand needs a label.")
            fields = {k: v for k, v in entry.items() if k in office.BRAND_FIELDS}
            brand = Brand.objects.filter(label=str(entry["label"]).lower()).first()
            logo = None
            if entry.get("logo"):
                logo_path = (file.parent / entry["logo"]).resolve()
                if not logo_path.is_file():
                    raise CommandError(f"Logo not found: {logo_path}")
                logo = File(logo_path.open("rb"), name=logo_path.name)
            try:
                saved = office.save_brand(brand=brand, fields=fields, by_user=person, logo=logo)
            except (OfferError, ValidationError) as exc:
                raise CommandError(f"{entry['label']}: {exc}") from None
            finally:
                if logo is not None:
                    logo.close()
            self.stdout.write(f"{'Updated' if brand else 'Created'} brand {saved.label}.")
