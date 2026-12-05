"""SAFE-ELEC shared service center APIs and customer/staff portal."""
import os, re
from datetime import datetime, timezone
from uuid import UUID
import requests
from flask import Blueprint, jsonify, redirect, render_template_string, request, session
from werkzeug.security import check_password_hash, generate_password_hash

service_center_bp = Blueprint("safe_elec_service_center", __name__)
URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
ROLES = {"customer_service", "technician"}
DEPARTMENTS = ROLES
STATUSES = {"new", "triaged", "in_progress", "waiting_parts", "resolved", "closed"}

def _db(method, table, params=None, payload=None, prefer=None):
    if not URL or not KEY: raise RuntimeError("STORAGE_UNAVAILABLE")
    headers = {"apikey": KEY, "Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    if prefer: headers["Prefer"] = prefer
    r = requests.request(method, f"{URL}/rest/v1/{table}", headers=headers,
                         params=params, json=payload, timeout=10)
    r.raise_for_status()
    return r.json() if r.content else []

def _logged(): return bool(session.get("username"))
def _customer(): return str(session.get("cust_id") or "").strip()
def _admin(): return _customer() == "ALL"
def _role():
    if _admin(): return "admin"
    role = str(session.get("service_staff_role") or "")
    return role if role in ROLES else ""
def _text(v, n): return str(v or "").strip()[:n]
def _err(code, status): return jsonify({"ok": False, "error": code}), status
def _staff(roles=None):
    if not _logged(): return _err("AUTH_REQUIRED", 401)
    role = _role()
    if not role: return _err("STAFF_ACCESS_REQUIRED", 403)
    if roles and role != "admin" and role not in roles: return _err("DEPARTMENT_ACCESS_REQUIRED", 403)
    return None

@service_center_bp.get("/service-center")
def page():
    if not _logged(): return redirect("/login")
    return render_template_string(PAGE, staff=bool(_role()), admin=_admin(),
        role=_role(), name=session.get("name") or session.get("username"))

@service_center_bp.route("/service-center/staff/login", methods=["GET","POST"])
def staff_login():
    if request.method == "GET": return render_template_string(LOGIN, error="")
    u, p = _text(request.form.get("username"),80), str(request.form.get("password") or "")
    try:
        rows = _db("GET","safe_elec_service_staff",{"username":"eq."+u,"is_active":"eq.true",
            "select":"username,password_hash,display_name,department","limit":"1"})
        if not rows or not check_password_hash(rows[0]["password_hash"],p) or rows[0]["department"] not in ROLES:
            return render_template_string(LOGIN,error="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"),401
        x=rows[0]; session.clear(); session.update(username=x["username"],name=x["display_name"],
            service_staff_role=x["department"],cust_id="STAFF")
        return redirect("/service-center")
    except Exception as e:
        print("[SAFE-ELEC] staff login:",type(e).__name__)
        return render_template_string(LOGIN,error="ระบบเข้าสู่ระบบยังไม่พร้อม"),503

@service_center_bp.get("/service-center/staff/logout")
def staff_logout():
    if not _role(): return redirect("/login")
    session.clear(); return redirect("/login")

@service_center_bp.post("/api/service-center/staff")
def create_staff():
    denied=_staff()
    if denied: return denied
    if not _admin(): return _err("ADMIN_REQUIRED",403)
    d=request.get_json(silent=True) or {}
    u=_text(d.get("username"),80); name=_text(d.get("display_name"),120)
    pw=str(d.get("password") or ""); dept=_text(d.get("department"),40)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}",u): return _err("INVALID_USERNAME",400)
    if len(pw)<12: return _err("PASSWORD_MUST_BE_AT_LEAST_12_CHARACTERS",400)
    if not name or dept not in ROLES: return _err("INVALID_STAFF_PROFILE",400)
    try:
        rows=_db("POST","safe_elec_service_staff",{"on_conflict":"username"},
            {"username":u,"password_hash":generate_password_hash(pw),"display_name":name,
             "department":dept,"is_active":True,"updated_at":datetime.now(timezone.utc).isoformat()},
            "resolution=merge-duplicates,return=representation")
        return jsonify(ok=True,staff={k:rows[0][k] for k in ("username","display_name","department")}),201
    except Exception as e:
        print("[SAFE-ELEC] staff create:",type(e).__name__); return _err("STAFF_SAVE_FAILED",503)

@service_center_bp.route("/api/service-center/tickets",methods=["GET","POST"])
def tickets():
    if not _logged(): return _err("AUTH_REQUIRED",401)
    role=_role()
    if request.method=="GET":
        if not role and not _customer(): return _err("CUSTOMER_SCOPE_REQUIRED",403)
        cols=("id,customer_id,device_id,subject,description,issue_type,priority,status,assigned_department,diagnosis,internal_notes,created_by,created_at,updated_at"
              if role else "id,device_id,subject,description,issue_type,priority,status,created_at,updated_at")
        params={"select":cols,"order":"created_at.desc","limit":"100"}
        if not role: params["customer_id"]="eq."+_customer()
        try: return jsonify(ok=True,tickets=_db("GET","safe_elec_service_tickets",params))
        except Exception as e:
            print("[SAFE-ELEC] tickets read:",type(e).__name__); return _err("TICKET_READ_FAILED",503)
    d=request.get_json(silent=True) or {}
    cid=_text(d.get("customer_id"),80) if role else _customer()
    if not cid or cid=="ALL": return _err("CUSTOMER_SCOPE_REQUIRED",400)
    subject,desc=_text(d.get("subject"),160),_text(d.get("description"),5000)
    kind=_text(d.get("issue_type"),40) or "general"; priority=_text(d.get("priority"),20) or "normal"
    if not subject or not desc: return _err("SUBJECT_AND_DESCRIPTION_REQUIRED",400)
    if kind not in {"general","device_failure","power","sensor","relay","other"}: return _err("INVALID_ISSUE_TYPE",400)
    if priority not in {"low","normal","high","urgent"}: return _err("INVALID_PRIORITY",400)
    device_id=_text(d.get("device_id"),100) or None
    if device_id and not role:
        try:
            owned=_db("GET","safe_elec_devices",{"device_id":"eq."+device_id,
                "customer_id":"eq."+cid,"select":"device_id","limit":"1"})
            if not owned: return _err("DEVICE_OUTSIDE_CUSTOMER_SCOPE",403)
        except Exception as e:
            print("[SAFE-ELEC] ticket device scope check:",type(e).__name__)
            return _err("DEVICE_SCOPE_CHECK_FAILED",503)
    payload={"customer_id":cid,"device_id":device_id,
        "subject":subject,"description":desc,"issue_type":kind,"priority":priority,
        "status":"new","assigned_department":"technician" if role=="technician" else "customer_service",
        "created_by":_text(session.get("username"),80)}
    try:
        rows=_db("POST","safe_elec_service_tickets",{},payload,"return=representation")
        return jsonify(ok=True,ticket=rows[0]),201
    except Exception as e:
        print("[SAFE-ELEC] ticket create:",type(e).__name__); return _err("TICKET_CREATE_FAILED",503)

@service_center_bp.patch("/api/service-center/tickets/<ticket_id>")
def update_ticket(ticket_id):
    denied=_staff()
    if denied: return denied
    try: UUID(ticket_id)
    except (ValueError,TypeError): return _err("INVALID_TICKET_ID",400)
    d=request.get_json(silent=True) or {}; patch={"updated_at":datetime.now(timezone.utc).isoformat()}
    if "status" in d:
        if d["status"] not in STATUSES: return _err("INVALID_STATUS",400)
        patch["status"]=d["status"]
    if "assigned_department" in d:
        if d["assigned_department"] not in DEPARTMENTS: return _err("INVALID_DEPARTMENT",400)
        patch["assigned_department"]=d["assigned_department"]
    if "diagnosis" in d:
        if _role() not in {"technician","admin"}: return _err("TECHNICIAN_ACCESS_REQUIRED",403)
        patch["diagnosis"]=_text(d["diagnosis"],5000)
    if "internal_notes" in d: patch["internal_notes"]=_text(d["internal_notes"],5000)
    if len(patch)==1: return _err("NO_UPDATABLE_FIELDS",400)
    try:
        rows=_db("PATCH","safe_elec_service_tickets",{"id":"eq."+ticket_id},patch,"return=representation")
        return (jsonify(ok=True,ticket=rows[0]) if rows else _err("TICKET_NOT_FOUND",404))
    except Exception as e:
        print("[SAFE-ELEC] ticket update:",type(e).__name__); return _err("TICKET_UPDATE_FAILED",503)

@service_center_bp.route("/api/service-center/knowledge",methods=["GET","POST"])
def knowledge():
    if not _logged(): return _err("AUTH_REQUIRED",401)
    role=_role()
    if request.method=="GET":
        params={"select":"id,category,title,answer,keywords,audience,updated_at",
                "published":"eq.true","order":"updated_at.desc","limit":"200"}
        if not role: params["audience"]="in.(customer,both)"
        try: return jsonify(ok=True,articles=_db("GET","safe_elec_service_knowledge",params))
        except Exception as e:
            print("[SAFE-ELEC] knowledge read:",type(e).__name__); return _err("KNOWLEDGE_READ_FAILED",503)
    denied=_staff()
    if denied: return denied
    d=request.get_json(silent=True) or {}; title=_text(d.get("title"),180); answer=_text(d.get("answer"),10000)
    audience=_text(d.get("audience"),20) or "both"; keywords=d.get("keywords") if isinstance(d.get("keywords"),list) else []
    keywords=[_text(x,60) for x in keywords[:30] if _text(x,60)]
    if not title or not answer or audience not in {"customer","internal","both"}: return _err("INVALID_KNOWLEDGE_ARTICLE",400)
    try:
        rows=_db("POST","safe_elec_service_knowledge",{},{"title":title,"answer":answer,
            "category":_text(d.get("category"),60) or "general","keywords":keywords,
            "audience":audience,"published":True,"created_by":_text(session.get("username"),80)},"return=representation")
        return jsonify(ok=True,article=rows[0]),201
    except Exception as e:
        print("[SAFE-ELEC] knowledge save:",type(e).__name__); return _err("KNOWLEDGE_SAVE_FAILED",503)

@service_center_bp.post("/api/service-center/ai/ask")
def ask():
    if not _logged(): return _err("AUTH_REQUIRED",401)
    question=_text((request.get_json(silent=True) or {}).get("question"),1000)
    if len(question)<3: return _err("QUESTION_TOO_SHORT",400)
    params={"select":"id,title,answer,keywords,audience","published":"eq.true","limit":"200"}
    if not _role(): params["audience"]="in.(customer,both)"
    try:
        rows=_db("GET","safe_elec_service_knowledge",params)
        terms=set(re.findall(r"[\wก-๙-]{2,}",question.lower())); ranked=[]
        for x in rows:
            text=" ".join([x.get("title",""),x.get("answer","")]+(x.get("keywords") or [])).lower()
            score=sum(1 for t in terms if t in text)
            if score: ranked.append((score,x))
        ranked.sort(key=lambda x:x[0],reverse=True)
        if not ranked:
            return jsonify(ok=True,answered=False,
                answer="ยังไม่พบคำตอบที่ยืนยันได้จากฐานความรู้ SAFE-ELEC ระบบจะไม่เดาคำตอบ กรุณาส่งเรื่องให้ฝ่ายบริการลูกค้าหรือฝ่ายช่างตรวจสอบ",
                sources=[],handoff=True)
        return jsonify(ok=True,answered=True,answer=ranked[0][1]["answer"],
            sources=[{"id":x["id"],"title":x["title"]} for _,x in ranked[:3]],handoff=False)
    except Exception as e:
        print("[SAFE-ELEC] AI knowledge lookup:",type(e).__name__); return _err("AI_KNOWLEDGE_UNAVAILABLE",503)

@service_center_bp.route("/api/service-center/parts",methods=["GET","POST"])
def parts():
    denied=_staff()
    if denied: return denied
    if request.method=="GET":
        try:
            return jsonify(ok=True,parts=_db("GET","safe_elec_service_parts",{
                "select":"id,ticket_id,customer_id,part_number,item_name,model,quantity,unit,estimated_unit_cost,supplier,reason,status,created_by,created_at,updated_at",
                "order":"created_at.desc","limit":"200"}))
        except Exception as e:
            print("[SAFE-ELEC] parts read:",type(e).__name__); return _err("PARTS_READ_FAILED",503)
    if _role() not in {"technician","admin"}: return _err("TECHNICIAN_ACCESS_REQUIRED",403)
    d=request.get_json(silent=True) or {}; name=_text(d.get("item_name"),180); reason=_text(d.get("reason"),2000)
    try: qty=int(d.get("quantity",1)); cost=float(d.get("estimated_unit_cost",0) or 0)
    except (TypeError,ValueError): return _err("INVALID_QUANTITY_OR_COST",400)
    if not name or not reason or not 1<=qty<=100000 or cost<0: return _err("INVALID_PART_REQUEST",400)
    ticket=_text(d.get("ticket_id"),36) or None; cid=None
    if ticket:
        try: UUID(ticket)
        except ValueError: return _err("INVALID_TICKET_ID",400)
        try:
            found=_db("GET","safe_elec_service_tickets",{"id":"eq."+ticket,"select":"id,customer_id","limit":"1"})
            if not found: return _err("TICKET_NOT_FOUND",404)
            cid=found[0]["customer_id"]
        except Exception as e:
            print("[SAFE-ELEC] part ticket lookup:",type(e).__name__); return _err("TICKET_LOOKUP_FAILED",503)
    payload={"ticket_id":ticket,"customer_id":cid,"part_number":_text(d.get("part_number"),100) or None,
        "item_name":name,"model":_text(d.get("model"),120) or None,"quantity":qty,
        "unit":_text(d.get("unit"),30) or "ชิ้น","estimated_unit_cost":cost,
        "supplier":_text(d.get("supplier"),180) or None,"reason":reason,
        "status":"requested","created_by":_text(session.get("username"),80)}
    try:
        rows=_db("POST","safe_elec_service_parts",{},payload,"return=representation")
        return jsonify(ok=True,part=rows[0]),201
    except Exception as e:
        print("[SAFE-ELEC] part request save:",type(e).__name__); return _err("PART_REQUEST_SAVE_FAILED",503)

PAGE = r"""<!doctype html><html lang="th"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SAFE-ELEC ศูนย์บริการ</title><style>
*{box-sizing:border-box}body{margin:0;padding:18px;background:#10182b;color:#eef4ff;font:16px system-ui,'Noto Sans Thai',sans-serif}main{max-width:900px;margin:auto}
h1{color:#7dd3fc}h2{font-size:19px}.muted{color:#a9bad3;font-size:13px}.card{background:#1b2945;border:1px solid #344867;border-radius:14px;padding:16px;margin:14px 0}
input,textarea,select{width:100%;padding:11px;margin:6px 0 12px;border-radius:8px;border:1px solid #506482;background:#101a30;color:white;font:inherit}
button,.link{display:inline-block;padding:10px 14px;border:0;border-radius:8px;background:#35d49a;color:#062b26;font-weight:700;text-decoration:none;cursor:pointer}
.secondary{background:#3b82f6;color:white}.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}.ticket{border-top:1px solid #40516c;padding:12px 0}
</style><main><h1>🎧 SAFE-ELEC ศูนย์บริการลูกค้าและฝ่ายช่าง</h1>
<p class="muted">ฐานข้อมูลกลางร่วมกัน: ฝ่ายบริการ · ฝ่ายช่าง · AI · อะไหล่จัดซื้อ</p>
<p>ผู้ใช้งาน {{name}} {% if staff %}· {{role}}{% else %}· ลูกค้า{% endif %}
<a class="link secondary" href="/dashboard">กลับหน้าอุปกรณ์</a>
{% if staff %}<a class="link" href="/service-center/staff/logout">ออกจากระบบเจ้าหน้าที่</a>{% endif %}</p>
<section class="card"><h2>🤖 ผู้ช่วยตอบคำถามจากฐานความรู้</h2><p class="muted">ตอบจากข้อมูลที่เจ้าหน้าที่บันทึกและตรวจสอบแล้ว หากไม่พบคำตอบจะส่งต่อ ไม่เดาวิธีซ่อมไฟฟ้า</p>
<textarea id="q" rows="3" placeholder="พิมพ์คำถามหรืออาการ"></textarea><button onclick="ask()">ถามผู้ช่วย</button><div id="answer"></div></section>
{% if not staff %}<section class="card"><h2>ติดต่อฝ่ายบริการลูกค้า / แจ้งอุปกรณ์เสีย</h2><form id="ticket">
<div class="row"><label>รหัสอุปกรณ์<input name="device_id" placeholder="เช่น SAFE-001"></label><label>ประเภท<select name="issue_type"><option value="general">สอบถามทั่วไป</option><option value="device_failure">อุปกรณ์เสีย</option><option value="power">ระบบไฟฟ้า</option><option value="sensor">เซ็นเซอร์</option><option value="relay">รีเลย์</option><option value="other">อื่น ๆ</option></select></label></div>
<label>หัวข้อ<input name="subject" required maxlength="160"></label><label>รายละเอียด<textarea name="description" required maxlength="5000"></textarea></label>
<label>ความเร่งด่วน<select name="priority"><option value="normal">ปกติ</option><option value="high">เร่งด่วน</option><option value="urgent">เร่งด่วนมาก</option><option value="low">ไม่เร่งด่วน</option></select></label>
<button>ส่งเรื่องให้ฝ่ายบริการ</button></form><div id="ticket-result"></div></section>{% endif %}
{% if staff %}<section class="card"><h2>งานบริการและงานซ่อม</h2><button onclick="loadTickets()">โหลดรายการ</button><div id="tickets"></div></section>
<section class="card"><h2>ฐานความรู้กลางสำหรับ AI และทุกฝ่าย</h2><form id="knowledge"><label>หัวข้อ<input name="title" required maxlength="180"></label><label>หมวดหมู่<input name="category" value="general"></label><label>คำค้น (คั่นด้วยเครื่องหมายจุลภาค)<input name="keywords"></label><label>กลุ่มผู้ใช้<select name="audience"><option value="both">ลูกค้าและภายใน</option><option value="customer">ลูกค้า</option><option value="internal">ภายในเท่านั้น</option></select></label><label>คำตอบ/ขั้นตอนที่ผ่านการตรวจสอบ<textarea name="answer" required maxlength="10000"></textarea></label><button>บันทึกเข้าฐานความรู้</button></form><div id="knowledge-result"></div></section>
{% if admin %}<section class="card"><h2>เพิ่มบัญชีเจ้าหน้าที่</h2><form id="staff-form"><div class="row"><label>ชื่อผู้ใช้<input name="username" required minlength="3"></label><label>ชื่อแสดงผล<input name="display_name" required></label><label>แผนก<select name="department"><option value="customer_service">ฝ่ายบริการลูกค้า</option><option value="technician">ฝ่ายช่าง</option></select></label><label>รหัสผ่าน (อย่างน้อย 12 ตัว)<input name="password" type="password" minlength="12" required></label></div><button>สร้างบัญชีเจ้าหน้าที่</button></form><div id="staff-result"></div></section>{% endif %}
<section class="card"><h2>บันทึกอุปกรณ์ที่ต้องซื้อมาเปลี่ยน</h2><form id="parts"><div class="row">
<label>รหัสอะไหล่<input name="part_number"></label><label>ชื่ออุปกรณ์<input name="item_name" required></label><label>รุ่น<input name="model"></label>
<label>จำนวน<input name="quantity" type="number" min="1" value="1"></label><label>ราคาต่อหน่วย<input name="estimated_unit_cost" type="number" min="0" step=".01" value="0"></label>
<label>ผู้ขาย<input name="supplier"></label><label>รหัสใบงาน<input name="ticket_id"></label></div>
<label>เหตุผลที่เปลี่ยน<input name="reason" required></label><button>บันทึกรายการจัดซื้อ</button></form><div id="parts-result"></div><div id="parts-list"></div></section>{% endif %}
</main><script>
async function api(url,opt={}){let r=await fetch(url,{credentials:'same-origin',headers:{'Content-Type':'application/json'},...opt}),d=await r.json().catch(()=>({}));if(!r.ok||d.ok===false)throw Error(d.error||('HTTP '+r.status));return d}
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function ask(){let b=document.getElementById('answer');b.textContent='กำลังค้นฐานความรู้...';try{let d=await api('/api/service-center/ai/ask',{method:'POST',body:JSON.stringify({question:document.getElementById('q').value})});b.innerHTML='<p>'+esc(d.answer)+'</p><small>'+d.sources.map(x=>esc(x.title)).join(' · ')+'</small>'+(d.handoff?'<p>กรุณาส่งเรื่องให้เจ้าหน้าที่ตรวจสอบ</p>':'')}catch(e){b.textContent=e.message}}
let tf=document.getElementById('ticket');if(tf)tf.addEventListener('submit',async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(tf));try{let x=await api('/api/service-center/tickets',{method:'POST',body:JSON.stringify(d)});document.getElementById('ticket-result').textContent='รับเรื่องแล้ว เลขที่ '+x.ticket.id;tf.reset()}catch(x){document.getElementById('ticket-result').textContent=x.message}});
async function loadTickets(){let b=document.getElementById('tickets');try{let d=await api('/api/service-center/tickets');b.innerHTML=d.tickets.map(t=>'<div class="ticket"><b>'+esc(t.subject)+'</b> · '+esc(t.status)+' · '+esc(t.assigned_department)+'<p>'+esc(t.customer_id)+' / '+esc(t.device_id||'-')+'</p><p>'+esc(t.description)+'</p><p>วิเคราะห์: '+esc(t.diagnosis||'-')+'</p><p>บันทึกภายใน: '+esc(t.internal_notes||'-')+'</p><button onclick="updateTicket(\''+t.id+'\',\'triaged\')">รับเรื่อง</button> <button onclick="updateTicket(\''+t.id+'\',\'in_progress\')">ดำเนินการ</button> <button onclick="updateTicket(\''+t.id+'\',\'waiting_parts\')">รออะไหล่</button> <button onclick="updateTicket(\''+t.id+'\',\'resolved\')">แก้ไขแล้ว</button></div>').join('')||'ยังไม่มีรายการ'}catch(e){b.textContent=e.message}}
async function updateTicket(id,status){try{await api('/api/service-center/tickets/'+id,{method:'PATCH',body:JSON.stringify({status})});loadTickets()}catch(e){alert(e.message)}}
let kf=document.getElementById('knowledge');if(kf)kf.addEventListener('submit',async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(kf));d.keywords=(d.keywords||'').split(',').map(x=>x.trim()).filter(Boolean);try{await api('/api/service-center/knowledge',{method:'POST',body:JSON.stringify(d)});document.getElementById('knowledge-result').textContent='บันทึกฐานความรู้แล้ว';kf.reset()}catch(x){document.getElementById('knowledge-result').textContent=x.message}});
let sf=document.getElementById('staff-form');if(sf)sf.addEventListener('submit',async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(sf));try{await api('/api/service-center/staff',{method:'POST',body:JSON.stringify(d)});document.getElementById('staff-result').textContent='สร้างบัญชีเจ้าหน้าที่แล้ว';sf.reset()}catch(x){document.getElementById('staff-result').textContent=x.message}});
let pf=document.getElementById('parts');if(pf)pf.addEventListener('submit',async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(pf));d.quantity=Number(d.quantity);d.estimated_unit_cost=Number(d.estimated_unit_cost);try{await api('/api/service-center/parts',{method:'POST',body:JSON.stringify(d)});document.getElementById('parts-result').textContent='บันทึกรายการแล้ว';pf.reset();loadParts()}catch(x){document.getElementById('parts-result').textContent=x.message}});
async function loadParts(){let b=document.getElementById('parts-list');try{let d=await api('/api/service-center/parts');b.innerHTML=d.parts.map(p=>'<div class="ticket">'+esc(p.item_name)+' · '+esc(p.model)+' · '+esc(p.quantity)+' · '+esc(p.status)+'<p>'+esc(p.reason)+'</p></div>').join('')||'ยังไม่มีรายการ'}catch(e){b.textContent=e.message}}
if(document.getElementById('tickets')){loadTickets();loadParts()}
</script></main></html>"""
LOGIN = """<!doctype html><html lang=th><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>เจ้าหน้าที่ SAFE-ELEC</title><style>body{background:#10182b;color:white;font:16px system-ui;max-width:420px;margin:10vh auto;padding:20px}input,button{box-sizing:border-box;width:100%;padding:13px;margin:8px 0;border-radius:8px}input{background:#1b2945;color:white;border:1px solid #506482}button{background:#35d49a;border:0;font-weight:bold}.error{color:#fca5a5}</style><h2>เข้าสู่ระบบเจ้าหน้าที่</h2><p>ฝ่ายบริการลูกค้าและฝ่ายช่าง</p><form method=post><input name=username placeholder='ชื่อผู้ใช้' required><input name=password type=password placeholder='รหัสผ่าน' required><button>เข้าสู่ระบบ</button></form><p class=error>{{error}}</p><a href=/service-center>กลับหน้าศูนย์บริการ</a></html>"""
