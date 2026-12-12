# TEMPORARY - removed together with the diagnostic.
import hashlib, hmac, json
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

SECRET = 'wh' + 'ab12' * 16


@override_settings(MODEMPAY_WEBHOOK_SECRET=SECRET)
class WebhookDiagnosticTest(APITestCase):
    def post(self, body, signed_body, key=SECRET.encode()):
        sig = hmac.new(key, signed_body.encode('utf-8'), hashlib.sha512).hexdigest()
        url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})
        with self.assertLogs('services.gateways.modempay', level='WARNING') as logs:
            self.client.post(url, data=body.encode('utf-8'), content_type='application/json', HTTP_X_MODEM_SIGNATURE=sig)
        return logs.output[0], sig

    def obj(self):
        return {'event': 'payment_intent.created', 'payload': {'z': 1, 'a': 'secret-value-123'}}

    def check_no_leaks(self, line, sig):
        for leaked in (SECRET, SECRET[2:], sig, 'secret-value-123'):
            self.assertNotIn(leaked, line)

    def test_raw_match_logs_event_and_keys_only(self):
        body = json.dumps(self.obj())
        line, sig = self.post(body, body)
        self.assertIn('event=payment_intent.created', line)
        self.assertIn("top_level_keys=['event', 'payload']", line)
        self.assertIn("matched=['full+raw']", line)
        self.check_no_leaks(line, sig)

    def test_detects_payload_only_signing(self):
        o = self.obj()
        line, sig = self.post(json.dumps(o), json.dumps(o['payload'], separators=(',', ':'), sort_keys=True))
        self.assertIn('full+payload_only_ascii_true_sorted', line)
        self.check_no_leaks(line, sig)

    def test_detects_key_without_prefix_and_hex_decoded_key(self):
        body = json.dumps(self.obj())
        line, _ = self.post(body, body, key=SECRET[2:].encode())
        self.assertIn('no_wh_prefix+raw', line)
        line, _ = self.post(body, body, key=bytes.fromhex(SECRET[2:]))
        self.assertIn('hex_decoded+raw', line)

    def test_detects_trailing_newline(self):
        body = json.dumps(self.obj())
        line, _ = self.post(body, body + '\n')
        self.assertIn('full+raw_plus_newline', line)
