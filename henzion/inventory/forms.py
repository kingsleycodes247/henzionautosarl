from decimal import Decimal

from django import forms

from core.forms import StyledForm, StyledModelForm

from .models import Category, Country, Product, StockMovement


class ProductForm(StyledModelForm):
    initial_stock = forms.IntegerField(
        required=False, min_value=0, label="Opening stock",
        help_text="Quantity currently on the shelf (only used when creating).",
    )

    stock_on_hand = forms.DecimalField(
        required=False, min_value=0, max_digits=10, decimal_places=1, label="Stock on hand",
        help_text="What is in stock right now. To remove or add stock, type the correct number here and save: "
                  "the change is recorded in the stock history.",
    )

    class Meta:
        model = Product
        fields = ["name", "sku", "category", "origin", "unit", "cost_price", "selling_price", "reorder_level",
                  "allow_half", "pieces_per_carton", "retail_version", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        Country.ensure_defaults()
        self.fields["origin"].queryset = Country.objects.all()
        self.fields["origin"].label_from_instance = lambda c: f"{c.name} ({'local' if c.is_local else 'foreign'})"
        self.fields["origin"].help_text = "Local or foreign: add or remove countries under Products > Countries."
        if self.instance.pk:
            del self.fields["initial_stock"]
            self.fields["stock_on_hand"].initial = self.instance.stock
        else:
            del self.fields["stock_on_hand"]
        self.order_fields(["name", "sku", "category", "origin", "unit", "cost_price", "selling_price", "stock_on_hand"])
        # the retail listing to choose from: any other product (usually named "... (RETAIL)")
        qs = Product.objects.filter(is_active=True)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        self.fields["retail_version"].queryset = qs

    def clean_stock_on_hand(self):
        qty = self.cleaned_data.get("stock_on_hand")
        if qty is None:
            return qty
        if (qty * 2) % 1 != 0:
            raise forms.ValidationError("Use a whole number or a half (for example 2 or 2.5).")
        return qty

    def clean(self):
        data = super().clean()
        qty = data.get("stock_on_hand")
        if qty is not None and qty % 1 != 0 and not data.get("allow_half"):
            self.add_error("stock_on_hand", "Only products ticked 'Can be sold by the half' can have a half in stock.")
        if data.get("retail_version") and not data.get("pieces_per_carton"):
            self.add_error("pieces_per_carton", "Enter how many pieces one carton holds to link a retail listing.")
        if data.get("pieces_per_carton") and not data.get("retail_version"):
            self.add_error("retail_version", "Choose the retail listing that opened cartons go into.")
        return data


class CategoryForm(StyledModelForm):
    class Meta:
        model = Category
        fields = ["name"]


class ReceiveStockForm(StyledForm):
    product = forms.ModelChoiceField(queryset=Product.objects.filter(is_active=True))
    quantity = forms.IntegerField(min_value=1)
    supplier = forms.CharField(required=False, max_length=120)
    reference = forms.CharField(required=False, max_length=60, label="Delivery note / reference")
    cost_price = forms.IntegerField(
        required=False, min_value=0, label="New cost price (FCFA)",
        help_text="Optional: update the product's cost price.",
    )


class AdjustStockForm(StyledForm):
    product = forms.ModelChoiceField(queryset=Product.objects.all())
    quantity = forms.DecimalField(
        max_digits=10, decimal_places=1,
        help_text="Use a negative number to remove stock (damage, loss, count correction). Half cartons: 0.5",
    )
    note = forms.CharField(max_length=200, label="Reason")

    def clean_quantity(self):
        qty = self.cleaned_data["quantity"]
        if qty == 0:
            raise forms.ValidationError("Enter a number other than 0.")
        if (qty * 2) % 1 != 0:
            raise forms.ValidationError("Use a whole number or a half (for example 2 or 2.5).")
        return qty

    def clean(self):
        data = super().clean()
        qty, product = data.get("quantity"), data.get("product")
        if qty is not None and product is not None and qty % 1 != 0 and not product.allow_half:
            self.add_error("quantity", f"{product.name} can't be counted in halves. Tick 'Can be sold by the half' on the product first.")
        return data


class CountryForm(StyledModelForm):
    class Meta:
        model = Country
        fields = ["name", "is_local"]


class MarkDamagedForm(StyledForm):
    product = forms.ModelChoiceField(
        queryset=Product.objects.none(), label="Product",
        help_text="Choose the normal product that has gone bad.",
    )
    condition = forms.ChoiceField(choices=[(Product.DAMAGED, "Damaged"), (Product.EXPIRED, "Expired")], label="What happened?")
    quantity = forms.DecimalField(min_value=Decimal('0.5'), max_digits=10, decimal_places=1)
    clearance_price = forms.IntegerField(
        min_value=0, label="Selling price for these goods (FCFA)",
        help_text="What the cashier will sell them for. It can be below the cost price (or 0 if you only want to record the loss).",
    )
    expiry_date = forms.DateField(required=False, label="Expiry date (optional)")
    note = forms.CharField(required=False, max_length=150, label="Note (optional)")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = Product.objects.filter(is_active=True, condition=Product.GOOD)
