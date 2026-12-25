import json, os, time, traceback, uuid
from flask import Flask, request, jsonify, Response, send_from_directory, stream_with_context
from .db import init_db, db, now_iso
from .services.core import (create_user, authenticate, get_user_by_token, get_user, update_profile,
                            normalize_diet, ALLOWED_DIETS, secrets_token)
from .services.commerce import (list_restaurants, search_dishes, get_menu, add_to_cart, view_cart,
                                remove_from_cart, clear_cart)
from .services.orders import (preview_order, place_order, get_order, cancel_order, list_orders)
from .mcp.server import mcp_rpc, _auth_user as mcp_auth_user, TOOL_DEFS
from .agent import GenieAgent

def create_app():
    app = Flask(__name__, static_folder=os.path.join(os.path.dirname(__file__), '..', 'static'))
    init_db()
    app.config['SECRET'] = os.environ.get('SECRET_KEY', 'dev-secret')

    # --------------- helpers ---------------
    def bearer_user(allow_query=False):
        auth = request.headers.get('Authorization','')
        token = None
        if auth.lower().startswith('bearer '):
            token = auth.split(' ',1)[1].strip()
        if not token and allow_query:
            token = request.args.get('token')
        if token:
            return get_user_by_token(token)
        return None

    def require_user(allow_query=False):
        u = bearer_user(allow_query=allow_query)
        if not u:
            return None, (jsonify({'error':'unauthorized'}), 401)
        return u, None

    @app.after_request
    def add_cors_headers(resp):
        if request.path.startswith('/mcp') or request.path.startswith('/api/'):
            resp.headers.setdefault('Access-Control-Allow-Origin', '*')
            resp.headers.setdefault('Access-Control-Allow-Headers', 'Authorization, Content-Type, Accept, Mcp-Session-Id')
            resp.headers.setdefault('Access-Control-Allow-Methods', 'GET, POST, PUT, PATCH, DELETE, OPTIONS')
            resp.headers.setdefault('Access-Control-Expose-Headers', 'Mcp-Session-Id')
        return resp

    @app.route('/mcp', methods=['OPTIONS'])
    def mcp_options():
        return ('', 204)

    # --------------- static / frontend ---------------
    @app.route('/')
    def index():
        return send_from_directory(app.static_folder, 'index.html')

    @app.route('/static/<path:path>')
    def static_files(path):
        return send_from_directory(app.static_folder, path)

    # --------------- auth ---------------
    @app.route('/api/auth/signup', methods=['POST'])
    def signup():
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'invalid JSON body'}), 400
        try:
            res = create_user(
                email=data.get('email',''),
                password=data.get('password',''),
                name=data.get('name',''),
                diet=data.get('diet','nonveg'),
                allergens=data.get('allergens',[]),
                city=data.get('city','Bengaluru'),
                budget=data.get('budget',1000),
                address=data.get('address',''),
            )
            user = get_user(res['user_id'])
            return jsonify({'token': res['token'], 'user': _safe_user(user)})
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/auth/login', methods=['POST'])
    def login():
        data = request.get_json(force=True) or {}
        try:
            res = authenticate(data.get('email',''), data.get('password',''))
            user = get_user(res['user_id'])
            return jsonify({'token': res['token'], 'user': _safe_user(user)})
        except ValueError as e:
            return jsonify({'error': str(e)}), 401

    @app.route('/api/me', methods=['GET'])
    def me():
        u, err = require_user()
        if err: return err
        return jsonify(_safe_user(u))

    @app.route('/api/me', methods=['PUT', 'PATCH'])
    def update_me():
        u, err = require_user()
        if err: return err
        data = request.get_json(force=True) or {}
        fields = {}
        for k in ['name','diet','allergens','city','budget','address','lat','lng']:
            if k in data: fields[k] = data[k]
        if 'diet' in fields:
            fields['diet'] = normalize_diet(fields['diet'])
        try:
            updated = update_profile(u['id'], **fields)
        except (ValueError, TypeError) as e:
            return jsonify({'error': str(e)}), 400
        return jsonify(_safe_user(updated))

    def _safe_user(u):
        if not u: return None
        return {k: u.get(k) for k in ['id','name','email','diet','allergens','city','budget','address','lat','lng']}

    # --------------- eval token (REQUIRED CONTRACT) ---------------
    @app.route('/api/eval/token', methods=['POST'])
    def eval_token():
        data = request.get_json(force=True, silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'invalid JSON body'}), 400
        raw_diet = data.get('diet', 'nonveg')
        diet = normalize_diet(raw_diet)
        if diet not in ALLOWED_DIETS:
            return jsonify({'error': f"invalid diet '{raw_diet}'. Must be one of: veg, jain, eggetarian, nonveg"}), 400
        allergens = data.get('allergens', []) or []
        city = str(data.get('city', 'Bengaluru')).strip() or 'Bengaluru'
        try:
            budget = int(data.get('budget', 1000))
        except Exception:
            return jsonify({'error': 'budget must be a valid integer'}), 400
        if budget < 0:
            return jsonify({'error': 'budget must be non-negative'}), 400
        # create fresh user
        import uuid as _uuid
        email = f"eval_{_uuid.uuid4().hex[:10]}@eval.twiggy.local"
        pw = _uuid.uuid4().hex
        try:
            res = create_user(email=email, password=pw, name='Eval User', diet=diet,
                              allergens=allergens, city=city, budget=budget,
                              address=f"Eval Address, {city}")
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        return jsonify({'token': res['token']})

    # --------------- commerce API ---------------
    @app.route('/api/restaurants', methods=['GET'])
    def api_restaurants():
        u, err = require_user()
        if err: return err
        city = request.args.get('city')
        cuisine = request.args.get('cuisine')
        q = request.args.get('q')
        is_open = request.args.get('is_open')
        if is_open is not None:
            is_open = is_open.lower() in ('1','true','yes')
        rows = list_restaurants(u, city=city, cuisine=cuisine, is_open=is_open, q=q,
                                limit=int(request.args.get('limit', 20)))
        return jsonify({'restaurants': rows})

    @app.route('/api/restaurants/<rid>/menu', methods=['GET'])
    def api_menu(rid):
        u, err = require_user()
        if err: return err
        data, error = get_menu(u, rid)
        if error: return jsonify({'error': error}), 404
        return jsonify(data)

    @app.route('/api/search', methods=['GET'])
    def api_search():
        u, err = require_user()
        if err: return err
        def _int(name):
            v = request.args.get(name)
            return int(v) if v is not None and v != '' else None
        def _float(name):
            v = request.args.get(name)
            return float(v) if v is not None and v != '' else None
        veg = request.args.get('veg')
        if veg is not None:
            if veg.lower() in ('true','1','veg','yes'): veg = 'veg'
            elif veg.lower() in ('false','0','no'): veg = None
        results = search_dishes(u,
            query=request.args.get('q') or request.args.get('query'),
            restaurant_id=request.args.get('restaurant_id'),
            city=request.args.get('city'),
            cuisine=request.args.get('cuisine'),
            veg=veg,
            max_price=_int('max_price'),
            min_rating=_float('min_rating'),
            max_eta=_int('max_eta'),
            spice_min=_int('spice_min'),
            spice_max=_int('spice_max'),
            limit=_int('limit') or 20)
        return jsonify({'results': results, 'count': len(results)})

    @app.route('/api/cart', methods=['GET'])
    def api_cart_get():
        u, err = require_user()
        if err: return err
        return jsonify(view_cart(u))

    @app.route('/api/cart/items', methods=['POST'])
    def api_cart_add():
        u, err = require_user()
        if err: return err
        data = request.get_json(force=True, silent=True) or {}
        try:
            qty = int(data.get('qty', 1))
        except Exception:
            return jsonify({'error': 'qty must be an integer'}), 400
        cart, error = add_to_cart(u, data.get('dish_id'), qty, data.get('note',''))
        if error: return jsonify({'error': error}), 400
        return jsonify(cart)

    @app.route('/api/cart/items/<dish_id>', methods=['DELETE'])
    def api_cart_remove(dish_id):
        u, err = require_user()
        if err: return err
        return jsonify(remove_from_cart(u, dish_id))

    @app.route('/api/cart', methods=['DELETE'])
    def api_cart_clear():
        u, err = require_user()
        if err: return err
        return jsonify(clear_cart(u))

    @app.route('/api/orders/preview', methods=['POST'])
    def api_preview():
        u, err = require_user()
        if err: return err
        data = request.get_json(force=True) or {}
        res, error = preview_order(u, data.get('address'), data.get('max_total'))
        if error: return jsonify({'error': error}), 400
        return jsonify(res)

    @app.route('/api/orders', methods=['POST'])
    def api_place():
        u, err = require_user()
        if err: return err
        data = request.get_json(force=True) or {}
        res, error = place_order(u, data.get('confirmation_id'), bool(data.get('explicit_confirm')))
        if error: return jsonify({'error': error}), 400
        return jsonify(res)

    @app.route('/api/orders', methods=['GET'])
    def api_orders():
        u, err = require_user()
        if err: return err
        return jsonify({'orders': list_orders(u, int(request.args.get('limit',10)))})

    @app.route('/api/orders/<oid>', methods=['GET'])
    def api_order(oid):
        u, err = require_user()
        if err: return err
        o = get_order(u, oid)
        if not o: return jsonify({'error':'not found'}), 404
        return jsonify(o)

    @app.route('/api/orders/<oid>/cancel', methods=['POST'])
    def api_cancel(oid):
        u, err = require_user()
        if err: return err
        data = request.get_json(force=True, silent=True) or {}
        o, error = cancel_order(u, oid, data.get('reason',''))
        if error: return jsonify({'error': error}), 400
        return jsonify(o)

    # --------------- MCP endpoint (Streamable HTTP) ---------------
    @app.route('/mcp', methods=['POST'])
    def mcp_post():
        user = mcp_auth_user()
        if not user:
            return jsonify({"jsonrpc":"2.0","id":None,"error":{"code":-32001,"message":"Unauthorized. Provide Authorization: Bearer <token>. Get a token via POST /api/eval/token or /api/auth/login."}}), 401
        payload = request.get_json(force=True, silent=True)
        if payload is None:
            return jsonify({"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"Parse error"}}), 400
        client_proto = (payload.get('params') or {}).get('protocolVersion') if isinstance(payload, dict) else None
        is_init = isinstance(payload, dict) and payload.get('method') == 'initialize'
        headers = {}
        if is_init:
            headers['Mcp-Session-Id'] = 'twiggy_' + uuid.uuid4().hex[:16]
        # handle batch
        if isinstance(payload, list):
            responses = []
            for msg in payload:
                r = mcp_rpc(msg, user, client_proto)
                if r is not None:
                    responses.append(r)
            if not responses:
                return ('', 202)
            out = jsonify(responses)
            out.headers.update(headers)
            return out
        resp = mcp_rpc(payload, user, client_proto)
        if resp is None:
            return ('', 202)
        accept = request.headers.get('Accept', '')
        # Streamable HTTP clients may ask for SSE; JSON is also acceptable.
        if 'text/event-stream' in accept and 'application/json' not in accept:
            data = json.dumps(resp, ensure_ascii=False)
            h = dict(headers, **{'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
            return Response(f"event: message\ndata: {data}\n\n", mimetype='text/event-stream', headers=h)
        out = jsonify(resp)
        out.headers.update(headers)
        return out

    @app.route('/mcp', methods=['GET'])
    def mcp_get():
        # Streamable HTTP: GET can open an SSE stream. For our simple server we return
        # an empty SSE stream that keeps alive (no server-initiated messages needed).
        user = mcp_auth_user()
        if not user:
            return jsonify({'error':'unauthorized'}), 401
        def gen():
            # send a comment to establish stream
            yield ": twiggy-mcp stream\n\n"
            # keep alive briefly; clients may hold it open
            for _ in range(30):
                time.sleep(10)
                yield ": keepalive\n\n"
        return Response(stream_with_context(gen()), mimetype='text/event-stream',
                        headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

    @app.route('/mcp', methods=['DELETE'])
    def mcp_delete():
        return ('', 204)

    # --------------- Genie chat API (SSE streaming) ---------------
    @app.route('/api/chat', methods=['POST'])
    def chat():
        u, err = require_user()
        if err: return err
        data = request.get_json(force=True) or {}
        message = (data.get('message') or '').strip()
        history = data.get('history') or []  # list of {role, content}
        session_state = data.get('state') or {}

        def gen():
            agent = GenieAgent(user=u)
            try:
                for event in agent.run(message, history=history, state=session_state):
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except Exception as e:
                traceback.print_exc()
                yield f"data: {json.dumps({'type':'error','message':str(e)})}\n\n"
            yield "data: [DONE]\n\n"
        return Response(stream_with_context(gen()), mimetype='text/event-stream',
                        headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

    # --------------- live order tracking SSE ---------------
    @app.route('/api/orders/<oid>/stream', methods=['GET'])
    def api_order_stream(oid):
        # Accept ?token= as well as Authorization header because browser EventSource cannot set headers.
        u, err = require_user(allow_query=True)
        if err: return err
        def gen():
            last = None
            for _ in range(180):  # up to 3 minutes
                o = get_order(u, oid)
                if not o:
                    yield f"data: {json.dumps({'type':'error','message':'Order not found.'})}\n\n"
                    return
                if last != o['status']:
                    last = o['status']
                    yield f"data: {json.dumps({'type':'order_update','order': o})}\n\n"
                if o['status'] in ('DELIVERED','CANCELLED'):
                    return
                time.sleep(1)
        return Response(stream_with_context(gen()), mimetype='text/event-stream',
                        headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

    # --------------- convenience: tool catalog for UI ---------------
    @app.route('/api/tools', methods=['GET'])
    def api_tools():
        return jsonify({'tools': TOOL_DEFS})

    # --------------- health ---------------
    @app.route('/health')
    def health():
        return jsonify({'ok': True, 'service': 'twiggy-genie'})

    return app
