# TEMPORARY - removed together with the diagnostic.
import hashlib, hmac, json
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

SECRET = 'whsec-probe'


@override_settings(MODEMPAY_WEBHOOK_SECRET=SECRET)
class WebhookDiagnosticTest(APITestCase):
    def post(self, body, signed_body=None, content_type='application/json'):
        sig = hmac.new(SECRET.encode(), (signed_body or body).encode('utf-8'), hashlib.sha512).hexdigest()
        url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})
        with self.assertLogs('services.gateways.modempay', level='WARNING') as logs:
            self.client.post(url, data=body.encode('utf-8'), content_type=content_type, HTTP_X_MODEM_SIGNATURE=sig)
        return logs.output[0], sig

    def test_raw_body_match_and_no_leaks(self):
        body = json.dumps({'event': 'charge.created', 'payload': {'id': 'x', 'u': 'a/b'}})
        line, sig = self.post(body)
        self.assertIn("'raw_body': True", line)
        self.assertIn("content_type='application/json'", line)
        self.assertIn('non_ascii=False', line)
        for leaked in (SECRET, sig, 'a/b'):
            self.assertNotIn(leaked, line)

    def test_detects_unescaped_unicode_serialization_and_non_ascii(self):
        obj = {'event': 'charge.created', 'payload': {'name': 'Dalasi — D5', 'id': 'y'}}
        spaced = json.dumps(obj, ensure_ascii=False)  # what is sent (with spaces)
        signed = json.dumps(obj, ensure_ascii=False, separators=(',', ':'))  # what was signed
        line, _ = self.post(spaced, signed_body=signed)
        self.assertIn("'raw_body': False", line)
        self.assertIn("'compact_ensure_ascii_false': True", line)
        self.assertIn("'compact_ensure_ascii_true': False", line)
        self.assertIn('non_ascii=True', line)

    def test_detects_sorted_ascii_serialization(self):
        obj = {'event': 'charge.created', 'payload': {'z': 1, 'a': 2}}
        sent = json.dumps(obj)
        signed = json.dumps(obj, separators=(',', ':'), sort_keys=True)
        line, _ = self.post(sent, signed_body=signed)
        self.assertIn("'compact_sorted_ensure_ascii_true': True", line)
