from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import DecimalField, Sum, Value
from django.db.models.functions import Coalesce


class Category(models.Model):
    name = models.CharField(max_length=80, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class Country(models.Model):
    """Where goods come from. 'Local' countries (e.g. Cameroon) are grouped apart from foreign ones."""

    name = models.CharField(max_length=60, unique=True)
    is_local = models.BooleanField("Local (home country)", default=False)

    class Meta:
        ordering = ["-is_local", "name"]
        verbose_name_plural = "countries"

    def __str__(self):
        return f"{self.name} ({'local' if self.is_local else 'foreign'})"

    @classmethod
    def ensure_defaults(cls):
        """First use: Cameroon is local; Nigeria and China are foreign. The boss can add or remove any."""
        if not cls.objects.exists():
            cls.objects.create(name="Cameroon", is_local=True)
            cls.objects.create(name="Nigeria", is_local=False)
            cls.objects.create(name="China", is_local=False)


def clean_qty(value):
    """4.0 -> 4, 4.5 -> Decimal('4.5'): whole numbers stay whole everywhere they are shown."""
    value = Decimal(value or 0)
    return int(value) if value == value.to_integral_value() else value.quantize(Decimal("0.1"))


class ProductQuerySet(models.QuerySet):
    def with_stock(self):
        """Adds `stock_qty` = sum of every stock movement (the ledger)."""
        return self.annotate(
            stock_qty=Coalesce(Sum("movements__quantity"), Value(Decimal("0")), output_field=DecimalField(max_digits=12, decimal_places=1))
        )


class Product(models.Model):
    name = models.CharField(max_length=160)
    sku = models.CharField("Code / SKU", max_length=40, unique=True)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL, related_name="products")
    unit = models.CharField(max_length=20, default="pcs")
    cost_price = models.BigIntegerField("Cost price (FCFA)", default=0)
    selling_price = models.BigIntegerField("Selling price (FCFA)")
    reorder_level = models.PositiveIntegerField("Low-stock alert at", default=5)
    allow_half = models.BooleanField(
        "Can be sold by the half", default=False,
        help_text="Tick for cartons that are sometimes sold as half a carton (stock then shows e.g. 4.5).",
    )
    pieces_per_carton = models.PositiveIntegerField(
        "Pieces in a carton", null=True, blank=True,
        help_text="Only for a carton product that has a retail listing: how many retail pieces one carton holds.",
    )
    retail_version = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="carton_versions",
        verbose_name="Retail listing of this carton",
        help_text="The '(RETAIL)' product that opened cartons are moved into.",
    )
    origin = models.ForeignKey(
        Country, null=True, blank=True, on_delete=models.SET_NULL, related_name="products",
        verbose_name="Country of origin",
    )
    GOOD, DAMAGED, EXPIRED = "good", "damaged", "expired"
    CONDITION_CHOICES = [(GOOD, "Good"), (DAMAGED, "Damaged"), (EXPIRED, "Expired")]
    condition = models.CharField(max_length=8, choices=CONDITION_CHOICES, default=GOOD, db_index=True)
    damaged_from = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="clearance_items",
        help_text="For damaged/expired stock: the normal product it came from.",
    )
    expiry_date = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.sku})"

    @property
    def stock(self):
        value = getattr(self, "stock_qty", None)
        if value is None:
            value = self.movements.aggregate(s=Sum("quantity"))["s"] or 0
        return clean_qty(value)

    @property
    def is_clearance(self):
        return self.condition != self.GOOD

    @property
    def can_open_carton(self):
        return bool(self.retail_version_id and self.pieces_per_carton)

    @property
    def is_low(self):
        return self.stock <= self.reorder_level


class StockMovement(models.Model):
    """Append-only stock ledger: quantity on hand is the sum of these rows."""

    RECEIPT = "receipt"
    SALE = "sale"
    RETURN = "return"
    ADJUSTMENT = "adjustment"
    OPENING = "opening"
    TRANSFER = "transfer"
    WRITEOFF = "writeoff"
    KIND_CHOICES = [
        (WRITEOFF, "Written off (thrown away)"),
        (TRANSFER, "Carton opened (moved to shelf)"),
        (OPENING, "Opening stock"),
        (RECEIPT, "Stock received"),
        (SALE, "Sale"),
        (RETURN, "Sale cancelled / return"),
        (ADJUSTMENT, "Adjustment"),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="movements")
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    quantity = models.DecimalField(max_digits=10, decimal_places=1, help_text="Positive = stock in, negative = stock out.")
    reference = models.CharField(max_length=60, blank=True)
    supplier = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.product} {self.quantity:+} ({self.kind})"
