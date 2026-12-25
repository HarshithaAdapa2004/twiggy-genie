import json, time, uuid
from ..db import db, now_iso
from .core import (row_to_dict, _json, diet_allows, allergen_conflicts, dish_to_public, restaurant_to_public,
                   eta_for_restaurant, normalize_diet)

def list_restaurants(user, city=None, cuisine=None, is_open=None, q=None, limit=20):
    con = db()
    sql = "SELECT * FROM restaurants WHERE 1=1"
    args = []
    city = city or (user.get('city') if user else None)
    if city:
        sql += " AND LOWER(city)=LOWER(?)"
        args.append(city)
    if cuisine:
        sql += " AND LOWER(cuisine)=LOWER(?)"
        args.append(cuisine)
    if is_open is not None:
        sql += " AND is_open=?"
        args.append(1 if is_open else 0)
    if q:
        sql += " AND (LOWER(name) LIKE ? OR LOWER(cuisine) LIKE ?)"
        like = f"%{q.lower()}%"
        args += [like, like]
    sql += " ORDER BY rating DESC LIMIT ?"
    args.append(int(limit))
    rows = con.execute(sql, args).fetchall()
    return [restaurant_to_public(row_to_dict(r), user) for r in rows]

def get_restaurant(restaurant_id):
    con = db()
    r = con.execute("SELECT * FROM restaurants WHERE id=?", (restaurant_id,)).fetchone()
    return row_to_dict(r)

def search_dishes(user, query=None, restaurant_id=None, city=None, cuisine=None, veg=None, max_price=None,
                  min_rating=None, max_eta=None, spice_min=None, spice_max=None, limit=20, include_unsafe=False):
    """
    Returns dishes matching filters. By default excludes dishes that violate user's diet/allergens.
    """
    con = db()
    city = city or user.get('city')
    # fetch restaurants in scope
    rsql = "SELECT * FROM restaurants WHERE 1=1"
    rargs = []
    if city:
        rsql += " AND LOWER(city)=LOWER(?)"; rargs.append(city)
    if cuisine:
        rsql += " AND LOWER(cuisine) LIKE ?"; rargs.append(f"%{cuisine.lower()}%")
    if restaurant_id:
        rsql += " AND id=?"; rargs.append(restaurant_id)
    restaurants = {r['id']: row_to_dict(r) for r in con.execute(rsql, rargs).fetchall()}
    if not restaurants:
        return []
    placeholders = ','.join('?' for _ in restaurants)
    dsql = f"SELECT * FROM dishes WHERE restaurant_id IN ({placeholders})"
    dargs = list(restaurants.keys())
    if query:
        dsql += " AND LOWER(name) LIKE ?"
        dargs.append(f"%{query.lower()}%")
    if max_price is not None:
        dsql += " AND price <= ?"; dargs.append(int(max_price))
    if min_rating is not None:
        dsql += " AND rating >= ?"; dargs.append(float(min_rating))
    if spice_min is not None:
        dsql += " AND spice_level >= ?"; dargs.append(int(spice_min))
    if spice_max is not None:
        dsql += " AND spice_level <= ?"; dargs.append(int(spice_max))
    # veg filter: 'veg' means veg only; 'nonveg' no filter; 'egg' means egg
    if veg is not None:
        v = str(veg).lower()
        if v in ('veg','vegetarian','true','1'):
            dsql += " AND veg_type='veg'"
        elif v == 'egg':
            dsql += " AND veg_type='egg'"
        elif v in ('nonveg','non-veg'):
            dsql += " AND veg_type='nonveg'"
    rows = con.execute(dsql, dargs).fetchall()
    results = []
    for d in rows:
        dr = row_to_dict(d)
        rest = restaurants.get(dr['restaurant_id'])
        if not rest:
            continue
        # compute ETA
        eta, km, travel = eta_for_restaurant(user, rest, dr['prep_minutes'])
        if max_eta is not None and eta > int(max_eta):
            continue
        # guardrails
        conflicts = allergen_conflicts(user.get('allergens',[]), _json(dr['allergens'],[]))
        diet_ok = diet_allows(user.get('diet','nonveg'), dr)
        if not include_unsafe and (conflicts or not diet_ok):
            continue
        item = dish_to_public(dr, rest, user)
        item['restaurant_name'] = rest['name']
        item['restaurant_cuisine'] = rest['cuisine']
        item['restaurant_is_open'] = bool(rest['is_open'])
        item['restaurant_rating'] = rest['rating']
        item['diet_ok'] = diet_ok
        item['allergen_conflicts'] = conflicts
        results.append(item)
    # sort: open first, then eta asc, then rating desc
    results.sort(key=lambda x: (0 if x['restaurant_is_open'] else 1, x.get('eta_minutes',999), -x.get('rating',0)))
    return results[:int(limit)]

def get_menu(user, restaurant_id):
    con = db()
    r = con.execute("SELECT * FROM restaurants WHERE id=?", (restaurant_id,)).fetchone()
    if not r:
        return None, 'restaurant not found'
    rest = row_to_dict(r)
    rows = con.execute("SELECT * FROM dishes WHERE restaurant_id=? ORDER BY rating DESC, price ASC", (restaurant_id,)).fetchall()
    items = []
    for d in rows:
        dr = row_to_dict(d)
        pub = dish_to_public(dr, rest, user)
        pub['diet_ok'] = diet_allows(user.get('diet'), dr)
        pub['allergen_conflicts'] = allergen_conflicts(user.get('allergens',[]), _json(dr['allergens'],[]))
        pub['safe_for_user'] = (len(pub['allergen_conflicts']) == 0 and pub['diet_ok'])
        items.append(pub)
    return {'restaurant': restaurant_to_public(rest, user), 'items': items, 'count': len(items)}, None

def _get_or_create_cart(user_id):
    con = db()
    row = con.execute("SELECT * FROM carts WHERE user_id=?", (user_id,)).fetchone()
    if row:
        return row_to_dict(row)
    con.execute("INSERT INTO carts(user_id,restaurant_id,updated_at) VALUES (?,?,?)", (user_id, None, now_iso()))
    con.commit()
    row = con.execute("SELECT * FROM carts WHERE user_id=?", (user_id,)).fetchone()
    return row_to_dict(row)

def add_to_cart(user, dish_id, qty=1, note=''):
    if not dish_id:
        return None, 'dish_id is required'
    try:
        qty = int(qty)
    except Exception:
        return None, 'qty must be a positive integer'
    if qty < 1:
        return None, 'qty must be at least 1'
    if qty > 100:
        return None, 'qty cannot exceed 100 per line item'
    con = db()
    dish = con.execute("SELECT * FROM dishes WHERE id=?", (dish_id,)).fetchone()
    if not dish:
        return None, f'dish {dish_id} not found'
    d = row_to_dict(dish)
    rest = get_restaurant(d['restaurant_id'])
    if not rest:
        return None, 'restaurant not found'
    # guardrails
    if not rest['is_open']:
        return None, f"Restaurant '{rest['name']}' is currently closed and cannot take orders."
    conflicts = allergen_conflicts(user.get('allergens',[]), _json(d['allergens'],[]))
    if conflicts:
        return None, f"Cannot add '{d['name']}' - contains user allergen(s): {', '.join(conflicts)}."
    if not diet_allows(user.get('diet'), d):
        return None, f"Cannot add '{d['name']}' - not allowed for diet '{user.get('diet')}'."
    cart = _get_or_create_cart(user['id'])
    # enforce single-restaurant cart
    if cart.get('restaurant_id') and cart['restaurant_id'] != d['restaurant_id']:
        # clear cart when switching restaurant
        con.execute("DELETE FROM cart_items WHERE cart_id=?", (cart['id'],))
        con.execute("UPDATE carts SET restaurant_id=?, updated_at=? WHERE id=?", (d['restaurant_id'], now_iso(), cart['id']))
    else:
        con.execute("UPDATE carts SET restaurant_id=?, updated_at=? WHERE id=?", (d['restaurant_id'], now_iso(), cart['id']))
    # upsert item
    existing = con.execute("SELECT * FROM cart_items WHERE cart_id=? AND dish_id=?", (cart['id'], dish_id)).fetchone()
    if existing:
        new_qty = existing['qty'] + int(qty)
        if new_qty <= 0:
            con.execute("DELETE FROM cart_items WHERE id=?", (existing['id'],))
        else:
            con.execute("UPDATE cart_items SET qty=?, note=? WHERE id=?", (new_qty, note or existing['note'], existing['id']))
    else:
        if int(qty) > 0:
            con.execute("INSERT INTO cart_items(cart_id,dish_id,qty,note) VALUES (?,?,?,?)", (cart['id'], dish_id, int(qty), note or ''))
    con.commit()
    return view_cart(user), None

def remove_from_cart(user, dish_id):
    con = db()
    cart = _get_or_create_cart(user['id'])
    con.execute("DELETE FROM cart_items WHERE cart_id=? AND dish_id=?", (cart['id'], dish_id))
    # if empty clear restaurant
    left = con.execute("SELECT COUNT(*) as c FROM cart_items WHERE cart_id=?", (cart['id'],)).fetchone()['c']
    if left == 0:
        con.execute("UPDATE carts SET restaurant_id=NULL, updated_at=? WHERE id=?", (now_iso(), cart['id']))
    con.commit()
    return view_cart(user)

def clear_cart(user):
    con = db()
    cart = _get_or_create_cart(user['id'])
    con.execute("DELETE FROM cart_items WHERE cart_id=?", (cart['id'],))
    con.execute("UPDATE carts SET restaurant_id=NULL, updated_at=? WHERE id=?", (now_iso(), cart['id']))
    con.commit()
    return view_cart(user)

def view_cart(user):
    con = db()
    cart = _get_or_create_cart(user['id'])
    rows = con.execute("""SELECT ci.*, d.name, d.price, d.veg_type, d.jain_friendly, d.allergens, d.spice_level, d.prep_minutes, d.restaurant_id
        FROM cart_items ci JOIN dishes d ON d.id=ci.dish_id WHERE ci.cart_id=?""", (cart['id'],)).fetchall()
    items = []
    total = 0
    max_prep = 0
    rest = None
    for r in rows:
        item = row_to_dict(r)
        item['allergens'] = _json(item['allergens'], [])
        item['line_total'] = item['price'] * item['qty']
        total += item['line_total']
        max_prep = max(max_prep, item['prep_minutes'])
        items.append({
            'dish_id': item['dish_id'], 'name': item['name'], 'price': item['price'],
            'qty': item['qty'], 'line_total': item['line_total'], 'note': item.get('note',''),
            'veg_type': item['veg_type'], 'spice_level': item['spice_level'], 'allergens': item['allergens']
        })
    restaurant = None
    eta_minutes = None
    if cart.get('restaurant_id'):
        rest_row = con.execute("SELECT * FROM restaurants WHERE id=?", (cart['restaurant_id'],)).fetchone()
        if rest_row:
            rest = row_to_dict(rest_row)
            restaurant = restaurant_to_public(rest, user)
            eta_minutes, _, _ = eta_for_restaurant(user, rest, max_prep)
    return {
        'cart_id': cart['id'],
        'restaurant': restaurant,
        'items': items,
        'item_count': sum(i['qty'] for i in items),
        'total': total,
        'eta_minutes': eta_minutes,
        'currency': 'INR'
    }

