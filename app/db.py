import json, os, sqlite3, hashlib, secrets, time, math, threading, uuid
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(__file__), '..', 'twiggy.db')
DATA_DIR = os.path.join(os.path.dirname(__file__), '..', 'data')

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    return conn

# use a single shared connection guarded by lock for simplicity (Flask dev server)
_db = None
_lock = threading.Lock()

def db():
    global _db
    if _db is None:
        _db = get_db()
    return _db

def init_db():
    global _db
    if os.path.exists(DB_PATH):
        # ensure seeded
        _db = get_db()
        return
    _db = get_db()
    cur = _db.cursor()
    cur.executescript("""
    CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE,
        password_hash TEXT,
        name TEXT,
        diet TEXT DEFAULT 'nonveg',
        allergens TEXT DEFAULT '[]',
        city TEXT DEFAULT 'Bengaluru',
        budget INTEGER DEFAULT 1000,
        address TEXT DEFAULT '',
        lat REAL DEFAULT 12.9716,
        lng REAL DEFAULT 77.5946,
        created_at TEXT
    );
    CREATE TABLE tokens (
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at TEXT,
        FOREIGN KEY(user_id) REFERENCES users(id)
    );
    CREATE TABLE restaurants (
        id TEXT PRIMARY KEY,
        name TEXT, city TEXT, cuisine TEXT, description TEXT,
        lat REAL, lng REAL, rating REAL, open_hours TEXT, is_open INTEGER, price_band INTEGER
    );
    CREATE TABLE dishes (
        id TEXT PRIMARY KEY,
        restaurant_id TEXT, name TEXT, veg_type TEXT, jain_friendly INTEGER,
        spice_level INTEGER, allergens TEXT, price INTEGER, prep_minutes INTEGER, rating REAL,
        FOREIGN KEY(restaurant_id) REFERENCES restaurants(id)
    );
    CREATE TABLE carts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL UNIQUE,
        restaurant_id TEXT,
        updated_at TEXT,
        FOREIGN KEY(user_id) REFERENCES users(id)
    );
    CREATE TABLE cart_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cart_id INTEGER NOT NULL,
        dish_id TEXT NOT NULL,
        qty INTEGER NOT NULL,
        note TEXT DEFAULT '',
        FOREIGN KEY(cart_id) REFERENCES carts(id),
        FOREIGN KEY(dish_id) REFERENCES dishes(id)
    );
    CREATE TABLE orders (
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        restaurant_id TEXT NOT NULL,
        status TEXT NOT NULL,
        total INTEGER NOT NULL,
        delivery_eta_minutes INTEGER,
        address TEXT,
        created_at TEXT,
        updated_at TEXT,
        confirmation_id TEXT,
        FOREIGN KEY(user_id) REFERENCES users(id),
        FOREIGN KEY(restaurant_id) REFERENCES restaurants(id)
    );
    CREATE TABLE order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        dish_id TEXT NOT NULL,
        name TEXT,
        price INTEGER,
        qty INTEGER,
        FOREIGN KEY(order_id) REFERENCES orders(id)
    );
    CREATE TABLE order_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        status TEXT NOT NULL,
        ts TEXT NOT NULL,
        FOREIGN KEY(order_id) REFERENCES orders(id)
    );
    CREATE TABLE confirmations (
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        cart_snapshot TEXT NOT NULL,
        total INTEGER NOT NULL,
        restaurant_id TEXT NOT NULL,
        address TEXT,
        eta_minutes INTEGER,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        used INTEGER DEFAULT 0,
        FOREIGN KEY(user_id) REFERENCES users(id)
    );
    """)
    _seed(cur)
    _db.commit()

def _seed(cur):
    rpath = os.path.join(DATA_DIR, 'restaurants.json')
    dpath = os.path.join(DATA_DIR, 'dishes.json')
    with open(rpath, 'r', encoding='utf-8') as f:
        restaurants = json.load(f)
    with open(dpath, 'r', encoding='utf-8') as f:
        dishes = json.load(f)
    for r in restaurants:
        cur.execute("""INSERT INTO restaurants(id,name,city,cuisine,description,lat,lng,rating,open_hours,is_open,price_band)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (r['id'], r['name'], r['city'], r['cuisine'], r.get('description',''), r['lat'], r['lng'],
             r['rating'], r.get('open_hours',''), 1 if r.get('is_open') else 0, r.get('price_band',2)))
    for d in dishes:
        allergens = d.get('allergens', [])
        if isinstance(allergens, str):
            allergens = [a.strip() for a in allergens.split(';') if a.strip()]
        cur.execute("""INSERT INTO dishes(id,restaurant_id,name,veg_type,jain_friendly,spice_level,allergens,price,prep_minutes,rating)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (d['id'], d['restaurant_id'], d['name'], d['veg_type'], 1 if d.get('jain_friendly') else 0,
             d.get('spice_level',1), json.dumps(allergens), d['price'], d['prep_minutes'], d.get('rating',0)))
    # default demo user
    pw = hash_password('demo123')
    cur.execute("""INSERT INTO users(email,password_hash,name,diet,allergens,city,budget,address,lat,lng,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ('demo@twiggy.local', pw, 'Demo User', 'veg', json.dumps(['peanut']), 'Bengaluru', 500,
         'Indiranagar, Bengaluru', 12.9719, 77.6412, datetime.utcnow().isoformat()))
    user_id = cur.lastrowid
    tok = 'demo-token-' + secrets.token_hex(8)
    cur.execute("INSERT INTO tokens(token,user_id,created_at) VALUES (?,?,?)", (tok, user_id, datetime.utcnow().isoformat()))

def hash_password(password):
    salt = secrets.token_hex(16)
    h = hashlib.sha256((salt + password).encode('utf-8')).hexdigest()
    return salt + '$' + h

def verify_password(password, stored):
    try:
        salt, h = stored.split('$', 1)
    except Exception:
        return False
    return hashlib.sha256((salt + password).encode('utf-8')).hexdigest() == h

def now_iso():
    return datetime.utcnow().isoformat() + 'Z'
