import os
import tempfile

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["DEVICE_KEY"] = "k123"

import app as A  # noqa: E402

c = A.app.test_client()
H = {"X-API-Key": "k123"}


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        raise SystemExit(1)


r = c.get("/")
check("dashboard page loads", r.status_code == 200 and b"Smart medicine dispenser" in r.data)

r = c.post("/api/schedule", json={"medicine": "Paracetamol", "slot": 1, "time": "08:00", "stock": 4})
check("add dose", r.status_code == 201)
r = c.post("/api/schedule", json={"medicine": "Paracetamol", "slot": 1, "time": "20:00"})
check("add 2nd time without stock", r.status_code == 201)
r = c.post("/api/schedule", json={"medicine": "Other", "slot": 1, "time": "09:00", "stock": 1})
check("slot conflict 409", r.status_code == 409)
r = c.post("/api/schedule", json={"medicine": "X", "slot": 9, "time": "09:00", "stock": 1})
check("bad slot rejected", r.status_code == 400)
r = c.post("/api/schedule", json={"medicine": "X", "slot": 2, "time": "25:00", "stock": 1})
check("bad time rejected", r.status_code == 400)

r = c.get("/api/device/schedule")
check("device without key 401", r.status_code == 401)
r = c.get("/api/device/schedule", headers=H)
d = r.get_json()
check("device schedule", r.status_code == 200 and d["changed"] and d["count"] == 2)
ver = d["version"]
r = c.get("/api/device/schedule?version=%d" % ver, headers=H)
check("unchanged version", r.get_json()["changed"] is False)
dose = d["doses"][0]

r = c.post("/api/device/event", headers=H, json={"dose_id": dose["id"], "status": "due"})
check("due event", r.status_code == 200 and not r.get_json()["duplicate"])
r = c.post("/api/device/event", headers=H, json={"dose_id": dose["id"], "status": "due"})
check("due event is idempotent", r.get_json()["duplicate"] is True)
r = c.post("/api/device/event", headers=H, json={"dose_id": dose["id"], "status": "taken", "via": "ir"})
check("taken reduces stock", r.get_json()["stock"] == 3)
r = c.post("/api/device/event", headers=H, json={"dose_id": dose["id"], "status": "missed"})
check("late missed ignored after taken", r.get_json()["duplicate"] is True)
r = c.post("/api/device/event", headers=H, json={"dose_id": 9999, "status": "taken"})
check("unknown dose 404 with resync", r.status_code == 404 and r.get_json()["resync"])
r = c.post("/api/device/event", headers=H, json={"dose_id": dose["id"], "status": "bogus"})
check("bad status 400", r.status_code == 400)

d2 = d["doses"][1]
r = c.post("/api/device/event", headers=H, json={"dose_id": d2["id"], "status": "missed"})
check("missed event", r.status_code == 200 and not r.get_json()["duplicate"])

s = c.get("/api/status").get_json()
check("status device online", s["device"]["online"] is True)
check("status adherence 50%", s["adherence"]["percent"] == 50)
check("low stock flagged", s["slots"][0]["low"] is True)
kinds = [a["kind"] for a in s["alerts"]]
check("alerts logged", {"due", "taken", "missed", "low_stock"} <= set(kinds))
check("logs endpoint", len(c.get("/api/logs").get_json()) == 3)

r = c.post("/api/schedule/bulk", json={"items": [
    {"medicine": "A", "slot": 2, "times": ["08:00", "14:00"], "stock": 5},
    {"medicine": "B", "slot": 3, "times": ["21:00"], "stock": 5}]})
check("bulk save", r.status_code == 201)
r = c.post("/api/schedule/bulk", json={"items": [{"medicine": "Z", "slot": 4, "times": ["bad"], "stock": 5}]})
check("bulk bad rejected", r.status_code == 400)
check("bad bulk left no half-saved slot", c.get("/api/status").get_json()["slots"][3]["medicine"] is None)

r = c.delete("/api/slot/2")
check("delete slot", r.status_code == 200)
r = c.post("/api/scan")
check("scan without key 503", r.status_code == 503)
check("times from frequency", A.times_from_frequency("BD") == ["08:00", "20:00"]
      and A.times_from_frequency("1-0-1") == ["08:00", "20:00"])
print("ALL PASSED")
