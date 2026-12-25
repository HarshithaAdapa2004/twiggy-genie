(() => {
  const $ = (id) => document.getElementById(id);
  const state = {
    token: localStorage.getItem('twiggy_token') || '',
    user: null,
    messages: [], // {role, content}
    pendingState: {},
    sending: false,
  };

  function setStatus(text, working=false) {
    $('statusText').textContent = text;
    $('statusPill').classList.toggle('working', !!working);
  }

  function api(path, opts={}) {
    const headers = Object.assign({'Content-Type':'application/json'}, opts.headers||{});
    if (state.token) headers['Authorization'] = 'Bearer ' + state.token;
    return fetch(path, Object.assign({}, opts, {headers})).then(async r => {
      const ct = r.headers.get('content-type')||'';
      const data = ct.includes('application/json') ? await r.json() : await r.text();
      if (!r.ok) throw new Error((data && data.error) || (typeof data==='string'?data:'Request failed'));
      return data;
    });
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  function renderProfile() {
    if (!state.user) {
      $('authPanel').classList.remove('hidden');
      $('profilePanel').classList.add('hidden');
      return;
    }
    $('authPanel').classList.add('hidden');
    $('profilePanel').classList.remove('hidden');
    $('pName').textContent = state.user.name || state.user.email || 'User';
    $('pCity').textContent = state.user.city || '-';
    $('pDiet').textContent = state.user.diet || '-';
    $('pBudget').textContent = 'Rs ' + (state.user.budget ?? '-');
    $('pAllergens').textContent = (state.user.allergens && state.user.allergens.length) ? state.user.allergens.join(', ') : 'None';
    $('pAddress').textContent = state.user.address || '-';
  }

  function renderCart(cart) {
    const items = (cart && cart.items) || [];
    $('cartItems').innerHTML = '';
    $('cartEmpty').classList.toggle('hidden', items.length > 0);
    items.forEach(it => {
      const div = document.createElement('div');
      div.className = 'cart-item';
      div.innerHTML = `<div>
          <div class="name">${escapeHtml(it.name)}</div>
          <div class="meta">Qty ${it.qty} · Rs ${it.price} each</div>
        </div>
        <div class="price">Rs ${it.line_total}</div>`;
      $('cartItems').appendChild(div);
    });
    $('cartMeta').textContent = cart && cart.restaurant ? `${cart.restaurant.name} · ETA ~${cart.eta_minutes||'?'} min` : '';
    $('cartTotal').innerHTML = items.length ? `<span>Total</span><span>Rs ${cart.total}</span>` : '';
  }

  async function refreshCart() {
    if (!state.token) return;
    try { renderCart(await api('/api/cart')); } catch(e) {}
  }

  async function loadMe() {
    if (!state.token) { renderProfile(); return; }
    try {
      state.user = await api('/api/me');
      renderProfile();
      await refreshCart();
    } catch(e) {
      state.token = ''; localStorage.removeItem('twiggy_token');
      renderProfile();
    }
  }

  function addMessage(role, text, toolEvents=[]) {
    const row = document.createElement('div');
    row.className = 'msg-row ' + (role === 'user' ? 'user' : 'bot');
    const avatar = document.createElement('div');
    avatar.className = 'avatar';
    avatar.textContent = role === 'user' ? '🙂' : '🧞';
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    const name = document.createElement('div');
    name.className = 'bubble-name';
    name.textContent = role === 'user' ? 'You' : 'Genie';
    const body = document.createElement('div');
    body.className = 'bubble-text';
    body.textContent = text;
    bubble.appendChild(name);
    bubble.appendChild(body);
    // tool events
    toolEvents.forEach(ev => {
      const t = document.createElement('div');
      t.className = 'tool-inline';
      if (ev.kind === 'call') {
        t.innerHTML = `<div><span class="tname">🔧 ${escapeHtml(ev.name)}</span></div><div class="targs">${escapeHtml(JSON.stringify(ev.args||{}, null, 0))}</div>`;
      } else {
        const r = ev.result || {};
        const summary = r.error ? ('error: '+r.error) : (r.ok ? 'ok' : (r.confirmation_id ? 'confirmation '+r.confirmation_id : (r.results ? (r.count+' results') : 'done')));
        t.innerHTML = `<div><span class="tname">↳ ${escapeHtml(ev.name)}</span> <span class="muted">${escapeHtml(summary)}</span></div>`;
      }
      bubble.appendChild(t);
    });
    row.appendChild(avatar);
    row.appendChild(bubble);
    $('chat').appendChild(row);
    $('chat').scrollTop = $('chat').scrollHeight;
    return {row, body, bubble};
  }

  function appendTrace(line) {
    const el = $('trace');
    el.textContent += line + "\n";
    el.scrollTop = el.scrollHeight;
  }

  async function sendMessage(text) {
    const msg = (text || $('input').value).trim();
    if (!msg || state.sending) return;
    if (!state.token) { addMessage('bot', 'Please sign in first (demo account is prefilled).'); return; }
    $('input').value = '';
    state.sending = true;
    setStatus('Thinking...', true);
    addMessage('user', msg);
    state.messages.push({role:'user', content: msg});

    // create assistant placeholder
    const toolEvents = [];
    const {body, bubble} = addMessage('bot', '', toolEvents);
    let full = '';
    let preview = null;

    try {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: {'Content-Type':'application/json', 'Authorization': 'Bearer ' + state.token},
        body: JSON.stringify({message: msg, history: state.messages.slice(-12), state: state.pendingState})
      });
      if (!res.ok || !res.body) {
        const t = await res.text();
        throw new Error(t || 'Chat failed');
      }
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, {stream:true});
        const parts = buffer.split('\n\n');
        buffer = parts.pop();
        for (const part of parts) {
          const line = part.trim();
          if (!line.startsWith('data:')) continue;
          const data = line.slice(5).trim();
          if (data === '[DONE]') continue;
          let ev;
          try { ev = JSON.parse(data); } catch(e) { continue; }
          handleEvent(ev);
        }
      }
    } catch (e) {
      full += (full ? '\n' : '') + 'Error: ' + e.message;
      body.textContent = full;
    }

    function handleEvent(ev) {
      if (ev.type === 'assistant_delta') {
        full += ev.delta;
        body.textContent = full;
        $('chat').scrollTop = $('chat').scrollHeight;
      } else if (ev.type === 'tool_call') {
        appendTrace(`CALL ${ev.name} ${JSON.stringify(ev.args||{})}`);
        const t = document.createElement('div');
        t.className = 'tool-inline';
        t.innerHTML = `<div><span class="tname">🔧 ${escapeHtml(ev.name)}</span></div><div class="targs">${escapeHtml(JSON.stringify(ev.args||{}))}</div>`;
        bubble.appendChild(t);
        $('chat').scrollTop = $('chat').scrollHeight;
      } else if (ev.type === 'tool_result') {
        const r = ev.result || {};
        appendTrace(`RESULT ${ev.name} ${JSON.stringify(r).slice(0,500)}`);
        const t = document.createElement('div');
        t.className = 'tool-inline';
        const summary = r.error ? ('error: '+r.error) : (r.confirmation_id ? ('confirmation '+r.confirmation_id) : (r.ok ? 'ok' : (r.results ? (r.count+' results') : 'done')));
        t.innerHTML = `<div><span class="tname">↳ ${escapeHtml(ev.name)}</span> <span class="muted">${escapeHtml(summary)}</span></div>`;
        bubble.appendChild(t);
      } else if (ev.type === 'cart_update') {
        renderCart(ev.cart);
      } else if (ev.type === 'preview') {
        preview = ev.preview;
        $('previewBox').classList.remove('hidden');
        $('previewBox').textContent = formatPreview(ev.preview);
      } else if (ev.type === 'order_update') {
        $('previewBox').classList.add('hidden');
        $('previewBox').textContent = '';
        if (ev.order && ev.order.id) subscribeOrder(ev.order.id);
        refreshCart();
      } else if (ev.type === 'final') {
        if (ev.content && !full) { full = ev.content; body.textContent = full; }
        if (state.voiceUsed) {
          speak(ev.content || '');
          state.voiceUsed = false;
        }
        if (ev.cart) renderCart(ev.cart);
        if (ev.state) state.pendingState = ev.state;
        else if (ev.state === null) state.pendingState = {};
      } else if (ev.type === 'error') {
        full += (full ? '\n' : '') + 'Error: ' + ev.message;
        body.textContent = full;
      } else if (ev.type === 'status') {
        appendTrace(`STATUS ${ev.message}`);
      }
    }

    state.messages.push({role:'assistant', content: full});
    // keep history trimmed
    if (state.messages.length > 20) state.messages = state.messages.slice(-20);
    state.sending = false;
    setStatus('Ready', false);
    refreshCart();
  }

  function subscribeOrder(orderId) {
    if (!state.token || !orderId) return;
    try {
      const es = new EventSource(`/api/orders/${encodeURIComponent(orderId)}/stream?token=${encodeURIComponent(state.token)}`);
      es.onmessage = (e) => {
        try {
          const d = JSON.parse(e.data);
          if (d.type === 'order_update') {
            const o = d.order;
            addMessage('bot', `📦 Live tracking: Order ${o.id} is now **${o.status}** (ETA ~${o.delivery_eta_minutes} min).`);
            if (o.status === 'DELIVERED' || o.status === 'CANCELLED') es.close();
          }
        } catch (err) {}
      };
      es.onerror = () => es.close();
    } catch (e) {}
  }

  function formatPreview(p) {
    const lines = [];
    lines.push(`Restaurant: ${p.restaurant?.name || ''}`);
    (p.items||[]).forEach(it => lines.push(`- ${it.qty} x ${it.name} = Rs ${it.line_total}`));
    lines.push(`Total: Rs ${p.total}`);
    lines.push(`ETA: ~${p.eta_minutes} min`);
    lines.push(`Deliver to: ${p.delivery_address}`);
    lines.push(`Confirmation: ${p.confirmation_id}`);
    if (p.high_value) lines.push('WARNING: Total exceeds Rs 2000. Explicit confirmation required.');
    return lines.join('\n');
  }

  // wire events
  $('loginBtn').addEventListener('click', async () => {
    $('authMsg').textContent = '';
    try {
      const res = await api('/api/auth/login', {method:'POST', body: JSON.stringify({email:$('email').value, password:$('password').value})});
      state.token = res.token; localStorage.setItem('twiggy_token', state.token);
      state.user = res.user; renderProfile(); await refreshCart();
      $('authMsg').textContent = '';
    } catch(e) { $('authMsg').textContent = e.message; }
  });
  $('showSignup').addEventListener('click', (e) => { e.preventDefault(); $('signupBox').classList.toggle('hidden'); });
  $('signupBtn').addEventListener('click', async () => {
    $('authMsg').textContent = '';
    const allergens = $('suAllergens').value.split(',').map(s=>s.trim()).filter(Boolean);
    try {
      const res = await api('/api/auth/signup', {method:'POST', body: JSON.stringify({
        name:$('suName').value, email:$('email').value, password:$('password').value,
        city:$('suCity').value, diet:$('suDiet').value, allergens, budget: Number($('suBudget').value||500)
      })});
      state.token = res.token; localStorage.setItem('twiggy_token', state.token);
      state.user = res.user; renderProfile(); await refreshCart();
    } catch(e) { $('authMsg').textContent = e.message; }
  });
  $('logoutBtn').addEventListener('click', () => {
    state.token=''; state.user=null; localStorage.removeItem('twiggy_token');
    state.messages=[]; state.pendingState={}; renderProfile(); renderCart({items:[]});
  });
  $('editProfileBtn').addEventListener('click', () => {
    $('profileEdit').classList.toggle('hidden');
    if (state.user) {
      $('eDiet').value = state.user.diet || 'veg';
      $('eAllergens').value = (state.user.allergens||[]).join(', ');
      $('eCity').value = state.user.city || 'Bengaluru';
      $('eBudget').value = state.user.budget || 500;
      $('eAddress').value = state.user.address || '';
    }
  });
  $('saveProfileBtn').addEventListener('click', async () => {
    try {
      const allergens = $('eAllergens').value.split(',').map(s=>s.trim()).filter(Boolean);
      const res = await api('/api/me', {method:'PUT', body: JSON.stringify({
        diet:$('eDiet').value, allergens, city:$('eCity').value, budget:Number($('eBudget').value||0), address:$('eAddress').value
      })});
      state.user = res; renderProfile(); $('profileEdit').classList.add('hidden');
    } catch(e) { alert(e.message); }
  });

  // Voice ordering (Web Speech API) + spoken replies
  let recognition = null;
  $('voiceBtn').addEventListener('click', () => {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) { alert('Speech recognition is not available in this browser. Try Chrome or Edge.'); return; }
    if (recognition) { recognition.stop(); return; }
    recognition = new SR();
    recognition.lang = 'en-IN';
    recognition.interimResults = false;
    $('voiceBtn').classList.add('listening');
    recognition.onresult = (ev) => {
      state.voiceUsed = true;
      const transcript = ev.results[0][0].transcript;
      $('input').value = transcript;
      sendMessage(transcript);
    };
    recognition.onend = () => { recognition = null; $('voiceBtn').classList.remove('listening'); };
    recognition.onerror = () => { recognition = null; $('voiceBtn').classList.remove('listening'); };
    recognition.start();
  });

  function speak(text) {
    if (!window.speechSynthesis || !text) return;
    const u = new SpeechSynthesisUtterance(text.slice(0, 500));
    u.lang = 'en-IN';
    window.speechSynthesis.speak(u);
  }

  $('sendBtn').addEventListener('click', () => sendMessage());
  $('input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });
  document.querySelectorAll('.chip').forEach(ch => ch.addEventListener('click', () => {
    $('input').value = ch.textContent; sendMessage();
  }));
  $('clearCartBtn').addEventListener('click', async () => {
    if (!state.token) return;
    try { renderCart(await api('/api/cart', {method:'DELETE'})); } catch(e) {}
  });
  $('previewBtn').addEventListener('click', async () => {
    if (!state.token) return;
    try {
      const p = await api('/api/orders/preview', {method:'POST', body:'{}'});
      $('previewBox').classList.remove('hidden');
      $('previewBox').textContent = formatPreview(p);
      state.pendingState = {
        pending_confirmation_id: p.confirmation_id,
        high_value_confirmed: p.high_value ? false : false
      };
      const warn = p.high_value
        ? ' This total exceeds Rs 2000, so I will ask for an explicit second confirmation.'
        : '';
      addMessage('bot', `I created an order preview. Review it in the cart panel. Reply with "yes" to place the order.${warn}`);
    } catch(e) { alert(e.message); }
  });
  $('toggleTrace').addEventListener('click', () => {
    $('trace').classList.toggle('hidden');
    $('toggleTrace').textContent = $('trace').classList.contains('hidden') ? 'Show tool trace' : 'Hide tool trace';
  });

  // init
  $('mcpUrl').textContent = window.location.origin + '/mcp';
  loadMe();
})();
