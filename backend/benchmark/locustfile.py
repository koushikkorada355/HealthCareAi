"""MediConnect API benchmark — Metric 1 only (before/after comparable).
Endpoints: hospital discovery, doctor listing, appointment availability.
Usage: locust -f locustfile.py --host http://localhost:8002 --users 10 --spawn-rate 2 --run-time 2m --headless
"""
from locust import HttpUser, task, between
import json

class MediConnectUser(HttpUser):
    wait_time = between(0.5, 1.5)

    def on_start(self):
        r = self.client.post("/api/v1/auth/login",
            json={"email": "aarav@example.org", "password": "password123"},
            name="login")
        try:
            tok = r.json().get("access_token", "")
        except Exception:
            tok = ""
        self.token = tok
        self.headers = {"Authorization": f"Bearer {tok}"} if tok else {}

    @task(1)
    def hospitals(self):
        self.client.get("/api/v1/hospitals", headers=self.headers, name="GET /hospitals")

    @task(1)
    def doctors(self):
        self.client.get("/api/v1/doctors", headers=self.headers, name="GET /doctors")

    @task(1)
    def availability(self):
        self.client.get("/api/v1/availability?doctor_id=1&days_ahead=7",
                        headers=self.headers, name="GET /availability")
