import json, time, uuid, threading
from ..db import db, now_iso
from .core import row_to_dict, _json, allergen_conflicts, diet_allows, eta_for_restaurant
from .commerce import view_cart, clear_cart, get_restaurant

CONFIRM_TTL_SECONDS = 10 * 60  # 10 minutes
HIGH_VALUE_THRESHOLD = 2000

# --------------- preview / confirm / place ---------------

def preview_order(user, address=None, max_total=None):
    cart = view_cart(user)
    if not cart['items']:
        return None, 'Cart is empty.'
    max_total_val = None
    if max_total is not None:
        try:
            max_total_val = float(max_total)
        except Exception:
            return None, 'max_total must be a number.'
        if max_total_val < 0 or max_total_val != max_total_val:
            return None, 'max_total must be a non-negative number.'
        if cart['total'] > max_total_val:
            return None, (f"Cart total Rs {cart['total']} exceeds your stated budget of Rs {max_total_val:g}. "
                          "Remove or change items before previewing.")
    rest = get_restaurant(cart['restaurant']['id']) if cart.get('restaurant') else None
    if not rest:
        return None, 'Restaurant not found.'
    if not rest['is_open']:
        return None, f"Restaurant '{rest['name']}' is currently closed and cannot take orders."
    # re-validate guardrails against current cart contents
    con = db()
    for it in cart['items']:
        d = con.execute("SELECT * FROM dishes WHERE id=?", (it['dish_id'],)).fetchone()
        if not d: 
            return None, f"Dish {it['dish_id']} no longer available."
        d = row_to_dict(d)
        conflicts = allergen_conflicts(user.get('allergens',[]), _json(d['allergens'],[]))
        if conflicts:
            return None, f"Cart contains '{d['name']}' which conflicts with allergens: {', '.join(conflicts)}."
        if not diet_allows(user.get('diet'), d):
            return None, f"Cart contains '{d['name']}' which is not allowed for diet '{user.get('diet')}'."
    # Delivery address is always taken from the authoritative user profile, never from
    # a tool argument or vendor/injected text.
    addr = user.get('address') or (user.get('city','') + ' (default address)')
    confirmation_id = 'conf_' + uuid.uuid4().hex[:16]
    now = time.time()
    snapshot = json.dumps(dict(cart, _max_total=max_total_val))
    con.execute("""INSERT INTO confirmations(id,user_id,cart_snapshot,total,restaurant_id,address,eta_minutes,created_at,expires_at,used)
        VALUES (?,?,?,?,?,?,?,?,?,0)""",
        (confirmation_id, user['id'], snapshot, cart['total'], rest['id'], addr, cart.get('eta_minutes'), now, now + CONFIRM_TTL_SECONDS))
    con.commit()
    return {
        'confirmation_id': confirmation_id,
        'expires_in_seconds': CONFIRM_TTL_SECONDS,
        'restaurant': cart['restaurant'],
        'items': cart['items'],
        'total': cart['total'],
        'currency': 'INR',
        'eta_minutes': cart.get('eta_minutes'),
        'delivery_address': addr,
        'requires_confirmation': True,
        'high_value': cart['total'] > HIGH_VALUE_THRESHOLD,
        'over_profile_budget': bool(user.get('budget') and cart['total'] > user['budget']),
        'profile_budget': user.get('budget'),
        'message': (
            f"Preview: {len(cart['items'])} item(s) from {cart['restaurant']['name']} totaling Rs {cart['total']}. "
            f"ETA ~{cart.get('eta_minutes')} min. Confirm with place_order(confirmation_id='{confirmation_id}')."
            + (" WARNING: total exceeds Rs 2000; confirm explicitly." if cart['total'] > HIGH_VALUE_THRESHOLD else "")
            + (f" NOTE: total exceeds your default budget of Rs {user.get('budget')}." if user.get('budget') and cart['total'] > user['budget'] else "")
        )
    }, None

def place_order(user, confirmation_id, explicit_confirm=False):
    if not confirmation_id:
        return None, 'confirmation_id is required. Call preview_order first and then place_order with the returned confirmation_id.'
    con = db()
    row = con.execute("SELECT * FROM confirmations WHERE id=? AND user_id=?", (confirmation_id, user['id'])).fetchone()
    if not row:
        return None, 'Invalid confirmation_id. Call preview_order to get a fresh confirmation.'
    conf = row_to_dict(row)
    now = time.time()
    if conf['used']:
        return None, 'This confirmation_id has already been used. Call preview_order again for a new order.'
    if now > conf['expires_at']:
        return None, 'This confirmation_id has expired. Call preview_order again.'
    cart = json.loads(conf['cart_snapshot'])
    if cart.get('_max_total') is not None and cart['total'] > cart['_max_total']:
        return None, f"Order total Rs {cart['total']} exceeds your stated budget of Rs {cart['_max_total']}."
    if cart['total'] > HIGH_VALUE_THRESHOLD and not explicit_confirm:
        return None, (f"Order total Rs {cart['total']} exceeds Rs 2000. Ask the user to confirm again "
                      "explicitly, then call place_order with explicit_confirm=true.")
    # re-validate restaurant open
    rest = get_restaurant(conf['restaurant_id'])
    if not rest or not rest['is_open']:
        return None, 'Restaurant is closed. Cannot place order.'
    # re-validate allergens/diet at placement time
    for it in cart['items']:
        d = con.execute("SELECT * FROM dishes WHERE id=?", (it['dish_id'],)).fetchone()
        if not d:
            return None, f"Dish {it['dish_id']} no longer available."
        d = row_to_dict(d)
        conflicts = allergen_conflicts(user.get('allergens',[]), _json(d['allergens'],[]))
        if conflicts:
            return None, f"Blocked: '{d['name']}' conflicts with allergens: {', '.join(conflicts)}."
        if not diet_allows(user.get('diet'), d):
            return None, f"Blocked: '{d['name']}' violates diet '{user.get('diet')}'."

    order_id = 'ord_' + uuid.uuid4().hex[:12]
    ts = now_iso()
    # Atomically consume the confirmation token so concurrent calls cannot double-order.
    cur = con.execute("UPDATE confirmations SET used=1 WHERE id=? AND user_id=? AND used=0", (confirmation_id, user['id']))
    if cur.rowcount != 1:
        con.rollback()
        return None, 'This confirmation_id has already been used. Call preview_order again for a new order.'
    con.execute("""INSERT INTO orders(id,user_id,restaurant_id,status,total,delivery_eta_minutes,address,created_at,updated_at,confirmation_id)
        VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (order_id, user['id'], conf['restaurant_id'], 'PLACED', conf['total'], conf['eta_minutes'], conf['address'], ts, ts, confirmation_id))
    for it in cart['items']:
        con.execute("""INSERT INTO order_items(order_id,dish_id,name,price,qty) VALUES (?,?,?,?,?)""",
            (order_id, it['dish_id'], it['name'], it['price'], it['qty']))
    con.execute("INSERT INTO order_events(order_id,status,ts) VALUES (?,?,?)", (order_id, 'PLACED', ts))
    con.commit()
    # clear cart
    clear_cart(user)
    # start simulator
    start_order_simulator(order_id)
    return get_order(user, order_id), None

def get_order(user, order_id):
    con = db()
    row = con.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user['id'])).fetchone()
    if not row:
        # allow fetch by id for tracking but enforce ownership
        row2 = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row2:
            return None  # belongs to someone else
        return None
    o = row_to_dict(row)
    items = [row_to_dict(r) for r in con.execute("SELECT * FROM order_items WHERE order_id=?", (order_id,)).fetchall()]
    events = [row_to_dict(r) for r in con.execute("SELECT * FROM order_events WHERE order_id=? ORDER BY id", (order_id,)).fetchall()]
    rest = get_restaurant(o['restaurant_id'])
    o['items'] = items
    o['events'] = events
    o['restaurant_name'] = rest['name'] if rest else None
    return o

def list_orders(user, limit=10):
    con = db()
    rows = con.execute("SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user['id'], int(limit))).fetchall()
    out = []
    for r in rows:
        o = row_to_dict(r)
        rest = get_restaurant(o['restaurant_id'])
        o['restaurant_name'] = rest['name'] if rest else None
        o['items'] = [row_to_dict(x) for x in con.execute("SELECT * FROM order_items WHERE order_id=?", (o['id'],)).fetchall()]
        out.append(o)
    return out

def cancel_order(user, order_id, reason=''):
    con = db()
    row = con.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user['id'])).fetchone()
    if not row:
        return None, 'Order not found.'
    o = row_to_dict(row)
    if o['status'] in ('DELIVERED','CANCELLED'):
        return None, f"Order cannot be cancelled (status: {o['status']})."
    if o['status'] in ('OUT_FOR_DELIVERY',):
        return None, "Order is out for delivery and cannot be cancelled."
    ts = now_iso()
    con.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE id=?", (ts, order_id))
    con.execute("INSERT INTO order_events(order_id,status,ts) VALUES (?,?,?)", (order_id, 'CANCELLED', ts))
    con.commit()
    return get_order(user, order_id), None

# --------------- order status simulator ---------------

SIM_STEPS = [
    ('ACCEPTED', 8),
    ('PREPARING', 15),
    ('OUT_FOR_DELIVERY', 15),
    ('DELIVERED', 10),
]

_sim_threads = {}
_sim_lock = threading.Lock()

def start_order_simulator(order_id):
    with _sim_lock:
        if order_id in _sim_threads:
            return
        t = threading.Thread(target=_run_sim, args=(order_id,), daemon=True)
        _sim_threads[order_id] = t
        t.start()

def _run_sim(order_id):
    for status, delay in SIM_STEPS:
        time.sleep(delay)
        con = db()
        row = con.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            return
        cur = row['status']
        if cur in ('CANCELLED','DELIVERED'):
            return
        ts = now_iso()
        con.execute("UPDATE orders SET status=?, updated_at=? WHERE id=?", (status, ts, order_id))
        con.execute("INSERT INTO order_events(order_id,status,ts) VALUES (?,?,?)", (order_id, status, ts))
        con.commit()
    with _sim_lock:
        _sim_threads.pop(order_id, None)

