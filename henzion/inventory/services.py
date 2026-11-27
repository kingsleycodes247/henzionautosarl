from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from core.models import log
from core.qty import fmt_qty, line_money, num_qty

from .models import Product, StockMovement, clean_qty


def stock_valuation():
    """What the goods on the shelf are worth.

    cost    = quantity x cost price      (what the boss paid / has tied up in stock)
    retail  = quantity x selling price   (what it brings in if it all sells at list price)
    profit  = retail - cost              (potential gross profit)
    """
    rows = []
    categories = {}
    origins = {}
    clearance = {"units": 0, "cost": 0, "retail": 0, "products": 0}  # damaged / expired goods, kept apart
    totals = {"units": 0, "cost": 0, "retail": 0, "profit": 0, "products": 0, "missing_cost": 0}

    for p in Product.objects.with_stock().select_related("category", "origin").filter(is_active=True):
        if p.is_clearance:
            q = clean_qty(max(p.stock_qty, 0))
            if q > 0:
                clearance["units"] += q
                clearance["cost"] += line_money(p.cost_price, q)
                clearance["retail"] += line_money(p.selling_price, q)
                clearance["products"] += 1
            continue
        qty = clean_qty(max(p.stock_qty, 0))  # never count negative stock as value
        cost_value = line_money(p.cost_price, qty)
        retail_value = line_money(p.selling_price, qty)
        rows.append({
            "product": p, "qty": qty,
            "cost_value": cost_value, "retail_value": retail_value, "profit": retail_value - cost_value,
        })

        name = p.category.name if p.category else "No category"
        cat = categories.setdefault(name, {"name": name, "units": 0, "cost": 0, "retail": 0})
        cat["units"] += qty
        cat["cost"] += cost_value
        cat["retail"] += retail_value

        oname = p.origin.name if p.origin else "Not set"
        org = origins.setdefault(oname, {
            "name": oname, "local": bool(p.origin and p.origin.is_local), "units": 0, "cost": 0, "retail": 0})
        org["units"] += qty
        org["cost"] += cost_value
        org["retail"] += retail_value

        totals["units"] += qty
        totals["cost"] += cost_value
        totals["retail"] += retail_value
        if qty > 0:
            totals["products"] += 1
            if p.cost_price == 0:
                totals["missing_cost"] += 1  # stock with no cost price makes the cost value too low

    totals["profit"] = totals["retail"] - totals["cost"]
    rows.sort(key=lambda r: -r["cost_value"])
    return {
        "rows": rows,
        "totals": totals,
        "categories": sorted(categories.values(), key=lambda c: -c["cost"]),
        "origins": sorted(origins.values(), key=lambda o: (not o["local"], -o["cost"])),
        "clearance": clearance,
    }


class StockError(Exception):
    pass


@transaction.atomic
def open_carton(user, carton_id, count=1):
    """Moves whole cartons from the store onto the shelf: the carton product goes down by `count`,
    its retail listing goes up by count x pieces-per-carton. Both rows are in the stock history."""
    carton = Product.objects.filter(pk=carton_id, is_active=True).first()
    if carton is None or not carton.can_open_carton:
        raise StockError("This product has no retail listing set up for opening cartons.")
    count = int(count)
    if count < 1:
        raise StockError("Open at least one carton.")
    locked = {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=[carton.pk, carton.retail_version_id]).order_by("pk")}
    carton, retail = locked[carton.pk], locked.get(carton.retail_version_id)
    if retail is None:
        raise StockError("The retail listing of this carton no longer exists.")
    in_store = StockMovement.objects.filter(product=carton).aggregate(s=Sum("quantity"))["s"] or 0
    if in_store < count:
        left = fmt_qty(in_store)
        raise StockError(f"Only {left} carton(s) of {carton.name} left in the store, so {count} can't be opened.")
    pieces = count * carton.pieces_per_carton
    note = f"Opened {count} carton(s) = {pieces} pieces moved to the shelf"
    StockMovement.objects.create(product=carton, kind=StockMovement.TRANSFER, quantity=-count, note=note, created_by=user)
    StockMovement.objects.create(product=retail, kind=StockMovement.TRANSFER, quantity=pieces, note=note, created_by=user)
    log(user, "carton opened", carton, f"{count} -> +{pieces} {retail.name}")
    return {
        "pieces": pieces,
        "carton_id": carton.pk, "carton_stock": num_qty(in_store - count),
        "retail_id": retail.pk, "retail_stock": num_qty(
            StockMovement.objects.filter(product=retail).aggregate(s=Sum("quantity"))["s"] or 0),
    }


CONDITION_LABELS = {Product.DAMAGED: "DAMAGED", Product.EXPIRED: "EXPIRED"}
CONDITION_SKU = {Product.DAMAGED: "DMG", Product.EXPIRED: "EXP"}


def _unique_sku(base):
    sku, n = base[:40], 1
    while Product.objects.filter(sku=sku).exists():
        n += 1
        tail = f"-{n}"
        sku = base[: 40 - len(tail)] + tail
    return sku


@transaction.atomic
def mark_damaged(user, product_id, quantity, condition, clearance_price, expiry_date=None, note=""):
    """Takes `quantity` out of normal stock and puts it on a separate 'damaged' / 'expired' product that the
    cashier can sell at any price the boss chooses (even below cost). Returns the clearance product."""
    if condition not in CONDITION_LABELS:
        raise StockError("Choose damaged or expired.")
    source = Product.objects.select_for_update().filter(pk=product_id, is_active=True).first()
    if source is None or source.is_clearance:
        raise StockError("Choose a normal product from the list.")
    qty = Decimal(str(quantity))
    if qty <= 0 or (qty * 2) % 1 != 0 or (qty % 1 != 0 and not source.allow_half):
        raise StockError("Enter a whole number" + (" or a half." if source.allow_half else "."))
    price = int(clearance_price)
    if price < 0:
        raise StockError("The price can't be negative.")
    in_stock = StockMovement.objects.filter(product=source).aggregate(s=Sum("quantity"))["s"] or 0
    if qty > in_stock:
        raise StockError(f"Only {fmt_qty(in_stock)} of {source.name} in stock.")

    label = CONDITION_LABELS[condition]
    target = Product.objects.select_for_update().filter(damaged_from=source, condition=condition).first()
    if target is None:
        target = Product.objects.create(
            name=f"{source.name} ({label})"[:160], sku=_unique_sku(f"{source.sku[:34]}-{CONDITION_SKU[condition]}"),
            category=source.category, unit=source.unit, origin=source.origin, allow_half=source.allow_half,
            cost_price=source.cost_price, selling_price=price, reorder_level=0,
            condition=condition, damaged_from=source, expiry_date=expiry_date, is_active=True,
        )
    else:
        target.cost_price, target.selling_price = source.cost_price, price
        if expiry_date:
            target.expiry_date = expiry_date
        target.is_active = True
        target.save()
    why = f"Marked {label.lower()}" + (f": {note}" if note else "")
    StockMovement.objects.create(product=source, kind=StockMovement.TRANSFER, quantity=-qty, note=why[:200], created_by=user)
    StockMovement.objects.create(product=target, kind=StockMovement.TRANSFER, quantity=qty, note=why[:200], created_by=user)
    log(user, f"goods marked {label.lower()}", source, f"{fmt_qty(qty)} -> {target.name} at {price} FCFA (cost {source.cost_price})")
    return target


@transaction.atomic
def set_clearance_price(user, product_id, price):
    item = Product.objects.select_for_update().filter(pk=product_id).exclude(condition=Product.GOOD).first()
    if item is None:
        raise StockError("This is not a damaged/expired item.")
    price = int(price)
    if price < 0:
        raise StockError("The price can't be negative.")
    old, item.selling_price = item.selling_price, price
    item.save(update_fields=["selling_price"])
    log(user, "clearance price changed", item, f"{old} -> {price}")
    return item


@transaction.atomic
def write_off(user, product_id, quantity=None, note=""):
    """Throws away damaged/expired stock (no sale): the quantity leaves the shelf and is recorded as a loss."""
    item = Product.objects.select_for_update().filter(pk=product_id).exclude(condition=Product.GOOD).first()
    if item is None:
        raise StockError("This is not a damaged/expired item.")
    in_stock = StockMovement.objects.filter(product=item).aggregate(s=Sum("quantity"))["s"] or 0
    qty = Decimal(str(quantity)) if quantity not in (None, "") else Decimal(in_stock)
    if qty <= 0 or qty > in_stock:
        raise StockError(f"Nothing to write off (stock: {fmt_qty(in_stock)}).")
    StockMovement.objects.create(
        product=item, kind=StockMovement.WRITEOFF, quantity=-qty, note=(note or "Thrown away")[:200], created_by=user)
    log(user, "goods written off", item, f"{fmt_qty(qty)} (cost {line_money(item.cost_price, qty)} FCFA)")
    return qty


@transaction.atomic
def set_stock(user, product_id, new_qty, reason="Stock corrected on the product page"):
    """Makes the stock on hand equal `new_qty` by recording the difference in the ledger (history is kept)."""
    product = Product.objects.select_for_update().get(pk=product_id)
    new_qty = Decimal(str(new_qty))
    if new_qty < 0 or (new_qty * 2) % 1 != 0 or (new_qty % 1 != 0 and not product.allow_half):
        raise StockError("Stock must be a whole number" + (" or a half." if product.allow_half else "."))
    current = StockMovement.objects.filter(product=product).aggregate(s=Sum("quantity"))["s"] or Decimal(0)
    delta = new_qty - current
    if delta == 0:
        return Decimal(0)
    StockMovement.objects.create(
        product=product, kind=StockMovement.ADJUSTMENT, quantity=delta,
        note=f"{reason}: {fmt_qty(current)} -> {fmt_qty(new_qty)}"[:200], created_by=user)
    log(user, "stock corrected", product, f"{fmt_qty(current)} -> {fmt_qty(new_qty)}")
    return delta
