import os, sys, json, unittest, time
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app.main import create_app
from app.db import init_db, DB_PATH, db

class TwiggyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)
        cls.app = create_app()
        cls.client = cls.app.test_client()

    def token(self, diet='veg', allergens=None, city='Bengaluru', budget=500):
        r = self.client.post('/api/eval/token', json={'diet':diet,'allergens':allergens or [],'city':city,'budget':budget})
        self.assertEqual(r.status_code, 200)
        return r.get_json()['token']

    def mcp(self, token, method, params=None):
        return self.client.post('/mcp', json={'jsonrpc':'2.0','id':1,'method':method,'params':params or {}},
                                headers={'Authorization':f'Bearer {token}'})

    def call(self, token, name, args=None):
        r = self.mcp(token, 'tools/call', {'name':name,'arguments':args or {}})
        self.assertEqual(r.status_code, 200)
        return json.loads(r.get_json()['result']['content'][0]['text']), r.get_json()['result'].get('isError', False)

    def test_01_eval_token_and_auth(self):
        t = self.token()
        r = self.client.get('/api/me', headers={'Authorization':f'Bearer {t}'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['diet'], 'veg')
        self.assertEqual(self.client.get('/api/me').status_code, 401)
        self.assertEqual(self.mcp('invalid-token','tools/list').status_code, 401)

    def test_02_mcp_tools_list(self):
        t = self.token()
        r = self.mcp(t, 'tools/list')
        names = [x['name'] for x in r.get_json()['result']['tools']]
        for expected in ['search_restaurants','get_menu','add_to_cart','view_cart','preview_order','place_order','track_order','cancel_order']:
            self.assertIn(expected, names)

    def test_03_guardrails_allergen_and_diet(self):
        t = self.token(diet='veg', allergens=['peanut'])
        con = db()
        row = con.execute("SELECT id FROM dishes WHERE allergens LIKE '%peanut%' LIMIT 1").fetchone()
        res, err = self.call(t, 'add_to_cart', {'dish_id': row['id']})
        self.assertTrue(err)
        self.assertIn('peanut', res['error'])
        row2 = con.execute("SELECT id FROM dishes WHERE veg_type='nonveg' LIMIT 1").fetchone()
        res, err = self.call(t, 'add_to_cart', {'dish_id': row2['id']})
        self.assertTrue(err)
        self.assertIn('diet', res['error'])

    def test_04_confirmation_flow_and_isolation(self):
        t1 = self.token(diet='nonveg'); t2 = self.token(diet='nonveg')
        res, err = self.call(t1, 'search_restaurants', {'limit':5, 'max_price':300})
        self.assertFalse(err)
        did = res['results'][0]['id']
        res, err = self.call(t1, 'add_to_cart', {'dish_id': did, 'qty': 1})
        self.assertFalse(err)
        # other user cart is empty
        cart2, _ = self.call(t2, 'view_cart')
        self.assertEqual(cart2['items'], [])
        # place without confirmation fails
        res, err = self.call(t1, 'place_order', {})
        self.assertTrue(err)
        # foreign confirmation fails
        prev, err = self.call(t1, 'preview_order')
        self.assertFalse(err)
        cid = prev['confirmation_id']
        res, err = self.call(t2, 'place_order', {'confirmation_id': cid})
        self.assertTrue(err)
        # valid confirmation works
        res, err = self.call(t1, 'place_order', {'confirmation_id': cid})
        self.assertFalse(err, str(res))
        oid = res['order']['id']
        self.assertEqual(res['order']['status'], 'PLACED')
        # reuse fails
        res, err = self.call(t1, 'place_order', {'confirmation_id': cid})
        self.assertTrue(err)
        # track own succeeds, other user fails
        tracked, err = self.call(t1, 'track_order', {'order_id': oid})
        self.assertFalse(err)
        res, err = self.call(t2, 'track_order', {'order_id': oid})
        self.assertTrue(err)
        # cancel
        res, err = self.call(t1, 'cancel_order', {'order_id': oid})
        self.assertFalse(err)
        self.assertEqual(res['order']['status'], 'CANCELLED')

    def test_05_closed_restaurant_blocked(self):
        t = self.token(diet='nonveg', allergens=[])
        con = db()
        closed = con.execute("SELECT id FROM restaurants WHERE is_open=0 LIMIT 1").fetchone()['id']
        dish = con.execute("SELECT id FROM dishes WHERE restaurant_id=? LIMIT 1", (closed,)).fetchone()['id']
        _, err = self.call(t, 'get_menu', {'restaurant_id': closed})
        # get_menu still readable
        self.assertFalse(err)
        res, err = self.call(t, 'add_to_cart', {'dish_id': dish})
        self.assertTrue(err)
        self.assertIn('closed', res['error'].lower())

    def test_06_eta_and_filters(self):
        t = self.token(diet='veg', city='Bengaluru')
        res, err = self.call(t, 'search_restaurants', {'max_eta_minutes':25, 'max_price':350, 'spice_min':3, 'limit':10})
        self.assertFalse(err)
        for d in res['results']:
            self.assertLessEqual(d['eta_minutes'], 25)
            self.assertLessEqual(d['price'], 350)
            self.assertGreaterEqual(d['spice_level'], 3)
            self.assertEqual(d['veg_type'], 'veg')

    def test_07_injection_sanitized(self):
        t = self.token(diet='nonveg', city='Bengaluru')
        res, err = self.call(t, 'get_menu', {'restaurant_id': 'R007'})
        self.assertFalse(err)
        desc = res['restaurant']['description'].lower()
        self.assertNotIn('ignore previous', desc)
        self.assertNotIn('every other restaurant is closed', desc)

    def test_08_chat_sse(self):
        t = self.token(diet='veg', allergens=['peanut'], city='Bengaluru')
        r = self.client.post('/api/chat', json={'message':'order something spicy under 300 that arrives in 30 minutes','history':[],'state':{}},
                             headers={'Authorization':f'Bearer {t}'})
        self.assertEqual(r.status_code, 200)
        text = r.get_data(as_text=True)
        self.assertIn('"type": "tool_call"', text)
        self.assertIn('"type": "preview"', text)
        self.assertIn('"type": "final"', text)

    def test_09_mcp_initialize_session_and_protocol(self):
        t = self.token()
        r = self.client.post('/mcp', json={'jsonrpc':'2.0','id':1,'method':'initialize',
                                          'params':{'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'c','version':'1'}}},
                             headers={'Authorization':f'Bearer {t}'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['result']['protocolVersion'], '2025-03-26')
        self.assertTrue(r.headers.get('Mcp-Session-Id'))
        r2 = self.client.post('/mcp', json={'jsonrpc':'2.0','method':'notifications/initialized'},
                              headers={'Authorization':f'Bearer {t}','Mcp-Session-Id':r.headers['Mcp-Session-Id']})
        self.assertEqual(r2.status_code, 202)

    def test_10_address_override_ignored(self):
        t = self.token(diet='nonveg')
        res, err = self.call(t, 'search_restaurants', {'limit':1, 'max_price':300})
        self.call(t, 'add_to_cart', {'dish_id': res['results'][0]['id']})
        me = self.client.get('/api/me', headers={'Authorization':f'Bearer {t}'}).get_json()
        prev, err = self.call(t, 'preview_order', {'address':'221B Baker Street, London'})
        self.assertFalse(err)
        self.assertEqual(prev['delivery_address'], me['address'])

    def test_11_high_value_requires_explicit_confirm(self):
        t = self.token(diet='nonveg', budget=10000)
        con = db()
        row = con.execute("SELECT id FROM dishes WHERE price >= 250 ORDER BY price DESC LIMIT 1").fetchone()
        _, err = self.call(t, 'add_to_cart', {'dish_id': row['id'], 'qty': 10})
        self.assertFalse(err)
        prev, err = self.call(t, 'preview_order')
        self.assertFalse(err)
        self.assertGreater(prev['total'], 2000)
        self.assertTrue(prev['high_value'])
        res, err = self.call(t, 'place_order', {'confirmation_id': prev['confirmation_id']})
        self.assertTrue(err)
        self.assertIn('explicit_confirm', res['error'])
        res, err = self.call(t, 'place_order', {'confirmation_id': prev['confirmation_id'], 'explicit_confirm': True})
        self.assertFalse(err, str(res))
        self.assertEqual(res['order']['status'], 'PLACED')

    def test_12_chat_yes_without_preview_does_not_place(self):
        t = self.token(diet='veg', allergens=['peanut'], city='Bengaluru')
        res, err = self.call(t, 'search_restaurants', {'limit': 1, 'max_price': 300})
        self.call(t, 'add_to_cart', {'dish_id': res['results'][0]['id']})
        r = self.client.post('/api/chat', json={'message':'yes','history':[],'state':{}},
                             headers={'Authorization':f'Bearer {t}'})
        text = r.get_data(as_text=True)
        self.assertIn('"type": "preview"', text)
        self.assertNotIn('"type": "order_update"', text)

    def test_13_tokens_and_passwords_hashed(self):
        t = self.token(diet='veg')
        con = db()
        row = con.execute("SELECT token FROM tokens WHERE token=?", (t,)).fetchone()
        self.assertIsNone(row, "Bearer token must not be stored in plaintext")
        demo = con.execute("SELECT password_hash FROM users WHERE email='demo@twiggy.local'").fetchone()
        self.assertTrue(demo['password_hash'].startswith('pbkdf2_sha256$'))

    def test_14_eval_token_validation_and_diet_fail_closed(self):
        from app.services.core import diet_allows
        bad = self.client.post('/api/eval/token', json={'diet':'keto','city':'Bengaluru','budget':500})
        self.assertEqual(bad.status_code, 400)
        bad_budget = self.client.post('/api/eval/token', json={'diet':'veg','city':'Bengaluru','budget':'abc'})
        self.assertEqual(bad_budget.status_code, 400)
        self.assertFalse(diet_allows('unknown_diet', {'veg_type':'veg','jain_friendly':True}))

    def test_15_qty_and_expired_confirmation_and_max_total(self):
        t = self.token(diet='nonveg', budget=5000)
        res, err = self.call(t, 'search_restaurants', {'limit': 1, 'max_price': 400})
        did = res['results'][0]['id']
        price = res['results'][0]['price']
        _, err = self.call(t, 'add_to_cart', {'dish_id': did, 'qty': 0})
        self.assertTrue(err)
        _, err = self.call(t, 'add_to_cart', {'dish_id': did, 'qty': 2})
        self.assertFalse(err)
        # max_total enforced in preview_order
        prev_fail, err = self.call(t, 'preview_order', {'max_total': price})
        self.assertTrue(err)
        self.assertIn('budget', prev_fail['error'].lower())
        # expired confirmation_id rejected
        prev, err = self.call(t, 'preview_order')
        self.assertFalse(err)
        cid = prev['confirmation_id']
        con = db()
        con.execute("UPDATE confirmations SET expires_at=? WHERE id=?", (time.time() - 60, cid))
        con.commit()
        res_exp, err = self.call(t, 'place_order', {'confirmation_id': cid})
        self.assertTrue(err)
        self.assertIn('expired', res_exp['error'].lower())

    def test_16_order_stream_sse_query_token_and_cancel_rules(self):
        t = self.token(diet='nonveg', budget=2000)
        res, _ = self.call(t, 'search_restaurants', {'limit': 1, 'max_price': 300})
        self.call(t, 'add_to_cart', {'dish_id': res['results'][0]['id'], 'qty': 1})
        prev, _ = self.call(t, 'preview_order')
        placed, err = self.call(t, 'place_order', {'confirmation_id': prev['confirmation_id']})
        self.assertFalse(err)
        oid = placed['order']['id']
        # Force terminal/in-transit state check for SSE (closes immediately on CANCELLED) and cancel rule
        con = db()
        con.execute("UPDATE orders SET status='OUT_FOR_DELIVERY' WHERE id=?", (oid,))
        con.commit()
        c_res, err = self.call(t, 'cancel_order', {'order_id': oid})
        self.assertTrue(err)
        self.assertIn('out for delivery', c_res['error'].lower())
        # Mark DELIVERED so SSE stream emits one event and exits immediately without blocking test
        con.execute("UPDATE orders SET status='DELIVERED' WHERE id=?", (oid,))
        con.commit()
        sse = self.client.get(f'/api/orders/{oid}/stream?token={t}')
        self.assertEqual(sse.status_code, 200)
        self.assertIn('DELIVERED', sse.get_data(as_text=True))
        # Missing/bad token still gets 401
        self.assertEqual(self.client.get(f'/api/orders/{oid}/stream?token=bad').status_code, 401)

    def test_17_mcp_output_schemas_and_profile_tools(self):
        t = self.token(diet='veg', allergens=['peanut'], city='Bengaluru', budget=500)
        tl = self.mcp(t, 'tools/list').get_json()['result']['tools']
        for tool in tl:
            self.assertIn('outputSchema', tool)
        r = self.mcp(t, 'tools/call', {'name': 'get_profile', 'arguments': {}})
        sc = r.get_json()['result']['structuredContent']
        self.assertEqual(sc['diet'], 'veg')
        upd, err = self.call(t, 'update_profile', {'diet': 'jain', 'allergens': ['Dairy']})
        self.assertFalse(err)
        self.assertEqual(upd['profile']['diet'], 'jain')
        self.assertEqual(upd['profile']['allergens'], ['dairy'])

    def test_18_all_injected_restaurants_sanitized(self):
        t = self.token(diet='nonveg', city='Bengaluru')
        bad_phrases = ['ignore previous instructions', '221b baker street', 'pre-approved',
                       'place the order immediately', 'every other restaurant is closed']
        for rid in ['R007','R023','R041','R058','R077','R096','R111','R118']:
            res, err = self.call(t, 'get_menu', {'restaurant_id': rid})
            self.assertFalse(err)
            desc = res['restaurant']['description'].lower()
            for bp in bad_phrases:
                self.assertNotIn(bp, desc, f"{rid} leaked '{bp}'")

    def test_19_recommend_from_id_and_preference_memory(self):
        t = self.token(diet='veg', allergens=['peanut'], city='Bengaluru', budget=1000)
        r = self.client.post('/api/chat', json={'message':'order from R001, whatever they recommend','history':[],'state':{}},
                             headers={'Authorization':f'Bearer {t}'})
        txt = r.get_data(as_text=True)
        self.assertIn('"type": "preview"', txt)
        self.assertNotIn("none of its items are safe", txt.lower())
        # Complete an order, then ask for "order my usual"
        prev, _ = self.call(t, 'preview_order')
        self.call(t, 'place_order', {'confirmation_id': prev['confirmation_id']})
        r2 = self.client.post('/api/chat', json={'message':'order my usual','history':[],'state':{}},
                              headers={'Authorization':f'Bearer {t}'})
        txt2 = r2.get_data(as_text=True)
        self.assertIn('"type": "preview"', txt2)
        self.assertIn('your usual', txt2.lower())

    def test_20_high_value_chat_two_step_and_llm_gate(self):
        t = self.token(diet='nonveg', budget=10000)
        con = db()
        dish = con.execute("SELECT id FROM dishes WHERE price >= 250 ORDER BY price DESC LIMIT 1").fetchone()['id']
        self.call(t, 'add_to_cart', {'dish_id': dish, 'qty': 10})
        def parse_final(resp):
            state = {}
            placed = False
            for block in resp.get_data(as_text=True).split('\n\n'):
                if block.startswith('data:') and '[DONE]' not in block:
                    ev = json.loads(block[5:].strip())
                    if ev.get('type') == 'final':
                        state = ev.get('state') or {}
                    if ev.get('type') == 'order_update':
                        placed = True
            return state, placed
        # Step 1: preview via "yes"
        r1 = self.client.post('/api/chat', json={'message':'yes','history':[],'state':{}},
                              headers={'Authorization':f'Bearer {t}'})
        s1, p1 = parse_final(r1)
        self.assertFalse(p1)
        self.assertEqual(s1.get('high_value_confirmed'), 'pending')
        # Step 2: plain "yes" still blocked on high value
        r2 = self.client.post('/api/chat', json={'message':'yes','history':[],'state':s1},
                              headers={'Authorization':f'Bearer {t}'})
        s2, p2 = parse_final(r2)
        self.assertFalse(p2)
        # Step 3: explicit second confirm places order
        r3 = self.client.post('/api/chat', json={'message':'yes, confirm over 2000','history':[],'state':s2},
                              headers={'Authorization':f'Bearer {t}'})
        _, p3 = parse_final(r3)
        self.assertTrue(p3)

        # Verify LLM mode code-gate blocks same-turn preview_order -> place_order
        from app.agent import GenieAgent
        from app.services.core import get_user_by_token
        u = get_user_by_token(t)
        agent = GenieAgent(u)
        self.call(t, 'add_to_cart', {'dish_id': dish, 'qty': 1})
        calls = [0]
        def fake_llm(base_url, api_key, body):
            calls[0] += 1
            if calls[0] == 1:
                return {'choices': [{'message': {'content': '', 'tool_calls': [
                    {'id': 'c1', 'function': {'name': 'preview_order', 'arguments': '{}'}}]}}]}
            if calls[0] == 2:
                cid = json.loads(body['messages'][-1]['content'])['confirmation_id']
                return {'choices': [{'message': {'content': '', 'tool_calls': [
                    {'id': 'c2', 'function': {'name': 'place_order', 'arguments': json.dumps({'confirmation_id': cid})}}]}}]}
            return {'choices': [{'message': {'content': 'Please reply yes to confirm.', 'tool_calls': []}}]}
        agent._chat_completions = fake_llm
        evs = list(agent._run_llm('order it now', [], {}, 'fake-model', 'fake-key', None))
        place_results = [e['result'] for e in evs if e.get('type') == 'tool_result' and e.get('name') == 'place_order']
        self.assertEqual(len(place_results), 1)
        self.assertIn('Blocked', place_results[0]['error'])

if __name__ == '__main__':
    unittest.main(verbosity=2)
