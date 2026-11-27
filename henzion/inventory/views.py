from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Q
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from django.urls import reverse, reverse_lazy
from django.views.generic import CreateView, DeleteView, ListView, UpdateView

from core.models import log
from core.permissions import FormPageMixin, OwnerRequiredMixin, owner_required

from .forms import AdjustStockForm, CategoryForm, CountryForm, MarkDamagedForm, ProductForm, ReceiveStockForm
from core.qty import line_money

from .models import Category, Country, Product, StockMovement, clean_qty
from .services import (
    StockError, mark_damaged, open_carton, set_clearance_price, set_stock, stock_valuation, write_off,
)


class ProductListView(LoginRequiredMixin, ListView):
    template_name = "inventory/product_list.html"
    context_object_name = "products"
    paginate_by = 30

    def get_queryset(self):
        qs = Product.objects.with_stock().select_related("category", "origin")
        q = self.request.GET.get("q", "").strip()
        if q:  # typing a category (or country) name lists everything in it
            qs = qs.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(category__name__icontains=q)
                           | Q(origin__name__icontains=q))
        category = self.request.GET.get("category", "")
        if category == "none":
            qs = qs.filter(category__isnull=True)
        elif category.isdigit():
            qs = qs.filter(category_id=int(category))
        origin = self.request.GET.get("origin", "")
        if origin == "local":
            qs = qs.filter(origin__is_local=True)
        elif origin == "foreign":
            qs = qs.filter(origin__is_local=False)
        elif origin == "none":
            qs = qs.filter(origin__isnull=True)
        elif origin.isdigit():
            qs = qs.filter(origin_id=int(origin))
        condition = self.request.GET.get("condition", "")
        if condition in (Product.GOOD, Product.DAMAGED, Product.EXPIRED):
            qs = qs.filter(condition=condition)
        if self.request.GET.get("low"):
            from django.db.models import F

            qs = qs.filter(stock_qty__lte=F("reorder_level"), condition=Product.GOOD)
        if self.request.GET.get("show") != "all":
            qs = qs.filter(is_active=True)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["q"] = self.request.GET.get("q", "")
        ctx["categories"] = Category.objects.all()
        ctx["category"] = self.request.GET.get("category", "")
        Country.ensure_defaults()
        ctx["countries"] = Country.objects.all()
        ctx["origin"] = self.request.GET.get("origin", "")
        ctx["condition"] = self.request.GET.get("condition", "")
        ctx["low"] = self.request.GET.get("low", "")
        ctx["show"] = self.request.GET.get("show", "")
        if self.request.user.is_owner:
            ctx["valuation"] = stock_valuation()["totals"]
        return ctx


class ProductCreateView(OwnerRequiredMixin, FormPageMixin, CreateView):
    model = Product
    form_class = ProductForm
    page_title = "New product"
    cancel_url = reverse_lazy("product_list")

    @transaction.atomic
    def form_valid(self, form):
        response = super().form_valid(form)
        qty = form.cleaned_data.get("initial_stock")
        if qty:
            StockMovement.objects.create(
                product=self.object, kind=StockMovement.OPENING, quantity=qty,
                note="Opening stock", created_by=self.request.user,
            )
        log(self.request.user, "product created", self.object)
        messages.success(self.request, f"{self.object.name} added.")
        return response

    def get_success_url(self):
        return reverse("product_list")


class ProductUpdateView(OwnerRequiredMixin, FormPageMixin, UpdateView):
    model = Product
    form_class = ProductForm
    cancel_url = reverse_lazy("product_list")

    def get_page_title(self):
        return f"Edit {self.object.name}"

    @transaction.atomic
    def form_valid(self, form):
        response = super().form_valid(form)
        log(self.request.user, "product updated", self.object, str(form.changed_data))
        new_stock = form.cleaned_data.get("stock_on_hand")
        # Only when the boss actually typed a different number (so a sale made meanwhile is never overwritten).
        if new_stock is not None and "stock_on_hand" in form.changed_data:
            delta = set_stock(self.request.user, self.object.pk, new_stock)
            if delta:
                messages.info(self.request, f"Stock set to {new_stock:g} ({delta:+g}). It is in the stock history.")
        messages.success(self.request, "Product updated.")
        return response

    def get_success_url(self):
        return reverse("product_list")


class ProductDeleteView(OwnerRequiredMixin, DeleteView):
    model = Product
    template_name = "confirm_delete.html"
    success_url = reverse_lazy("product_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["warning"] = "Its stock history is deleted too. Products that were already sold can only be hidden: untick 'Is active' when editing instead."
        ctx["cancel_url"] = reverse("product_list")
        return ctx

    def form_valid(self, form):
        from django.db.models import ProtectedError

        name = str(self.object)
        try:
            response = super().form_valid(form)
        except ProtectedError:
            messages.error(self.request, "This product appears on past sales, so it can't be deleted. Mark it inactive instead.")
            return redirect("product_list")
        log(self.request.user, "product deleted", name)
        messages.success(self.request, "Product deleted.")
        return response


@owner_required
def stock_value(request):
    """The boss's view of what the goods in the shop are worth (cost prices stay hidden from cashiers)."""
    data = stock_valuation()
    q = request.GET.get("q", "").strip().lower()
    rows = data["rows"]
    category = request.GET.get("category", "")
    if q:  # a category name lists everything in that category
        rows = [
            r for r in rows
            if q in r["product"].name.lower() or q in r["product"].sku.lower()
            or (r["product"].category and q in r["product"].category.name.lower())
        ]
    if category == "none":
        rows = [r for r in rows if r["product"].category_id is None]
    elif category.isdigit():
        rows = [r for r in rows if r["product"].category_id == int(category)]
    selection = None
    if q or category:
        selection = {k: sum(r[k] for r in rows) for k in ("qty", "cost_value", "retail_value")}
        selection["products"] = len(rows)
    return render(request, "inventory/stock_value.html", {
        "rows": rows, "totals": data["totals"], "categories": data["categories"], "q": request.GET.get("q", ""),
        "category_list": Category.objects.all(), "category": category, "selection": selection,
        "origins": data["origins"], "clearance": data["clearance"],
    })


class CategoryListView(OwnerRequiredMixin, ListView):
    model = Category
    template_name = "inventory/category_list.html"
    context_object_name = "categories"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["form"] = kwargs.get("form") or CategoryForm()
        return ctx

    def post(self, request, *args, **kwargs):
        if "delete" in request.POST:
            Category.objects.filter(pk=request.POST["delete"]).delete()
            messages.success(request, "Category deleted.")
            return redirect("category_list")
        form = CategoryForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Category added.")
            return redirect("category_list")
        self.object_list = self.get_queryset()
        return self.render_to_response(self.get_context_data(form=form))


class MovementListView(LoginRequiredMixin, ListView):
    template_name = "inventory/movement_list.html"
    context_object_name = "movements"
    paginate_by = 40

    def get_queryset(self):
        qs = StockMovement.objects.select_related("product", "created_by")
        if self.request.GET.get("product"):
            qs = qs.filter(product_id=self.request.GET["product"])
        if self.request.GET.get("kind"):
            qs = qs.filter(kind=self.request.GET["kind"])
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["kinds"] = StockMovement.KIND_CHOICES
        ctx["product_id"] = self.request.GET.get("product", "")
        ctx["kind"] = self.request.GET.get("kind", "")
        return ctx


@owner_required
def receive_stock(request):
    form = ReceiveStockForm(request.POST or None, initial={"product": request.GET.get("product")})
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        with transaction.atomic():
            StockMovement.objects.create(
                product=d["product"], kind=StockMovement.RECEIPT, quantity=d["quantity"],
                supplier=d["supplier"], reference=d["reference"], created_by=request.user,
            )
            if d["cost_price"] is not None:
                d["product"].cost_price = d["cost_price"]
                d["product"].save(update_fields=["cost_price"])
        log(request.user, "stock received", d["product"], f"+{d['quantity']}")
        messages.success(request, f"Received {d['quantity']} × {d['product'].name}.")
        return redirect("product_list")
    return render(request, "form.html", {
        "form": form, "page_title": "Receive stock", "submit_label": "Add to stock",
        "cancel_url": reverse("product_list"),
    })


@owner_required
def adjust_stock(request):
    form = AdjustStockForm(request.POST or None, initial={"product": request.GET.get("product")})
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        StockMovement.objects.create(
            product=d["product"], kind=StockMovement.ADJUSTMENT, quantity=d["quantity"],
            note=d["note"], created_by=request.user,
        )
        log(request.user, "stock adjusted", d["product"], f"{d['quantity']:+}: {d['note']}")
        messages.success(request, "Stock adjusted.")
        return redirect("product_list")
    return render(request, "form.html", {
        "form": form, "page_title": "Adjust stock", "submit_label": "Save adjustment",
        "cancel_url": reverse("product_list"),
    })


@login_required
@require_POST
def open_carton_view(request):
    """Cashier or boss moves cartons onto the shelf. JSON from the till, or a plain form from the product list."""
    import json

    wants_json = request.content_type == "application/json"
    try:
        data = json.loads(request.body or b"{}") if wants_json else request.POST
        result = open_carton(request.user, int(data.get("product_id")), int(data.get("count") or 1))
    except StockError as exc:
        if wants_json:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect("product_list")
    except (ValueError, TypeError):
        if wants_json:
            return JsonResponse({"ok": False, "error": "Bad request."}, status=400)
        return redirect("product_list")
    if wants_json:
        return JsonResponse({"ok": True, **result})
    messages.success(request, f"Moved {result['pieces']} pieces to the shelf.")
    return redirect("product_list")


# --------------------------------------------------------------------------- countries (local / foreign)

@owner_required
def origin_list(request):
    Country.ensure_defaults()
    form = CountryForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            form = CountryForm(request.POST)
            if form.is_valid():
                country = form.save()
                log(request.user, "country added", country)
                messages.success(request, f"{country.name} added.")
                return redirect("origin_list")
        elif action == "toggle":
            c = Country.objects.filter(pk=request.POST.get("pk")).first()
            if c:
                c.is_local = not c.is_local
                c.save(update_fields=["is_local"])
                messages.success(request, f"{c.name} is now {'local' if c.is_local else 'foreign'}.")
            return redirect("origin_list")
        elif action == "delete":
            c = Country.objects.filter(pk=request.POST.get("pk")).first()
            if c:
                n = c.products.count()
                name = c.name
                c.delete()  # products keep working; their origin just becomes 'not set'
                messages.success(request, f"{name} removed." + (f" {n} product(s) now have no origin." if n else ""))
            return redirect("origin_list")
    countries = list(Country.objects.all())
    for c in countries:
        c.product_count = c.products.count()
    return render(request, "inventory/origin_list.html", {"countries": countries, "form": form})


# --------------------------------------------------------------------------- damaged / expired goods

@owner_required
def damaged_list(request):
    form = MarkDamagedForm(request.POST or None, prefix="m") if request.method == "POST" and request.POST.get("action") == "mark" else MarkDamagedForm(prefix="m")
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "mark":
                if form.is_valid():
                    d = form.cleaned_data
                    item = mark_damaged(request.user, d["product"].pk, d["quantity"], d["condition"],
                                        d["clearance_price"], d.get("expiry_date"), d.get("note", ""))
                    messages.success(request, f"{d['quantity']:g} of {d['product'].name} moved to “{item.name}” at {item.selling_price} FCFA. The cashier can now sell it.")
                    return redirect("damaged_list")
            elif action == "price":
                item = set_clearance_price(request.user, int(request.POST["pk"]), int(request.POST["price"]))
                messages.success(request, f"{item.name} now sells at {item.selling_price} FCFA.")
                return redirect("damaged_list")
            elif action == "writeoff":
                qty = write_off(request.user, int(request.POST["pk"]), request.POST.get("quantity") or None, request.POST.get("note", ""))
                messages.success(request, f"{qty:g} written off (thrown away).")
                return redirect("damaged_list")
        except StockError as exc:
            messages.error(request, str(exc))
        except (ValueError, KeyError, TypeError):
            messages.error(request, "Please check the numbers you entered.")
    items = list(Product.objects.with_stock().exclude(condition=Product.GOOD).select_related("damaged_from", "category", "origin")
                 .order_by("-condition", "name"))
    live = [i for i in items if i.stock_qty > 0]
    gone = [i for i in items if i.stock_qty <= 0]
    totals = {"cost": 0, "price": 0, "units": 0}
    for i in live:
        q = clean_qty(i.stock_qty)
        i.margin = i.selling_price - i.cost_price
        i.cost_value, i.price_value = line_money(i.cost_price, q), line_money(i.selling_price, q)
        totals["cost"] += i.cost_value
        totals["price"] += i.price_value
        totals["units"] += q
    totals["loss"] = totals["cost"] - totals["price"]
    return render(request, "inventory/damaged_list.html", {"form": form, "live": live, "gone": gone, "totals": totals})
