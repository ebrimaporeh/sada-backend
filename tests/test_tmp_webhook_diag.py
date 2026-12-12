# TEMPORARY - removed together with the diagnostic.
import hashlib, hmac, json
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase


class WebhookDiagnosticTest(APITestCase):
    @override_settings(MODEMPAY_WEBHOOK_SECRET='whsec-xyz', MODEMPAY_SECRET_KEY='sk-abc', MODEMPAY_PUBLIC_KEY='')
    def test_logs_only_booleans_and_never_secrets(self):
        body = json.dumps({'event': 'charge.created', 'payload': {'id': 'x', 'metadata': {}}})
        sig = hmac.new(b'sk-abc', body.encode(), hashlib.sha512).hexdigest()
        url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})
        with self.assertLogs('services.gateways.modempay', level='WARNING') as logs:
            self.client.post(url, data=body, content_type='application/json', HTTP_X_MODEM_SIGNATURE=sig)
        line = logs.output[0]
        self.assertIn("'MODEMPAY_WEBHOOK_SECRET': False", line)
        self.assertIn("'MODEMPAY_SECRET_API_KEY': True", line)
        self.assertIn("'MODEMPAY_PUBLIC_API_KEY': 'unset'", line)
        self.assertIn(f'body_len={len(body)}', line)
        for leaked in ('whsec-xyz', 'sk-abc', sig):
            self.assertNotIn(leaked, line)
