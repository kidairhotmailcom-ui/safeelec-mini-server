import unittest
from unittest.mock import patch
import main, service_center

class ServiceCenterTests(unittest.TestCase):
 def setUp(self):
  self.client=main.app.test_client()
  self.before={k:list(v) for k,v in main.app.before_request_funcs.items()}
  main.app.before_request_funcs[None]=[]
 def tearDown(self):
  main.app.before_request_funcs.clear(); main.app.before_request_funcs.update(self.before)
 def customer(self):
  with self.client.session_transaction() as s:s.update(username="cust0891",cust_id="CUST-0891",name="Customer")
 def technician(self):
  with self.client.session_transaction() as s:s.update(username="tech01",cust_id="STAFF",service_staff_role="technician",name="Tech")
 def admin(self):
  with self.client.session_transaction() as s:s.update(username="admin",cust_id="ALL",name="Admin")
 def test_customer_ticket_uses_session_tenant_not_payload(self):
  self.customer()
  with patch.object(service_center,"_db",return_value=[{"id":"ticket"}]) as db:
   r=self.client.post("/api/service-center/tickets",json={"customer_id":"CUST-0002","subject":"เสีย","description":"ไม่ทำงาน"})
  self.assertEqual(r.status_code,201); self.assertEqual(db.call_args.args[3]["customer_id"],"CUST-0891")
 def test_customer_cannot_attach_another_customers_device_to_ticket(self):
  self.customer()
  with patch.object(service_center,"_db",return_value=[]) as db:
   r=self.client.post("/api/service-center/tickets",json={"device_id":"SAFE-OTHER","subject":"เสีย","description":"ไม่ทำงาน"})
  self.assertEqual(r.status_code,403)
  self.assertEqual(db.call_args.args[2]["customer_id"],"eq.CUST-0891")
 def test_customer_ticket_list_is_tenant_scoped_and_hides_internal_notes(self):
  self.customer()
  with patch.object(service_center,"_db",return_value=[]) as db:r=self.client.get("/api/service-center/tickets")
  self.assertEqual(r.status_code,200); self.assertEqual(db.call_args.args[2]["customer_id"],"eq.CUST-0891")
  self.assertNotIn("internal_notes",db.call_args.args[2]["select"])
 def test_customer_cannot_create_staff(self):
  self.customer(); r=self.client.post("/api/service-center/staff",json={})
  self.assertEqual(r.status_code,403)
 def test_customer_ai_cannot_read_internal_knowledge(self):
  self.customer()
  with patch.object(service_center,"_db",return_value=[]) as db:r=self.client.post("/api/service-center/ai/ask",json={"question":"อุปกรณ์เสียทำอย่างไร"})
  self.assertEqual(r.status_code,200); self.assertEqual(db.call_args.args[2]["audience"],"in.(customer,both)")
  self.assertTrue(r.get_json()["handoff"])
 def test_technician_can_record_replacement_part(self):
  self.technician()
  with patch.object(service_center,"_db",return_value=[{"id":"part"}]) as db:
   r=self.client.post("/api/service-center/parts",json={"item_name":"Power supply","quantity":2,"estimated_unit_cost":150,"reason":"เสีย"})
  self.assertEqual(r.status_code,201); self.assertEqual(db.call_args.args[3]["quantity"],2)
 def test_technician_role_is_not_promoted_to_admin(self):
  with main.app.test_request_context():
   service_center.session.update(username="tech01",cust_id="STAFF",service_staff_role="technician",name="Tech")
   self.assertEqual(service_center._role(),"technician")
 def test_customer_cannot_record_parts(self):
  self.customer(); r=self.client.post("/api/service-center/parts",json={"item_name":"Relay","reason":"เสีย"})
  self.assertEqual(r.status_code,403)
 def test_invalid_ticket_status_rejected(self):
  self.admin(); r=self.client.patch("/api/service-center/tickets/123e4567-e89b-12d3-a456-426614174000",json={"status":"bad"})
  self.assertEqual(r.status_code,400)
 def test_dashboard_full_tab_restores_full_view(self):
  self.customer()
  with patch.object(main,"sync_safe_elec_device_registry"):
   r=self.client.get("/dashboard")
  self.assertEqual(r.status_code,200)
  self.assertIn(b'id="tab-full" onclick="setView(\'full\')"',r.data)
  self.assertNotIn(b'href="/service-center"',r.data)

if __name__=="__main__":unittest.main()
