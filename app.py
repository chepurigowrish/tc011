import os
import json
import urllib.request
import urllib.parse
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import firebase_admin
from firebase_admin import credentials, firestore
from flask import Flask, request, jsonify, session
from flask_cors import CORS
from tariff_service import get_tariffs_payload, lookup_live_tariff
from tradebot_service import ask_tradebot
from ais_service import get_ais_vessels

app = Flask(__name__, static_folder='frontend/dist', static_url_path='/')
CORS(app)
app.secret_key = 'tradeconnect_secret_2024'

# --- FIREBASE INITIALIZATION ---
try:
    cred = credentials.Certificate('frontend/serviceAccountKey.json')
    firebase_admin.initialize_app(cred)
    db = firestore.client()
    print("Firebase Admin Initialized Successfully")
except Exception as e:
    print(f"Error initializing Firebase: {e}")

STATS_DATA = {
    "years": [2020, 2021, 2022, 2023, 2024, 2025],
    "USA": [120, 145, 160, 178, 195, 210],
    "Canada": [80, 92, 105, 118, 130, 142],
    "Australia": [60, 72, 85, 91, 103, 115],
    "goods": {
        "labels": ["Basmati Rice", "Spices", "Cotton", "Mobiles", "Soaps", "Batteries"],
        "USA": [40, 25, 20, 35, 15, 10],
        "Canada": [30, 18, 15, 20, 12, 8],
        "Australia": [20, 15, 12, 18, 10, 6],
    }
}

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve(path):
    if path != "" and os.path.exists(app.static_folder + '/' + path):
        return app.send_static_file(path)
    else:
        return app.send_static_file('index.html')

@app.route('/api/login', methods=['POST'])
def login():
    data = request.json
    uid = data.get('uid')
    role = data.get('role')
    
    user_ref = db.collection('users').document(str(uid)).get()
    
    if user_ref.exists:
        user_data = user_ref.to_dict()
        if user_data.get('role') == role:
            user_data['id'] = user_ref.id
            if 'password' in user_data: del user_data['password']
            session['user'] = user_data
            return jsonify({"success": True, "user": user_data})
            
    return jsonify({"success": False, "message": "Invalid role or user not found"}), 401

@app.route('/api/register', methods=['POST'])
def register():
    data = request.json
    uid = data.get('uid')
    role = data.get('role')
    
    users_ref = db.collection('users').document(str(uid))
    if users_ref.get().exists:
        return jsonify({"success": False, "message": "User already exists"}), 400

    new_profile = {
        "name": data.get('name'),
        "company": data.get('company'),
        "email": data.get('email'),
        "role": role
    }

    if role == 'exporter':
        avatar = "".join([n[0] for n in data.get('name', 'User').split() if n]).upper()[:2]
        new_profile.update({
            "product": "Various",
            "category": "agriculture",
            "license": data.get('license'),
            "state": data.get('state'),
            "rating": 5.0,
            "avatar": avatar,
            "speciality": "New Exporter",
            "phone": data.get('mobile', '')
        })
    elif role == 'importer':
        new_profile.update({
            "phone": data.get('mobile', ''),
            "license": data.get('license')
        })

    users_ref.set(new_profile)
    new_profile['id'] = uid

    session['user'] = new_profile
    return jsonify({"success": True, "user": new_profile})

@app.route('/api/exporters')
def get_exporters():
    category = request.args.get('category', 'agriculture')
    users_ref = db.collection('users')
    query = users_ref.where('role', '==', 'exporter').where('category', '==', category).stream()

    # Group export orders by exporter_id so importer cards show live created orders
    orders_by_exporter = {}
    for odoc in db.collection('orders').stream():
        odata = odoc.to_dict()
        odata['id'] = odoc.id
        exp_id = str(odata.get('exporter_id', ''))
        if exp_id:
            orders_by_exporter.setdefault(exp_id, []).append(odata)

    for exp_id in orders_by_exporter:
        orders_by_exporter[exp_id].sort(key=lambda o: o.get('created_at', o.get('date', '')), reverse=True)

    exporters = []
    for doc in query:
        data = doc.to_dict()
        data['id'] = doc.id
        if 'password' in data: del data['password']
        data['export_orders'] = orders_by_exporter.get(str(doc.id), [])
        exporters.append(data)

    return jsonify(exporters)

@app.route('/api/orders')
def get_orders():
    exporter_id = request.args.get('exporterId')
    orders_ref = db.collection('orders')
    stream = orders_ref.where('exporter_id', '==', str(exporter_id)).stream() if exporter_id else orders_ref.stream()

    orders = []
    user_cache = {}
    for doc in stream:
        data = doc.to_dict()
        data['id'] = doc.id
        exp_id = str(data.get('exporter_id', ''))
        if exp_id and not data.get('exporter_name'):
            if exp_id not in user_cache:
                udoc = db.collection('users').document(exp_id).get()
                user_cache[exp_id] = udoc.to_dict() if udoc.exists else {}
            u = user_cache[exp_id]
            data['exporter_name'] = u.get('name', f'Exporter #{exp_id}')
            data['exporter_company'] = u.get('company', '')
            data['exporter_state'] = u.get('state', '')
            data['exporter_rating'] = u.get('rating', 5.0)
            data['exporter_avatar'] = u.get('avatar', 'EX')
        orders.append(data)

    orders.sort(key=lambda o: o.get('created_at', o.get('date', '')), reverse=True)
    return jsonify(orders)

@app.route('/api/submit_order', methods=['POST'])
def submit_order():
    data = request.json or {}
    exporter_id = str(data.get('exporterId', '')).strip()
    product = str(data.get('product', '')).strip()
    qty = str(data.get('qty', '')).strip()
    destination = str(data.get('destination', '')).strip()
    category = str(data.get('category', 'agriculture')).strip()

    if not exporter_id or not product or not qty:
        return jsonify({"success": False, "message": "Exporter, product, and quantity are required"}), 400

    exporter_doc = db.collection('users').document(exporter_id).get()
    exp = exporter_doc.to_dict() if exporter_doc.exists else {}

    now = datetime.datetime.now(datetime.timezone.utc)
    new_order = {
        "exporter_id": exporter_id,
        "exporter_name": exp.get('name', f'Exporter #{exporter_id}'),
        "exporter_company": exp.get('company', ''),
        "exporter_state": exp.get('state', ''),
        "exporter_rating": exp.get('rating', 5.0),
        "exporter_avatar": exp.get('avatar', 'EX'),
        "product": product,
        "qty": qty,
        "destination": destination or 'Global',
        "category": category or exp.get('category', 'agriculture'),
        "status": "Confirmed",
        "date": now.strftime("%Y-%m-%d"),
        "created_at": now.isoformat(),
    }

    doc_ref = db.collection('orders').document()
    new_order['id'] = doc_ref.id
    doc_ref.set(new_order)

    return jsonify({"success": True, "message": "Export order created successfully!", "order": new_order})

@app.route('/api/stats')
def get_stats():
    return jsonify(STATS_DATA)

_TRANSLATE_CACHE = {}

def _translate_one(text, target):
    key = (target, text)
    if key in _TRANSLATE_CACHE:
        return _TRANSLATE_CACHE[key]
    try:
        q = urllib.parse.quote(text)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl={target}&dt=t&q={q}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        translated = "".join(part[0] for part in (data[0] or []) if part and part[0]) or text
        _TRANSLATE_CACHE[key] = translated
        return translated
    except Exception:
        return text

@app.route('/api/translate', methods=['POST'])
def translate_texts():
    data = request.json or {}
    target = str(data.get('target', 'en')).strip().lower()
    texts = data.get('texts', [])
    if target not in ('te', 'hi') or not isinstance(texts, list):
        return jsonify({"success": True, "translations": {}})

    unique_texts = [str(t) for t in dict.fromkeys(texts) if str(t).strip()][:80]
    translations = {}
    uncached = []
    for txt in unique_texts:
        if (target, txt) in _TRANSLATE_CACHE:
            translations[txt] = _TRANSLATE_CACHE[(target, txt)]
        else:
            uncached.append(txt)

    if uncached:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(_translate_one, txt, target): txt for txt in uncached}
            for fut in as_completed(futs):
                orig = futs[fut]
                translations[orig] = fut.result()

    return jsonify({"success": True, "translations": translations})

@app.route('/api/tariffs')
def get_tariffs():
    force_refresh = request.args.get('refresh', '').lower() in ('1', 'true', 'yes')
    country = request.args.get('country')
    payload = get_tariffs_payload(force_refresh=force_refresh)
    if country and country in payload.get('countries', {}):
        return jsonify({
            "success": True,
            "cached": payload.get("cached", False),
            "fetchedAt": payload.get("fetchedAt"),
            "country": payload["countries"][country],
            "fx": payload.get("fx"),
        })
    return jsonify(payload)

@app.route('/api/tariffs/lookup')
def tariffs_lookup():
    query = request.args.get('q', '')
    market = request.args.get('market', 'uk')
    result = lookup_live_tariff(query, market=market)
    status_code = 200 if result.get('success') else 400
    return jsonify(result), status_code

@app.route('/api/ais/vessels')
def ais_vessels():
    q = request.args.get('q', '')
    vessel_filter = request.args.get('type', 'cargo')
    underway_only = request.args.get('underway', '').lower() in ('1', 'true', 'yes')
    force_refresh = request.args.get('refresh', '').lower() in ('1', 'true', 'yes')
    limit = request.args.get('limit', 60)
    result = get_ais_vessels(
        query=q,
        vessel_filter=vessel_filter,
        underway_only=underway_only,
        limit=limit,
        force_refresh=force_refresh,
    )
    status_code = 200 if result.get('success') else 502
    return jsonify(result), status_code

@app.route('/api/orders/<order_id>/assign_vessel', methods=['PUT'])
def assign_vessel_to_order(order_id):
    data = request.json or {}
    mmsi = str(data.get('mmsi', '')).strip()
    vessel_name = str(data.get('vesselName', '')).strip()
    if not mmsi:
        return jsonify({"success": False, "message": "MMSI is required"}), 400
    order_ref = db.collection('orders').document(str(order_id))
    if not order_ref.get().exists:
        return jsonify({"success": False, "message": "Order not found"}), 404
    order_ref.update({
        "vessel_mmsi": mmsi,
        "vessel_name": vessel_name or f"MMSI {mmsi}",
    })
    return jsonify({"success": True, "message": "Vessel assigned to export order"})

@app.route('/api/import_request', methods=['POST'])
def import_request():
    data = request.json
    
    exporter_id = str(data.get('exporterId'))
    exporter_doc = db.collection('users').document(exporter_id).get()
    exporter_name = exporter_doc.to_dict().get('name') if exporter_doc.exists else f'Exporter #{exporter_id}'
    
    new_req = {
        "importer_id": str(data.get('importerId')),
        "exporter_id": exporter_id,
        "importer_name": data.get('importerName'),
        "exporter_name": exporter_name,
        "product": data.get('product'),
        "qty": data.get('qty'),
        "status": "Pending",
        "date": datetime.datetime.now().strftime("%Y-%m-%d")
    }
    
    doc_ref = db.collection('import_requests').document()
    new_req['id'] = doc_ref.id
    doc_ref.set(new_req)
    
    return jsonify({"success": True, "message": "Import request sent successfully!"})

@app.route('/api/import_requests/exporter/<exporter_id>')
def get_exporter_requests(exporter_id):
    docs = db.collection('import_requests').where('exporter_id', '==', str(exporter_id)).stream()
    return jsonify([{**d.to_dict(), 'id': d.id} for d in docs])

@app.route('/api/import_requests/importer/<importer_id>')
def get_importer_requests(importer_id):
    docs = db.collection('import_requests').where('importer_id', '==', str(importer_id)).stream()
    return jsonify([{**d.to_dict(), 'id': d.id} for d in docs])

@app.route('/api/import_request/<req_id>/status', methods=['PUT'])
def update_request_status(req_id):
    new_status = request.json.get('status')
    req_ref = db.collection('import_requests').document(str(req_id))
    if req_ref.get().exists:
        req_ref.update({'status': new_status})
        return jsonify({"success": True, "message": f"Request {new_status}"})
    return jsonify({"success": False, "message": "Request not found"}), 404

@app.route('/api/schedule_meet', methods=['POST'])
def schedule_meet():
    data = request.json
    req_id = str(data.get('requestId'))
    
    req_doc = db.collection('import_requests').document(req_id).get()
    if not req_doc.exists or req_doc.to_dict().get('status') != 'Accepted':
        return jsonify({"success": False, "message": "Request not found or not accepted"}), 400

    req_data = req_doc.to_dict()
    meeting = {
        "request_id": req_id,
        "importer_id": req_data.get('importer_id'),
        "exporter_id": req_data.get('exporter_id'),
        "importer_name": req_data.get('importer_name'),
        "exporter_name": req_data.get('exporter_name'),
        "product": req_data.get('product'),
        "date": data.get('date'),
        "time": data.get('time'),
        "notes": data.get('notes', ''),
        "scheduled_on": datetime.datetime.now().strftime("%Y-%m-%d")
    }
    
    doc_ref = db.collection('meetings').document()
    meeting['id'] = doc_ref.id
    doc_ref.set(meeting)
    
    return jsonify({"success": True, "message": "Meeting scheduled successfully!", "meeting": meeting})

@app.route('/api/meetings/importer/<importer_id>')
def get_importer_meetings(importer_id):
    docs = db.collection('meetings').where('importer_id', '==', str(importer_id)).stream()
    meetings = []
    for d in docs:
        m = d.to_dict()
        m['id'] = d.id
        exp_doc = db.collection('users').document(m['exporter_id']).get()
        if exp_doc.exists:
            exp_data = exp_doc.to_dict()
            m['exporter_email'] = exp_data.get('email', 'N/A')
            m['exporter_phone'] = exp_data.get('phone', 'N/A')
        meetings.append(m)
    return jsonify(meetings)

@app.route('/api/meetings/exporter/<exporter_id>')
def get_exporter_meetings(exporter_id):
    docs = db.collection('meetings').where('exporter_id', '==', str(exporter_id)).stream()
    meetings = []
    for d in docs:
        m = d.to_dict()
        m['id'] = d.id
        imp_doc = db.collection('users').document(m['importer_id']).get()
        if imp_doc.exists:
            imp_data = imp_doc.to_dict()
            m['importer_email'] = imp_data.get('email', 'N/A')
            m['importer_phone'] = imp_data.get('phone', 'N/A')
        meetings.append(m)
    return jsonify(meetings)
@app.route('/api/chat', methods=['POST'])
def auto_chat():
    data = request.json or {}
    user_message = str(data.get('message', '')).strip()
    history = data.get('history', [])
    user_ctx = data.get('user')
    if not user_message:
        return jsonify({"success": False, "message": "No message provided"}), 400

    try:
        result = ask_tradebot(
            user_message,
            history=history,
            db=globals().get('db'),
            stats_data=STATS_DATA,
            user_ctx=user_ctx,
        )
        return jsonify(result)
    except Exception as e:
        print("Ollama Error:", str(e))
        return jsonify({"success": False, "message": "Failed to connect to Local AI model."}), 500

@app.route('/api/seed', methods=['POST'])
def seed_db():
    users_ref = db.collection('users')
    if len(list(users_ref.limit(1).stream())) > 0:
        return jsonify({"message": "DB already seeded"})
    
    EXPORTER_PROFILES = [
        {"name": "Rajesh Kumar", "company": "GoldenGrain Exports", "product": "Basmati Rice",
         "category": "agriculture", "license": "LIC****1234", "state": "Punjab", "rating": 4.8,
         "avatar": "RK", "speciality": "Paddy - Basmati", "password": "password123",
         "email": "rajesh@gmail.com", "phone": "+91 98765 43210", "role": "exporter"},
        {"name": "Priya Sharma", "company": "SpiceRoute Ltd", "product": "Spices",
         "category": "agriculture", "license": "LIC****5678", "state": "Kerala", "rating": 4.6,
         "avatar": "PS", "speciality": "Spices - Turmeric", "password": "password123",
         "email": "priya@gmail.com", "phone": "+91 91234 56789", "role": "exporter"},
        {"name": "Mohammed Ali", "company": "TechExport Co", "product": "Mobile Phones",
         "category": "manufacture", "license": "LIC****9012", "state": "Maharashtra", "rating": 4.7,
         "avatar": "MA", "speciality": "Mobiles - Samsung", "password": "password123",
         "email": "mohammed@gmail.com", "phone": "+91 87654 32109", "role": "exporter"},
        {"name": "Sunita Patel", "company": "CleanCare Exports", "product": "Soaps",
         "category": "manufacture", "license": "LIC****3456", "state": "Gujarat", "rating": 4.5,
         "avatar": "SP", "speciality": "Soaps - Herbal", "password": "password123",
         "email": "sunita@gmail.com", "phone": "+91 76543 21098", "role": "exporter"},
    ]
    IMPORTER_PROFILES = [
        {"name": "Global Traders Inc", "email": "global@gmail.com", "role": "importer",
         "password": "password123", "phone": "+1 415 555 0101", "company": "Global Traders Inc"},
    ]
    for p in EXPORTER_PROFILES + IMPORTER_PROFILES:
        doc = users_ref.document()
        p['id'] = doc.id
        doc.set(p)
        
    return jsonify({"message": "Seeded database successfully"})

@app.route('/api/admin/users')
def admin_get_users():
    users = []
    for doc in db.collection('users').stream():
        data = doc.to_dict()
        data['id'] = doc.id
        if 'password' in data: del data['password']
        users.append(data)
    return jsonify(users)

@app.route('/api/admin/requests')
def admin_get_requests():
    docs = db.collection('import_requests').stream()
    return jsonify([{**d.to_dict(), 'id': d.id} for d in docs])

@app.route('/api/admin/meetings')
def admin_get_meetings():
    docs = db.collection('meetings').stream()
    return jsonify([{**d.to_dict(), 'id': d.id} for d in docs])

@app.route('/api/admin/user/<user_id>', methods=['PUT'])
def admin_update_user(user_id):
    data = request.json
    user_ref = db.collection('users').document(str(user_id))
    if not user_ref.get().exists:
        return jsonify({"success": False, "message": "User not found"}), 404
    if 'password' in data: del data['password']
    if 'id' in data: del data['id']
    user_ref.update(data)
    return jsonify({"success": True, "message": "User updated"})

@app.route('/api/admin/user/<user_id>', methods=['DELETE'])
def admin_delete_user(user_id):
    user_ref = db.collection('users').document(str(user_id))
    if not user_ref.get().exists:
        return jsonify({"success": False, "message": "User not found"}), 404
    user_ref.delete()
    return jsonify({"success": True, "message": "User deleted"})

@app.route('/api/admin/create_user', methods=['POST'])
def admin_create_user():
    import firebase_admin.auth as fb_auth
    data = request.json
    email = data.get('email')
    password = data.get('password', 'TradeConnect@2024')
    role = data.get('role', 'importer')

    try:
        # Create Firebase Auth user
        fb_user = fb_auth.create_user(email=email, password=password)
        uid = fb_user.uid
    except Exception as e:
        return jsonify({"success": False, "message": f"Auth creation failed: {str(e)}"}), 400

    new_profile = {
        "name": data.get('name', ''),
        "company": data.get('company', ''),
        "email": email,
        "role": role,
        "phone": data.get('phone', ''),
        "license": data.get('license', ''),
    }

    if role == 'exporter':
        name = data.get('name', 'User')
        avatar = "".join([n[0] for n in name.split() if n]).upper()[:2]
        new_profile.update({
            "product": data.get('product', 'Various'),
            "category": data.get('category', 'agriculture'),
            "state": data.get('state', ''),
            "rating": float(data.get('rating', 5.0)),
            "avatar": avatar,
            "speciality": data.get('speciality', 'New Exporter'),
        })

    db.collection('users').document(uid).set(new_profile)
    new_profile['id'] = uid
    return jsonify({"success": True, "user": new_profile})

if __name__ == '__main__':
    app.run(debug=True, port=5000)
