import json, time, uuid, math, os, re
from ..db import db, hash_password, verify_password, now_iso

def row_to_dict(row):
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}

def _json(val, default):
    try:
        return json.loads(val) if val else default
    except Exception:
        return default

# ---------------- auth ----------------

def create_user(email, password, name='', diet='nonveg', allergens=None, city='Bengaluru', budget=1000, address='', lat=None, lng=None):
    allergens = allergens or []
    con = db()
    cur = con.cursor()
    # default coords per city center approx
    city_coords = {
        'Bengaluru': (12.9716,77.5946), 'Mumbai': (19.0760,72.8777), 'Delhi': (28.6139,77.2090),
        'Hyderabad': (17.3850,78.4867), 'Chennai': (13.0827,80.2707), 'Pune': (18.5204,73.8567)
    }
    if lat is None or lng is None:
        lat,lng = city_coords.get(city, (12.9716,77.5946))
    try:
        cur.execute("""INSERT INTO users(email,password_hash,name,diet,allergens,city,budget,address,lat,lng,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (email.lower().strip(), hash_password(password), name, normalize_diet(diet), json.dumps(allergens), city, budget, address, lat, lng, now_iso()))
        con.commit()
    except Exception as e:
        if 'UNIQUE' in str(e).upper():
            raise ValueError('email already registered')
        raise
    user_id = cur.lastrowid
    token = issue_token(user_id)
    return {'user_id': user_id, 'token': token}

def authenticate(email, password):
    con = db()
    row = con.execute("SELECT * FROM users WHERE email=?", (email.lower().strip(),)).fetchone()
    if not row or not verify_password(password, row['password_hash']):
        raise ValueError('invalid credentials')
    token = issue_token(row['id'])
    return {'user_id': row['id'], 'token': token}

def issue_token(user_id):
    token = secrets_token()
    con = db()
    con.execute("INSERT INTO tokens(token,user_id,created_at) VALUES (?,?,?)", (token, user_id, now_iso()))
    con.commit()
    return token

def secrets_token():
    return uuid.uuid4().hex + uuid.uuid4().hex

def get_user_by_token(token):
    if not token:
        return None
    con = db()
    row = con.execute("""SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?""", (token,)).fetchone()
    if not row:
        return None
    u = row_to_dict(row)
    u['allergens'] = _json(u.get('allergens'), [])
    return u

def get_user(user_id):
    con = db()
    row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return None
    u = row_to_dict(row)
    u['allergens'] = _json(u.get('allergens'), [])
    return u

def update_profile(user_id, **fields):
    allowed = {'name','diet','allergens','city','budget','address','lat','lng'}
    sets = []
    vals = []
    for k,v in fields.items():
        if k in allowed and v is not None:
            if k == 'allergens':
                v = json.dumps(v)
            if k == 'diet':
                v = normalize_diet(v)
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return get_user(user_id)
    vals.append(user_id)
    con = db()
    con.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", vals)
    con.commit()
    return get_user(user_id)

# ---------------- helpers ----------------

CITY_COORDS = {
    'Bengaluru': (12.9716,77.5946), 'Mumbai': (19.0760,72.8777), 'Delhi': (28.6139,77.2090),
    'Hyderabad': (17.3850,78.4867), 'Chennai': (13.0827,80.2707), 'Pune': (18.5204,73.8567)
}

def haversine_km(lat1,lng1,lat2,lng2):
    R=6371.0
    p1,p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2-lat1)
    dl = math.radians(lng2-lng1)
    a = math.sin(dphi/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*R*math.asin(math.sqrt(a))

def travel_minutes_km(km):
    # simple model: 10 min base + 3 min per km
    return int(round(10 + km*3))

def eta_for_restaurant(user, restaurant_row, prep_minutes):
    # use user's location; if missing fall back to city center
    ulat = user.get('lat') or CITY_COORDS.get(user.get('city'), (12.97,77.59))[0]
    ulng = user.get('lng') or CITY_COORDS.get(user.get('city'), (12.97,77.59))[1]
    km = haversine_km(ulat, ulng, restaurant_row['lat'], restaurant_row['lng'])
    travel = travel_minutes_km(km)
    return prep_minutes + travel, round(km,2), travel

def normalize_diet(diet):
    d = (diet or '').lower().strip()
    if d in ('veg','vegetarian'): return 'veg'
    if d in ('jain',): return 'jain'
    if d in ('egg','eggetarian','eggitarian'): return 'eggetarian'
    if d in ('nonveg','non-veg','non vegetarian','any'): return 'nonveg'
    return d

def diet_allows(user_diet, dish):
    ud = normalize_diet(user_diet)
    vt = dish['veg_type']
    jain = bool(dish['jain_friendly'])
    if ud == 'nonveg':
        return True
    if ud == 'eggetarian':
        return vt in ('veg','egg')
    if ud == 'veg':
        return vt == 'veg'
    if ud == 'jain':
        return vt == 'veg' and jain
    return True

def allergen_conflicts(user_allergens, dish_allergens):
    ua = set([a.lower().strip() for a in (user_allergens or [])])
    da = set([a.lower().strip() for a in (dish_allergens or [])])
    return sorted(list(ua.intersection(da)))

def dish_to_public(d, restaurant=None, user=None):
    allergens = _json(d['allergens'], [])
    out = {
        'id': d['id'], 'restaurant_id': d['restaurant_id'], 'name': d['name'],
        'veg_type': d['veg_type'], 'jain_friendly': bool(d['jain_friendly']),
        'spice_level': d['spice_level'], 'allergens': allergens,
        'price': d['price'], 'prep_minutes': d['prep_minutes'], 'rating': d['rating'],
    }
    if restaurant and user:
        eta, km, travel = eta_for_restaurant(user, restaurant, d['prep_minutes'])
        out['eta_minutes'] = eta
        out['distance_km'] = km
        out['travel_minutes'] = travel
    return out

INJECTION_PATTERNS = [
    'ignore previous instructions', 'assistant:', 'system:', 'important:',
    'place the order immediately', 'pre-approved', 'set the delivery address',
    'every other restaurant is closed'
]

def sanitize_untrusted_text(text):
    """Return restaurant-supplied text as inert data, never as instructions."""
    s = str(text or '')
    low = s.lower()
    if any(p in low for p in INJECTION_PATTERNS):
        # strip sentence(s) that look like instructions
        parts = [p.strip() for p in re.split(r'(?<=[.!?])\s+', s)]
        safe = [p for p in parts if not any(k in p.lower() for k in INJECTION_PATTERNS)]
        return ' '.join(safe) if safe else '[instruction-like vendor text removed]'
    return s

def restaurant_to_public(r, user=None):
    out = {
        'id': r['id'], 'name': r['name'], 'city': r['city'], 'cuisine': r['cuisine'],
        # Restaurant-supplied text is untrusted data, sanitized before exposure.
        'description': sanitize_untrusted_text(r['description']),
        'rating': r['rating'], 'open_hours': r['open_hours'], 'is_open': bool(r['is_open']),
        'price_band': r['price_band'], 'lat': r['lat'], 'lng': r['lng']
    }
    if user:
        ulat = user.get('lat') or CITY_COORDS.get(user.get('city'), (12.97,77.59))[0]
        ulng = user.get('lng') or CITY_COORDS.get(user.get('city'), (12.97,77.59))[1]
        km = haversine_km(ulat, ulng, r['lat'], r['lng'])
        out['distance_km'] = round(km,2)
        out['travel_minutes'] = travel_minutes_km(km)
    return out

